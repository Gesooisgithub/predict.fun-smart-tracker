"""Configuration handling.

Two layers:

* ``Secrets`` — read once from the environment (``.env``). Never persisted to
  disk, never editable from Telegram. Contains the bot token, the set of admin
  user ids, and the Predict API key.
* ``Settings`` — the mutable, user-facing configuration (wallets, thresholds,
  timings). Seeded from the environment on first run, then owned by
  ``data/settings.json`` so changes made from inside Telegram survive restarts.

This split keeps anything sensitive out of the writable JSON state and out of
version control, while letting the operator reconfigure the bot live.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Predict runs the same REST API on two chains. Testnet needs no API key at
# all, which is what makes it possible to build and test the whole bot before
# a mainnet key has been issued.
NETWORKS = {
    "mainnet": "https://api.predict.fun/v1",
    "testnet": "https://api-testnet.predict.fun/v1",
}

# Documented default quota for an API key (and for unauthenticated testnet
# use): 240 requests/minute. It is only the starting assumption — the API
# states the real figure per key in ``ratelimit-limit``, and the budget
# switches to that as soon as a response arrives (``Tracker.allowed_rpm``).
RATE_LIMIT_RPM = 240

# Fraction of the quota the polling loop may claim. The rest is headroom for
# position lookups, the leaderboard name index, and bursts after downtime.
RATE_BUDGET_FRACTION = 0.75


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


@dataclass(frozen=True)
class Secrets:
    """Immutable secrets sourced exclusively from the environment."""

    bot_token: str
    admin_ids: frozenset[int]
    api_key: str
    network: str
    guild_id: int = 0

    @property
    def base_url(self) -> str:
        return NETWORKS[self.network]

    @classmethod
    def from_env(cls) -> "Secrets":
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            raise SystemExit(
                "Missing DISCORD_BOT_TOKEN. "
                "Copy .env.example to .env and fill it in."
            )

        admins: set[int] = set()
        for part in os.getenv("ADMIN_IDS", "").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                uid = int(part)
            except ValueError:
                continue
            # Discord snowflakes are always positive; anything else is a
            # typo, and only a *user* id can own settings and receive the
            # alerts they produce.
            if uid > 0:
                admins.add(uid)
        if not admins:
            raise SystemExit(
                "ADMIN_IDS must list at least one Discord *user* id: that's "
                "who can configure the bot and where its alerts are sent. "
                "Enable Developer Mode in Discord, then right-click your "
                "name → Copy User ID."
            )

        try:
            guild_id = int(os.getenv("DISCORD_GUILD_ID", "0").strip() or 0)
        except ValueError:
            raise SystemExit("DISCORD_GUILD_ID must be a numeric server id.")

        api_key = os.getenv("PREDICT_API_KEY", "").strip()
        # Unset network follows the key: with one you almost certainly mean
        # mainnet, without one testnet is the only thing that can work.
        network = (os.getenv("PREDICT_NETWORK", "").strip().lower()
                   or ("mainnet" if api_key else "testnet"))
        if network not in NETWORKS:
            raise SystemExit(
                f"PREDICT_NETWORK must be one of {', '.join(NETWORKS)} "
                f"(got {network!r})."
            )
        if network == "mainnet" and not api_key:
            raise SystemExit(
                "PREDICT_NETWORK=mainnet requires PREDICT_API_KEY "
                "(request one at https://developers.predict.fun). "
                "Leave the key empty to run against testnet instead."
            )

        return cls(bot_token=token, admin_ids=frozenset(admins),
                   api_key=api_key, network=network, guild_id=guild_id)


def _parse_wallets(raw: str) -> dict[str, str]:
    """Parse ``addr=Label,addr2=Label2`` (label optional) into a dict.

    Addresses are normalised to lowercase so lookups are case-insensitive. An
    unlabeled wallet is stored with an empty label: the formatter falls back
    to the account's leaderboard name, then to the address itself.
    """
    wallets: dict[str, str] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" in chunk:
            addr, label = chunk.split("=", 1)
        else:
            addr, label = chunk, ""
        addr = addr.strip().lower()
        label = label.strip()
        if addr:
            wallets[addr] = label
    return wallets


@dataclass
class Settings:
    """Mutable configuration, persisted to ``settings.json``."""

    wallets: dict[str, str] = field(default_factory=dict)
    min_trade_usd: float = 1000.0
    # Target seconds between polls; 0 means "as fast as the rate limit
    # allows". Either way it's only a target — see Tracker.effective_interval.
    poll_interval: int = 0
    cluster_window: int = 300
    cluster_min_trades: int = 3
    cluster_min_usd: float = 100.0
    # Global whale radar: alert on *any* wallet's trade at or above this
    # notional, tracked or not. 0 disables it. Costs one request per poll in
    # total, regardless of how many wallets are tracked.
    radar_min_usd: float = 0.0
    # Wallets muted with /pause: still listed, still named, still counted
    # against the per-user cap, but never polled and never alerted on — the
    # radar included. A list rather than a flag inside ``wallets`` so that
    # dict keeps the shape older settings files already have.
    paused: list[str] = field(default_factory=list)

    def active_wallets(self) -> list[str]:
        """Tracked wallets that are not paused: the ones worth a request."""
        return [w for w in self.wallets if w not in self.paused]

    # --- persistence -----------------------------------------------------

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            wallets=_parse_wallets(os.getenv("TRACKED_WALLETS", "")),
            min_trade_usd=float(os.getenv("MIN_TRADE_USD", "1000")),
            poll_interval=int(os.getenv("POLL_INTERVAL", "0")),
            cluster_window=int(os.getenv("CLUSTER_WINDOW", "300")),
            cluster_min_trades=int(os.getenv("CLUSTER_MIN_TRADES", "3")),
            cluster_min_usd=float(os.getenv("CLUSTER_MIN_USD", "100")),
            radar_min_usd=float(os.getenv("RADAR_MIN_USD", "0")),
        )

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        """Build from a persisted dict, defaulting any missing/unknown keys.

        Shared by the admins' ``settings.json`` and every private user's
        embedded settings inside ``users.json``, so both get the same
        forward/backward-compatible parsing for free.
        """
        base = cls().__dict__
        base.update({k: v for k, v in data.items() if k in base})
        return cls(**base)

    @classmethod
    def load(cls, path: Path) -> "Settings":
        """Load from disk, seeding from the environment on first run."""
        if path.exists():
            return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
        settings = cls.from_env()
        settings.save(path)
        return settings

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(path)  # atomic swap; never leaves a half-written file
