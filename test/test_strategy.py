"""Offline tests for Steady Perp Harvest strategy math and order planning.

Run: python3 -m pytest test/  (or python3 test/test_strategy.py)
No network, no live orders: every input is synthetic.
"""

import math
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
import strategy as st


def series(start: float, hourly: float, n: int = 96, wiggle: float = 0.001):
    out, price = [], start
    for i in range(n):
        price *= (1 + hourly + wiggle * math.sin(i / 5))
        out.append(price)
    return out


def flat_history():
    return {b: series(100.0, 0.0) for b in st.UNIVERSE}


def test_trend_score_sign_and_bounds():
    up = st.trend_score(series(100.0, 0.004))
    down = st.trend_score(series(100.0, -0.004))
    assert 0.3 < up <= 1.0
    assert -1.0 <= down < -0.3
    assert st.trend_score([100.0] * 10) == 0.0  # too little history


def test_target_weights_respect_caps():
    history = {
        "BTC": series(50000.0, 0.006),
        "ETH": series(1600.0, 0.005),
        "SOL": series(60.0, -0.005),
        "HYPE": series(70.0, 0.007),
        "XRP": series(0.8, -0.004),
    }
    w = st.target_weights(history)
    assert set(w) == set(st.UNIVERSE)
    assert all(abs(v) <= st.NAME_CAP + 1e-9 for v in w.values())
    assert sum(abs(v) for v in w.values()) <= st.GROSS_TARGET + 1e-9
    assert abs(sum(w.values())) <= st.NET_CAP + 1e-9
    assert w["BTC"] > 0 and w["SOL"] < 0  # long strength, short weakness


def test_cooldown_zeroes_name():
    history = {b: series(100.0, 0.005) for b in st.UNIVERSE}
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    w = st.target_weights(history, {"BTC": now + timedelta(hours=3)}, now)
    assert w["BTC"] == 0.0


def test_gross_shrinks_when_vol_spikes():
    assert st.gross_for_volatility(0.03) == st.GROSS_TARGET
    spiked = st.gross_for_volatility(0.12)
    assert st.VOL_GROSS_FLOOR <= spiked < st.GROSS_TARGET


def test_plan_orders_band_and_cap():
    equity = 100_000.0
    targets = {"BTC": 0.08, "ETH": 0.01, "SOL": -0.08, "HYPE": 0.0, "XRP": 0.05}
    current = {"BTC": 0.0, "ETH": 0.0, "SOL": -1000.0, "HYPE": 3000.0, "XRP": 4800.0}
    intents = {i.base: i for i in st.plan_orders(targets, current, equity)}
    assert intents["BTC"].side == "buy" and intents["BTC"].notional == 8000.0
    assert "ETH" not in intents          # 1% gap is inside the 4% band
    assert intents["SOL"].side == "sell"  # adding to a short
    assert intents["HYPE"].side == "sell" and intents["HYPE"].reduces
    assert "XRP" not in intents          # already at target
    assert all(i.notional <= 0.20 * equity for i in intents.values())


def test_plan_orders_caps_single_order():
    targets = {b: 0.0 for b in st.UNIVERSE}
    targets["BTC"] = 0.085
    intents = st.plan_orders(targets, {b: -40000.0 for b in st.UNIVERSE}, 100_000.0)
    btc = [i for i in intents if i.base == "BTC"][0]
    assert btc.notional == 20_000.0  # capped below the venue 25% rule


def test_guards():
    assert st.guard_action(0.0025) == "lock"
    assert st.guard_action(0.01) == "lock"
    assert st.guard_action(-0.003) == "guard"
    assert st.guard_action(-0.02) == "guard"
    assert st.guard_action(0.001) is None
    assert st.guard_action(-0.001) is None


def test_stop_prices_long_and_short():
    trigger, limit = st.stop_prices(100.0, 10.0)
    assert trigger < 100.0 and limit < trigger
    assert abs(trigger - 97.8) < 0.01
    trigger, limit = st.stop_prices(100.0, -10.0)
    assert trigger > 100.0 and limit > trigger
    assert abs(trigger - 102.2) < 0.01


def test_sig_fig_rounding():
    assert st.round_sig_figs(1234.56) == 1234.6
    assert st.round_sig_figs(0.802245) == 0.80225 or st.round_sig_figs(0.802245) == 0.80224
    assert st.round_sig_figs(49237.5) == 49238.0 or st.round_sig_figs(49237.5) == 49237.0


def test_qty_rounding_and_tag():
    assert st.round_qty(1.23456, 0.01) == 1.23
    assert st.round_qty(0.000019, 0.00001) == 0.00001
    assert st.order_tag("abcd1234", 7) == "mf1.abcd1234.7"


def test_adverse_move():
    assert st.adverse_move(100.0, 97.0, 5.0) < -0.029
    assert st.adverse_move(100.0, 103.0, -5.0) < -0.029
    assert st.adverse_move(100.0, 103.0, 5.0) > 0.029


def test_race_timing():
    before = datetime(2027, 1, 2, 23, 17, tzinfo=timezone.utc)
    at = datetime(2027, 1, 2, 23, 18, tzinfo=timezone.utc)
    assert not st.flatten_due(before)
    assert st.flatten_due(at)
    assert st.entries_open(datetime(2027, 1, 1, 12, tzinfo=timezone.utc))
    assert not st.entries_open(datetime(2027, 1, 2, 12, tzinfo=timezone.utc))
    assert st.rebalance_slot(datetime(2026, 12, 28, 0, 5, tzinfo=timezone.utc))
    assert st.rebalance_slot(datetime(2026, 12, 28, 12, 5, tzinfo=timezone.utc))
    assert st.rebalance_slot(datetime(2026, 12, 28, 6, 5, tzinfo=timezone.utc)) is None


def test_position_parsing_shape():
    # Mirrors GET /v1/positions items: signed qty strings, optional mark.
    positions = [
        {"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.16", "avg_cost": "49000",
         "mark_price": "49237.5"},
        {"symbol": "SOL-PERP.HYPERLIQUID", "qty": "-120", "avg_cost": "61.0"},
    ]
    notionals = {}
    for pos in positions:
        base = pos["symbol"].split("-PERP")[0]
        mark = float(pos.get("mark_price") or pos["avg_cost"])
        notionals[base] = float(pos["qty"]) * mark
    assert notionals["BTC"] > 7000
    assert notionals["SOL"] < -7000


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)
