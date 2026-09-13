"""Tests for the Predict API client: parsing, filtering and paging.

The fixtures mirror real ``/orders/matches`` payloads captured from the BNB
testnet, including the case that is easiest to get wrong — Predict matches a
bid on *Yes* against a bid on *No*, so the two sides of one match carry
different outcomes, different prices and the same "Bid" quote type.
"""

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from predict_tracker.predictfun import MIN_EXECUTED_AFTER_MS, PredictClient, _parse_match

WEI = 10**18

ALICE = "0xAAaaAAaaAAaaAAaaAAaaAAaaAAaaAAaaAAaaAAaa"
BOB = "0xBBbbBBbbBBbbBBbbBBbbBBbbBBbbBBbbBBbbBBbb"
CAROL = "0xCCccCCccCCccCCccCCccCCccCCccCCccCCccCCcc"


def market(**kw):
    base = {
        "id": 1081861,
        "title": "Jacob Elordi",
        "question": "Will Jacob Elordi be the #1 searched person this year?",
        "conditionId": "0xcond",
        "categorySlug": "1-searched-person-2026",
        "marketVariant": "DEFAULT",
    }
    base.update(kw)
    return base


def fill(signer, quote, outcome, amount, price, order_hash="0xorder"):
    return {
        "signer": signer,
        "quoteType": quote,
        "outcome": {"name": outcome, "indexSet": 1, "onChainId": "1"},
        "amount": str(int(amount * WEI)),
        "price": str(int(price * WEI)),
        "hash": order_hash,
        "fee": {"amount": "0", "type": "COLLATERAL"},
    }


def match(taker, makers, amount_filled, price_executed, settlement="s1", tx="0xtx"):
    return {
        "market": market(),
        "taker": taker,
        "makers": makers,
        "amountFilled": str(int(amount_filled * WEI)),
        "priceExecuted": str(int(price_executed * WEI)),
        "transactionHash": tx,
        "settlementId": settlement,
        "executedAt": "2026-09-12T20:24:37.000Z",
    }


# A complementary match: both sides *buy*, on opposite outcomes.
COMPLEMENTARY = match(
    taker=fill(ALICE, "Bid", "Yes", 100, 0.60, "0xa1"),
    makers=[fill(BOB, "Bid", "No", 100, 0.40, "0xb1")],
    amount_filled=100, price_executed=0.60,
)

# A plain match: Carol sells Yes to Alice.
DIRECT = match(
    taker=fill(CAROL, "Ask", "Yes", 50, 0.62, "0xc1"),
    makers=[fill(ALICE, "Bid", "Yes", 50, 0.62, "0xa2")],
    amount_filled=50, price_executed=0.62, settlement="s2", tx="0xtx2",
)


def test_complementary_match_reads_each_side_on_its_own_terms():
    alice = _parse_match(COMPLEMENTARY, ALICE.lower())[0]
    bob = _parse_match(COMPLEMENTARY, BOB.lower())[0]
    # Both bought, but different outcomes at different prices — reading the
    # counterparty's fields for either side would invert the bet.
    assert (alice.side, alice.outcome, alice.price) == ("BUY", "Yes", 0.60)
    assert (bob.side, bob.outcome, bob.price) == ("BUY", "No", 0.40)
    assert alice.usd == 60.0 and bob.usd == 40.0


def test_ask_is_a_sell():
    carol = _parse_match(DIRECT, CAROL.lower())[0]
    assert carol.side == "SELL"
    assert carol.is_maker is False


def test_amounts_and_prices_are_wei_scaled():
    alice = _parse_match(COMPLEMENTARY, ALICE.lower())[0]
    assert alice.size == 100.0
    assert alice.price == 0.60
    assert alice.usd == 60.0


def test_market_fields_come_from_the_embedded_market():
    alice = _parse_match(COMPLEMENTARY, ALICE.lower())[0]
    assert alice.title.startswith("Will Jacob Elordi")
    assert alice.category_slug == "1-searched-person-2026"
    assert alice.market_id == 1081861
    assert alice.condition_id == "0xcond"


def test_other_wallets_fills_are_dropped():
    assert _parse_match(COMPLEMENTARY, CAROL.lower()) == []


def test_no_wallet_filter_keeps_every_fill():
    # This is the radar's view: the point is to see wallets we don't know.
    everyone = _parse_match(COMPLEMENTARY, None)
    assert {t.wallet for t in everyone} == {ALICE.lower(), BOB.lower()}


def test_keys_are_unique_per_fill_and_stable():
    first = _parse_match(COMPLEMENTARY, ALICE.lower())[0]
    second = _parse_match(DIRECT, ALICE.lower())[0]
    assert first.key != second.key
    assert first.key == _parse_match(COMPLEMENTARY, ALICE.lower())[0].key


def test_zero_sized_fills_are_ignored():
    empty = match(taker=fill(ALICE, "Bid", "Yes", 0, 0.6),
                  makers=[], amount_filled=0, price_executed=0.6)
    assert _parse_match(empty, ALICE.lower()) == []


def test_malformed_match_does_not_raise():
    assert _parse_match({"market": None, "taker": "nonsense"}, ALICE.lower()) == []
    assert _parse_match("not a dict", ALICE.lower()) == []


# --- HTTP behaviour --------------------------------------------------------


def run(coro):
    return asyncio.run(coro)


def client_with(handler, api_key="") -> PredictClient:
    return PredictClient("https://api.test/v1", api_key=api_key,
                         transport=httpx.MockTransport(handler))


def json_response(rows, cursor=None):
    return httpx.Response(200, json={"success": True, "data": rows,
                                     "cursor": cursor})


