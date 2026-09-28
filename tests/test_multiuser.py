"""Tests for the multi-owner polling layer.

The admin config and every approved private user are evaluated independently,
but a wallet several of them follow must still be fetched only once — that
shared fetch is what keeps the bot inside Predict's 240 requests/minute.
"""

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from predict_tracker.config import Secrets, Settings
from predict_tracker.predictfun import Position, Trade
from predict_tracker.tracker import (
    IDLE_POLL_INTERVAL,
    MAX_WALLETS_PER_USER,
    MIN_POLL_INTERVAL,
    Tracker,
    access_for,
    approve_user,
    deny_user,
    pause_wallet,
    resume_wallet,
    wallet_cap_error,
)

ADMIN = 111
USER = 222
WALLET = "0x" + "a" * 40
OTHER = "0x" + "b" * 40
# Anchored to the real clock: poll_once evaluates against time.time(), and the
# detector drops fills older than the observation window.
NOW = int(time.time())


def trade(ts=NOW + 10, usd=5000, wallet=WALLET, order="0x1", outcome="Yes"):
    return Trade(
        wallet=wallet, tx_hash="0xtx", settlement_id="s1", order_hash=order,
        timestamp=ts, market_id=7, condition_id="0xc", category_slug="slug",
        side="BUY", outcome=outcome, size=usd * 2, price=0.5, usd=usd,
        title="Will it happen?",
    )


class StubClient:
    """Stands in for PredictClient; records what was asked of it."""

    def __init__(self, wallet_trades=None, radar_trades=None):
        self.wallet_trades = wallet_trades or {}
        self.radar_trades = radar_trades or []
        self.wallet_calls: list[tuple[str, int]] = []
        self.radar_calls: list[tuple[int, float]] = []
        self.names = {}
        # What the real client learns from the rate-limit headers.
        self.rate_remaining = None
        self.rate_limit = None

    async def fetch_new_trades(self, wallet, since_ts, max_pages=5):
        self.wallet_calls.append((wallet, since_ts))
        return list(self.wallet_trades.get(wallet, []))

    async def fetch_recent_trades(self, since_ts, min_usd=0.0, max_pages=3):
        self.radar_calls.append((since_ts, min_usd))
        return list(self.radar_trades)

    async def fetch_position(self, address, market_id, outcome):
        return Position(size=1234.0, avg_price=0.4, pnl_usd=56.0)

    async def refresh_names(self, max_pages=5, force=False):
        return len(self.names)

    def name_for(self, address):
        return self.names.get(address.lower(), "")

    async def aclose(self):
        pass


def build(tmp_path, stub, admin_wallets=None, **admin_settings):
    secrets = Secrets(bot_token="t", admin_ids=frozenset({ADMIN}),
                      api_key="", network="testnet")
    settings = Settings(wallets=admin_wallets or {}, **admin_settings)
    tracker = Tracker(secrets, settings, tmp_path)
    tracker.client = stub
    return tracker


def add_user(tracker, uid=USER, wallets=None, **settings):
    tracker.users.create_pending(uid, NOW, display_name="Friend", approved=True)
    rec = tracker.users.get(uid)
    rec.settings.wallets = dict(wallets or {})
    for key, value in settings.items():
        setattr(rec.settings, key, value)
    approve_user(tracker, uid)
    return rec


def poll(tracker):
    asyncio.run(tracker.poll_once())
    return tracker.outbox


