"""Read-only replay: would the outside regime score's parts have told the desk's winning coin trades from its losers?

The desk shows the crypto-regime-analyzer skill's daily score beside its own coin regime (dashboard/regime_score.py)
and no rule trades on it. This replay asks whether one should. It rebuilds each part of the score as the daily job
would have reported it at 00:00 UTC of every entry day, from data known by then, and sets it against how the
positions opened that day ended. It writes nothing and changes nothing in the desk.

Guesses declared before any outcome was looked at (Nov 30 2026):
  H1 washout   - shorts opened while under 10% of the top-20 coins are up over 30 days do WORSE than the rest.
  H2 crowding  - shorts opened while average perp funding is negative (shorts pay) do WORSE than the rest.
  H3 composite - shorts opened at a LOWER composite (more risk-off) do BETTER than those at a higher one.

How to read it: the unit of evidence is the entry DAY, since positions opened the same day share one reading, and
partial closes of one position count once. A slow drift in a part lines up with any slow drift in results, so the
stress section removes the calendar trend, tests day-to-day changes and circular shifts, drops the worst five-day
stretch and repeats the split inside each book. A part earns a rule only if it survives those.

First run, Nov 30 2026 (157 positions, 24 entry days, all shorts, one falling market): nothing survived. The raw
link (higher score, better shorts) was the calendar, the two books and the Nov 21-25 bounce.

Limits: the coin universe and the price history are today's (the free history reaches 365 days back, so entry days
more than about 165 days before the run lose the 200-day averages and are skipped); the drawdown part uses the
history a past day has, which is under a full year; funding is the settled rate, not the predicted one the job
reads; BTC dominance cannot be rebuilt. Needs the daily job's cache for today (com.tradingagents.crypto-regime).

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../research/regime_replay.py
"""

import collections
import datetime as dt
import json
import math
import random
import statistics
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))
sys.path.insert(0, str(Path.home() / ".claude" / "skills" / "crypto-regime-analyzer" / "scripts"))

import calculators.drawdown_vol_calculator as ddv  # noqa: E402
from calculators.alt_breadth_calculator import calculate_alt_breadth  # noqa: E402
from calculators.btc_trend_calculator import calculate_btc_trend  # noqa: E402
from calculators.funding_calculator import calculate_funding_regime  # noqa: E402
from calculators.momentum_thrust_calculator import calculate_momentum_thrust  # noqa: E402
from scorer import calculate_composite_score  # noqa: E402

import lessons  # noqa: E402
import store  # noqa: E402

UTC = dt.timezone.utc
CACHE = store.HOME / "crypto-regime" / "cache"
MIN_BTC_DAYS = 200                   # an entry day with less BTC history than this cannot be rebuilt and is skipped
FEATURES = ("composite", "btc_vs_50d", "btc_3d", "alts_above_200d", "alts_above_50d", "funding_8h_bp", "drawdown", "vol_30d", "up_30d")
mean = lambda xs: sum(xs) / len(xs) if xs else float("nan")  # noqa: E731
win = lambda ps: mean([p["pct"] > 0 for p in ps]) * 100  # noqa: E731


# ---- data: the job's price cache, Binance's funding history, the desk's closed trades ---------
def load_prices() -> tuple[dt.date, dict, list]:
    """The newest day the job cached whole: its date, {symbol: daily closes} and the perps the job read funding for.
    Each series ends with the price at fetch time; the point before it is 00:00 UTC of the cache day."""
    for path in sorted(CACHE.glob("*_universe_top20.json"), reverse=True):
        day = path.name[:10]
        coins = json.loads(path.read_text())
        files = [CACHE / f"{day}_hist_{c['id']}.json" for c in coins]
        perps = sorted(CACHE.glob(f"{day}_funding_*.json"))
        if all(f.exists() for f in files) and perps:
            return dt.date.fromisoformat(day), {c["symbol"]: json.loads(f.read_text()) for c, f in zip(coins, files)}, list(json.loads(perps[0].read_text()))
    sys.exit(f"No complete day in {CACHE}: let the daily regime job finish a run first.")


