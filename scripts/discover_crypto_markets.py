"""Short-term Kalshi crypto edge screen (all assets, 15-min + hourly).

Expands crypto discovery to every listed asset (BTC, ETH, XRP, SOL, DOGE, BNB,
...), restricted to short frequencies (15-minute + hourly), and screens for
markets where a log-normal model's implied probability diverges from the market
price by more than a threshold AFTER Kalshi fees.

*** READ BEFORE TRUSTING THE EDGE COLUMN ***
We have shown the BTC 15M market is EFFICIENT (actual settlement tracks the
traded price within ~1-3 points). On an efficient market, a large model-vs-market
gap is almost always MODEL ERROR (a wrong short-horizon vol estimate / mis-timed
close), not alpha. This is therefore a RESEARCH SCREEN, not a trade signal: the
only honest arbiter is the real-settlement backtest (next step, using Kalshi's
`result`/`expiration_value`). The plausible inefficiency lives in THIN ALTCOIN
books, not BTC/ETH -- watch which assets actually surface.

Model: threshold_implied_probability(spot, strike, seconds_to_close, vol) with
realized vol from the trailing 60x1m Coinbase closes. Spot + candles from the
Coinbase public API (api.binance.com geo-blocks US IPs); markets from Kalshi's
public /markets endpoint. Read-only, keyless.

Run:
    uv run python scripts/discover_crypto_markets.py
    uv run python scripts/discover_crypto_markets.py --min-edge 0.10 --assets BTC,ETH,SOL
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from phantom.signals.realized_vol import realized_volatility
from phantom.strategy.bin_probability import threshold_implied_probability

KALSHI_MARKETS = "https://api.elections.kalshi.com/trade-api/v2/markets"
# Coinbase, not Binance: api.binance.com geo-blocks US IPs (operator is US-East).
COINBASE = "https://api.exchange.coinbase.com"

# asset -> (coinbase_product, [kalshi series roots: 15-minute, hourly]).
# BNB is intentionally absent: Coinbase (US) does not list it.
ASSETS: dict[str, tuple[str, list[str]]] = {
    "BTC": ("BTC-USD", ["KXBTC15M", "KXBTC"]),
    "ETH": ("ETH-USD", ["KXETH15M", "KXETH"]),
    "XRP": ("XRP-USD", ["KXXRP15M", "KXXRP"]),
    "SOL": ("SOL-USD", ["KXSOL15M", "KXSOL"]),
    "DOGE": ("DOGE-USD", ["KXDOGE15M", "KXDOGE"]),
}
MAX_SECONDS_TO_CLOSE = 5400  # enforce "15M/1H only": drop anything >90 min out


@dataclass(slots=True)
class EdgeMarket:
    asset: str
    ticker: str
    freq: str
    direction: str
    strike: float
    minutes_to_close: float
    yes_bid: float
    yes_ask: float
    open_interest: float
    model_prob: float
    action: str
    edge_after_fees: float


def _f(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _fee_frac(price: float) -> float:
    """Kalshi fee (7*p*(1-p) cents) expressed as a probability fraction."""
    p = min(max(price, 0.01), 0.99)
    return max(0.01, 7.0 * p * (1.0 - p)) / 100.0


def fetch_spot_vol(client: httpx.Client, product: str) -> tuple[float, float] | None:
    """Live spot + annualized realized vol (trailing 60x1m) from Coinbase public API."""
    try:
        tick = client.get(f"{COINBASE}/products/{product}/ticker")
        spot = float(tick.json()["price"])
        candles = client.get(
            f"{COINBASE}/products/{product}/candles",
            params={"granularity": 60},
        ).json()
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        return None
    # Coinbase candles: [time, low, high, open, close, volume], newest-first.
    closes = [float(c[4]) for c in candles if isinstance(c, list) and len(c) > 4]
    closes.reverse()
    closes = closes[-60:]
    if len(closes) < 20 or spot <= 0:
        return None
    vol = realized_volatility(closes, interval_seconds=60, min_samples=20)
    if not vol or vol <= 0:
        return None
    return spot, vol


def fetch_open_markets(client: httpx.Client, series: str) -> list[dict]:
    """Fetch OPEN markets for one series (throttled, 429-aware, max 2 pages)."""
    out: list[dict] = []
    cursor: str | None = None
    pages = 0
    while pages < 2:
        params: dict[str, object] = {"series_ticker": series, "status": "open", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        r = client.get(KALSHI_MARKETS, params=params)
        if r.status_code == 429:
            time.sleep(2.0)
            continue
        if r.status_code != 200:
            break
        data = r.json()
        ms = data.get("markets", [])
        out.extend(ms)
        cursor = data.get("cursor")
        pages += 1
        if not cursor or not ms:
            break
        time.sleep(0.3)
    return out


def _seconds_to_close(close_iso: str, now_s: float) -> float:
    try:
        dt = datetime.fromisoformat(close_iso.replace("Z", "+00:00"))
    except ValueError:
        return -1.0
    return dt.timestamp() - now_s


def score(asset: str, m: dict, spot: float, vol: float, now_s: float) -> EdgeMarket | None:
    """Score one market: model prob vs market price, fee-adjusted, both sides."""
    s2c = _seconds_to_close(str(m.get("close_time", "")), now_s)
    if not 0 < s2c <= MAX_SECONDS_TO_CLOSE:
        return None
    strike_type = str(m.get("strike_type", ""))
    if strike_type == "greater":
        direction, raw_strike = "above", m.get("floor_strike")
    elif strike_type == "less":
        direction, raw_strike = "below", m.get("cap_strike")
    else:
        return None
    if raw_strike is None:
        return None
    yes_bid, yes_ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    model_p = threshold_implied_probability(
        spot=spot, threshold=float(raw_strike), seconds_to_close=s2c,
        annualized_vol=vol, direction=direction,
    )
    # Buy YES: pay yes_ask, win 1 if YES. Buy NO: pay (1 - yes_bid), win 1 if NO.
    yes_edge = (model_p - yes_ask - _fee_frac(yes_ask)) if yes_ask > 0 else -1.0
    no_edge = (yes_bid - model_p - _fee_frac(1.0 - yes_bid)) if yes_bid > 0 else -1.0
    action, edge = ("BUY_YES", yes_edge) if yes_edge >= no_edge else ("BUY_NO", no_edge)
    return EdgeMarket(
        asset=asset, ticker=str(m.get("ticker", "")),
        freq=("15M" if "15M" in str(m.get("ticker", "")) else "1H"),
        direction=direction, strike=float(raw_strike),
        minutes_to_close=s2c / 60.0, yes_bid=yes_bid, yes_ask=yes_ask,
        open_interest=_f(m.get("open_interest_fp")), model_prob=model_p,
        action=action, edge_after_fees=edge,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Short-term crypto edge screen (research, not signal).")
    p.add_argument("--assets", default=",".join(ASSETS),
                   help="Comma-separated assets to scan.")
    p.add_argument("--min-edge", type=float, default=0.08,
                   help="Min fee-adjusted edge to surface (default 0.08).")
    p.add_argument("--min-open-interest", type=float, default=0.0,
                   help="Min open interest to surface (default 0).")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    assets = [a.strip().upper() for a in args.assets.split(",") if a.strip()]
    now_s = datetime.now(UTC).timestamp()
    surfaced: list[EdgeMarket] = []
    scanned = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "phantom-copy/screen"}) as cl:
        for asset in assets:
            if asset not in ASSETS:
                print(f"  {asset}: unknown, skipping", file=sys.stderr)
                continue
            product, series_list = ASSETS[asset]
            sv = fetch_spot_vol(cl, product)
            if sv is None:
                print(f"  {asset}: no spot/vol from Coinbase ({product})", file=sys.stderr)
                continue
            spot, vol = sv
            n_asset = 0
            for series in series_list:
                for m in fetch_open_markets(cl, series):
                    em = score(asset, m, spot, vol, now_s)
                    if em is None:
                        continue
                    scanned += 1
                    n_asset += 1
                    if (em.edge_after_fees >= args.min_edge
                            and em.open_interest >= args.min_open_interest):
                        surfaced.append(em)
                time.sleep(0.3)
            print(f"  {asset}: spot={spot:,.2f} vol={vol:.0%} mkts={n_asset}",
                  file=sys.stderr)
            time.sleep(0.3)

    print(f"\nScanned {scanned} short-term (<=90min) crypto markets across {len(assets)} assets.")
    print(f"Surfaced {len(surfaced)} with fee-adjusted edge >= {args.min_edge:.0%}.")
    print("\n*** SCREEN, NOT SIGNAL: on efficient markets a big edge is MODEL ERROR")
    print("*** (bad vol estimate), not alpha. Only the real-settlement backtest can")
    print("*** confirm. Watch whether thin ALTCOINS dominate (plausible) vs BTC/ETH")
    print("*** (model error). Validate before any capital.\n")
    surfaced.sort(key=lambda e: (-e.open_interest, -e.edge_after_fees))
    print(f"{'asset':5} {'freq':4} {'dir':5} {'strike':>13} {'min':>4} "
          f"{'price':>5} {'model':>6} {'edge':>6} {'OI':>9}  action")
    for e in surfaced[:30]:
        price = e.yes_ask if e.action == "BUY_YES" else 1.0 - e.yes_bid
        print(f"{e.asset:5} {e.freq:4} {e.direction:5} ${e.strike:>12,.0f} "
              f"{e.minutes_to_close:>4.0f} {price:>5.2f} {e.model_prob:>6.2f} "
              f"{e.edge_after_fees:>+6.2f} {e.open_interest:>9,.0f}  {e.action}")
    if not surfaced:
        print("(none surfaced — which is the efficient-market null result)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
