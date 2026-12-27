"""Steady Perp Harvest: pure strategy math for the predicted-perps-week-01 race.

Design goal is a positive MPPM(gamma=10), not maximum return. Gamma=10
punishes variance roughly five times harder than it rewards mean return, a
liquidation scores -100, and only MPPM > 0 is paid. So the book stays small
(about a quarter of equity gross, long and short), rebalances rarely behind a
wide no-trade band so fees and funding cannot eat the edge, locks in a good
UTC day, and stops trading a bad one. Scoring splits are UTC calendar days,
so the profit-lock and drawdown guard reset on UTC midnight.

Everything here is a pure function of price history and account state; the
live runner in bot.py owns all network and persistence concerns.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

# The liquid perpetuals predicted.gg lists, as <BASE>-PERP.HYPERLIQUID.
# NEAR and ZEC are listed too but are thinner and jumpier; five names are
# enough diversification at this gross size.
UNIVERSE = ("BTC", "ETH", "SOL", "HYPE", "XRP")

GROSS_TARGET = 0.24        # sum of |weights| as a share of equity
NAME_CAP = 0.085           # largest single-name weight, either direction
NET_CAP = 0.13             # largest |net| weight: keeps the book hedged
NO_TRADE_BAND = 0.04       # rebalance a name only past 4% of equity drift
REBALANCE_HOURS_UTC = (0, 12)
PROFIT_LOCK = 0.0025       # +0.25% on the UTC day: flatten, stop for the day
DRAWDOWN_GUARD = -0.0030   # -0.30% on the UTC day: flatten, stop for the day
STOP_ADVERSE = 0.022       # per-name stop 2.2% adverse from average cost
STOP_COOLDOWN_HOURS = 12
MAX_ORDER_EQUITY_SHARE = 0.20   # venue rule is 25%; stay clear of it
MIN_ORDER_NOTIONAL = 250.0
VOL_GROSS_FLOOR = 0.14     # gross shrinks toward this when vol spikes
VOL_REFERENCE = 0.045      # ~4.5% daily vol is the calm reference point

# Race window (UTC). Flatten half an hour before the deadline lock and
# never open anything after the last full rebalance slot.
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 2, 23, 18, tzinfo=timezone.utc)
LAST_ENTRY_AT = datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc)


def symbol_for(base: str) -> str:
    return f"{base}-PERP.HYPERLIQUID"


def hourly_log_returns(closes: list[float]) -> list[float]:
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0]


def daily_volatility(closes: list[float], hours: int = 72) -> float:
    """Realized daily volatility from the last `hours` hourly closes."""
    rets = hourly_log_returns(closes[-(hours + 1):])
    if len(rets) < 12:
        return VOL_REFERENCE
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var) * math.sqrt(24), 0.008)


def trend_score(closes: list[float]) -> float:
    """Volatility-normalized momentum blend, roughly in [-1, 1].

    12h and 48h log returns, each squashed by tanh against the move a
    1.2-sigma drift would produce over that horizon. Fast enough to follow
    a week-long race, slow enough not to chase hourly noise.
    """
    if len(closes) < 49:
        return 0.0
    vol = daily_volatility(closes)
    score = 0.0
    for lookback, weight in ((12, 0.4), (48, 0.6)):
        move = math.log(closes[-1] / closes[-1 - lookback])
        scale = vol * math.sqrt(lookback / 24) * 1.2
        score += weight * math.tanh(move / scale)
    return score


def gross_for_volatility(basket_vol: float) -> float:
    """Scale gross down as basket volatility rises above the reference."""
    if basket_vol <= VOL_REFERENCE:
        return GROSS_TARGET
    scaled = GROSS_TARGET * VOL_REFERENCE / basket_vol
    return max(VOL_GROSS_FLOOR, min(GROSS_TARGET, scaled))


def target_weights(history: dict[str, list[float]],
                   cooldowns: dict[str, datetime] | None = None,
                   now: datetime | None = None) -> dict[str, float]:
    """Target signed weights (share of equity) for every universe name.

    Raw conviction is trend score per unit of volatility, normalized to the
    volatility-scaled gross budget, then clipped per name and de-netted so
    the book cannot become a one-way leveraged bet.
    """
    cooldowns = cooldowns or {}
    now = now or datetime.now(timezone.utc)
    raw: dict[str, float] = {}
    vols: dict[str, float] = {}
    for base in UNIVERSE:
        closes = history.get(base) or []
        vols[base] = daily_volatility(closes)
        if cooldowns.get(base) and cooldowns[base] > now:
            raw[base] = 0.0
        else:
            raw[base] = trend_score(closes) / vols[base]
    basket_vol = sum(vols.values()) / len(vols)
    gross = gross_for_volatility(basket_vol)
    total = sum(abs(v) for v in raw.values())
    if total <= 0:
        return {base: 0.0 for base in UNIVERSE}
    weights = {base: raw[base] / total * gross for base in UNIVERSE}
    weights = {b: max(-NAME_CAP, min(NAME_CAP, w)) for b, w in weights.items()}
    # Water-fill: clipping at the name cap must not silently shrink the
    # book. Hand the clipped gross to names still under their cap, in
    # proportion to conviction, until the budget is spent or all are capped.
    for _ in range(len(UNIVERSE)):
        spent = sum(abs(w) for w in weights.values())
        room = {b: NAME_CAP - abs(w) for b, w in weights.items()
                if raw[b] != 0 and abs(w) < NAME_CAP - 1e-12}
        if gross - spent < 1e-9 or not room:
            break
        room_raw = sum(abs(raw[b]) for b in room) or 1.0
        for base in room:
            add = min(room[base], (gross - spent) * abs(raw[base]) / room_raw)
            weights[base] += math.copysign(add, raw[base])
    net = sum(weights.values())
    if abs(net) > NET_CAP:
        # Trim only the names leaning with the net, in proportion to their
        # weight, so a cooled-down or contrarian name is never pushed into
        # a position it did not ask for.
        excess = abs(net) - NET_CAP
        leaning = {b: w for b, w in weights.items()
                   if w != 0 and (w > 0) == (net > 0)}
        leaning_total = sum(abs(w) for w in leaning.values()) or 1.0
        for base, weight in leaning.items():
            cut = excess * abs(weight) / leaning_total
            weights[base] = weight - math.copysign(min(cut, abs(weight)), weight)
    return weights


@dataclass
class OrderIntent:
    base: str
    side: str               # "buy" or "sell"
    notional: float         # USD, always positive
    reduces: bool           # True when the order only shrinks a position


def plan_orders(targets: dict[str, float], current: dict[str, float],
                equity: float, band: float = NO_TRADE_BAND) -> list[OrderIntent]:
    """Diff target weights against current weights into order intents.

    `current` is signed notional per name in USD. A name trades only when
    the gap clears the no-trade band (or the target is flat), the order is
    worth sending, and it respects the single-order equity cap; an oversized
    gap is sent at the cap and finished at the next rebalance.
    """
    intents: list[OrderIntent] = []
    cap_notional = MAX_ORDER_EQUITY_SHARE * equity
    for base in UNIVERSE:
        target_notional = targets.get(base, 0.0) * equity
        held = current.get(base, 0.0)
        gap = target_notional - held
        # The band damps churn on held names. A flat name only needs a
        # meaningful target (1.5% of equity) to open, otherwise sliced
        # entries could never clear a band wider than the slice itself.
        effective_band = band if held != 0.0 else min(band, 0.015)
        if abs(gap) < effective_band * equity and target_notional != 0.0:
            continue
        if abs(gap) < MIN_ORDER_NOTIONAL:
            continue
        notional = min(abs(gap), cap_notional)
        reduces = held != 0.0 and (gap > 0) != (held > 0) and abs(gap) <= abs(held)
        intents.append(OrderIntent(
            base=base,
            side="buy" if gap > 0 else "sell",
            notional=notional,
            reduces=reduces,
        ))
    return intents


def guard_action(day_return: float) -> str | None:
    """'lock', 'guard', or None for the UTC day's return so far."""
    if day_return >= PROFIT_LOCK:
        return "lock"
    if day_return <= DRAWDOWN_GUARD:
        return "guard"
    return None


