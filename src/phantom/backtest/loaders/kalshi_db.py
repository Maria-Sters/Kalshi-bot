"""Real-Kalshi window generator (Sprint 4 Day 3).

Builds `BacktestWindow` instances from REAL Kalshi trade data (from the
`backfill_kxbtc.py` cache) paired with real Binance BTC prices (from the
Sprint 3 Binance cache). Unlike Sprint 3's `hybrid.py` (which uses real
BTC + a tanh-synth Kalshi book), this generator uses real Kalshi
*trades* — observed market prices, not synthesized.

Caveat: the trades table records executed prices only, not orderbook
bid/ask. This loader reconstructs `yes_bid_cents` / `yes_ask_cents` by
widening each trade price by `±spread_cents/2`. The proper bid/ask
loader from Sprint 1's `ParquetRecorder` is Sprint 4 Day 4 work.

Resolution truth: derived from real Binance close vs ticker threshold
(same as Sprint 3 hybrid). Sprint 5+ may switch to real Kalshi
settlement once the `result` field is enumerated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import duckdb

from phantom.backtest.harness import BacktestWindow, TickPoint
from phantom.backtest.loaders.binance_historical import DEFAULT_INTERVAL, read_klines
from phantom.strategy.tickers import parse_btc_threshold
from phantom.strategy.view import ExternalSnapshot

# -------------------- config + meta + dataset --------------------

@dataclass(frozen=True, slots=True)
class RealKalshiConfig:
    """Controls real-Kalshi window generation.

    `window_seconds` matches Kalshi's hourly KXBTC cadence by default.
    `spread_cents` widens each observed trade price into a bid/ask
    surrounding it (default 2c → ±1c per side). `min_trades_per_window`
    skips windows with too few real trades to be meaningful.

    Binance fields wire to the Sprint 3 cache (`data/binance.duckdb`).
    `symbol` and `interval` mirror `HybridConfig` for consistency.
    """
    window_seconds: int = 3600
    spread_cents: int = 2
    min_trades_per_window: int = 3
    binance_symbol: str = "BTCUSDT"
    binance_interval: str = DEFAULT_INTERVAL


@dataclass(frozen=True, slots=True)
class RealKalshiWindowMeta:
    """Per-window ground truth from the generator (for diagnostics)."""
    window_index: int
    market_ticker: str
    window_open_ms: int
    window_close_ms: int
    threshold_usd: float
    n_kalshi_trades: int
    initial_btc: float
    final_btc: float
    resolution: Literal["yes", "no"]


@dataclass(frozen=True, slots=True)
class RealKalshiDataset:
    """A bundle of generated windows + their per-window metadata."""
    windows: tuple[BacktestWindow, ...]
    metas: tuple[RealKalshiWindowMeta, ...] = field(default_factory=tuple)


# -------------------- ticker datehour decoder --------------------

_DATEHOUR_RE = re.compile(r"^(\d{2})([A-Z]{3})(\d{2})(\d{2})$")

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def datehour_to_close_ms(datehour: str) -> int | None:
    """Decode a Kalshi KXBTC datehour string into epoch ms (UTC).

    Format: `YY` + 3-letter month (uppercase) + `DD` + `HH`.
    Example: `"26MAY1417"` → 2026-05-14 17:00:00 UTC.

    Returns None for unparseable strings (caller skips the market).
    """
    if not isinstance(datehour, str):
        return None
    m = _DATEHOUR_RE.match(datehour)
    if m is None:
        return None
    yy, mon, dd, hh = m.group(1), m.group(2), m.group(3), m.group(4)
    month = _MONTH_MAP.get(mon)
    if month is None:
        return None
    try:
        dt = datetime(2000 + int(yy), month, int(dd), int(hh), tzinfo=UTC)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


# -------------------- bid/ask reconstruction --------------------

def _bid_ask_from_price(price: int, spread_cents: int) -> tuple[int, int]:
    """Synthesize bid/ask from an observed trade price.

    bid = price - spread/2 (clamped to [1, 99])
    ask = price + spread/2 + (spread % 2 — odd-spread bias goes to ask)

    For spread=2c: bid=price-1, ask=price+1.
    For spread=1c: bid=price, ask=price+1.
    For spread=3c: bid=price-1, ask=price+2.
    """
    half_down = spread_cents // 2
    half_up = spread_cents - half_down
    bid = max(1, price - half_down)
    ask = max(bid + 1, min(99, price + half_up))
    bid = min(bid, ask - 1)
    return bid, ask


# -------------------- main generator --------------------

def generate_real_kalshi_windows(
    kalshi_conn: duckdb.DuckDBPyConnection,
    binance_conn: duckdb.DuckDBPyConnection,
    start_ms: int,
    end_ms: int,
    *,
    config: RealKalshiConfig | None = None,
) -> RealKalshiDataset:
    """Build BacktestWindows from real Kalshi trades + real Binance BTC.

    Iterates every distinct ticker in the Kalshi `trades` table whose
    `close_ms` (decoded from the ticker name) falls within `[start_ms,
    end_ms]`. For each:

      1. Parse the ticker via `parse_btc_threshold` (T-prefix only;
         B-prefix range markets skipped).
      2. Decode the datehour to `window_close_ms`; `window_open_ms =
         window_close_ms - config.window_seconds * 1000`.
      3. Read trades for the ticker; if fewer than
         `min_trades_per_window`, skip.
      4. Build one `TickPoint` per trade with synthesized bid/ask
         (`_bid_ask_from_price`).
      5. Read the Binance bar at `window_open_ms` for the
         `external_at_open` price.
      6. Read the Binance bar at `window_close_ms` for the resolution
         truth (final BTC vs threshold).

    Windows where Binance data is missing at open or close are skipped
    silently — same convention as Sprint 3's `hybrid.py`.
    """
    if start_ms > end_ms:
        raise ValueError(f"start_ms ({start_ms}) > end_ms ({end_ms})")
    cfg = config or RealKalshiConfig()
    if cfg.window_seconds <= 0:
        raise ValueError(f"window_seconds must be >0, got {cfg.window_seconds}")
    if cfg.spread_cents < 1:
        raise ValueError(f"spread_cents must be >=1, got {cfg.spread_cents}")
    if cfg.min_trades_per_window < 1:
        raise ValueError(
            f"min_trades_per_window must be >=1, got {cfg.min_trades_per_window}"
        )

    window_ms = cfg.window_seconds * 1000

    # Enumerate distinct tickers that have at least one trade in the range.
    ticker_rows = kalshi_conn.execute(
        "SELECT DISTINCT ticker FROM trades WHERE ts_ms BETWEEN ? AND ? ORDER BY ticker",
        [start_ms, end_ms],
    ).fetchall()

    windows: list[BacktestWindow] = []
    metas: list[RealKalshiWindowMeta] = []

    for (ticker,) in ticker_rows:
        parsed = parse_btc_threshold(ticker)
        if parsed is None:
            continue
        close_ms = datehour_to_close_ms(parsed.datehour)
        if close_ms is None:
            continue
        if not (start_ms <= close_ms <= end_ms):
            continue
        open_ms = close_ms - window_ms

        # Fetch this ticker's trades within the window. Some trades may be
        # outside [open_ms, close_ms] if the market opened earlier or stayed
        # open longer; clip to the strategy's notion of "window".
        trade_rows = kalshi_conn.execute(
            """
            SELECT ts_ms, price_cents, count, taker_side
            FROM trades
            WHERE ticker = ? AND ts_ms BETWEEN ? AND ?
            ORDER BY ts_ms, price_cents
            """,
            [ticker, open_ms, close_ms],
        ).fetchall()

        if len(trade_rows) < cfg.min_trades_per_window:
            continue

        # Build TickPoints from real Kalshi trades.
        ticks: list[TickPoint] = []
        for idx, (ts_ms, price, _count, _side) in enumerate(trade_rows):
            bid, ask = _bid_ask_from_price(int(price), cfg.spread_cents)
            ticks.append(TickPoint(
                ts=ts_ms / 1000.0,
                yes_bid_cents=bid,
                yes_ask_cents=ask,
                sequence=idx + 1,
            ))

        # Look up Binance BTC at window_open_ms and window_close_ms.
        # Use a small lookback to find the nearest bar at or before each
        # timestamp (Binance 1m bars; window edges may not align exactly).
        binance_bars = read_klines(
            binance_conn, cfg.binance_symbol,
            open_ms - 5 * 60_000,  # 5-minute lookback before open
            close_ms + 5 * 60_000,  # 5-minute lookahead after close
            interval=cfg.binance_interval,
        )
        if len(binance_bars) < 2:
            continue
        # Initial: most recent bar at or before window_open_ms.
        initial = None
        for b in binance_bars:
            if b.open_ms <= open_ms:
                initial = b
            else:
                break
        # Final: most recent bar at or before window_close_ms.
        final = None
        for b in binance_bars:
            if b.open_ms <= close_ms:
                final = b
            else:
                break
        if initial is None or final is None:
            continue

        initial_btc = initial.close_price
        final_btc = final.close_price
        resolution: Literal["yes", "no"] = (
            "yes" if final_btc > parsed.threshold_usd else "no"
        )

        external = ExternalSnapshot(
            price=initial_btc,
            ts=open_ms / 1000.0,
            recent_prices=(),
            disagreement_bps=0,
            healthy=True,
        )

        windows.append(BacktestWindow(
            market_ticker=ticker,
            window_open_at=open_ms / 1000.0,
            window_close_at=close_ms / 1000.0,
            ticks=tuple(ticks),
            external_at_open=external,
            resolution=resolution,
        ))
        metas.append(RealKalshiWindowMeta(
            window_index=len(windows) - 1,
            market_ticker=ticker,
            window_open_ms=open_ms,
            window_close_ms=close_ms,
            threshold_usd=parsed.threshold_usd,
            n_kalshi_trades=len(trade_rows),
            initial_btc=initial_btc,
            final_btc=final_btc,
            resolution=resolution,
        ))

    return RealKalshiDataset(
        windows=tuple(windows),
        metas=tuple(metas),
    )
