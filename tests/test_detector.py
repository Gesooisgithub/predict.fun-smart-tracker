"""Unit tests for the detector, the radar and the alert embed.

These exercise the pure logic end-to-end without touching the network, which
is where all the interesting decisions (thresholds, cadence, noise) live.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from predict_tracker import formatter
from predict_tracker.config import Settings
from predict_tracker.detector import Detector, Radar
from predict_tracker.predictfun import Trade

WALLET = "0x" + "a" * 40
OTHER = "0x" + "b" * 40


def make_trade(ts, usd, title="Will the Fed cut rates in 2026?", side="BUY",
               cid="0xcond", size=None, price=0.5, settlement="s1",
               order="0xorder", outcome="Yes", wallet=WALLET, market_id=7,
               is_maker=False):
    size = size if size is not None else usd / price
    return Trade(
        wallet=wallet, tx_hash="0xtx", settlement_id=settlement,
        order_hash=order, timestamp=ts, market_id=market_id, condition_id=cid,
        category_slug="fed-rates-2026", side=side, outcome=outcome,
        size=size, price=price, usd=usd, title=title, is_maker=is_maker,
    )


def base_settings(**kw):
    s = Settings(wallets={WALLET: "Whale"}, min_trade_usd=1000, poll_interval=45,
                 cluster_window=300, cluster_min_trades=3, cluster_min_usd=100)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


# --- size ------------------------------------------------------------------


def test_large_single_trade_fires():
    det, s = Detector(), base_settings()
    alerts = det.ingest(WALLET, [make_trade(1_700_000_000, 1500)], s,
                        now_ts=1_700_000_000)
    assert len(alerts) == 1
    assert alerts[0].kind == "large"
    assert alerts[0].total_usd == 1500


def test_small_trade_below_threshold_is_silent():
    det, s = Detector(), base_settings()
    assert det.ingest(WALLET, [make_trade(1_700_000_000, 100)], s,
                      now_ts=1_700_000_000) == []


def test_every_market_uses_the_same_threshold():
    det, s = Detector(), base_settings()
    geo = "Will there be a ceasefire in 2026?"
    assert det.ingest(WALLET, [make_trade(1_700_000_000, 300, title=geo)], s,
                      now_ts=1_700_000_000) == []
    later = det.ingest(WALLET, [make_trade(1_700_000_100, 1500, title=geo,
                                           order="0x2")], s,
                       now_ts=1_700_000_100)
    assert len(later) == 1 and later[0].kind == "large"


# --- cadence ---------------------------------------------------------------


def test_accumulation_of_small_fills_fires_once():
    det, s = Detector(), base_settings(min_trade_usd=1000, cluster_min_trades=3)
    trades = [make_trade(1_700_000_000 + i, 200, order=f"0x{i}") for i in range(3)]
    alerts = det.ingest(WALLET, trades, s, now_ts=1_700_000_010)
    assert len(alerts) == 1
    assert alerts[0].kind == "accumulation"
    assert alerts[0].count == 3
    assert alerts[0].total_usd == 600


def test_accumulation_needs_its_own_usd_floor():
    det, s = Detector(), base_settings(cluster_min_trades=3, cluster_min_usd=1000)
    trades = [make_trade(1_700_000_000 + i, 10, order=f"0x{i}") for i in range(3)]
    assert det.ingest(WALLET, trades, s, now_ts=1_700_000_010) == []


def test_fills_split_across_polls_still_accumulate():
    det, s = Detector(), base_settings(cluster_min_trades=3, cluster_min_usd=100)
    assert det.ingest(WALLET, [make_trade(1_700_000_000, 200, order="0x1")], s,
                      now_ts=1_700_000_000) == []
    assert det.ingest(WALLET, [make_trade(1_700_000_010, 200, order="0x2")], s,
                      now_ts=1_700_000_010) == []
    alerts = det.ingest(WALLET, [make_trade(1_700_000_020, 200, order="0x3")], s,
                        now_ts=1_700_000_020)
    assert len(alerts) == 1 and alerts[0].count == 3


def test_stale_fills_drop_out_of_the_window():
    det, s = Detector(), base_settings(cluster_min_trades=3, cluster_window=300)
    det.ingest(WALLET, [make_trade(1_700_000_000, 200, order="0x1")], s,
               now_ts=1_700_000_000)
    # Two more, but long after the first has aged out of the window.
    trades = [make_trade(1_700_001_000, 200, order="0x2"),
              make_trade(1_700_001_001, 200, order="0x3")]
    assert det.ingest(WALLET, trades, s, now_ts=1_700_001_001) == []


# --- separation ------------------------------------------------------------


def test_buy_and_sell_never_merge():
    det, s = Detector(), base_settings(cluster_min_trades=2, cluster_min_usd=100)
    trades = [make_trade(1_700_000_000, 600, side="BUY", order="0x1"),
              make_trade(1_700_000_001, 600, side="SELL", order="0x2")]
    assert det.ingest(WALLET, trades, s, now_ts=1_700_000_001) == []


def test_opposite_outcomes_never_merge():
    # Buying Yes and buying No on the same market are opposite bets.
    det, s = Detector(), base_settings(cluster_min_trades=2, cluster_min_usd=100)
    trades = [make_trade(1_700_000_000, 600, outcome="Yes", order="0x1"),
              make_trade(1_700_000_001, 600, outcome="No", order="0x2")]
    assert det.ingest(WALLET, trades, s, now_ts=1_700_000_001) == []


def test_same_market_side_and_outcome_aggregate_into_one_alert():
    det, s = Detector(), base_settings(min_trade_usd=1000)
    trades = [make_trade(1_700_000_000, 600, order="0x1", size=1200, price=0.5),
              make_trade(1_700_000_060, 600, order="0x2", size=1000, price=0.6)]
    alerts = det.ingest(WALLET, trades, s, now_ts=1_700_000_060)
    assert len(alerts) == 1
    assert alerts[0].total_usd == 1200
    assert alerts[0].total_size == 2200
    # Size-weighted, not a plain mean of the two prices.
    assert round(alerts[0].avg_price, 4) == round((1200 * 0.5 + 1000 * 0.6) / 2200, 4)
    assert alerts[0].window_secs == 60


# --- de-duplication --------------------------------------------------------


def test_the_same_fill_delivered_twice_alerts_once():
    det, s = Detector(), base_settings()
    trade = make_trade(1_700_000_000, 1500)
    assert len(det.ingest(WALLET, [trade], s, now_ts=1_700_000_000)) == 1
    assert det.ingest(WALLET, [trade], s, now_ts=1_700_000_000) == []


def test_replaying_a_whole_batch_is_a_no_op():
    # The feed is cursor-bounded, so a re-delivery is the only way an old fill
    # can come back — and it must never produce a second alert, even once its
    # key has been pruned.
    det, s = Detector(), base_settings(min_trade_usd=100)
    batch = [make_trade(1_700_000_000 + i, 500, order=f"0x{i}") for i in range(40)]
    first = det.ingest(WALLET, batch, s, now_ts=1_700_000_040)
    assert first
    assert det.ingest(WALLET, batch, s, now_ts=1_700_000_040) == []


def test_state_survives_a_restart():
    det, s = Detector(), base_settings()
    trade = make_trade(1_700_000_000, 1500)
    det.ingest(WALLET, [trade], s, now_ts=1_700_000_000)

    revived = Detector()
    revived.load(json.loads(json.dumps(det.export())))  # through the state file
    assert revived.cursor_for(WALLET) == 1_700_000_000
    assert revived.ingest(WALLET, [trade], s, now_ts=1_700_000_000) == []


def test_seen_keys_do_not_grow_without_bound():
    det, s = Detector(), base_settings(min_trade_usd=10**9)
    batch = [make_trade(1_700_000_000 + i, 5, order=f"0x{i}") for i in range(300)]
    det.ingest(WALLET, batch, s, now_ts=1_700_000_300)
    kept = det.export()[WALLET]["seen"]
    # Only the keys that could still be re-delivered — the ones at the cursor —
    # are worth keeping.
    assert len(kept) < 20


# --- priming ---------------------------------------------------------------


def test_priming_only_reports_future_trades():
    det, s = Detector(), base_settings()
    det.prime(WALLET, 1_700_000_000)
    old = make_trade(1_699_000_000, 5000)
    assert det.ingest(WALLET, [old], s, now_ts=1_700_000_000) == []


def test_priming_never_rewinds_an_existing_cursor():
    det, s = Detector(), base_settings()
    det.ingest(WALLET, [make_trade(1_700_000_500, 1500)], s, now_ts=1_700_000_500)
    det.prime(WALLET, 1_700_000_000)  # redundant add
    assert det.cursor_for(WALLET) == 1_700_000_500


def test_forget_then_prime_resets_a_wallet():
    det, s = Detector(), base_settings()
    det.ingest(WALLET, [make_trade(1_700_000_500, 1500)], s, now_ts=1_700_000_500)
    det.forget(WALLET)
    det.prime(WALLET, 1_700_001_000)
    assert det.cursor_for(WALLET) == 1_700_001_000


# --- radar -----------------------------------------------------------------


def test_radar_fires_on_size_for_any_wallet():
    radar = Radar()
    radar.prime(1_700_000_000)
    trades = [make_trade(1_700_000_001, 5000, wallet=OTHER, order="0x1")]
    alerts = radar.ingest(trades, min_usd=1000)
    assert len(alerts) == 1
    assert alerts[0].kind == "radar"
    assert alerts[0].wallet == OTHER


def test_radar_is_off_at_zero():
    radar = Radar()
    assert radar.ingest([make_trade(1_700_000_001, 5000)], min_usd=0) == []


def test_radar_keeps_wallets_apart():
    radar = Radar()
    trades = [make_trade(1_700_000_001, 3000, wallet=WALLET, order="0x1"),
              make_trade(1_700_000_002, 3000, wallet=OTHER, order="0x2")]
    alerts = radar.ingest(trades, min_usd=1000)
    assert {a.wallet for a in alerts} == {WALLET, OTHER}


def test_radar_aggregates_one_wallets_fills_on_one_market():
    radar = Radar()
    trades = [make_trade(1_700_000_001, 600, order="0x1"),
              make_trade(1_700_000_002, 600, order="0x2")]
    alerts = radar.ingest(trades, min_usd=1000)
    assert len(alerts) == 1 and alerts[0].count == 2 and alerts[0].total_usd == 1200


def test_radar_caps_a_noisy_poll_and_keeps_the_biggest():
    radar = Radar()
    trades = [make_trade(1_700_000_001, 1000 * (i + 1),
                         wallet=f"0x{i:040x}", order=f"0x{i}")
              for i in range(20)]
    alerts = radar.ingest(trades, min_usd=500, max_alerts=3)
    assert len(alerts) == 3
    assert [a.total_usd for a in alerts] == [20000, 19000, 18000]


def test_radar_does_not_repeat_itself():
    radar = Radar()
    trades = [make_trade(1_700_000_001, 5000)]
    assert len(radar.ingest(trades, min_usd=1000)) == 1
    assert radar.ingest(trades, min_usd=1000) == []


# --- rendering -------------------------------------------------------------


def test_embed_carries_the_essentials():
    formatter.configure("mainnet")
    det, s = Detector(), base_settings()
    alerts = det.ingest(WALLET, [make_trade(1_700_000_000, 42000, size=84000,
                                            price=0.5)], s, now_ts=1_700_000_000)
    alert = alerts[0]
    alert.username = "Whale One"
    alert.position_size, alert.position_avg_price, alert.position_pnl = 120000, 0.421, 3200
    embed = formatter.alert_embed(alert)
    body = embed.description
    assert "BUY" in embed.title and "Large position" in embed.title
    assert "Whale One" in body
    assert "predict.fun/portfolio/" in body
    # Singular: /markets/<slug> is the category listing, which answers 200
    # for anything and silently swallows the link.
    assert "predict.fun/market/fed-rates-2026" in body
    assert "$42.0k" in body and "84,000 shares @ 0.500" in body
    assert "120,000 Yes" in body
    assert embed.footer.text is None  # no network badge on mainnet


def test_testnet_alerts_are_labelled():
    formatter.configure("testnet")
    det, s = Detector(), base_settings()
    alert = det.ingest(WALLET, [make_trade(1_700_000_000, 1500)], s,
                       now_ts=1_700_000_000)[0]
    embed = formatter.alert_embed(alert)
    assert "testnet" in embed.footer.text
    assert "testnet.bscscan.com" in embed.description
    formatter.configure("mainnet")


def test_market_titles_cannot_break_out_of_their_link():
    formatter.configure("mainnet")
    det, s = Detector(), base_settings()
    nasty = "Will **X** [close](https://evil.example) happen?"
    alert = det.ingest(WALLET, [make_trade(1_700_000_000, 1500, title=nasty)], s,
                       now_ts=1_700_000_000)[0]
    body = formatter.alert_embed(alert).description
    assert "evil.example" not in body.split("\n")[1].split("](")[1]
    assert "**X**" not in body  # the markdown is escaped, not honoured


def test_radar_alert_tells_you_how_to_follow_the_wallet():
    radar = Radar()
    alert = radar.ingest([make_trade(1_700_000_001, 5000, wallet=OTHER)],
                         min_usd=1000)[0]
    body = formatter.alert_embed(alert).description
    assert f"/add wallet:{OTHER}" in body
    assert OTHER[:6] in body  # identified by address: nobody labelled it


def test_position_says_only_how_much_is_held():
    # The average entry and PnL still ride along on the Alert — they cost
    # nothing, the same lookup returns them — but they describe the whole
    # position, not this trade, so the line stays quiet about them.
    formatter.configure("mainnet")
    det, s = Detector(), base_settings()
    alert = det.ingest(WALLET, [make_trade(1_700_000_000, 1500)], s,
                       now_ts=1_700_000_000)[0]
    alert.position_size, alert.position_avg_price, alert.position_pnl = 3000, 0.99, -980.0
    body = formatter.alert_embed(alert).description
    assert "Position: **3,000 Yes**" in body
    assert "avg" not in body and "PnL" not in body


# --- maker or taker --------------------------------------------------------


def test_crossing_the_spread_reads_as_taker():
    formatter.configure("mainnet")
    det, s = Detector(), base_settings()
    alert = det.ingest(WALLET, [make_trade(1_700_000_000, 1500)], s,
                       now_ts=1_700_000_000)[0]
    assert alert.taker_usd == 1500
    assert "⚡ Order: Taker" in formatter.alert_embed(alert).description


def test_a_resting_order_reads_as_maker():
    # The same notional, but they sat on the book instead of crossing — which
    # is what a market maker's inventory looks like, not a conviction trade.
    det, s = Detector(), base_settings()
    alert = det.ingest(WALLET, [make_trade(1_700_000_000, 1500, is_maker=True)],
                       s, now_ts=1_700_000_000)[0]
    assert alert.taker_usd == 0
    assert "🪝 Order: Maker" in formatter.alert_embed(alert).description


def test_a_mixed_batch_follows_whichever_moved_more_money():
    det, s = Detector(), base_settings(min_trade_usd=1000)
    mostly_made = [make_trade(1_700_000_000, 300, order="0x1"),
                   make_trade(1_700_000_001, 700, order="0x2", is_maker=True)]
    alert = det.ingest(WALLET, mostly_made, s, now_ts=1_700_000_001)[0]
    assert alert.taker_usd == 300
    assert "🪝 Order: Maker" in formatter.alert_embed(alert).description


def test_an_even_split_counts_as_taking():
    # Crossing the spread at all is the notable half.
    det, s = Detector(), base_settings(min_trade_usd=1000)
    half = [make_trade(1_700_000_000, 500, order="0x1"),
            make_trade(1_700_000_001, 500, order="0x2", is_maker=True)]
    alert = det.ingest(WALLET, half, s, now_ts=1_700_000_001)[0]
    assert "⚡ Order: Taker" in formatter.alert_embed(alert).description


def test_the_radar_reports_it_too():
    radar = Radar()
    alert = radar.ingest([make_trade(1_700_000_001, 5000, wallet=OTHER,
                                     is_maker=True)], min_usd=1000)[0]
    assert "🪝 Order: Maker" in formatter.alert_embed(alert).description


def test_an_alert_queued_before_this_existed_just_omits_it():
    # Alert.taker_usd defaults to None for anything rebuilt from an outbox
    # written by an older build: unknown must not render as "Maker".
    det, s = Detector(), base_settings()
    alert = det.ingest(WALLET, [make_trade(1_700_000_000, 1500)], s,
                       now_ts=1_700_000_000)[0]
    alert.taker_usd = None
    assert "Order:" not in formatter.alert_embed(alert).description


def test_fills_buffered_by_an_older_build_do_not_crash_the_aggregation():
    # state.json survives the upgrade, and its pending fills have no maker
    # flag at all.
    det, s = Detector(), base_settings(min_trade_usd=1000)
    det.ingest(WALLET, [make_trade(1_700_000_000, 600, order="0x1")], s,
               now_ts=1_700_000_000)
    for fill in det.export()[WALLET]["pending"]:
        fill.pop("maker", None)
    revived = Detector()
    revived.load(det.export())
    alerts = revived.ingest(WALLET, [make_trade(1_700_000_001, 600, order="0x2")],
                            s, now_ts=1_700_000_001)
    assert len(alerts) == 1 and alerts[0].total_usd == 1200
