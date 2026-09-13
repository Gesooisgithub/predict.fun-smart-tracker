"""Private per-user records for the multi-tenant tracking layer.

Kept separate from ``config.py``, whose docstring scopes it to exactly two
layers (``Secrets``, ``Settings``) — this is a third, orthogonal concept: who
is allowed to use the bot privately, and what each of them tracks.

Each approved user gets their own ``Settings`` (wallets, threshold, cadence,
radar) — the very same dataclass the admins share — so the menu/command code
in ``bot.py`` can treat a private user's config and the admins' config
identically. Persisted via the existing generic ``StateStore``, so a crash
mid-write can never corrupt ``data/users.json``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Settings, _as_bool
from .store import StateStore

log = logging.getLogger(__name__)

# UserRecord.status values. Plain string literals, not an enum — matches the
# rest of this codebase's style (see Alert.kind in detector.py).
PENDING = "pending"
APPROVED = "approved"
BANNED = "banned"


def new_user_settings() -> Settings:
    """What a brand-new private user starts with.

    Stated in full, so the starting point stays visible here rather than
    drifting with Settings' field defaults. The radar starts off: it is a
    platform-wide feed and should be an explicit choice, not a surprise.
    """
    return Settings(
        min_trade_usd=1000.0,
        cluster_min_trades=3,
        cluster_window=300,      # 5 minutes
        cluster_min_usd=500.0,
        radar_min_usd=0.0,
    )


@dataclass
class UserRecord:
    status: str = PENDING
    settings: Settings = field(default_factory=new_user_settings)
    created_ts: int = 0
    display_name: str = ""  # for admin listings only, never shown in alerts

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "settings": asdict(self.settings),
            "created_ts": self.created_ts,
            "display_name": self.display_name,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "UserRecord":
        raw = d.get("settings")
        return cls(
            status=str(d.get("status", PENDING)),
            # A record with no settings block at all is treated as brand new,
            # so it lands on the same starting point as a fresh signup rather
            # than on Settings' own (stricter) field defaults.
            settings=Settings.from_dict(raw) if isinstance(raw, dict) and raw
            else new_user_settings(),
            created_ts=int(d.get("created_ts", 0)),
            display_name=str(d.get("display_name", "")),
        )


class UsersStore:
    """Owns every private user's record plus the open-signup flag.

    Never touches the admins' shared Settings/Detector — those keep living
    exactly where they already did, in ``settings.json``/``state.json``.
    """

    def __init__(self, path: Path):
        self._state = StateStore(path)
        self.open_signup: bool = False
        self.users: dict[int, UserRecord] = {}

    @classmethod
    def load(cls, path: Path) -> "UsersStore":
        store = cls(path)
        if path.exists():
            raw = store._state.load()
            store.open_signup = bool(raw.get("open_signup", False))
            # Skip anything unreadable rather than raising: a single hand-
            # edited or truncated entry must cost that one user their record,
            # never take the whole bot down at startup. Matches StateStore's
            # own best-effort contract.
            for uid, rec in (raw.get("users") or {}).items():
                try:
                    store.users[int(uid)] = UserRecord.from_dict(rec)
                except (TypeError, ValueError, AttributeError):
                    log.warning("skipping malformed user entry %r", uid)
        else:
            # First run only: seed from the environment, like Settings.load().
            store.open_signup = _as_bool(os.getenv("OPEN_SIGNUP"), False)
            store.save()
        return store

    def save(self) -> None:
        self._state.save({
            "open_signup": self.open_signup,
            "users": {str(uid): rec.to_dict() for uid, rec in self.users.items()},
        })

    # --- lookups -----------------------------------------------------------

    def get(self, user_id: int) -> UserRecord | None:
        return self.users.get(user_id)

    def pending(self) -> list[tuple[int, UserRecord]]:
        return [(uid, r) for uid, r in self.users.items() if r.status == PENDING]

    def approved(self) -> list[tuple[int, UserRecord]]:
        return [(uid, r) for uid, r in self.users.items() if r.status == APPROVED]

    # --- transitions ---------------------------------------------------
    # None of these prime/forget any Detector — the caller (bot.py, which owns
    # the per-user Detector map) is responsible for priming wallets to "now"
    # on approval/re-approval so a returning user never gets a history replay.

    def create_pending(self, user_id: int, now_ts: int, display_name: str = "",
                       approved: bool = False) -> UserRecord:
        rec = UserRecord(status=APPROVED if approved else PENDING,
                         created_ts=now_ts, display_name=display_name)
        self.users[user_id] = rec
        self.save()
        return rec

    def approve(self, user_id: int) -> UserRecord | None:
        rec = self.users.get(user_id)
        if rec is None:
            return None
        rec.status = APPROVED
        self.save()
        return rec

    def deny(self, user_id: int) -> bool:
        """Reject a pending request; returns False if there was none to reject.

        Only pops a *pending* record — a stale Deny button tapped after the
        same user was separately approved must never delete their now-live
        settings. Use ban() to revoke someone already approved.
        """
        rec = self.users.get(user_id)
        if rec is None or rec.status != PENDING:
            return False
        self.users.pop(user_id, None)
        self.save()
        return True

    def ban(self, user_id: int) -> UserRecord | None:
        rec = self.users.get(user_id)
        if rec is None:
            return None
        rec.status = BANNED
        self.save()
        return rec