def fetch_funding(symbols: list, start: dt.date) -> dict:
    """{symbol: [(time ms, settled rate)]} from `start` to now, oldest first."""
    out, first = {}, int(dt.datetime(start.year, start.month, start.day, tzinfo=UTC).timestamp() * 1000)
    for sym in symbols:
        rows, since = [], first
        while True:
            r = requests.get("https://fapi.binance.com/fapi/v1/fundingRate", params={"symbol": sym, "startTime": since, "limit": 1000}, timeout=30)
            r.raise_for_status()
            page = r.json()
            rows += [(x["fundingTime"], float(x["fundingRate"])) for x in page]
            if len(page) < 1000:
                break
            since = page[-1]["fundingTime"] + 1
            time.sleep(0.3)
        out[sym] = rows
        time.sleep(0.3)
    return out


def load_positions() -> list:
    """The desk's closed coin positions: the legs of one position (a half close, then the rest) are one outcome."""
    legs = collections.defaultdict(list)
    for t in lessons.journal():
        if t["market"] == "crypto":
            legs[(t["book"], t["ticker"], t["side"], round(t["opened"]))].append(t)
    out = []
    for (book, ticker, side, opened), ts in legs.items():
        qty = sum(t["quantity"] for t in ts)
        out.append({"book": book, "ticker": ticker, "side": side, "day": dt.datetime.fromtimestamp(opened, UTC).date(), "legs": len(ts),
                    "pct": sum(t["pct"] * t["quantity"] for t in ts) / qty, "pnl": sum(t["pnl"] for t in ts),
                    "stopped": any(t["exitKind"] in ("stop", "guard") for t in ts)})
    return out


def as_of(day: dt.date, cache_day: dt.date, series: dict, funding: dict) -> dict | None:
    """The parts from data known at 00:00 UTC of `day`, or None when the history does not reach back far enough."""
    back = (cache_day - day).days
    cut = {s: v[: len(v) - 1 - back] for s, v in series.items()}
    btc = cut["BTC"]
    if back < 0 or len(btc) < MIN_BTC_DAYS:
        return None
    ms = dt.datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() * 1000
    fmap = {s: known[-1] for s, rows in funding.items() if (known := [r for t, r in rows if t <= ms])}
    ddv.MIN_HISTORY = min(365, len(btc))
    parts = {"btc_trend": calculate_btc_trend(btc), "alt_breadth": calculate_alt_breadth({s: v for s, v in cut.items() if s != "BTC"}),
             "dominance": {"score": 50, "data_available": False}, "funding": calculate_funding_regime(fmap),
             "drawdown_vol": ddv.calculate_drawdown_vol(btc), "momentum_thrust": calculate_momentum_thrust(cut)}
    fund = parts["funding"].get("avg_funding_8h")
    return {"composite": calculate_composite_score(parts)["score"], "btc_vs_50d": (btc[-1] / (sum(btc[-50:]) / 50) - 1) * 100,
            "btc_3d": (btc[-1] / btc[-4] - 1) * 100, "alts_above_200d": parts["alt_breadth"].get("pct_above_200dma"),
            "alts_above_50d": parts["alt_breadth"].get("pct_above_50dma"), "funding_8h_bp": None if fund is None else fund * 1e4,
            "drawdown": parts["drawdown_vol"].get("drawdown_pct"), "vol_30d": parts["drawdown_vol"].get("realized_vol_30d"),
            "up_30d": parts["momentum_thrust"].get("pct_positive_30d")}


# ---- rank statistics over days -------------------------------------------------------------
def ranks(xs: list) -> list:
    order, r, i = sorted(range(len(xs)), key=lambda k: xs[k]), [0.0] * len(xs), 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return r


