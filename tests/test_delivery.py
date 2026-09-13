"""Tests for the outbox drain.

Delivery is where an alert can still be lost or, worse, silently block every
alert behind it — so the retry/drop decisions get their own coverage. Discord
is faked; nothing here touches the network.
"""

import asyncio
import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import predict_tracker.bot as bot_module
from predict_tracker.bot import TrackerClient
from predict_tracker.config import Secrets, Settings
from predict_tracker.delivery import DROP, OK, RETRY, Destinations
from predict_tracker.detector import Alert
from predict_tracker.tracker import OUTBOX_MAX_AGE

ADMIN = 111
USER = 222


def make_alert(title="Market?"):
    return Alert(
        wallet="0x" + "a" * 40, username="Whale", side="BUY", outcome="Yes",
        title=title, category_slug="slug", kind="large", count=1,
        total_usd=1500.0, total_size=3000.0, avg_price=0.5, window_secs=0,
        market_id=7, condition_id="0xc",
    )


def make_item(user_id=ADMIN, queued_ts=None, title="Market?"):
    return {"queued_ts": int(time.time()) if queued_ts is None else queued_ts,
            "user_id": user_id, "alert": asdict(make_alert(title))}


def make_client(tmp_path, monkeypatch, results):
    """A TrackerClient whose delivery is a script of outcomes.

    ``results`` maps call index -> one of OK/RETRY/DROP; anything not listed
    succeeds.
    """
    secrets = Secrets(bot_token="t", admin_ids=frozenset({ADMIN}),
                      api_key="", network="testnet")
    client = TrackerClient(secrets, Settings(), tmp_path)
    sent: list[tuple[int, str]] = []

    async def fake_deliver(_client, user_id, _channel_id, embed):
        outcome = results.get(len(sent), OK)
        sent.append((user_id, embed.title))
        return outcome

    monkeypatch.setattr(bot_module, "deliver", fake_deliver)
    return client, sent


def drain(client):
    asyncio.run(client._drain_outbox())


def test_delivered_alerts_leave_the_queue(tmp_path, monkeypatch):
    client, sent = make_client(tmp_path, monkeypatch, {})
    client.tracker.outbox[:] = [make_item(title="A"), make_item(title="B")]
    drain(client)
    assert len(sent) == 2
    assert client.tracker.outbox == []


def test_a_transient_failure_is_retried_next_tick(tmp_path, monkeypatch):
    client, sent = make_client(tmp_path, monkeypatch, {0: RETRY})
    client.tracker.outbox[:] = [make_item(title="A"), make_item(title="B")]
    drain(client)
    # Stopped at the first failure so this recipient's alerts stay in order.
    assert len(sent) == 1
    assert len(client.tracker.outbox) == 2
    drain(client)
    assert len(client.tracker.outbox) == 0


def test_a_permanent_failure_drops_just_that_alert(tmp_path, monkeypatch):
    client, sent = make_client(tmp_path, monkeypatch, {0: DROP})
    client.tracker.outbox[:] = [make_item(title="A"), make_item(title="B")]
    drain(client)
    assert [t for _, t in sent][-1].endswith("Large position")
    assert len(sent) == 2          # it moved on to the next one
    assert client.tracker.outbox == []


def test_one_stuck_recipient_does_not_block_the_others(tmp_path, monkeypatch):
    # A single shared FIFO would wedge everyone behind the person who closed
    # their DMs.
    client, sent = make_client(tmp_path, monkeypatch, {0: RETRY})
    client.tracker.outbox[:] = [make_item(user_id=ADMIN), make_item(user_id=USER)]
    drain(client)
    assert [uid for uid, _ in sent] == [ADMIN, USER]
    assert [i["user_id"] for i in client.tracker.outbox] == [ADMIN]


def test_stale_alerts_are_given_up_on(tmp_path, monkeypatch):
    client, sent = make_client(tmp_path, monkeypatch, {})
    old = int(time.time()) - OUTBOX_MAX_AGE - 1
    client.tracker.outbox[:] = [make_item(queued_ts=old)]
    drain(client)
    assert sent == []
    assert client.tracker.outbox == []


def test_malformed_entries_are_discarded(tmp_path, monkeypatch):
    client, sent = make_client(tmp_path, monkeypatch, {})
    client.tracker.outbox[:] = [
        {"queued_ts": int(time.time()), "user_id": ADMIN, "alert": {"bogus": 1}},
        {"queued_ts": int(time.time()), "alert": asdict(make_alert())},  # no recipient
        make_item(),
    ]
    drain(client)
    assert len(sent) == 1
    assert client.tracker.outbox == []


def test_the_queue_survives_a_restart(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch, {0: RETRY})
    client.tracker.outbox[:] = [make_item(title="A")]
    drain(client)

    revived, sent = make_client(tmp_path, monkeypatch, {})
    assert len(revived.tracker.outbox) == 1
    drain(revived)
    assert len(sent) == 1


def test_destinations_round_trip(tmp_path):
    path = tmp_path / "destinations.json"
    dest = Destinations.load(path)
    assert dest.get(USER) == 0          # DM by default
    dest.set(USER, 999)
    assert Destinations.load(path).get(USER) == 999
    dest.clear(USER)
    assert Destinations.load(path).get(USER) == 0


def test_the_loop_reschedules_itself_when_the_pace_changes(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch, {})
    client.tracker.settings.poll_interval = 0          # automatic
    client.tracker.settings.wallets = {f"0x{i:040x}": "" for i in range(360)}
    assert client.apply_interval() == 120              # 360 feeds / 180 per min
    assert client.monitor.seconds == 120

    # Drop the wallets and the loop speeds back up on its own, without anyone
    # running /interval.
    client.tracker.settings.wallets = {"0x" + "a" * 40: ""}
    assert client.apply_interval() == 10
    assert client.monitor.seconds == 10
