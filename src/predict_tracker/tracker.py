"""The tracking core: state, polling and who owns what.

Deliberately free of any Discord type — everything here is about *what* to
alert on, never *how* to deliver it. ``bot.py`` drives this on a timer and
``delivery.py`` takes the resulting queue to Discord.

Two parallel, independent kinds of configuration share one process:

* **The admin config** — ``Tracker.settings``/``Tracker.detector``, seeded
  from the environment and editable by every ``ADMIN_IDS`` user, who share
  this one config and each receive its alerts at their own destination.
* **Private users** — anyone approved (via admin approval, or automatically
  once open signup is on) gets their own wallets/thresholds/cadence/radar and
  their own alerts (``Tracker.users``, ``Tracker.user_detectors``).

Polling shares one Predict fetch per unique wallet address across every owner
tracking it and fans the result out to each owner's own
``Detector``/``Settings``, so thresholds stay fully independent per owner
while the network footprint doesn't multiply with the number of people using
the bot — which matters here, because the API's 240 requests/minute is a hard
ceiling on how many wallets the whole bot can watch.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import (
    RATE_BUDGET_FRACTION,
    RATE_LIMIT_RPM,
    Secrets,
    Settings,
)
from .delivery import Destinations
from .detector import Alert, Detector, Radar
from .predictfun import PredictClient
from .store import StateStore
from .users import APPROVED, PENDING, UsersStore

log = logging.getLogger(__name__)

# Give up on an undelivered alert after this long — by then it's stale news.
OUTBOX_MAX_AGE = 3600

# A poll_interval of 0 means "as fast as the rate limit allows", recomputed
# every tick. Anything else is a target the rate limit can still slow down.
AUTO_INTERVAL = 0
MIN_POLL_INTERVAL = 10
# With no wallets and no radar a poll makes no requests at all, so there's
# nothing to be fast about.
IDLE_POLL_INTERVAL = 60

# Ceiling on how many wallets one *private* user may track. Every wallet costs
# a Predict request per poll, shared by everyone: without a cap a single user
# could push the whole bot past the API's rate limit and starve everyone else
# of alerts. Admins are exempt — the shared config is the operator's own, and
# they can raise this for everyone via the environment.
MAX_WALLETS_PER_USER = int(os.getenv("MAX_WALLETS_PER_USER", "10"))


@dataclass
class Owner:
    """One configuration and the people its alerts are sent to."""

    detector: Detector
    radar: Radar
    settings: Settings
    recipients: list[int]


class Tracker:
    """Owns the long-lived collaborators and the polling logic."""

    def __init__(self, secrets: Secrets, settings: Settings, data_dir: Path):
        self.secrets = secrets
        self.settings = settings
        self._settings_path = data_dir / "settings.json"
        self._state = StateStore(data_dir / "state.json")
        self.client = PredictClient(secrets.base_url, secrets.api_key)
        self.destinations = Destinations.load(data_dir / "destinations.json")

        self.detector = Detector()
        self.radar = Radar()
        raw = self._state.load()
        self.detector.load(raw.get("detector", {}))
        self.radar.load(raw.get("radar", {}))
        # Alerts detected but not yet delivered; drained (with retry) each
        # tick. Each entry carries the ``user_id`` it is destined for — the
        # destination itself is resolved at send time, so rebinding a channel
        # never strands a queued alert.
        self.outbox: list[dict] = [x for x in raw.get("outbox", [])
                                   if isinstance(x, dict)]

        # --- private multi-user layer: separate files, additive ------------
        self.users = UsersStore.load(data_dir / "users.json")
        self._user_state = StateStore(data_dir / "user_state.json")
        user_raw = self._user_state.load()
        self.user_detectors: dict[int, Detector] = {}
        self.user_radars: dict[int, Radar] = {}
        for uid in self.users.users:
            blob = user_raw.get(str(uid), {})
            det, rad = Detector(), Radar()
            det.load(blob.get("detector", {}))
            rad.load(blob.get("radar", {}))
            self.user_detectors[uid] = det
            self.user_radars[uid] = rad

        # Never replay history: prime any wallet we've not seen before to
        # "now" — for the admin config, and for every approved private user.
        now = int(time.time())
        for wallet in settings.active_wallets():
            if self.detector.cursor_for(wallet) == 0:
                self.detector.prime(wallet, now)
        for uid, rec in self.users.approved():
            det = self.user_detectors.setdefault(uid, Detector())
            self.user_radars.setdefault(uid, Radar())
            for wallet in rec.settings.active_wallets():
                if det.cursor_for(wallet) == 0:
                    det.prime(wallet, now)
        self.persist_state()
        self.persist_user_state()

    # --- persistence helpers ---------------------------------------------

    def save_settings(self) -> None:
        self.settings.save(self._settings_path)

    def persist_state(self) -> None:
        self._state.save({
            "detector": self.detector.export(),
            "radar": self.radar.export(),
            "outbox": self.outbox,
        })

    def persist_user_state(self) -> None:
        self._user_state.save({
            str(uid): {
                "detector": det.export(),
                "radar": self.user_radars.get(uid, Radar()).export(),
            }
            for uid, det in self.user_detectors.items()
        })

    # --- owners -----------------------------------------------------------

    def owners(self) -> list[Owner]:
        """The admin config plus every approved private user.

        Resolved fresh on each poll, and captured up front there, so someone
        approved, denied or banned mid-tick simply takes effect from the next
        one instead of mutating a pass in flight.
        """
        out = [Owner(self.detector, self.radar, self.settings,
                     sorted(self.secrets.admin_ids))]
        for uid, rec in self.users.approved():
            out.append(Owner(
                self.user_detectors.setdefault(uid, Detector()),
                self.user_radars.setdefault(uid, Radar()),
                rec.settings, [uid],
            ))
        return out

    # --- rate budget ------------------------------------------------------

    def feeds(self) -> int:
        """Requests one poll costs: one per unique unpaused wallet, plus the radar."""
        wallets: set[str] = set()
        radar = False
        for owner in self.owners():
            wallets |= set(owner.settings.active_wallets())
            radar = radar or owner.settings.radar_min_usd > 0
        return len(wallets) + (1 if radar else 0)

    def allowed_rpm(self) -> int:
        """Requests per minute the poll loop may claim.

        A key's quota is whatever the API says it is: the documented 240 is
        only the default, ours answers 250, so the budget follows the
        ``ratelimit-limit`` header and falls back to the documented figure
        until the first response arrives. The quarter left on the table is
        not caution for its own sake — position lookups, the leaderboard
        name index and catch-up bursts after downtime spend from the same
        quota, and none of them are counted in ``needed``.
        """
        stated = self.client.rate_limit
        return max(int((stated or RATE_LIMIT_RPM) * RATE_BUDGET_FRACTION), 1)

    def rate_budget(self, interval: int | None = None) -> tuple[int, int, int]:
        """``(feeds, requests_per_minute_needed, requests_per_minute_allowed)``."""
        interval = max(int(interval or self.settings.poll_interval), 1)
        feeds = self.feeds()
        needed = math.ceil(feeds * 60 / interval)
        return feeds, needed, self.allowed_rpm()

    def min_interval(self) -> int:
        """Fastest poll interval the rate limit allows at the current size."""
        feeds = self.feeds()
        allowed = self.allowed_rpm()
        return max(math.ceil(feeds * 60 / allowed), MIN_POLL_INTERVAL) if feeds             else MIN_POLL_INTERVAL

    def effective_interval(self) -> int:
        """How often the loop should actually run, right now.

        ``settings.poll_interval`` is a *target*, not a promise: the API's
        rate limit is a floor under it, because a wallet added after the
        interval was set can push the bot past the quota. Polling slower than
        asked delays alerts; polling past the quota loses them to 429s, so
        the floor wins and ``/status`` says when the two differ.

        ``AUTO_INTERVAL`` asks for the floor itself — as fast as the quota
        allows, re-derived every tick as wallets come and go.
        """
        if self.settings.poll_interval == AUTO_INTERVAL:
            # Nothing to poll: idle slowly rather than spinning on an empty
            # wallet list.
            return IDLE_POLL_INTERVAL if self.feeds() == 0 else self.min_interval()
        return max(self.settings.poll_interval, self.min_interval())

    # --- polling ---------------------------------------------------------

    async def poll_once(self) -> None:
        """Detect new signals for every owner and queue delivery.

        Queueing and detector state land in the same persisted write, so a
        crash between detection and delivery can never lose an alert.
        """
        now = int(time.time())
        owners = self.owners()
        # Self-throttled: this only costs requests when the index is stale.
        await self.client.refresh_names()

        alerts: list[tuple[list[int], Alert]] = []
        alerts += await self._poll_wallets(owners, now)
        alerts += await self._poll_radar(owners, now)
        await self._enrich_positions(alerts)

        for recipients, alert in alerts:
            for user_id in recipients:
                self.outbox.append(
                    {"queued_ts": now, "user_id": user_id, "alert": asdict(alert)}
                )
        self.persist_state()
        self.persist_user_state()

    async def _poll_wallets(self, owners: list[Owner],
                            now: int) -> list[tuple[list[int], Alert]]:
        # Paused wallets are left out entirely: no fetch unless someone else
        # still wants it, and their stale cursor never drags the shared
        # minimum back for those who do.
        by_wallet: dict[str, list[Owner]] = {}
        for owner in owners:
            for wallet in owner.settings.active_wallets():
                by_wallet.setdefault(wallet, []).append(owner)

        out: list[tuple[list[int], Alert]] = []
        for wallet, subscribers in by_wallet.items():
            since = min(o.detector.cursor_for(wallet) for o in subscribers)
            trades = await self.client.fetch_new_trades(wallet, since)
            for owner in subscribers:
                # The fetch was awaited, so a /pause or /remove may have
                # landed meanwhile. Honour it now: ingesting anyway would
                # send one more alert and rebuild the state it just dropped.
                if (wallet in owner.settings.paused
                        or wallet not in owner.settings.wallets):
                    continue
                cursor = owner.detector.cursor_for(wallet)
                # The shared fetch used the *minimum* cursor across every
                # owner of this wallet, so it can include trades older than
                # this specific owner's own cursor (e.g. a freshly-primed
                # private user sharing a whale with someone tracking it for
                # weeks). Re-apply the same inclusive boundary the client
                # uses internally, so history never replays into a fresh
                # owner.
                relevant = [t for t in trades if t.timestamp >= cursor]
                for alert in owner.detector.ingest(wallet, relevant,
                                                   owner.settings, now):
                    alert.username = self._name_for(owner, wallet)
                    out.append((owner.recipients, alert))
        return out

    async def _poll_radar(self, owners: list[Owner],
                          now: int) -> list[tuple[list[int], Alert]]:
        """One platform-wide fetch, shared by everyone who enabled the radar."""
        watchers = [o for o in owners if o.settings.radar_min_usd > 0]
        if not watchers:
            return []
        for owner in watchers:
            owner.radar.prime(now)  # switching it on never replays history
        since = min(o.radar.cursor for o in watchers)
        floor = min(o.settings.radar_min_usd for o in watchers)
        trades = await self.client.fetch_recent_trades(since, floor)

        out: list[tuple[list[int], Alert]] = []
        for owner in watchers:
            relevant = [t for t in trades if t.timestamp >= owner.radar.cursor]
            for alert in owner.radar.ingest(relevant, owner.settings.radar_min_usd,
                                            muted=owner.settings.paused):
                alert.username = self._name_for(owner, alert.wallet)
                out.append((owner.recipients, alert))
        return out

    def _name_for(self, owner: Owner, wallet: str) -> str:
        """What this owner calls that wallet: their label, else its account name."""
        return owner.settings.wallets.get(wallet, "") or self.client.name_for(wallet)

    async def _enrich_positions(self,
                                alerts: list[tuple[list[int], Alert]]) -> None:
        """Attach each wallet's standing position on the market it just traded.

        Cached per (wallet, market, outcome) since fan-out can produce several
        identical alerts (one per owner) for one trade. The lookup must never
        cost us the alert itself, so any failure just leaves it unset and the
        formatter omits the line.
        """
        cache: dict[tuple[str, int, str], object] = {}
        for _, alert in alerts:
            if not alert.market_id:
                continue
            key = (alert.wallet, alert.market_id, alert.outcome)
            if key not in cache:
                try:
                    cache[key] = await self.client.fetch_position(
                        alert.wallet, alert.market_id, alert.outcome
                    )
                except Exception:
                    log.exception("position enrichment failed for %s", alert.wallet)
                    cache[key] = None
            position = cache[key]
            if position is not None:
                alert.position_size = position.size          # type: ignore[attr-defined]
                alert.position_avg_price = position.avg_price  # type: ignore[attr-defined]
                alert.position_pnl = position.pnl_usd        # type: ignore[attr-defined]

    async def aclose(self) -> None:
        await self.client.aclose()


# --- authorisation --------------------------------------------------------


@dataclass
class Access:
    """The resolved identity behind one command or button: whose settings apply.

    ``is_admin`` means the one config every ``ADMIN_IDS`` user shares — the
    operator's own, seeded from the environment. Everyone else who's been
    approved gets their own independent ``settings``/``detector`` pair.
    """

    tracker: Tracker
    settings: Settings
    detector: Detector
    radar: Radar
    is_admin: bool

    def save_settings(self) -> None:
        if self.is_admin:
            self.tracker.save_settings()
        else:
            self.tracker.users.save()

    def save_state(self) -> None:
        if self.is_admin:
            self.tracker.persist_state()
        else:
            self.tracker.persist_user_state()


DENY_TEXT = {
    "pending": "⏳ Your request is still waiting for approval.",
    "banned": "⛔ Not authorised.",
}


def is_admin(user_id: int, tracker: Tracker) -> bool:
    return user_id in tracker.secrets.admin_ids


def access_for(tracker: Tracker, user_id: int) -> tuple[Access | None, str]:
    """Resolve a Discord user id to an :class:`Access`, or a deny reason.

    ``"unknown"`` means "never seen before" — the caller decides whether that
    opens an access request or is simply refused.
    """
    if is_admin(user_id, tracker):
        return Access(tracker, tracker.settings, tracker.detector,
                      tracker.radar, True), ""
    rec = tracker.users.get(user_id)
    if rec is None:
        return None, "unknown"
    if rec.status == APPROVED:
        return Access(
            tracker, rec.settings,
            tracker.user_detectors.setdefault(user_id, Detector()),
            tracker.user_radars.setdefault(user_id, Radar()), False,
        ), ""
    if rec.status == PENDING:
        return None, "pending"
    return None, "banned"  # BANNED, or any unrecognised status


def approve_user(tracker: Tracker, uid: int):
    """Approve ``uid`` and reset their wallets' cursors to "now".

    Reset rather than resume: a previously-banned user's cursors stopped
    advancing while they were away, so resuming them would replay everything
    they missed *and* drag the shared-fetch minimum back down for everyone
    else tracking the same wallet. forget() first — prime() alone is a no-op
    once state exists.
    """
    rec = tracker.users.approve(uid)
    if rec is None:
        return None
    det = tracker.user_detectors.setdefault(uid, Detector())
    radar = tracker.user_radars.setdefault(uid, Radar())
    now = int(time.time())
    for wallet in rec.settings.active_wallets():
        det.forget(wallet)
        det.prime(wallet, now)
    radar.cursor = now
    tracker.persist_user_state()
    return rec


def deny_user(tracker: Tracker, uid: int) -> bool:
    """Reject a pending request and drop any detector state it left behind.

    Deny erases the record entirely, so keeping cursors would both leak state
    forever and make a later re-registration inherit them — replaying history
    into the chat of someone who just started fresh.
    """
    if not tracker.users.deny(uid):
        return False
    tracker.user_detectors.pop(uid, None)
    tracker.user_radars.pop(uid, None)
    tracker.persist_user_state()
    return True


def wallet_cap_error(access: Access, addr: str) -> str | None:
    """Refuse a private user's add once they're at the cap.

    Re-adding a wallet they already track (to rename it) stays allowed, so
    hitting the cap never strands them with an uneditable list.
    """
    if access.is_admin or addr in access.settings.wallets:
        return None
    if len(access.settings.wallets) >= MAX_WALLETS_PER_USER:
        return (f"You're tracking the maximum of {MAX_WALLETS_PER_USER} wallets. "
                "Remove one first.")
    return None


def pause_wallet(access: Access, addr: str) -> None:
    """Mute one tracked wallet without taking it off the list.

    Its detector state goes too, and is written out at once rather than at
    the next poll: fills buffered before the pause must not fire an alert
    after it, and a restart in between must not bring the old cursor back.
    """
    access.settings.paused.append(addr)
    access.detector.forget(addr)
    access.save_settings()
    access.save_state()


def resume_wallet(access: Access, addr: str) -> None:
    """Unmute a wallet from "now" — whatever it traded while paused stays unsaid.

    forget() first for the same reason as in :func:`approve_user`: prime()
    alone is a no-op once state exists.
    """
    access.settings.paused.remove(addr)
    access.detector.forget(addr)
    access.detector.prime(addr, int(time.time()))
    access.save_settings()
    access.save_state()
