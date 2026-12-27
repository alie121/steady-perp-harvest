"""Steady Perp Harvest live runner for predicted-perps-week-01.

Runs on the entrant's own machine against https://api.predicted.gg with the
agent key in CT_API_KEY. Prices come from Hyperliquid's public API (the
venue behind the <BASE>-PERP.HYPERLIQUID contracts), with Kraken spot as a
fallback reference if Hyperliquid rate-limits us; predicted.gg itself
serves account, positions and marks, not a quote feed.

Safety posture, in order:
  1. At/after the flatten time: cancel resting stops, close everything,
     never trade again.
  2. UTC-day profit-lock / drawdown guard: flatten and halt for the day.
  3. Per-name adverse stop checked every poll, backed by a resting
     venue-side stop-limit order so downtime cannot leave a position naked.
  4. Rebalance twice a day (00:00 and 12:00 UTC) behind a no-trade band;
     the first entry goes in two slices half an hour apart.

Every race order is tagged mf1.<RACE_COMMIT8>.<seq> with seq persisted
before sending, so a crash can never reuse a client_order_id with a
different body. The bind order (client_order_id starting "mf1:") is never
cancelled. DRY_RUN=1 prints intended orders and sends nothing.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import strategy as st

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
API_KEY = os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "")
STATE_PATH = os.environ.get(
    "STATE_PATH",
    os.path.expanduser("~/workspace/makefun/predicted-perps-week-01/state.json"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"
POLL_SECONDS = 300

KRAKEN_PAIRS = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD",
                "HYPE": "HYPEUSD", "XRP": "XRPUSD"}
# Fallback instrument metadata, refreshed from the venue at startup.
FALLBACK_META = {
    "BTC": {"qty_increment": 0.00001, "min_qty": 0.00001},
    "ETH": {"qty_increment": 0.0001, "min_qty": 0.0001},
    "SOL": {"qty_increment": 0.01, "min_qty": 0.01},
    "HYPE": {"qty_increment": 0.01, "min_qty": 0.01},
    "XRP": {"qty_increment": 1.0, "min_qty": 1.0},
}


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def http_json(method: str, url: str, body: dict | None = None,
              auth: bool = False, timeout: int = 30) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "User-Agent": "steady-perp-harvest/1.0"}
    if auth:
        headers["Authorization"] = f"Bearer {API_KEY}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # The venue's chunked responses occasionally truncate mid-body; retry
    # transport failures a few times. Order posts are safe to retry because
    # client_order_id is an idempotency key.
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, {"raw": raw[:300]}
        except Exception as exc:  # IncompleteRead, URLError, timeouts
            last_error = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{method} {url} failed after retries: {last_error!r}")


class State:
    def __init__(self) -> None:
        self.data: dict = {}
        if os.path.exists(STATE_PATH):
            with open(STATE_PATH) as fh:
                self.data = json.load(fh)
        self.data.setdefault("seq", 0)
        self.data.setdefault("history", {})
        self.data.setdefault("cooldowns", {})
        self.data.setdefault("halted_day", None)
        self.data.setdefault("day", None)
        self.data.setdefault("day_start_equity", None)
        self.data.setdefault("last_slot", None)
        self.data.setdefault("entry_slices_done", 0)
        self.data.setdefault("first_entry_at", None)
        self.data.setdefault("known_positions", {})
        self.data.setdefault("finished", False)

    def save(self) -> None:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh)
        os.replace(tmp, STATE_PATH)

    def next_tag(self) -> str:
        self.data["seq"] += 1
        self.save()  # persist before sending: never reuse an id
        return st.order_tag(COMMIT8, self.data["seq"])


class Bot:
    def __init__(self) -> None:
        self.state = State()
        self.meta = dict(FALLBACK_META)
        self.hl_backoff_until = 0.0

    # ---- venue reads -------------------------------------------------
    def account(self) -> dict:
        status, body = http_json("GET", f"{API}/v1/account", auth=True)
        if status != 200:
            raise RuntimeError(f"account HTTP {status}: {body}")
        return body

    def positions(self) -> list[dict]:
        status, body = http_json("GET", f"{API}/v1/positions", auth=True)
        if status != 200:
            raise RuntimeError(f"positions HTTP {status}: {body}")
        return body.get("items", [])

    def open_orders(self) -> list[dict]:
        status, body = http_json("GET", f"{API}/v1/orders?status=accepted&limit=200",
                                 auth=True)
        if status != 200:
            return []
        items = body.get("items", body if isinstance(body, list) else [])
        return [o for o in items
                if o.get("status") in ("accepted", "partially_filled")]

    def refresh_meta(self) -> None:
        status, body = http_json(
            "GET", f"{API}/v1/instruments?asset_class=crypto&instrument_type=perp&limit=500",
            auth=True)
        if status != 200:
            log(f"instrument refresh failed HTTP {status}; using fallback metadata")
            return
        for item in body.get("items", []):
            base = item["symbol"].split("-PERP")[0]
            if base in self.meta:
                self.meta[base] = {
                    "qty_increment": float(item["qty_increment"]),
                    "min_qty": float(item["min_qty"]),
                }
        log(f"instrument metadata refreshed for {sorted(self.meta)}")

    # ---- prices --------------------------------------------------------
    def seed_history(self) -> None:
        """Hourly closes for the trend lookbacks, fetched once and kept."""
        history = self.state.data["history"]
        if all(len(history.get(b, [])) >= 72 for b in st.UNIVERSE):
            return
        end = int(time.time() * 1000)
        start = end - 96 * 3600 * 1000
        for base in st.UNIVERSE:
            if len(history.get(base, [])) >= 72:
                continue
            closes = self._hl_candles(base, start, end) or self._kraken_candles(base)
            if closes:
                history[base] = closes[-96:]
                log(f"seeded {base} history: {len(history[base])} hourly closes")
            time.sleep(2)  # stay well inside public rate limits
        self.state.save()

    def _hl_candles(self, base: str, start: int, end: int) -> list[float]:
        try:
            status, body = http_json(
                "POST", "https://api.hyperliquid.xyz/info",
                {"type": "candleSnapshot",
                 "req": {"coin": base, "interval": "1h",
                         "startTime": start, "endTime": end}})
        except RuntimeError:
            return []
        if status != 200 or not isinstance(body, list):
            if status == 429:
                self.hl_backoff_until = time.time() + 900
            return []
        return [float(c["c"]) for c in body]

    def _kraken_candles(self, base: str) -> list[float]:
        pair = KRAKEN_PAIRS[base]
        try:
            status, body = http_json(
                "GET", f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60")
        except RuntimeError:
            return []
        if status != 200 or body.get("error"):
            return []
        key = next((k for k in body["result"] if k != "last"), None)
        if not key:
            return []
        return [float(row[4]) for row in body["result"][key]]

    def current_prices(self) -> dict[str, float]:
        prices: dict[str, float] = {}
        if time.time() >= self.hl_backoff_until:
            # Per-coin top-of-book: the allMids payload is large and its
            # chunked response truncates often enough to matter.
            for base in st.UNIVERSE:
                try:
                    status, body = http_json(
                        "POST", "https://api.hyperliquid.xyz/info",
                        {"type": "l2Book", "coin": base})
                except RuntimeError:
                    status, body = 0, {}
                if status == 429:
                    self.hl_backoff_until = time.time() + 900
                    log("Hyperliquid 429; backing off 15 min, using fallback")
                    break
                if status == 200 and isinstance(body, dict):
                    levels = body.get("levels") or []
                    if len(levels) == 2 and levels[0] and levels[1]:
                        bid = float(levels[0][0]["px"])
                        ask = float(levels[1][0]["px"])
                        prices[base] = (bid + ask) / 2
                time.sleep(0.5)
        if len(prices) < len(st.UNIVERSE):
            for base in st.UNIVERSE:
                if base in prices:
                    continue
                closes = self._kraken_candles(base)
                if closes:
                    prices[base] = closes[-1]
                time.sleep(1)
        return prices

    def record_hourly_close(self, prices: dict[str, float], now: datetime) -> None:
        history = self.state.data["history"]
        stamp = now.strftime("%Y-%m-%dT%H")
        if self.state.data.get("last_close_hour") == stamp:
            return
        if now.minute < 50:  # record near the hour boundary only
            return
        for base, price in prices.items():
            history.setdefault(base, []).append(price)
            history[base] = history[base][-120:]
        self.state.data["last_close_hour"] = stamp
        self.state.save()

    # ---- orders --------------------------------------------------------
    def send_order(self, body: dict) -> dict | None:
        body = dict(body)
        body["client_order_id"] = self.state.next_tag()
        if DRY_RUN:
            log(f"DRY_RUN order {json.dumps(body)}")
            return {"order": body}
        status, resp = http_json("POST", f"{API}/v1/orders", body, auth=True)
        if status in (200, 202):
            order = resp.get("order", {})
            log(f"order {body['client_order_id']} {body['side']} {body['symbol']} "
                f"qty={body.get('qty')} type={body['type']} -> {order.get('status')}")
            return resp
        log(f"order REFUSED HTTP {status} {json.dumps(body)} -> {json.dumps(resp)[:300]}")
        return None

    def cancel_resting_stops(self) -> None:
        for order in self.open_orders():
            cid = order.get("client_order_id", "")
            if cid.startswith("mf1:"):
                continue  # the bind order: never touch it
            if order.get("type") in ("stop", "stop_limit"):
                if DRY_RUN:
                    log(f"DRY_RUN cancel stop {order.get('id')}")
                    continue
                status, _ = http_json("DELETE", f"{API}/v1/orders/{order['id']}",
                                      auth=True)
                log(f"cancelled resting stop {order.get('id')} HTTP {status}")

    def place_resting_stop(self, base: str, signed_qty: float, avg_cost: float) -> None:
        trigger, limit = st.stop_prices(avg_cost, signed_qty)
        meta = self.meta[base]
        qty = st.round_qty(abs(signed_qty), meta["qty_increment"])
        if qty < meta["min_qty"]:
            return
        self.send_order({
            "symbol": st.symbol_for(base),
            "asset_class": "crypto",
            "side": "sell" if signed_qty > 0 else "buy",
            "type": "stop_limit",
            "time_in_force": "gtc",
            "qty": repr(qty),
            "stop_price": repr(trigger),
            "limit_price": repr(limit),
            "position_effect": "close",
        })

    def refresh_resting_stops(self, positions: list[dict]) -> None:
        self.cancel_resting_stops()
        for pos in positions:
            base = pos["symbol"].split("-PERP")[0]
            if base in st.UNIVERSE:
                self.place_resting_stop(base, float(pos["qty"]),
                                        float(pos["avg_cost"]))

    def close_position(self, pos: dict) -> None:
        qty = float(pos["qty"])
        self.send_order({
            "symbol": pos["symbol"],
            "asset_class": "crypto",
            "side": "sell" if qty > 0 else "buy",
            "type": "market",
            "time_in_force": "gtc",
            "qty": repr(abs(qty)),
            "position_effect": "close",
        })

    def flatten(self, reason: str) -> None:
        log(f"FLATTEN ({reason})")
        self.cancel_resting_stops()
        for pos in self.positions():
            if float(pos["qty"]) != 0:
                self.close_position(pos)
        self.state.data["known_positions"] = {}
        self.state.save()

    # ---- decision cycle --------------------------------------------------
    def signed_notionals(self, positions: list[dict],
                         prices: dict[str, float]) -> dict[str, float]:
        notionals = {base: 0.0 for base in st.UNIVERSE}
        for pos in positions:
            base = pos["symbol"].split("-PERP")[0]
            if base not in notionals:
                continue
            mark = float(pos.get("mark_price") or prices.get(base, 0.0))
            notionals[base] = float(pos["qty"]) * mark
        return notionals

    def check_vanished_positions(self, positions: list[dict], now: datetime) -> None:
        """A position gone since last poll means its venue stop fired."""
        held = {p["symbol"].split("-PERP")[0] for p in positions
                if float(p["qty"]) != 0}
        known = self.state.data.get("known_positions", {})
        for base in list(known):
            if base not in held:
                until = now + timedelta(hours=st.STOP_COOLDOWN_HOURS)
                self.state.data["cooldowns"][base] = until.isoformat()
                log(f"{base} position vanished (stop filled?); cooldown to {until}")
        self.state.data["known_positions"] = {b: True for b in held}
        self.state.save()

    def rebalance(self, equity: float, positions: list[dict],
                  prices: dict[str, float], now: datetime,
                  scale: float = 1.0) -> None:
        cooldowns = {}
        for base, iso in self.state.data["cooldowns"].items():
            try:
                cooldowns[base] = datetime.fromisoformat(iso)
            except ValueError:
                pass
        targets = st.target_weights(self.state.data["history"], cooldowns, now)
        if scale != 1.0:
            targets = {b: w * scale for b, w in targets.items()}
        current = self.signed_notionals(positions, prices)
        log(f"targets { {b: round(w, 4) for b, w in targets.items()} } "
            f"gross={sum(abs(w) for w in targets.values()):.3f} "
            f"net={sum(targets.values()):.3f} equity={equity:.2f}")
        # Never trade a basket we cannot price: two or more missing prices
        # means the feed is down, and a blind rebalance is worse than none.
        missing = [b for b in st.UNIVERSE if not prices.get(b)]
        if len(missing) >= 2:
            log(f"prices missing for {missing}; skipping rebalance")
            return
        # Fee-aware band: if realized fees already cost more than 0.05% of
        # equity, trade less often by widening the no-trade band.
        fees = self.state.data.get("fees_total", 0.0)
        band = 0.055 if fees > 0.0005 * equity else st.NO_TRADE_BAND
        if band != st.NO_TRADE_BAND:
            log(f"fees_total={fees:.2f} is heavy; band widened to {band}")
        intents = st.plan_orders(targets, current, equity, band=band)
        if not intents:
            log("rebalance: all names inside the no-trade band")
            return
        self.cancel_resting_stops()
        for intent in intents:
            price = prices.get(intent.base)
            if not price:
                log(f"no price for {intent.base}; skipping")
                continue
            meta = self.meta[intent.base]
            qty = st.round_qty(intent.notional / price, meta["qty_increment"])
            if qty < meta["min_qty"]:
                continue
            body = {
                "symbol": st.symbol_for(intent.base),
                "asset_class": "crypto",
                "side": intent.side,
                "type": "market",
                "time_in_force": "gtc",
                "qty": repr(qty),
            }
            if intent.reduces:
                body["position_effect"] = "close"
            self.send_order(body)
        time.sleep(20)  # let fills land before reading positions for stops
        self.refresh_resting_stops(self.positions())

    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        if self.state.data["finished"]:
            return
        acct = self.account()
        equity = float(acct["equity"])
        positions = self.positions()
        prices = self.current_prices()
        for pos in positions:  # venue marks beat any external reference
            base = pos["symbol"].split("-PERP")[0]
            if pos.get("mark_price"):
                prices[base] = float(pos["mark_price"])
        self.record_hourly_close(prices, now)
        try:
            self.state.data["fees_total"] = float(acct.get("fees_total") or 0)
        except (TypeError, ValueError):
            pass
        log(f"equity={equity:.2f} positions={len(positions)} "
            f"fees_total={acct.get('fees_total')} funding_total={acct.get('funding_total')}")

        if st.flatten_due(now):
            if positions:
                self.flatten("deadline")
            self.state.data["finished"] = True
            self.state.save()
            log("race finished; bot will idle")
            return

        # UTC-day baseline for the lock/guard pair.
        today = now.strftime("%Y-%m-%d")
        if self.state.data["day"] != today:
            self.state.data["day"] = today
            self.state.data["day_start_equity"] = equity
            self.state.save()
        day_start = self.state.data["day_start_equity"] or equity
        day_return = equity / day_start - 1.0

        self.check_vanished_positions(positions, now)

        if self.state.data["halted_day"] == today:
            if positions:
                self.flatten("halted day, residual position")
            return

        action = st.guard_action(day_return)
        if action and (positions or day_return != 0):
            log(f"day return {day_return:+.4%} trips {action}")
            self.flatten(action)
            self.state.data["halted_day"] = today
            self.state.save()
            return

        # Bot-side per-name stops (venue resting stops are the backup).
        stopped = False
        for pos in positions:
            base = pos["symbol"].split("-PERP")[0]
            mark = prices.get(base)
            if not mark:
                continue
            adverse = st.adverse_move(float(pos["avg_cost"]), mark,
                                      float(pos["qty"]))
            if adverse <= -st.STOP_ADVERSE:
                log(f"{base} adverse {adverse:.2%} past stop; closing")
                self.cancel_resting_stops()
                self.close_position(pos)
                until = now + timedelta(hours=st.STOP_COOLDOWN_HOURS)
                self.state.data["cooldowns"][base] = until.isoformat()
                self.state.save()
                stopped = True
        if stopped:
            time.sleep(20)
            self.refresh_resting_stops(self.positions())
            return

        if not st.entries_open(now):
            return

        # First entry in two slices, half an hour apart.
        slices = self.state.data["entry_slices_done"]
        if slices == 0:
            self.seed_history()
            self.rebalance(equity, positions, prices, now, scale=0.5)
            self.state.data["entry_slices_done"] = 1
            self.state.data["first_entry_at"] = now.isoformat()
            self.state.save()
            return
        if slices == 1:
            first = datetime.fromisoformat(self.state.data["first_entry_at"])
            if now - first >= timedelta(minutes=30):
                self.rebalance(equity, positions, prices, now, scale=1.0)
                self.state.data["entry_slices_done"] = 2
                self.state.save()
            return

        slot = st.rebalance_slot(now)
        if slot and slot != self.state.data["last_slot"]:
            self.state.data["last_slot"] = slot
            self.state.save()
            self.rebalance(equity, positions, prices, now)

    def run(self) -> None:
        if not API_KEY:
            raise SystemExit("CT_API_KEY is not set")
        if len(COMMIT8) != 8:
            raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of the "
                             "submitted commit")
        log(f"Steady Perp Harvest starting (dry_run={DRY_RUN}, commit8={COMMIT8})")
        self.refresh_meta()
        self.seed_history()
        while True:
            try:
                self.cycle()
            except Exception as exc:  # keep the bot alive; watchdog watches logs
                log(f"ERROR cycle failed: {exc!r}")
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    Bot().run()