def spearman(xs: list, ys: list) -> float:
    if len(xs) < 3:
        return float("nan")
    rx, ry = ranks(xs), ranks(ys)
    mx, my = mean(rx), mean(ry)
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / den if den else float("nan")


def perm_p(xs: list, ys: list, rho: float, n: int = 20000) -> float:
    """Share of random re-pairings at least as strong. Treats days as unrelated, which flatters a slow drift."""
    rng, ys = random.Random(7), list(ys)
    return sum(abs(spearman(xs, rng.sample(ys, len(ys)))) >= abs(rho) - 1e-12 for _ in range(n)) / n


def shift_p(xs: list, ys: list, rho: float) -> float:
    """The same over circular shifts, which keep each series' day-to-day order, so a drift is not evidence."""
    alts = [abs(spearman(xs, ys[s:] + ys[:s])) for s in range(1, len(xs))]
    return sum(a >= abs(rho) - 1e-12 for a in alts) / len(alts)


def resid(xs: list, zs: list) -> list:
    """The ranks of xs with a straight line on the ranks of zs taken out."""
    rx, rz = ranks(xs), ranks(zs)
    mx, mz = mean(rx), mean(rz)
    b = sum((a - mx) * (c - mz) for a, c in zip(rx, rz)) / sum((c - mz) ** 2 for c in rz)
    return [a - mx - b * (c - mz) for a, c in zip(rx, rz)]


def group(ps: list) -> str:
    if not ps:
        return "none"
    return (f"{len(ps):3d} pos {len({p['day'] for p in ps}):2d}d won {win(ps):3.0f}% avg {mean([p['pct'] for p in ps]):+5.2f}% "
            f"stopped {mean([p['stopped'] for p in ps]) * 100:3.0f}% P&L {sum(p['pnl'] for p in ps):+7.0f}")


