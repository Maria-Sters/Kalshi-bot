"""Backfill Kalshi daily high-temperature settled markets + trades (read-only, keyless).

Step 1 of the validate-first WEATHER plan. Pulls settled KXHIGH{CITY} daily
high-temp markets (e.g. "Will the high temp in NYC be >75 on May 21?") with their
REAL settlement (``result``) and trade paths into a DuckDB, so the calibration gate
(step 2) and the forecast-edge backtest (step 3) can be scored against true Kalshi
outcomes -- NOT a weather-reanalysis proxy (that would be the same resolution
circularity that faked the crypto edge).

Why weather, not crypto: the underlying is forecastable from a free, skillful public
model (NWS / Open-Meteo) and the counterparty is mostly retail. The structural gap is
the edge -- IF it survives this gate.

API (public, keyless): ``/markets?series_ticker=&status=settled`` (newest-first,
cursor-paginated) and ``/markets/trades?ticker=`` (cursor-paginated). Threshold
markets carry ``strike_type='greater'`` + ``floor_strike`` (>= X); range bins also
carry ``cap_strike``.

Resumable: markets already stored are skipped (so are their trades).

Run:
    uv run python scripts/backfill_weather.py --max-markets-per-series 400 --trade-pages 1
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

import duckdb
import httpx

BASE = "https://api.elections.kalshi.com/trade-api/v2"

# Daily high-temp series -> human city label. (lat/lon for the forecast step lives
# in the backtester.) Core liquid cities first; extend with --series.
SERIES: dict[str, str] = {
    "KXHIGHNY": "NYC",
    "KXHIGHCHI": "Chicago",
    "KXHIGHLAX": "Los Angeles",
    "KXHIGHMIA": "Miami",
    "KXHIGHDEN": "Denver",
    "KXHIGHPHIL": "Philadelphia",
    "KXHIGHAUS": "Austin",
    "KXHIGHHOU": "Houston",
}


def _ms(iso: str) -> int:
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, AttributeError):
        return 0


def _f(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS markets (
            ticker TEXT PRIMARY KEY, series TEXT, city TEXT, freq TEXT,
            strike_type TEXT, floor_strike DOUBLE, cap_strike DOUBLE,
            close_ms BIGINT, open_ms BIGINT, result TEXT, expiration_value DOUBLE
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS trades (
            ticker TEXT, ts_ms BIGINT, yes_price DOUBLE, count DOUBLE, taker_side TEXT
        )
        """
    )


def _existing_tickers(con: duckdb.DuckDBPyConnection) -> set[str]:
    return {r[0] for r in con.execute("SELECT ticker FROM markets").fetchall()}


def fetch_settled(client: httpx.Client, series: str, max_markets: int) -> list[dict]:
    """Page settled markets for a series (newest-first), up to ``max_markets``."""
    out: list[dict] = []
    cursor: str | None = None
    while len(out) < max_markets:
        params: dict[str, object] = {"series_ticker": series, "status": "settled", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        r = client.get(f"{BASE}/markets", params=params)
        if r.status_code == 429:
            time.sleep(2.0)
            continue
        if r.status_code != 200:
            break
        data = r.json()
        ms = data.get("markets", [])
        out.extend(ms)
        cursor = data.get("cursor")
        if not cursor or not ms:
            break
        time.sleep(0.3)
    return out[:max_markets]


def fetch_trades(client: httpx.Client, ticker: str, max_pages: int) -> list[tuple]:
    """Page trades for a market into (ticker, ts_ms, yes_price, count, taker_side) rows."""
    rows: list[tuple] = []
    cursor: str | None = None
    pages = 0
    while pages < max_pages:
        params: dict[str, object] = {"ticker": ticker, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        r = client.get(f"{BASE}/markets/trades", params=params)
        if r.status_code == 429:
            time.sleep(2.0)
            continue
        if r.status_code != 200:
            break
        data = r.json()
        trades = data.get("trades", [])
        for t in trades:
            rows.append((
                ticker, _ms(str(t.get("created_time", ""))),
                _f(t.get("yes_price_dollars")), _f(t.get("count_fp")),
                str(t.get("taker_side", "")),
            ))
        cursor = data.get("cursor")
        pages += 1
        if not cursor or not trades:
            break
        time.sleep(0.2)
    return rows


def parse_market(m: dict, series: str, city: str) -> tuple:
    """Settled high-temp market dict -> markets-table row."""
    ev = m.get("expiration_value")
    return (
        str(m.get("ticker", "")), series, city, "daily",
        str(m.get("strike_type", "")),
        _f(m.get("floor_strike")), _f(m.get("cap_strike")),
        _ms(str(m.get("close_time", ""))), _ms(str(m.get("open_time", ""))),
        str(m.get("result", "")), _f(ev) if ev not in (None, "") else None,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backfill Kalshi daily high-temp settled data.")
    p.add_argument("--series", default=",".join(SERIES),
                   help="Comma-separated KXHIGH* series tickers (default: core cities).")
    p.add_argument("--max-markets-per-series", type=int, default=400,
                   help="Newest N settled markets per series (default 400).")
    p.add_argument("--trade-pages", type=int, default=1,
                   help="Max 1000-trade pages per market (default 1; temp markets are thin).")
    p.add_argument("--db", type=Path, default=Path("data/kxweather.duckdb"))
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    series_list = [s.strip().upper() for s in args.series.split(",") if s.strip()]
    args.db.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(args.db))
    _ensure_schema(con)
    have = _existing_tickers(con)
    n_markets = n_trades = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "phantom-copy/weather"}) as cl:
        for series in series_list:
            city = SERIES.get(series, series)
            settled = fetch_settled(cl, series, args.max_markets_per_series)
            new_rows = []
            for m in settled:
                row = parse_market(m, series, city)
                if not row[0] or row[0] in have:
                    continue
                new_rows.append(row)
                have.add(row[0])
            if new_rows:
                con.executemany(
                    "INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?)", new_rows,
                )
                n_markets += len(new_rows)
            for row in new_rows:
                trades = fetch_trades(cl, row[0], args.trade_pages)
                if trades:
                    con.executemany("INSERT INTO trades VALUES (?,?,?,?,?)", trades)
                    n_trades += len(trades)
                time.sleep(0.15)
            print(f"  {series} ({city}): +{len(new_rows)} new markets", file=sys.stderr)

    con.close()
    print(f"\nBackfill complete: +{n_markets} markets, +{n_trades} trades -> {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
