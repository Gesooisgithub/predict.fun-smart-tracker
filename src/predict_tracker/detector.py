"""Signal detection: turn a stream of fills into a small number of alerts.

Two things matter for a tracked wallet and both are handled here:

* **Size** — a single fill (or a same-market/same-side batch) whose notional
  clears the threshold is a whale-sized move worth reporting.
* **Cadence** — many limit orders filling on the same market/side within a few
  minutes (the classic accumulation/distribution footprint) is a signal even
  when each individual fill is small.

To keep both without spamming, unreported fills are held in a per-wallet buffer
bounded by ``cluster_window``. On every evaluation the buffer is grouped by
(market, side, outcome); a group fires once when it clears a size or cadence
trigger, its fills are marked reported, and stale un-fired fills are dropped as
noise. This means a burst of small fills produces exactly one aggregated
alert, and a scatter of dust produces none.

:class:`Radar` is the deliberately simpler sibling for the platform-wide feed:
there is no cadence to track for wallets we don't follow, only "someone just
moved this much", so it fires on size alone and caps how many alerts one poll
may produce.
"""

from __future__ import annotations

from collections.abc import Container
from dataclasses import dataclass, field

from .config import Settings
from .predictfun import Trade


@dataclass
class Alert:
    wallet: str
    # How this wallet is shown: the owner's own label for it, else the
    # account's leaderboard name, else empty (the formatter then prints the
    # address). Filled in per owner by bot.py, after detection.
    username: str
    side: str
    outcome: str
    title: str
    category_slug: str
    kind: str                # "large" | "accumulation" | "radar"
    count: int
    total_usd: float
    total_size: float
    avg_price: float
    window_secs: int
    # How much of ``total_usd`` was taken rather than made — i.e. crossed the
    # spread instead of resting on the book. Kept as a number, not a label,
    # so the formatter owns the wording; ``None`` means unknown, which is
    # what an alert queued by an older build looks like.
    taker_usd: float | None = None
    market_id: int = 0
    condition_id: str = ""
    # The wallet's standing position on this market+outcome, fetched at
    # detection time; None when the lookup failed (the formatter then omits
    # the line). Only the size is shown — the average and PnL come free with
    # the same call and are kept for whoever wants them back.
    position_size: float | None = None
    position_avg_price: float | None = None
    position_pnl: float | None = None


def _aggregate(wallet: str, fills: list[dict], kind: str) -> Alert:
    """Fold one market/side/outcome group of fills into a single alert."""
    total_usd = sum(f["usd"] for f in fills)
    total_size = sum(f["size"] for f in fills)
    avg_price = (sum(f["price"] * f["size"] for f in fills) / total_size) if total_size else 0.0
    span = max(f["ts"] for f in fills) - min(f["ts"] for f in fills)
    first = fills[0]
    return Alert(
        wallet=wallet, username="",
        side=first["side"], outcome=first["outcome"],
        title=first["title"], category_slug=first["slug"],
        kind=kind, count=len(fills), total_usd=total_usd,
        total_size=total_size, avg_price=avg_price, window_secs=span,
        # .get: fills buffered by an older build have no maker flag, and a
        # restart shouldn't crash on them.
        taker_usd=sum(f["usd"] for f in fills if not f.get("maker", False)),
        market_id=first["mid"], condition_id=first["cid"],
    )


def _as_fill(t: Trade) -> dict:
    """The plain-dict form a fill is buffered and persisted in."""
    return {
        "ts": t.timestamp, "cid": t.condition_id, "mid": t.market_id,
        "side": t.side, "outcome": t.outcome, "size": t.size,
        "price": t.price, "usd": t.usd, "title": t.title,
        "slug": t.category_slug, "key": t.key, "maker": t.is_maker,
    }


# Seen-key retention. The feeds are cursor-bounded — a fetch only ever returns
# fills at or after the cursor — so a key older than the cursor can never come
# back and is safe to forget. The slack covers the deliberate one-millisecond
# rewind the client does to catch late siblings within the cursor's own
# second; the hard cap is a bound of last resort against pathological data.
SEEN_SLACK = 5
SEEN_MAX = 2000


def _prune_seen(seen: dict[str, int], cursor: int) -> dict[str, int]:
    kept = {k: ts for k, ts in seen.items() if ts >= cursor - SEEN_SLACK}
    if len(kept) > SEEN_MAX:
        newest = sorted(kept.items(), key=lambda kv: kv[1], reverse=True)[:SEEN_MAX]
        kept = dict(newest)
    return kept


