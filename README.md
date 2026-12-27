# Steady Perp Harvest

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/alie121/steady-perp-harvest/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/alie121/steady-perp-harvest/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

A live crypto perpetuals bot for the make.fun
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01)
race on [predicted.gg](https://predicted.gg): seven days, $100,000 paper
equity, ranked by annualized MPPM (gamma = 10) over eight UTC calendar-day
splits, paid places only above cash par.

## Why it trades small

Gamma = 10 punishes variance about five times harder than it rewards mean
return, one liquidation scores the floor (-100), and only MPPM > 0 is paid.
So this bot optimizes for a steady, survivable equity curve rather than a
big week:

- **Low gross, hedged.** About 24% of equity gross across the five liquid
  perps predicted.gg lists (BTC, ETH, SOL, HYPE, XRP as
  `<BASE>-PERP.HYPERLIQUID`), long strength and short weakness, 8.5% cap
  per name, 13% cap on net exposure. Gross shrinks further when realized
  volatility spikes. Leverage is never the point: the book is a fraction
  of equity, far from the venue's 5x cap and any liquidation price.
- **Trend with a fee-aware band.** Signal is a volatility-normalized
  12h/48h momentum blend. Rebalances happen twice a day (00:00 and 12:00
  UTC) and only when a name has drifted more than 4% of equity from
  target, so fees and hourly funding cannot quietly eat the edge. The
  first entry goes in two slices half an hour apart.
- **UTC-day lock and guard.** Scoring splits are UTC days, so the bot
  banks a +0.25% day by flattening and stopping, and cuts a -0.30% day
  the same way. A good day cannot be given back in the afternoon.
- **Stops that survive downtime.** Each position carries a resting
  venue-side stop-limit order 2.2% adverse from average cost
  (reduce-only via `position_effect: "close"`), refreshed after every
  rebalance, plus a bot-side check every five minutes. A stopped name
  cools down for 12 hours.
- **Clean finish.** Everything flattens 30 minutes before the
  2027-01-02T23:48Z deadline; no new entries after the last full
  rebalance slot.

Every race order is tagged `mf1.<commit8>.<seq>` with the sequence
persisted before sending. The far-below-touch bind order in
`PREDICTED.json` links this repo to the fresh predicted.gg agent
`steady-perp-harvest` and is never cancelled by the bot.

## Honest backtest note

On the 30 days of hourly data before the race (a choppy, mostly falling
month: BTC -18.9%), this exact parameter set returned about flat
(+0.02% at an assumed 5bp fee, -0.11% at 10bp) with 1.2% max drawdown,
versus -0.06% and 2.5% drawdown without the day lock/guard. That is a
survival profile, not a proven edge: one month, spot-proxy prices, assumed
fees, constant funding. The bet is that most of the field overtrades its
variance budget while this book stays near par with a chance to finish
above it.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt file for the race agent.
- `python/strategy.py` — pure strategy math (signals, sizing, guards).
- `python/bot.py` — live runner (stdlib only): predicted.gg orders,
  Hyperliquid public prices with a Kraken fallback, persisted state.
- `test/test_strategy.py` — offline tests, no network, no live orders.
- `ops/` — systemd unit, launcher and watchdog for the live run.

## Running it

The bot reads its key from the environment, never from the repo:

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 hex of the entered commit> \
  python3 python/bot.py
```

`DRY_RUN=1` prints intended orders and sends nothing. Prices come from
Hyperliquid's public API; read its terms before running. Paper trading
only — no real money moves on predicted.gg.

## License

MIT. See `LICENSE`.
