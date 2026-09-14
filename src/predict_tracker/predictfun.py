"""Thin async client for the public Predict.fun REST API.

Everything the tracker needs comes from three read-only endpoints, all of
which take just the API key — no JWT, so any wallet can be watched, not only
our own:

* ``GET /orders/matches`` — the fill feed. Filterable by ``signerAddress``
  (one wallet at a time), by ``minValueUsdtWei`` and by ``executedAfter``,
  sorted ``executedAt DESC``. Each record already embeds the full market, so
  one call yields everything an alert needs.
* ``GET /positions/{address}`` — the wallet's holdings on a market, including
  its average buy price and unrealised PnL.
* ``GET /leaderboard`` — the only public place where an address is paired
  with an account name; we keep a small cached index of it so alerts can say
  who traded instead of only printing a hex string.

Two API facts drive the parsing below and are easy to get wrong:

* **Each fill carries its own outcome, side and price.** Predict matches
  complementary orders (a bid on *Yes* against a bid on *No*), so the taker's
  outcome differs from the maker's in most matches and their prices differ
  too. A fill is only ever interpreted through its own fields.
* **Every amount and price is an 18-decimal wei string**, and the collateral
  (USDT on BNB Chain) is 18 decimals as well, so a notional is
  ``amount * price / 1e36``.

Reference: https://dev.predict.fun  ·  spec: https://api.predict.fun/docs
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime

import httpx

log = logging.getLogger(__name__)

WEI = 10**18

# The API rejects an ``executedAfter`` below this with a 400: it checks the
# value really looks like a millisecond timestamp (this is 2001-09-09). An
# unprimed cursor therefore has to be sent as "no lower bound" instead.
MIN_EXECUTED_AFTER_MS = 1_000_000_000_000

# How long the leaderboard-derived name index stays fresh.
NAME_INDEX_TTL = 1800


@dataclass(frozen=True)
class Trade:
    """A single normalised fill belonging to one wallet."""

    wallet: str             # lowercase signer address of *this* fill
    tx_hash: str
    settlement_id: str
    order_hash: str
    timestamp: int          # unix seconds
    market_id: int
    condition_id: str
    category_slug: str      # the predict.fun/market/<slug> page
    side: str               # BUY | SELL
    outcome: str            # "Yes" / "No" / candidate name
    size: float             # shares
    price: float            # 0..1
    usd: float              # notional in USDT
    title: str              # the market question
    # True when this fill was a resting order someone else traded against.
    # The taker crossed the spread to get done; a maker was sitting on the
    # book and got hit — which is what a market maker's inventory looks like,
    # and reads very differently from a whale in a hurry.
    is_maker: bool = False

    @property
    def key(self) -> str:
        """Stable de-duplication key for this fill.

        One settlement can fill several orders, and one order can be filled
        by several settlements, so neither id alone is unique — the pair is.
        """
        return f"{self.settlement_id}:{self.order_hash}:{self.size}"


@dataclass(frozen=True)
class Position:
    """A wallet's standing position on one market outcome."""

    size: float
    avg_price: float
    pnl_usd: float


def _to_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _wei(value: object) -> float:
    """Parse an 18-decimal wei string into a plain float."""
    return _to_float(value) / WEI


def _epoch(value: object) -> int:
    """Parse ``2026-09-12T20:24:37.000Z`` into unix seconds."""
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        # fromisoformat only learned to accept the "Z" suffix in 3.11.
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _after_params(since_ts: int) -> dict:
    """The ``executedAfter`` filter for a cursor, if it can carry one.

    The bound is *exclusive* and in milliseconds, so it is rewound by one:
    a sibling fill published late within the cursor's own second is then
    re-delivered rather than skipped, and key-level dedup drops the
    duplicate. A cursor too old to be a plausible timestamp (i.e. an
    unprimed zero) is sent as no filter at all rather than as a 400.
    """
    after = int(since_ts) * 1000 - 1
    return {"executedAfter": after} if after >= MIN_EXECUTED_AFTER_MS else {}


def _fills(match: dict) -> list[tuple[dict, bool]]:
    """Every order fill in a match, each flagged as maker or taker."""
    out: list[tuple[dict, bool]] = []
    taker = match.get("taker")
    if isinstance(taker, dict):
        out.append((taker, False))
    for maker in match.get("makers") or []:
        if isinstance(maker, dict):
            out.append((maker, True))
    return out