def main() -> None:
    cache_day, series, perps = load_prices()
    positions = load_positions()
    if not positions:
        sys.exit("No closed coin positions yet.")
    days = sorted({p["day"] for p in positions})
    funding = fetch_funding(perps, days[0] - dt.timedelta(days=10))
    feat = {d: as_of(d, cache_day, series, funding) for d in days}
    skipped = [d for d in days if feat[d] is None]
    positions = [p | {"f": feat[p["day"]]} for p in positions if feat[p["day"]]]
    days = [d for d in days if feat[d]]
    sides = collections.Counter(p["side"] for p in positions)
    print(f"Prices cached {cache_day}; {sum(p['legs'] for p in positions)} closed legs -> {len(positions)} positions on {len(days)} entry days "
          f"({days[0]} to {days[-1]}); {dict(sides)}" + (f"; {len(skipped)} entry days too old to rebuild" if skipped else ""))
    if len(sides) > 1:
        print("NOTE: longs and shorts are mixed below; the declared guesses are about shorts.")
    print(f"all: {group(positions)}")

    rows = []
    print("\n== by entry day ==\nday      n  won%   avg%  stop% | comp  btc50d  btc3d  alt200 alt50  fund_bp   dd%  vol30  up30d")
    for d in days:
        ps, f = [p for p in positions if p["day"] == d], feat[d]
        rows.append({"day": d, "avg": mean([p["pct"] for p in ps]), "stop": mean([p["stopped"] for p in ps]) * 100, **f})
        cell = lambda k, w, fmt: f"{f[k]:{fmt}}".rjust(w) if f[k] is not None else "—".rjust(w)  # noqa: E731
        print(f"{d:%m-%d} {len(ps):4d} {win(ps):5.0f} {rows[-1]['avg']:+6.2f} {rows[-1]['stop']:5.0f} | {cell('composite', 4, '.1f')} {cell('btc_vs_50d', 6, '+.1f')} "
              f"{cell('btc_3d', 6, '+.1f')} {cell('alts_above_200d', 6, '.1f')} {cell('alts_above_50d', 5, '.1f')} {cell('funding_8h_bp', 7, '+.3f')} "
              f"{cell('drawdown', 5, '.1f')} {cell('vol_30d', 6, '.3f')} {cell('up_30d', 5, '.1f')}")

    idx = list(range(len(rows)))
    avg = [r["avg"] for r in rows]
    worst = min(range(max(1, len(rows) - 4)), key=lambda i: mean(avg[i:i + 5]))
    keep = [i for i in idx if not worst <= i < worst + 5]
    print(f"\n== does a part's reading go with the day's average result? rank correlation over {len(rows)} entry days ==")
    print(f"calendar order alone: rho {spearman(idx, avg):+.2f} (a part must beat this to mean more than 'earlier' or 'later')")
    print(f"worst five-day stretch, left out in the last column: {rows[worst]['day']:%m-%d} to {rows[min(worst + 4, len(rows) - 1)]['day']:%m-%d}")
    print("part              low ..  high   values   rho    p(naive)  p(shift)  calendar out  day-to-day  worst 5d out")
    for k in FEATURES:
        ok = [i for i in idx if rows[i][k] is not None]
        xs, ys = [rows[i][k] for i in ok], [avg[i] for i in ok]
        if len(set(xs)) < 3:
            print(f"{k:16s} too little variation to test")
            continue
        rho = spearman(xs, ys)
        dx, dy = [b - a for a, b in zip(xs, xs[1:])], [b - a for a, b in zip(ys, ys[1:])]
        sub = [i for i in ok if i in keep]
        print(f"{k:16s} {min(xs):6.2f} .. {max(xs):6.2f}  {len(set(xs)):4d}   {rho:+.2f}    {perm_p(xs, ys, rho):.3f}     {shift_p(xs, ys, rho):.2f}        "
              f"{spearman(resid(xs, ok), resid(ys, ok)):+.2f}        {spearman(dx, dy):+.2f}        {spearman([rows[i][k] for i in sub], [avg[i] for i in sub]):+.2f}")
    print(f"({len(FEATURES)} parts tested: at p < 0.05 chance alone passes about one in twenty; a Bonferroni bar is p < {0.05 / len(FEATURES):.4f})")

    def split(label: str, key: str, flagged) -> None:
        ps = [p for p in positions if p["f"][key] is not None]
        print(f"  {label:36s} flagged {group([p for p in ps if flagged(p['f'][key])])}\n  {'':36s} rest    {group([p for p in ps if not flagged(p['f'][key])])}")

    comps = [r["composite"] for r in rows if r["composite"] is not None]
    med = statistics.median(comps) if comps else float("nan")
    print("\n== the declared guesses ==")
    split("H1 washout: up over 30d under 10%", "up_30d", lambda v: v < 10)
    split("H2 crowding: funding negative", "funding_8h_bp", lambda v: v < 0)
    split(f"H3 composite at or under median {med:.1f}", "composite", lambda v: v <= med)

    print("\n== threshold sensitivity: a real effect holds across neighbouring cut-offs ==")
    for key, label, cuts in (("up_30d", "up over 30d under {}%", (5, 10, 15)), ("funding_8h_bp", "funding under {:+.1f} bp", (-0.2, 0.0, 0.2, 0.4)),
                             ("composite", "composite under {}", (38, 40, 45, 50, 57)), ("btc_vs_50d", "BTC vs 50d average under {}%", (-10, -15, -19, -20))):
        for c in cuts:
            split(label.format(c), key, lambda v, c=c: v < c)

    print("\n== the composite split inside each book ==")
    for book in sorted({p["book"] for p in positions}):
        ps = [p for p in positions if p["book"] == book and p["f"]["composite"] is not None]
        print(f"  {book:14s} at or under {med:.1f}: {group([p for p in ps if p['f']['composite'] <= med])}\n  {'':14s} above: {group([p for p in ps if p['f']['composite'] > med])}")


if __name__ == "__main__":
    main()
