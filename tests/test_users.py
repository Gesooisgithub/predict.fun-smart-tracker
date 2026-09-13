"""Tests for the private-user store: who is allowed in, and what they own."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from predict_tracker.config import Settings
from predict_tracker.users import APPROVED, BANNED, PENDING, UsersStore

UID = 4242
NOW = 1_700_000_000


def store(tmp_path) -> UsersStore:
    return UsersStore.load(tmp_path / "users.json")


def test_a_new_request_starts_pending(tmp_path):
    users = store(tmp_path)
    rec = users.create_pending(UID, NOW, display_name="Friend")
    assert rec.status == PENDING
    assert users.pending() and not users.approved()


def test_open_signup_lets_someone_straight_in(tmp_path):
    users = store(tmp_path)
    rec = users.create_pending(UID, NOW, approved=True)
    assert rec.status == APPROVED
    assert [uid for uid, _ in users.approved()] == [UID]


def test_records_survive_a_restart(tmp_path):
    users = store(tmp_path)
    users.create_pending(UID, NOW, display_name="Friend", approved=True)
    users.get(UID).settings.min_trade_usd = 7777
    users.get(UID).settings.wallets["0x" + "a" * 40] = "Whale"
    users.save()

    revived = store(tmp_path)
    rec = revived.get(UID)
    assert rec.status == APPROVED
    assert rec.settings.min_trade_usd == 7777
    assert rec.settings.wallets == {"0x" + "a" * 40: "Whale"}


def test_every_user_gets_their_own_settings_object(tmp_path):
    users = store(tmp_path)
    users.create_pending(1, NOW, approved=True)
    users.create_pending(2, NOW, approved=True)
    users.get(1).settings.wallets["0xabc"] = "mine"
    assert users.get(2).settings.wallets == {}


def test_deny_only_touches_a_pending_record(tmp_path):
    users = store(tmp_path)
    users.create_pending(UID, NOW)
    users.approve(UID)
    # A stale Deny button tapped after approval must not delete live settings.
    assert users.deny(UID) is False
    assert users.get(UID).status == APPROVED


def test_ban_keeps_settings_so_unban_restores_them(tmp_path):
    users = store(tmp_path)
    users.create_pending(UID, NOW, approved=True)
    users.get(UID).settings.wallets["0xabc"] = "Whale"
    users.ban(UID)
    assert users.get(UID).status == BANNED
    assert not users.approved()

    users.approve(UID)
    assert users.get(UID).settings.wallets == {"0xabc": "Whale"}


def test_a_corrupt_entry_costs_only_that_user(tmp_path):
    path = tmp_path / "users.json"
    path.write_text(json.dumps({
        "open_signup": True,
        "users": {"1": {"status": "approved", "settings": {"min_trade_usd": 50}},
                  "not-an-id": {"status": "approved"},
                  "3": "nonsense"},
    }), encoding="utf-8")
    users = UsersStore.load(path)
    assert users.open_signup is True
    assert users.get(1).settings.min_trade_usd == 50
    assert 3 not in users.users


def test_settings_parsing_ignores_unknown_and_missing_keys(tmp_path):
    # Forwards- and backwards-compatible: a state file written by another
    # version must never stop the bot from starting.
    parsed = Settings.from_dict({"min_trade_usd": 1, "from_the_future": True})
    assert parsed.min_trade_usd == 1
    assert parsed.poll_interval == Settings().poll_interval
    assert not hasattr(parsed, "from_the_future")