def _parse_match(match: dict, wallet: str | None) -> list[Trade]:
    """Turn one match event into the fills belonging to ``wallet``.

    ``wallet=None`` keeps every fill in the match — that's the radar feed,
    where the point is precisely to find wallets we don't know yet.
    """
    if not isinstance(match, dict):
        return []
    market = match.get("market") or {}
    ts = _epoch(match.get("executedAt"))
    tx_hash = str(match.get("transactionHash") or "")
    settlement_id = str(match.get("settlementId") or tx_hash)
    title = str(market.get("question") or market.get("title") or "Unknown market")
    try:
        market_id = int(market.get("id"))
    except (TypeError, ValueError):
        market_id = 0

    trades: list[Trade] = []
    for fill, is_maker in _fills(match):
        signer = str(fill.get("signer") or "").lower()
        if not signer or (wallet is not None and signer != wallet):
            continue
        size = _wei(fill.get("amount"))
        price = _wei(fill.get("price"))
        usd = size * price
        if size <= 0 or usd <= 0:
            continue
        outcome = fill.get("outcome") or {}
        # A bid buys the outcome it names, an ask sells it. Both sides of a
        # match can be bids (on complementary outcomes), so this must be read
        # per fill and never inferred from the counterparty.
        quote = str(fill.get("quoteType") or "").lower()
        side = "BUY" if quote == "bid" else "SELL" if quote == "ask" else "TRADE"
        trades.append(Trade(
            wallet=signer,
            tx_hash=tx_hash,
            settlement_id=settlement_id,
            order_hash=str(fill.get("hash") or ""),
            timestamp=ts,
            market_id=market_id,
            condition_id=str(market.get("conditionId") or ""),
            category_slug=str(market.get("categorySlug") or ""),
            side=side,
            outcome=str(outcome.get("name") or ""),
            size=size,
            price=price,
            usd=usd,
            title=title,
            is_maker=is_maker,
        ))
    return trades


