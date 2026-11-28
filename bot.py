import argparse
import json
import os
import statistics
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API = "https://apiv2.nobitex.ir"
START_TOMAN = 10_000_000
FEE = float(os.getenv("PAPER_FEE", "0.002"))
TEHRAN = ZoneInfo("Asia/Tehran")


def fetch(path, *, allow_empty=False, **params):
    url = API + path + ("?" + urlencode(params) if params else "")
    request = Request(url, headers={"Accept": "application/json",
                                    "User-Agent": "NobitexPaperBot/1.0"})
    try:
        with urlopen(request, timeout=15) as response:
            data = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Nobitex {path} returned HTTP {error.code}") from None
    if allow_empty and data.get("s") == "no_data":
        return None
    if data.get("status", data.get("s")) != "ok":
        raise RuntimeError(f"Invalid Nobitex response for {path}")
    return data


def candles(minutes, now, count=350, start=None):
    params = {"countback": count} if start is None else {"from": start}
    data = fetch("/market/udf/history", symbol="BTCUSDT", resolution=minutes,
                 to=now, allow_empty=start is not None, **params)
    if data is None:
        return []
    return [row for row in zip(*(data[k] for k in "tohlcv"), strict=True)
            if row[0] + minutes * 60 <= now]


def book(symbol):
    data = fetch(f"/v3/orderbook/{symbol}")
    age = time.time() - int(data["lastUpdate"]) / 1000
    if not -5 <= age <= 120:
        raise RuntimeError(f"Stale order book for {symbol}")
    return tuple([(float(p), float(q)) for p, q in data[key]]
                 for key in ("bids", "asks"))


def average(values, period, alpha):
    value = statistics.mean(values[:period])
    for sample in values[period:]:
        value += alpha * (sample - value)
    return value


def ema(values, period):
    return average(values, period, 2 / (period + 1))


def setup(rows, hourly):
    if len(rows) < 30 or len(hourly) < 200:
        return None
    if any(b[0] - a[0] != step for series, step in ((rows, 900), (hourly, 3600))
           for a, b in zip(series, series[1:])):
        return None
    close = [r[4] for r in rows]
    trend = [r[4] for r in hourly]
    changes = [b - a for a, b in zip(close, close[1:])]
    gain = average([max(0, x) for x in changes], 14, 1 / 14)
    loss = average([max(0, -x) for x in changes], 14, 1 / 14)
    rsi = 100 * gain / (gain + loss) if gain + loss else 50
    ranges = [max(b[2] - b[3], abs(b[2] - a[4]), abs(b[3] - a[4]))
              for a, b in zip(rows, rows[1:])]
    if (ema(trend, 50) > ema(trend, 200)
            and close[-2] <= ema(close[:-1], 20) and close[-1] > ema(close, 20)
            and 50 <= rsi <= 70
            and rows[-1][5] >= statistics.median(r[5] for r in rows[-21:-1])):
        return 2 * average(ranges, 14, 1 / 14)
    return None


def fill(levels, quantity):
    cost = 0
    for price, available in levels:
        taken = min(quantity, available)
        cost += taken * price
        quantity -= taken
        if quantity <= 1e-12:
            return cost
    return None


def initial(cash, now, rate):
    return {"cash": cash, "initial": cash, "rate_toman": rate, "position": None,
            "trades": [], "last_signal": 0, "peak": cash, "drawdown": 0,
            "day": "", "day_start": cash, "halted": False, "started": now}


def step(state, now, bids, asks, signal_at=0, distance=None, exit_price=None):
    bid, ask = bids[0][0], asks[0][0]
    pos = state["position"]
    equity = state["cash"] + (pos["qty"] * bid * (1 - FEE) if pos else 0)
    day = datetime.fromtimestamp(now, TEHRAN).date().isoformat()
    if day != state["day"]:
        state.update(day=day, day_start=state.get("equity", equity), halted=False)
    state["halted"] |= equity <= state["day_start"] * 0.99

    if pos:
        observed = bid if exit_price is None else exit_price
        reason = ("stop" if observed <= pos["stop"] else
                  "target" if observed >= pos["target"] else
                  "time" if now - pos["time"] >= 86400 else None)
        proceeds = fill(bids, pos["qty"]) if reason else None
        if proceeds is not None:
            proceeds *= 1 - FEE
            state["cash"] += proceeds
            state["trades"].append({**pos, "exit_time": now, "reason": reason,
                                    "exit": proceeds / pos["qty"] / (1 - FEE),
                                    "pnl": proceeds - pos["cost"]})
            state["position"] = None

    if signal_at > state["last_signal"]:
        state["last_signal"] = signal_at
        if not pos and not state["halted"] and distance and distance < ask:
            risk_per_btc = distance + 2 * FEE * ask
            qty = min(equity * 0.0025 / risk_per_btc,
                      min(state["cash"], equity * 0.20) / (ask * 1.003 * (1 + FEE)))
            cost = fill(asks, qty)
            if (bid <= ask and (ask - bid) / ask <= 0.002 and cost is not None
                    and cost / qty <= ask * 1.003):
                entry = cost / qty
                cost *= 1 + FEE
                state["cash"] -= cost
                state["position"] = {"qty": qty, "entry": entry, "cost": cost,
                                     "stop": entry - distance,
                                     "target": entry + 2 * distance, "time": now}
    pos = state["position"]
    equity = state["cash"] + (pos["qty"] * bid * (1 - FEE) if pos else 0)
    state["peak"] = max(state["peak"], equity)
    state["drawdown"] = max(state["drawdown"], 1 - equity / state["peak"])
    state["halted"] |= equity <= state["day_start"] * 0.99
    state.update(equity=equity, updated=now)