def adverse_move(avg_cost: float, mark: float, signed_qty: float) -> float:
    """Signed return of a position against its average cost."""
    if avg_cost <= 0 or signed_qty == 0:
        return 0.0
    move = mark / avg_cost - 1.0
    return move if signed_qty > 0 else -move


def round_sig_figs(price: float, figs: int = 5) -> float:
    """Round to at most five significant figures (Hyperliquid price rule)."""
    if price <= 0:
        return price
    digits = figs - 1 - math.floor(math.log10(price))
    return round(price, digits)


def stop_prices(avg_cost: float, signed_qty: float) -> tuple[float, float]:
    """(stop trigger, limit) for a resting reduce-only stop-limit order.

    The limit sits 0.4% beyond the trigger so a fast move still fills
    instead of leaving the position naked.
    """
    if signed_qty > 0:
        trigger = avg_cost * (1 - STOP_ADVERSE)
        limit = trigger * (1 - 0.004)
    else:
        trigger = avg_cost * (1 + STOP_ADVERSE)
        limit = trigger * (1 + 0.004)
    return round_sig_figs(trigger), round_sig_figs(limit)


def round_qty(qty: float, increment: float) -> float:
    if increment <= 0:
        return qty
    steps = math.floor(qty / increment)
    return round(steps * increment, 10)


def order_tag(commit8: str, seq: int) -> str:
    return f"mf1.{commit8}.{seq}"


def flatten_due(now: datetime) -> bool:
    return now >= FLATTEN_AT


def entries_open(now: datetime) -> bool:
    return now <= LAST_ENTRY_AT


def rebalance_slot(now: datetime) -> str | None:
    """The 12h UTC slot key when `now` is inside a rebalance window."""
    if now.hour in REBALANCE_HOURS_UTC and now.minute < 30:
        return f"{now:%Y-%m-%d}T{now.hour:02d}"
    return None
