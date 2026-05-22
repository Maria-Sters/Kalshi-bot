"""Forecast-edge backtest for Kalshi daily high-temp markets vs REAL settlement.

Step 3 of the validate-first WEATHER plan -- the real test of the thesis: can a free,
skillful public forecast (Open-Meteo archived model output) beat Kalshi's traded price
on daily high-temperature markets, after fees?

Design (no proxy-resolution circularity -- the bug that faked the crypto edge):
  - SIGNAL: Open-Meteo Historical Forecast API daily ``temperature_2m_max`` for each
    city+date (free, keyless). Converted to P(YES) for each market's threshold via a
    normal model of the observed high ~ N(forecast, sigma), with a +/-0.5 continuity
    correction (settlement uses the integer observed high).
  - TRUTH: Kalshi's REAL ``result`` (yes/no). The forecast is ONLY the signal; it never
    touches resolution -> the signal and the truth come from different worlds.
  - DECISION: one per market, at the last trade >= LEAD-HOURS before close (a morning-of
    decision, before the afternoon high is realized). Per-market, not per-trade.

Three honest reads, in order of decisiveness:
  1. FORECAST ACCURACY: reconstruct the observed high from the YES ``between`` bin and
     measure Open-Meteo's bias / MAE / error-std vs Kalshi's actual settlement. If the
     forecast is not accurate, nothing else matters.
  2. BRIER market vs model on the SAME decision set -- is the forecast-implied P a better
     predictor than the traded price? (Lower Brier = better. This is threshold-free.)
  3. TRADING RULE: bet when |model_P - price| >= EDGE, hold to settlement, after fees,
     market-level, time-split OOS. Verdict = PnL/$ > 0 AND stable out-of-sample.

The decision price ignores the bid/ask spread (fills at the trade price) -> OPTIMISTIC,
same upper-bound convention as the crypto backtests.

Run:
    uv run python scripts/backtest_weather_forecast.py --sigma 3.0 --edge 0.08 --lead-hours 14
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb
import httpx

HIST_FC = "https://historical-forecast-api.open-meteo.com/v1/forecast"

# City label -> (lat, lon) of the EXACT NWS settlement station, verified against each
# market's `rules_primary` (NOT a third-party table -- which wrongly claimed NYC=LaGuardia
# and Chicago=O'Hare). Station accuracy matters: on 1-2F `between` bins an urban-heat-island
# offset flips outcomes. The Crux Test (per-city forecast MAE) empirically confirms each.
CITY_COORDS: dict[str, tuple[float, float]] = {
    "NYC": (40.7789, -73.9692),           # Central Park (KNYC)
    "Chicago": (41.7868, -87.7522),       # Chicago Midway (KMDW) -- NOT O'Hare
    "Los Angeles": (33.9416, -118.4085),  # Los Angeles Intl (KLAX)
    "Miami": (25.7932, -80.2906),         # Miami Intl (KMIA)
    "Denver": (39.8561, -104.6737),       # Denver Intl (KDEN)
    "Philadelphia": (39.8729, -75.2407),  # Philadelphia Intl (KPHL)
    "Austin": (30.1953, -97.6664),        # Austin-Bergstrom (KAUS)
}


def _fee(price: float) -> float:
    p = min(max(price, 0.01), 0.99)
    return max(0.01, 7.0 * p * (1.0 - p)) / 100.0


def _phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _target_date(ticker: str) -> str | None:
    """KXHIGHNY-26MAY21-T75 -> '2026-05-21' (the day whose high settles the market)."""
    parts = ticker.split("-")
    if len(parts) < 2:
        return None
    try:
        return datetime.strptime(parts[1], "%y%b%d").date().isoformat()
    except ValueError:
        return None


def _model_p_yes(strike_type: str, floor: float | None, cap: float | None,
                 forecast: float, sigma: float) -> float | None:
    """P(market resolves YES) under observed_high ~ N(forecast, sigma), integer degrees."""
    if strike_type == "greater" and floor is not None:        # high > floor  => high >= floor+1
        return 1.0 - _phi((floor + 0.5 - forecast) / sigma)
    if strike_type == "less" and cap is not None:             # high < cap    => high <= cap-1
        return _phi((cap - 0.5 - forecast) / sigma)
    if strike_type == "between" and floor is not None and cap is not None:  # floor..cap incl.
        return _phi((cap + 0.5 - forecast) / sigma) - _phi((floor - 0.5 - forecast) / sigma)
    return None


def _observed_high(strike_type: str, floor: float | None, cap: float | None) -> float | None:
    """Best point estimate of the observed high from a YES 'between' bin (its midpoint)."""
    if strike_type == "between" and floor is not None and cap is not None:
        return (floor + cap) / 2.0
    return None


@dataclass(slots=True)
class Mkt:
    ticker: str
    city: str
    date: str
    strike_type: str
    floor: float | None
    cap: float | None
    close_ms: int
    result_yes: bool
    price: float  # decision-time traded yes-price


def _load_markets(db: Path, lead_ms: int) -> list[Mkt]:
    con = duckdb.connect(str(db), read_only=True)
    rows = con.execute(
        "SELECT ticker, city, strike_type, floor_strike, cap_strike, close_ms, result "
        "FROM markets WHERE result IN ('yes','no')"
    ).fetchall()
    trades_by: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for tk, ts, px in con.execute(
        "SELECT ticker, ts_ms, yes_price FROM trades "
        "WHERE yes_price > 0 AND yes_price < 1 ORDER BY ticker, ts_ms"
    ).fetchall():
        trades_by[tk].append((int(ts), float(px)))
    con.close()

    out: list[Mkt] = []
    for tk, city, st, floor, cap, close_ms, result in rows:
        date = _target_date(tk)
        if date is None or city not in CITY_COORDS:
            continue
        cutoff = int(close_ms) - lead_ms
        price = None
        for ts, px in trades_by.get(tk, []):
            if ts <= cutoff:
                price = px
            else:
                break
        if price is None:
            continue
        out.append(Mkt(tk, city, date, str(st), floor, cap,
                       int(close_ms), result == "yes", float(price)))
    return out


def _load_forecasts(markets: list[Mkt], cache_path: Path) -> dict[str, float]:
    cache: dict[str, float] = {}
    if cache_path.is_file():
        cache = json.loads(cache_path.read_text())
    by_city: dict[str, list[str]] = defaultdict(list)
    for m in markets:
        key = f"{m.city}|{m.date}"
        if key not in cache:
            by_city[m.city].append(m.date)
    if by_city:
        with httpx.Client(timeout=30.0, headers={"User-Agent": "phantom-copy/wx"}) as cl:
            for city, dates in by_city.items():
                lat, lon = CITY_COORDS[city]
                r = cl.get(HIST_FC, params={
                    "latitude": lat, "longitude": lon,
                    "start_date": min(dates), "end_date": max(dates),
                    "daily": "temperature_2m_max", "temperature_unit": "fahrenheit",
                    "timezone": "auto",
                })
                if r.status_code != 200:
                    print(f"  WARN {city}: forecast HTTP {r.status_code}", file=sys.stderr)
                    continue
                d = r.json().get("daily", {})
                for dd, tt in zip(d.get("time", []), d.get("temperature_2m_max", [])):
                    if tt is not None:
                        cache[f"{city}|{dd}"] = float(tt)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache))
    return cache


def _forecast_accuracy(markets: list[Mkt], fc: dict[str, float]) -> None:
    errs: list[float] = []
    for m in markets:
        obs = _observed_high(m.strike_type, m.floor, m.cap)
        f = fc.get(f"{m.city}|{m.date}")
        if obs is not None and f is not None and m.result_yes:
            errs.append(f - obs)
    if not errs:
        print("\nFORECAST ACCURACY: no YES between-bins to reconstruct observed highs.")
        return
    n = len(errs)
    bias = sum(errs) / n
    mae = sum(abs(e) for e in errs) / n
    var = sum((e - bias) ** 2 for e in errs) / n
    print(f"\nFORECAST ACCURACY (Open-Meteo vs Kalshi-settled high, n={n} city-days):")
    print(f"  bias={bias:+.2f}F  MAE={mae:.2f}F  error_std={math.sqrt(var):.2f}F  "
          f"(use error_std as --sigma)")


def _brier(markets: list[Mkt], fc: dict[str, float], sigma: float) -> None:
    """Per-city + aggregate Brier. delta = market - model; want >= +0.005 (model better).

    Per-city matters: the thesis says the edge lives in THIN cities, so an aggregate
    dominated by liquid NYC/Chicago would mask it. We need a CONSISTENT per-city edge,
    not one cherry-picked outlier."""
    agg = [0.0, 0.0, 0]                                   # market_sse, model_sse, n
    per: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for m in markets:
        f = fc.get(f"{m.city}|{m.date}")
        if f is None:
            continue
        p = _model_p_yes(m.strike_type, m.floor, m.cap, f, sigma)
        if p is None:
            continue
        p = min(max(p, 0.0), 1.0)
        y = 1.0 if m.result_yes else 0.0
        em, emod = (m.price - y) ** 2, (p - y) ** 2
        agg[0] += em
        agg[1] += emod
        agg[2] += 1
        per[m.city][0] += em
        per[m.city][1] += emod
        per[m.city][2] += 1
    if agg[2] == 0:
        print("\nBRIER: no scorable markets.")
        return
    print("\nBRIER (lower=better; delta = market - model, want >= +0.005 = model wins):")
    print(f"  {'city':14s} {'n':>5s}  {'market':>8s} {'model':>8s} {'delta':>8s}")
    for city in sorted(per, key=lambda c: -per[c][2]):
        bm, bmod, cn = per[city]
        d = (bm - bmod) / cn
        print(f"  {city:14s} {int(cn):5d}  {bm / cn:8.4f} {bmod / cn:8.4f} {d:+8.4f}"
              f"{'  <-- EDGE' if d >= 0.005 else ''}")
    d = (agg[0] - agg[1]) / agg[2]
    print(f"  {'ALL':14s} {agg[2]:5d}  {agg[0] / agg[2]:8.4f} {agg[1] / agg[2]:8.4f} "
          f"{d:+8.4f}  (sigma={sigma:.1f})")


@dataclass(slots=True)
class Bet:
    close_ms: int
    ppd: float


def _pnl_per_dollar(action: str, yes_price: float, result_yes: bool) -> float:
    if action == "BUY_YES":
        entry, won = yes_price, result_yes
    else:
        entry, won = 1.0 - yes_price, not result_yes
    return ((1.0 if won else 0.0) - entry - _fee(entry)) / max(entry, 0.01)


def _trading_rule(markets: list[Mkt], fc: dict[str, float], sigma: float, edge: float) -> None:
    bets: list[Bet] = []
    for m in markets:
        f = fc.get(f"{m.city}|{m.date}")
        if f is None:
            continue
        p = _model_p_yes(m.strike_type, m.floor, m.cap, f, sigma)
        if p is None:
            continue
        gap = p - m.price
        if gap >= edge:
            action = "BUY_YES"
        elif gap <= -edge:
            action = "BUY_NO"
        else:
            continue
        bets.append(Bet(m.close_ms, _pnl_per_dollar(action, m.price, m.result_yes)))
    if not bets:
        print(f"\nTRADING RULE (edge>={edge:.2f}): 0 bets.")
        return
    bets.sort(key=lambda b: b.close_ms)
    ppds = [b.ppd for b in bets]
    n = len(ppds)
    wins = sum(1 for x in ppds if x > 0)
    mean = sum(ppds) / n
    mid = n // 2
    mf = sum(ppds[:mid]) / max(mid, 1)
    mo = sum(ppds[mid:]) / max(n - mid, 1)
    print(f"\nTRADING RULE  (|model_P - price| >= {edge:.2f}, after fees, market-level):")
    print(f"  bets={n}  win={wins / n:.1%}  PnL/$={mean:+.4f}  "
          f"in-sample={mf:+.4f}  OOS={mo:+.4f}")
    print("  Verdict = PnL/$ > 0 AND OOS holds.")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Forecast-edge backtest for Kalshi high-temp.")
    p.add_argument("--db", type=Path, default=Path("data/kxweather.duckdb"))
    p.add_argument("--cache", type=Path, default=Path("data/openmeteo_cache.json"))
    p.add_argument("--lead-hours", type=float, default=14.0,
                   help="Decision = last trade this many hours before close (morning-of).")
    p.add_argument("--sigma", type=float, default=3.0, help="Forecast-error std in F.")
    p.add_argument("--edge", type=float, default=0.08, help="Min |model_P - price| to bet.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.db.is_file():
        print(f"ERROR: db not found at {args.db}", file=sys.stderr)
        return 2
    markets = _load_markets(args.db, int(args.lead_hours * 3_600_000))
    if not markets:
        print("No markets with a decision-time trade. Backfill running, or too thin.")
        return 0
    fc = _load_forecasts(markets, args.cache)
    cities = sorted({m.city for m in markets})
    print(f"Forecast-edge backtest: {len(markets)} decisions across {len(cities)} cities "
          f"({', '.join(cities)}).")
    print(f"Decision = last trade >= {args.lead_hours:.0f}h pre-close. "
          f"Signal=Open-Meteo, truth=Kalshi result. Entry at trade price (optimistic).")
    _forecast_accuracy(markets, fc)
    _brier(markets, fc, args.sigma)
    _trading_rule(markets, fc, args.sigma, args.edge)
    return 0


if __name__ == "__main__":
    sys.exit(main())