def paper(path):
    state = json.loads(path.read_text()) if path.exists() else None
    now = int(time.time())
    if state is None:
        _, asks = book("USDTIRT")
        rate = asks[0][0] / 10
        state = initial(START_TOMAN / rate, now, rate)
    rows = candles(15, now)
    hourly = candles(60, now)
    signal_at = rows[-1][0] + 900
    distance = setup(rows, hourly) if now - signal_at < 900 else None
    bids, asks = book("BTCUSDT")
    step(state, now, bids, asks, signal_at, distance)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2) + "\n")
    temp.replace(path)
    print(json.dumps(report(state)))


def report(state):
    return {"initial_usdt": state["initial"], "equity_usdt": state["equity"],
            "return_pct": 100 * (state["equity"] / state["initial"] - 1),
            "max_drawdown_pct": 100 * state["drawdown"],
            "closed_trades": len(state["trades"]),
            "position_open": state["position"] is not None}


def history(minutes, start, end):
    rows = {}
    step_seconds = minutes * 60
    for cursor in range(start, end, 450 * step_seconds):
        boundary = min(end, cursor + 450 * step_seconds)
        rows.update((row[0], row) for row in candles(minutes, boundary, start=cursor))
        time.sleep(0.4)
    return [rows[key] for key in sorted(rows)]


def backtest(days, rate):
    from bisect import bisect_right

    end = int(time.time()) // 900 * 900
    start = end - days * 86400
    rows = history(15, start - 350 * 900, end)
    hours = history(60, start - 350 * 3600, end)
    for series, seconds in ((rows, 900), (hours, 3600)):
        if (not series or series[0][0] > start - 200 * seconds
                or series[-1][0] < end - 2 * seconds
                or any(b[0] - a[0] != seconds for a, b in zip(series, series[1:]))):
            raise RuntimeError(f"Incomplete historical data ({seconds // 60} minute candles)")
    hour_ends = [row[0] + 3600 for row in hours]
    state = initial(START_TOMAN / rate, start, rate)
    baseline = None
    for i, row in enumerate(rows):
        now, opening, _, low, _, _ = row
        if now < start or i == 0:
            continue
        baseline = baseline or opening
        previous = rows[i - 1]
        j = bisect_right(hour_ends, now)
        distance = (setup(rows[max(0, i - 350):i], hours[max(0, j - 350):j])
                    if previous[0] + 900 == now else None)
        position = state["position"]
        exit_reference = opening
        if position and opening > position["stop"] and opening < position["target"]:
            if low <= position["stop"]:
                exit_reference = position["stop"]
            elif row[2] >= position["target"]:
                exit_reference = position["target"]
        step(state, now, [(exit_reference * 0.999, float("inf"))],
             [(opening * 1.001, float("inf"))], now, distance, exit_reference)
    result = report(state)
    result.update(days=days, buy_hold_pct=100 * (rows[-1][4] * 0.999 * (1 - FEE)
                  / (baseline * 1.001 * (1 + FEE)) - 1))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, default=Path("state.json"))
    parser.add_argument("--backtest", type=int, metavar="DAYS")
    parser.add_argument("--rate", type=float, help="Historical starting USDT rate in toman")
    args = parser.parse_args()
    if not 0 <= FEE < 0.01:
        parser.error("PAPER_FEE must be between 0 and 0.01")
    if args.backtest is None:
        paper(args.state)
    elif args.backtest <= 0 or not args.rate or args.rate <= 0:
        parser.error("Provide positive --backtest DAYS and historical --rate")
    else:
        backtest(args.backtest, args.rate)
