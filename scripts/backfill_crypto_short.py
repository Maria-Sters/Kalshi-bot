"""Backfill Kalshi short-term crypto settled markets + trades (read-only, keyless).

Step 2 of the validate-first plan: pull settled KX{ASSET}15M / KX{ASSET} markets
with their REAL settlement (``result`` + ``expiration_value``) and trade paths
into a DuckDB, so the backtester (step 3) can score the edge screen against true
outcomes -- no Binance/Coinbase proxy contamination.

API (public, keyless): ``/markets?series_ticker=&status=settled`` (newest-first,
cursor-paginated) and ``/markets/trades?ticker=`` (cursor-paginated). Prices and
counts use the ``_dollars`` / ``_fp`` schema; settled ``strike_type`` is
``greater_or_equal`` / ``less_or_equal``.

Resumable: markets already stored are skipped (so are their trades). Bounded by
``--max-markets-per-series`` (newest N) and ``--trade-pages`` (1000 trades/page).

Run:
    uv run python scripts/backfill_crypto_short.py --max-markets-per-series 50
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
ASSETS: dict[str, list[str]] = {
    "BTC": ["KXBTC15M", "KXBTC", "KXBTCD"],
    "ETH": ["KXETH15M", "KXETH", "KXETHD"],
    "XRP": ["KXXRP15M", "KXXRP", "KXXRPD"],
}


def _ms(iso: str) -> int:
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, AttributeError):
        return 0


def _f(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS markets (
            ticker TEXT PRIMARY KEY, series TEXT, asset TEXT, freq TEXT,
            strike_type TEXT, strike_usd DOUBLE, close_ms BIGINT,
            result TEXT, expiration_value DOUBLE, open_ms BIGINT
        )
        """
    )
    con.execute("ALTER TABLE markets ADD COLUMN IF NOT EXISTS open_ms BIGINT")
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


def parse_market(m: dict, series: str, asset: str, freq: str) -> tuple:
    """Settled market dict -> markets-table row."""
    strike_type = str(m.get("strike_type", ""))
    raw_strike = m.get("floor_strike") if "greater" in strike_type else m.get("cap_strike")
    ev = m.get("expiration_value")
    return (
        str(m.get("ticker", "")), series, asset, freq, strike_type,
        _f(raw_strike) if raw_strike is not None else None,
        _ms(str(m.get("close_time", ""))),
        str(m.get("result", "")), _f(ev) if ev not in (None, "") else None,
        _ms(str(m.get("open_time", ""))),
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backfill Kalshi short-term crypto settled data.")
    p.add_argument("--assets", default=",".join(ASSETS), help="Comma-separated assets.")
    p.add_argument("--max-markets-per-series", type=int, default=50,
                   help="Newest N settled markets per series (default 50).")
    p.add_argument("--trade-pages", type=int, default=2,
                   help="Max 1000-trade pages per market (default 2).")
    p.add_argument("--db", type=Path, default=Path("data/kxcrypto_short.duckdb"))
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    assets = [a.strip().upper() for a in args.assets.split(",") if a.strip()]
    args.db.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(args.db))
    _ensure_schema(con)
    have = _existing_tickers(con)
    n_markets = n_trades = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "phantom-copy/backfill"}) as cl:
        for asset in assets:
            for series in ASSETS.get(asset, []):
                freq = "15M" if "15M" in series else ("D" if series.endswith("D") else "1H")
                settled = fetch_settled(cl, series, args.max_markets_per_series)
                new_rows = []
                for m in settled:
                    row = parse_market(m, series, asset, freq)
                    if not row[0] or row[0] in have:
                        continue
                    new_rows.append(row)
                    have.add(row[0])
                if new_rows:
                    con.executemany(
                        "INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?,?,?,?,?)", new_rows,
                    )
                    n_markets += len(new_rows)
                for row in new_rows:
                    trades = fetch_trades(cl, row[0], args.trade_pages)
                    if trades:
                        con.executemany("INSERT INTO trades VALUES (?,?,?,?,?)", trades)
                        n_trades += len(trades)
                    time.sleep(0.2)
                print(f"  {asset}/{series}: +{len(new_rows)} new markets", file=sys.stderr)

    con.close()
    print(f"\nBackfill complete: +{n_markets} markets, +{n_trades} trades -> {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