def test_a_shared_wallet_is_fetched_once_and_fans_out(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    tracker = build(tmp_path, stub, {WALLET: "Admin's name"}, min_trade_usd=1000)
    add_user(tracker, wallets={WALLET: "My name"}, min_trade_usd=1000)

    queued = poll(tracker)
    assert [w for w, _ in stub.wallet_calls] == [WALLET]      # one fetch
    assert sorted(item["user_id"] for item in queued) == [ADMIN, USER]


def test_each_owner_judges_by_their_own_threshold(tmp_path):
    stub = StubClient({WALLET: [trade(usd=5000)]})
    tracker = build(tmp_path, stub, {WALLET: ""}, min_trade_usd=1000)
    add_user(tracker, wallets={WALLET: ""}, min_trade_usd=10_000,
             cluster_min_usd=10_000)

    queued = poll(tracker)
    assert [item["user_id"] for item in queued] == [ADMIN]


def test_each_owner_sees_their_own_name_for_a_wallet(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    tracker = build(tmp_path, stub, {WALLET: "Alpha"}, min_trade_usd=1000)
    add_user(tracker, wallets={WALLET: "Beta"}, min_trade_usd=1000)

    names = {item["user_id"]: item["alert"]["username"] for item in poll(tracker)}
    assert names == {ADMIN: "Alpha", USER: "Beta"}


def test_an_unlabelled_wallet_falls_back_to_its_account_name(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    stub.names = {WALLET: "LeaderboardName"}
    tracker = build(tmp_path, stub, {WALLET: ""}, min_trade_usd=1000)
    assert poll(tracker)[0]["alert"]["username"] == "LeaderboardName"


def test_a_new_owner_does_not_inherit_history(tmp_path):
    # The shared fetch uses the *oldest* cursor of everyone tracking a wallet,
    # so a freshly-added owner must still be judged against their own.
    old, new = trade(ts=NOW - 100, order="0x1"), trade(ts=NOW + 10, order="0x2")
    stub = StubClient({WALLET: [old, new]})
    tracker = build(tmp_path, stub, {WALLET: ""}, min_trade_usd=1000)
    tracker.detector.forget(WALLET)
    tracker.detector.prime(WALLET, NOW - 10_000)   # an old hand
    add_user(tracker, wallets={WALLET: ""}, min_trade_usd=1000)  # primed to now

    per_user = {item["user_id"]: item["alert"] for item in poll(tracker)}
    assert per_user[ADMIN]["count"] == 2  # both fills, aggregated into one alert
    assert per_user[USER]["count"] == 1   # only the one after they joined


def test_positions_enrich_every_alert(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    tracker = build(tmp_path, stub, {WALLET: ""}, min_trade_usd=1000)
    alert = poll(tracker)[0]["alert"]
    assert alert["position_size"] == 1234.0
    assert alert["position_avg_price"] == 0.4
    assert alert["position_pnl"] == 56.0


def test_radar_is_one_shared_fetch_at_the_lowest_threshold(tmp_path):
    stub = StubClient(radar_trades=[trade(wallet=OTHER, usd=9000)])
    tracker = build(tmp_path, stub, {}, radar_min_usd=5000)
    add_user(tracker, wallets={}, radar_min_usd=20_000)

    queued = poll(tracker)
    assert len(stub.radar_calls) == 1
    assert stub.radar_calls[0][1] == 5000          # the lowest bar of the two
    # …but each owner still applies their own: only the admin clears 5k.
    assert [item["user_id"] for item in queued] == [ADMIN]
    assert queued[0]["alert"]["kind"] == "radar"


def test_radar_is_not_fetched_when_nobody_wants_it(tmp_path):
    stub = StubClient(radar_trades=[trade(usd=9000)])
    tracker = build(tmp_path, stub, {}, radar_min_usd=0)
    poll(tracker)
    assert stub.radar_calls == []


def test_state_and_queue_survive_a_restart(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    tracker = build(tmp_path, stub, {WALLET: ""}, min_trade_usd=1000)
    add_user(tracker, wallets={WALLET: ""}, min_trade_usd=1000)
    poll(tracker)

    revived = build(tmp_path, StubClient({WALLET: [trade()]}), {WALLET: ""},
                    min_trade_usd=1000)
    assert len(revived.outbox) == 2                    # nothing lost
    assert revived.detector.cursor_for(WALLET) == NOW + 10
    assert revived.users.get(USER).settings.wallets == {WALLET: ""}
    # The same trade after a restart must not alert twice.
    before = len(revived.outbox)
    poll(revived)
    assert len(revived.outbox) == before


# --- pausing --------------------------------------------------------------


def test_a_paused_wallet_is_neither_fetched_nor_alerted_on(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    tracker = build(tmp_path, stub, {WALLET: "Whale", OTHER: ""},
                    min_trade_usd=1000)
    pause_wallet(access_for(tracker, ADMIN)[0], WALLET)

    assert poll(tracker) == []
    assert [w for w, _ in stub.wallet_calls] == [OTHER]
    assert tracker.feeds() == 1                  # it costs no requests either
    assert tracker.settings.wallets == {WALLET: "Whale", OTHER: ""}  # kept


def test_pausing_is_per_owner(tmp_path):
    stub = StubClient({WALLET: [trade()]})
    tracker = build(tmp_path, stub, {WALLET: ""}, min_trade_usd=1000)
    add_user(tracker, wallets={WALLET: ""}, min_trade_usd=1000)
    pause_wallet(access_for(tracker, USER)[0], WALLET)

    queued = poll(tracker)
    assert [w for w, _ in stub.wallet_calls] == [WALLET]  # still wanted by one
    assert [item["user_id"] for item in queued] == [ADMIN]


def test_resuming_starts_from_now(tmp_path):
    # Whatever the wallet did while paused is exactly the noise the pause was
    # for; resuming must not deliver it all at once.
    tracker = build(tmp_path, StubClient(), {WALLET: ""}, min_trade_usd=1000)
    access, _ = access_for(tracker, ADMIN)
    pause_wallet(access, WALLET)
    assert tracker.detector.cursor_for(WALLET) == 0   # buffered fills dropped

    now = int(time.time())
    during = trade(ts=now - 60, order="0x1")
    after = trade(ts=now + 60, order="0x2")
    resume_wallet(access, WALLET)
    tracker.client = StubClient({WALLET: [during, after]})

    queued = poll(tracker)
    assert tracker.settings.paused == []
    assert len(queued) == 1 and queued[0]["alert"]["count"] == 1


def test_a_pause_during_a_poll_takes_effect_at_once(tmp_path):
    # The fetch is awaited, so a /pause can land while it is in flight.
    tracker = build(tmp_path, StubClient(), {WALLET: ""}, min_trade_usd=1000)
    access, _ = access_for(tracker, ADMIN)

    class PausedMidFetch(StubClient):
        async def fetch_new_trades(self, wallet, since_ts, max_pages=5):
            pause_wallet(access, wallet)
            return await super().fetch_new_trades(wallet, since_ts, max_pages)

    tracker.client = PausedMidFetch({WALLET: [trade()]})
    assert poll(tracker) == []
    assert tracker.detector.cursor_for(WALLET) == 0   # no state rebuilt


def test_a_paused_wallet_is_muted_on_the_radar_too(tmp_path):
    loud, other = (trade(wallet=WALLET, usd=9000, order="0x1"),
                   trade(wallet=OTHER, usd=9000, order="0x2"))
    tracker = build(tmp_path, StubClient(radar_trades=[loud, other]),
                    {WALLET: ""}, radar_min_usd=5000)
    pause_wallet(access_for(tracker, ADMIN)[0], WALLET)

    assert [item["alert"]["wallet"] for item in poll(tracker)] == [OTHER]
    # Consumed, not skipped: it must not come back once the wallet resumes.
    assert loud.key in tracker.radar.seen


def test_a_pause_survives_a_restart(tmp_path):
    tracker = build(tmp_path, StubClient())
    add_user(tracker, wallets={WALLET: "Whale"})
    pause_wallet(access_for(tracker, USER)[0], WALLET)

    revived = build(tmp_path, StubClient())
    assert revived.users.get(USER).settings.paused == [WALLET]
    assert revived.user_detectors[USER].cursor_for(WALLET) == 0  # not primed


def test_settings_from_before_pausing_existed_load_unpaused():
    settings = Settings.from_dict({"wallets": {WALLET: ""}})
    assert settings.paused == []
    assert settings.active_wallets() == [WALLET]


# --- access ---------------------------------------------------------------


def test_admins_share_one_config_private_users_do_not(tmp_path):
    tracker = build(tmp_path, StubClient(), {WALLET: ""})
    add_user(tracker)
    admin_access, _ = access_for(tracker, ADMIN)
    user_access, _ = access_for(tracker, USER)
    assert admin_access.is_admin and admin_access.settings is tracker.settings
    assert not user_access.is_admin
    assert user_access.settings is not tracker.settings


def test_unknown_pending_and_banned_are_told_apart(tmp_path):
    tracker = build(tmp_path, StubClient())
    assert access_for(tracker, 999)[1] == "unknown"
    tracker.users.create_pending(999, NOW)
    assert access_for(tracker, 999)[1] == "pending"
    tracker.users.ban(999)
    assert access_for(tracker, 999)[1] == "banned"


def test_reapproval_restarts_from_now(tmp_path):
    # A banned user's cursor went stale while they were away; resuming it
    # would dump everything they missed into their DMs at once.
    tracker = build(tmp_path, StubClient())
    add_user(tracker, wallets={WALLET: ""})
    tracker.user_detectors[USER].forget(WALLET)
    tracker.user_detectors[USER].prime(WALLET, NOW - 100_000)
    tracker.users.ban(USER)

    approve_user(tracker, USER)
    assert tracker.user_detectors[USER].cursor_for(WALLET) >= int(time.time()) - 5


def test_denying_a_request_leaves_nothing_behind(tmp_path):
    tracker = build(tmp_path, StubClient())
    tracker.users.create_pending(USER, NOW)
    tracker.user_detectors[USER] = tracker.user_detectors.get(USER) or None
    assert deny_user(tracker, USER) is True
    assert tracker.users.get(USER) is None
    assert USER not in tracker.user_detectors
    # A stale Deny tapped twice must not explode.
    assert deny_user(tracker, USER) is False


def test_private_users_are_capped_admins_are_not(tmp_path):
    tracker = build(tmp_path, StubClient())
    full = {f"0x{i:040x}": "" for i in range(MAX_WALLETS_PER_USER)}
    add_user(tracker, wallets=full)
    access, _ = access_for(tracker, USER)
    assert wallet_cap_error(access, OTHER) is not None
    # Re-adding one they already track (to rename it) stays allowed.
    assert wallet_cap_error(access, next(iter(full))) is None

    admin_access, _ = access_for(tracker, ADMIN)
    tracker.settings.wallets = dict(full)
    assert wallet_cap_error(admin_access, OTHER) is None


# --- rate budget ----------------------------------------------------------


def test_the_budget_counts_unique_wallets_plus_the_radar(tmp_path):
    tracker = build(tmp_path, StubClient(), {WALLET: "", OTHER: ""},
                    poll_interval=60)
    add_user(tracker, wallets={WALLET: ""})          # already counted
    assert tracker.feeds() == 2

    tracker.settings.radar_min_usd = 1000
    assert tracker.feeds() == 3
    feeds, needed, allowed = tracker.rate_budget()
    assert (feeds, needed) == (3, 3)                 # 3 feeds once a minute
    assert allowed == 180                            # 75% of 240/min


def test_the_budget_follows_the_quota_the_api_states(tmp_path):
    # 240/min is the documented default, not this key's quota: ours answers
    # 250, and budgeting against the smaller number leaves polls unspent.
    tracker = build(tmp_path, StubClient(), {WALLET: ""}, poll_interval=60)
    assert tracker.allowed_rpm() == 180              # nothing heard yet

    tracker.client.rate_limit = 250
    assert tracker.allowed_rpm() == 187              # 75% of what it said
    assert tracker.rate_budget()[2] == 187


def test_min_interval_grows_with_the_number_of_wallets(tmp_path):
    tracker = build(tmp_path, StubClient(),
                    {f"0x{i:040x}": "" for i in range(180)})
    assert tracker.min_interval() == 60              # 180 * 60 / 180
    assert tracker.rate_budget(10)[1] > tracker.rate_budget(60)[1]


def test_a_fixed_interval_is_a_target_the_rate_limit_can_slow_down(tmp_path):
    # Asking for 15s with more wallets than that allows must not overrun the
    # quota: polling past it would collect 429s instead of alerts.
    tracker = build(tmp_path, StubClient(),
                    {f"0x{i:040x}": "" for i in range(180)}, poll_interval=15)
    assert tracker.min_interval() == 60
    assert tracker.effective_interval() == 60


def test_a_comfortable_interval_is_honoured_as_asked(tmp_path):
    tracker = build(tmp_path, StubClient(), {WALLET: ""}, poll_interval=45)
    assert tracker.effective_interval() == 45


def test_automatic_means_as_fast_as_the_limit_allows(tmp_path):
    tracker = build(tmp_path, StubClient(), {WALLET: ""}, poll_interval=0)
    assert tracker.effective_interval() == MIN_POLL_INTERVAL   # one wallet: floor

    tracker.settings.wallets = {f"0x{i:040x}": "" for i in range(360)}
    assert tracker.effective_interval() == 120                 # 360 * 60 / 180


def test_automatic_idles_when_there_is_nothing_to_poll(tmp_path):
    tracker = build(tmp_path, StubClient(), {}, poll_interval=0)
    assert tracker.feeds() == 0
    assert tracker.effective_interval() == IDLE_POLL_INTERVAL


def test_the_pace_follows_wallets_being_added_and_removed(tmp_path):
    tracker = build(tmp_path, StubClient(), {}, poll_interval=0)
    tracker.settings.wallets = {f"0x{i:040x}": "" for i in range(540)}
    slowed = tracker.effective_interval()
    tracker.settings.wallets = {WALLET: ""}
    assert tracker.effective_interval() < slowed