class PredictClient:
    """Reads the public feeds, newest first, bounded by a timestamp cursor."""

    def __init__(self, base_url: str, api_key: str = "", timeout: float = 20.0,
                 page_size: int = 150,
                 transport: httpx.AsyncBaseTransport | None = None):
        # 150 is the server's hard page cap; asking for more silently returns
        # 150 anyway.
        self._page_size = min(page_size, 150)
        headers = {"User-Agent": "predictfun-smart-tracker/1.0"}
        if api_key:
            headers["x-api-key"] = api_key
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers=headers,
            transport=transport,  # tests inject a MockTransport here
        )
        # Last values of the API's own rate-limit headers, surfaced in
        # /status so the operator can see how close the poll loop is running
        # to the quota. ``rate_limit`` is the quota this key actually has,
        # which is not always the documented default, and the budget follows
        # it. Both are None until the first successful call.
        self.rate_remaining: int | None = None
        self.rate_limit: int | None = None
        self._names: dict[str, str] = {}
        self._names_ts: float = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- plumbing ---------------------------------------------------------

    async def _get(self, path: str, params: dict) -> dict | None:
        """GET one page; ``None`` on any failure (the caller then gives up).

        Failures are never raised: a transient API error must cost us one
        poll, not the recurring job.
        """
        try:
            resp = await self._client.get(path, params=params)
            remaining = resp.headers.get("ratelimit-remaining")
            if remaining is not None:
                self.rate_remaining = int(_to_float(remaining, -1))
            limit = resp.headers.get("ratelimit-limit")
            if limit is not None:
                stated = int(_to_float(limit, 0))
                if stated > 0:
                    self.rate_limit = stated
            if resp.status_code == 429:
                log.warning("rate limited by Predict (%s); backing off a poll", path)
                return None
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("GET %s failed: %s", path, exc)
            return None
        return data if isinstance(data, dict) else None

    async def _match_pages(self, params: dict, max_pages: int) -> list[dict] | None:
        """Follow the match feed's cursor; ``None`` if any page failed.

        All-or-nothing on purpose: a half-read feed would let the caller
        advance its cursor past fills it never saw, turning one transient
        error into a permanent hole.
        """
        collected: list[dict] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = dict(params, first=self._page_size)
            if cursor:
                page["after"] = cursor
            data = await self._get("/orders/matches", page)
            if data is None:
                return None
            rows = data.get("data")
            if not isinstance(rows, list) or not rows:
                break
            collected.extend(rows)
            cursor = data.get("cursor")
            if not cursor or len(rows) < self._page_size:
                break
        return collected

    # --- feeds ------------------------------------------------------------

    async def fetch_new_trades(self, wallet: str, since_ts: int,
                               max_pages: int = 5) -> list[Trade]:
        """Fills by ``wallet`` at or after ``since_ts`` (unix seconds)."""
        params = {"signerAddress": wallet, **_after_params(since_ts)}
        rows = await self._match_pages(params, max_pages)
        if rows is None:
            return []
        wanted = wallet.lower()
        return [t for row in rows for t in _parse_match(row, wanted)]

    async def fetch_recent_trades(self, since_ts: int, min_usd: float = 0.0,
                                  max_pages: int = 3) -> list[Trade]:
        """Every wallet's fills at or after ``since_ts`` — the radar feed.

        ``minValueUsdtWei`` does the filtering server-side, which is what
        keeps a platform-wide feed to a single request per poll.
        """
        params: dict = dict(_after_params(since_ts))
        if min_usd > 0:
            params["minValueUsdtWei"] = str(int(min_usd * WEI))
        rows = await self._match_pages(params, max_pages)
        if rows is None:
            return []
        return [t for row in rows for t in _parse_match(row, None)]

    async def fetch_position(self, address: str, market_id: int,
                             outcome: str) -> Position | None:
        """The wallet's holding on one market outcome.

        Returns a zero position for "sold out" and ``None`` only when the
        lookup failed, so the formatter can tell the two apart and simply
        omit the line in the latter case.
        """
        if not market_id:
            return None
        data = await self._get(f"/positions/{address}", {"marketId": market_id})
        if data is None:
            return None
        rows = data.get("data")
        if not isinstance(rows, list):
            return None
        wanted = outcome.strip().lower()
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str((row.get("outcome") or {}).get("name") or "").strip().lower()
            if name == wanted:
                return Position(
                    size=_wei(row.get("amount")),
                    avg_price=_to_float(row.get("averageBuyPriceUsd")),
                    pnl_usd=_to_float(row.get("pnlUsd")),
                )
        return Position(size=0.0, avg_price=0.0, pnl_usd=0.0)

    # --- account names ----------------------------------------------------

    async def refresh_names(self, max_pages: int = 5, force: bool = False) -> int:
        """Rebuild the address→name index from the points leaderboard.

        This is the only public pairing of an address with an account name on
        Predict: portfolio pages are keyed by address, not by name, and the
        match feed carries the address alone. Ranked accounts are exactly the cohort worth
        following, so the index covers the interesting wallets cheaply — a
        handful of requests every half hour.
        """
        if not force and self._names and time.time() - self._names_ts < NAME_INDEX_TTL:
            return len(self._names)
        names: dict[str, str] = {}
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict = {"first": 100}
            if cursor:
                params["after"] = cursor
            data = await self._get("/leaderboard", params)
            if data is None:
                break  # keep whatever we already had; this is best-effort
            rows = data.get("data")
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                addr = str(row.get("address") or "").lower()
                name = str(row.get("name") or "").strip()
                if addr and name:
                    names[addr] = name
            cursor = data.get("cursor")
            if not cursor:
                break
        if names:
            self._names = names
            self._names_ts = time.time()
        return len(self._names)

    def name_for(self, address: str) -> str:
        """Cached account name for an address, or ``""`` if unknown."""
        return self._names.get(address.lower(), "")

    async def resolve_name(self, name: str) -> tuple[str, str] | None:
        """Resolve an account name to ``(address, official_name)``.

        Only an exact (case-insensitive) match counts, so a typo can never
        silently track a stranger. Limited to leaderboard-ranked accounts —
        Predict exposes no public user search.
        """
        await self.refresh_names()
        wanted = name.strip().lstrip("@").lower()
        for addr, official in self._names.items():
            if official.lower() == wanted:
                return addr, official
        return None