@dataclass
class _WalletState:
    cursor: int = 0                       # newest timestamp already processed
    seen: dict[str, int] = field(default_factory=dict)  # fill key -> timestamp
    pending: list[dict] = field(default_factory=list)   # unreported fills

    def to_dict(self) -> dict:
        return {"cursor": self.cursor, "seen": self.seen, "pending": self.pending}

    @classmethod
    def from_dict(cls, d: dict) -> "_WalletState":
        raw = d.get("seen") or {}
        return cls(
            cursor=int(d.get("cursor", 0)),
            seen={str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {},
            pending=list(d.get("pending", [])),
        )


class Detector:
    """Stateful across polls; persisted via :meth:`export`/:meth:`load`."""

    def __init__(self):
        self._state: dict[str, _WalletState] = {}

    # --- persistence -----------------------------------------------------

    def load(self, data: dict) -> None:
        self._state = {w: _WalletState.from_dict(s) for w, s in data.items()}

    def export(self) -> dict:
        return {w: s.to_dict() for w, s in self._state.items()}

    def cursor_for(self, wallet: str) -> int:
        return self._state.get(wallet, _WalletState()).cursor

    def prime(self, wallet: str, now_ts: int) -> None:
        """Register a freshly-added wallet so we only report *future* trades.

        Deliberately a no-op when the wallet already has state: an existing
        cursor is hard-won progress and must not be rewound by a redundant
        add. To *reset* a wallet back to "now" — re-approving a user whose
        cursor went stale while they were away — call :meth:`forget` first.
        """
        self._state.setdefault(wallet, _WalletState(cursor=now_ts))

    def forget(self, wallet: str) -> None:
        self._state.pop(wallet, None)

    # --- core ------------------------------------------------------------

    def ingest(self, wallet: str, trades: list[Trade], settings: Settings,
               now_ts: int) -> list[Alert]:
        """Feed new fills for one wallet and return any alerts they trigger."""
        st = self._state.setdefault(wallet, _WalletState())
        # Anything older than the cursor has already been through here: the
        # feed is fetched with that cursor as a lower bound, so an older fill
        # can only be a re-delivery. Refusing it makes ingest idempotent even
        # when a pruned key is no longer around to recognise it.
        cutoff = st.cursor - SEEN_SLACK

        for t in trades:
            if t.timestamp < cutoff or t.key in st.seen:
                continue
            st.seen[t.key] = t.timestamp
            st.cursor = max(st.cursor, t.timestamp)
            st.pending.append(_as_fill(t))

        st.seen = _prune_seen(st.seen, st.cursor)
        return self._evaluate(wallet, settings, now_ts)

    def _evaluate(self, wallet: str, settings: Settings, now_ts: int) -> list[Alert]:
        st = self._state[wallet]

        # Drop fills older than the observation window (noise that never grouped
        # into anything worth reporting).
        fresh = [f for f in st.pending if now_ts - f["ts"] <= settings.cluster_window]

        # Group per outcome too: a BUY on "Yes" and a BUY on "No" of the same
        # market are opposite bets and must never be summed into one alert.
        groups: dict[tuple[str, str, str], list[dict]] = {}
        for f in fresh:
            groups.setdefault((f["cid"], f["side"], f["outcome"]), []).append(f)

        alerts: list[Alert] = []
        reported: set[str] = set()

        for fills in groups.values():
            total_usd = sum(f["usd"] for f in fills)
            count = len(fills)

            large = total_usd >= settings.min_trade_usd
            # Cadence trigger: several fills in the window whose combined size
            # clears its own (much lower) floor — catches accumulation below
            # the single-trade bar without firing on dust.
            accumulation = (
                count >= settings.cluster_min_trades
                and total_usd >= settings.cluster_min_usd
            )

            if not (large or accumulation):
                continue  # keep buffering; a later poll may push it over

            alerts.append(_aggregate(wallet, fills, "large" if large else "accumulation"))
            for f in fills:
                reported.add(f["key"])

        st.pending = [f for f in fresh if f["key"] not in reported]
        return alerts


# How many radar alerts one poll may emit per owner. The platform-wide feed
# has no per-wallet bound, so a burst of large trades (a resolution, a sports
# final) could otherwise arrive as dozens of messages at once; the biggest
# ones are kept and the rest are dropped with a log line.
RADAR_MAX_PER_POLL = 10


class Radar:
    """Size-only detection over the platform-wide feed.

    Separate from :class:`Detector` because the two answer different
    questions. The detector tracks *known* wallets over time, so it keeps a
    per-wallet buffer and can reason about cadence. The radar exists to
    surface wallets we've never seen, where there is no history to speak of —
    only "this trade was big". Keeping them apart also keeps each owner's
    radar threshold from leaking into their tracked-wallet threshold.
    """

    def __init__(self):
        self.cursor: int = 0
        self.seen: dict[str, int] = {}   # fill key -> timestamp

    def load(self, data: dict) -> None:
        self.cursor = int(data.get("cursor", 0))
        raw = data.get("seen") or {}
        self.seen = ({str(k): int(v) for k, v in raw.items()}
                     if isinstance(raw, dict) else {})

    def export(self) -> dict:
        return {"cursor": self.cursor, "seen": self.seen}

    def prime(self, now_ts: int) -> None:
        """Start from "now" so switching the radar on never replays history."""
        if self.cursor == 0:
            self.cursor = now_ts

    def ingest(self, trades: list[Trade], min_usd: float,
               max_alerts: int = RADAR_MAX_PER_POLL,
               muted: Container[str] = ()) -> list[Alert]:
        if min_usd <= 0:
            return []
        cutoff = self.cursor - SEEN_SLACK  # see Detector.ingest
        groups: dict[tuple[str, str, str, str], list[dict]] = {}
        for t in trades:
            if t.timestamp < cutoff or t.key in self.seen:
                continue
            self.seen[t.key] = t.timestamp
            self.cursor = max(self.cursor, t.timestamp)
            # A muted (paused) wallet's fill is still consumed — seen, cursor
            # advanced — so it can't resurface later, and it can't take one
            # of the capped slots from a wallet that is allowed to alert.
            if t.wallet in muted:
                continue
            groups.setdefault(
                (t.wallet, t.condition_id, t.side, t.outcome), []
            ).append(_as_fill(t))
        self.seen = _prune_seen(self.seen, self.cursor)

        alerts = [
            _aggregate(wallet, fills, "radar")
            for (wallet, _, _, _), fills in groups.items()
            if sum(f["usd"] for f in fills) >= min_usd
        ]
        # Biggest first, so if the cap bites it drops the least interesting.
        alerts.sort(key=lambda a: a.total_usd, reverse=True)
        return alerts[:max_alerts]