def test_fetch_new_trades_sends_an_exclusive_millisecond_bound():
    seen = {}

    def handler(request):
        seen.update(dict(request.url.params))
        return json_response([COMPLEMENTARY])

    c = client_with(handler)
    trades = run(c.fetch_new_trades(ALICE, 1_700_000_000))
    run(c.aclose())
    assert seen["signerAddress"] == ALICE
    # One millisecond back, so a late sibling inside the cursor's own second
    # is re-delivered rather than skipped.
    assert seen["executedAfter"] == str(1_700_000_000 * 1000 - 1)
    assert len(trades) == 1


def test_unprimed_cursor_sends_no_bound_at_all():
    # The API rejects a timestamp that small with a 400, so it must be
    # omitted instead of clamped.
    seen = {}

    def handler(request):
        seen.update(dict(request.url.params))
        return json_response([])

    c = client_with(handler)
    run(c.fetch_new_trades(ALICE, 0))
    run(c.aclose())
    assert "executedAfter" not in seen
    assert MIN_EXECUTED_AFTER_MS == 1_000_000_000_000


def test_api_key_is_sent_as_a_header():
    seen = {}

    def handler(request):
        seen["key"] = request.headers.get("x-api-key")
        return json_response([])

    c = client_with(handler, api_key="secret")
    run(c.fetch_new_trades(ALICE, 1_700_000_000))
    run(c.aclose())
    assert seen["key"] == "secret"


def test_paging_follows_the_cursor_until_a_short_page():
    pages = []

    def handler(request):
        pages.append(dict(request.url.params))
        if "after" not in request.url.params:
            return json_response([COMPLEMENTARY] * 150, cursor="page2")
        return json_response([DIRECT])  # short page ends it

    c = client_with(handler)
    trades = run(c.fetch_new_trades(ALICE, 1_700_000_000))
    run(c.aclose())
    assert len(pages) == 2 and pages[1]["after"] == "page2"
    assert len(trades) == 151


def test_a_failed_page_discards_everything():
    # All-or-nothing: a half-read feed would let the caller advance its cursor
    # past fills it never saw, turning one transient error into a silent gap.
    def handler(request):
        if "after" in request.url.params:
            return httpx.Response(500)
        return json_response([COMPLEMENTARY] * 150, cursor="page2")

    c = client_with(handler)
    assert run(c.fetch_new_trades(ALICE, 1_700_000_000)) == []
    run(c.aclose())


def test_rate_limited_poll_yields_nothing_and_is_recorded():
    def handler(request):
        return httpx.Response(429, json={"error": "too_many_requests"},
                              headers={"ratelimit-remaining": "0"})

    c = client_with(handler)
    assert run(c.fetch_new_trades(ALICE, 1_700_000_000)) == []
    assert c.rate_remaining == 0
    run(c.aclose())


def test_radar_feed_pushes_the_threshold_to_the_server():
    seen = {}

    def handler(request):
        seen.update(dict(request.url.params))
        return json_response([COMPLEMENTARY])

    c = client_with(handler)
    trades = run(c.fetch_recent_trades(1_700_000_000, min_usd=2500))
    run(c.aclose())
    assert seen["minValueUsdtWei"] == str(2500 * WEI)
    assert "signerAddress" not in seen
    assert len(trades) == 2  # every wallet in the match, not just one


def test_position_lookup_matches_the_outcome():
    def handler(request):
        assert request.url.params["marketId"] == "7"
        return httpx.Response(200, json={"success": True, "data": [
            {"outcome": {"name": "No"}, "amount": str(5 * WEI),
             "averageBuyPriceUsd": "0.3", "pnlUsd": "-2"},
            {"outcome": {"name": "Yes"}, "amount": str(120 * WEI),
             "averageBuyPriceUsd": "0.42", "pnlUsd": "31.5"},
        ]})

    c = client_with(handler)
    position = run(c.fetch_position(ALICE, 7, "Yes"))
    run(c.aclose())
    assert (position.size, position.avg_price, position.pnl_usd) == (120.0, 0.42, 31.5)


def test_position_absent_reads_as_zero_not_unknown():
    # "Sold out" and "the lookup failed" must stay distinguishable: only the
    # latter may hide the line from the alert.
    c = client_with(lambda r: httpx.Response(200, json={"success": True, "data": []}))
    assert run(c.fetch_position(ALICE, 7, "Yes")).size == 0.0
    run(c.aclose())

    broken = client_with(lambda r: httpx.Response(503))
    assert run(broken.fetch_position(ALICE, 7, "Yes")) is None
    run(broken.aclose())


def test_name_index_resolves_exact_names_only():
    def handler(request):
        return httpx.Response(200, json={"success": True, "cursor": None, "data": [
            {"address": ALICE, "name": "Whale One", "rank": 1, "totalPoints": 10},
            {"address": BOB, "name": "", "rank": 2, "totalPoints": 5},
        ]})

    c = client_with(handler)
    run(c.refresh_names())
    assert c.name_for(ALICE.lower()) == "Whale One"
    assert c.name_for(BOB.lower()) == ""          # unnamed accounts stay unnamed
    assert run(c.resolve_name("whale one"))[0] == ALICE.lower()
    assert run(c.resolve_name("@Whale One"))[0] == ALICE.lower()
    # A near-miss must never silently resolve to somebody else's wallet.
    assert run(c.resolve_name("Whale")) is None
    run(c.aclose())


def test_name_index_survives_a_failed_refresh():
    state = {"fail": False}

    def handler(request):
        if state["fail"]:
            return httpx.Response(500)
        return httpx.Response(200, json={"success": True, "cursor": None, "data": [
            {"address": ALICE, "name": "Whale One"},
        ]})

    c = client_with(handler)
    run(c.refresh_names())
    state["fail"] = True
    run(c.refresh_names(force=True))
    assert c.name_for(ALICE.lower()) == "Whale One"
    run(c.aclose())
