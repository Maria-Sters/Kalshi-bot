"""Live-recorder Parquet loader (Sprint 4 Day 4).

Builds `BacktestWindow` instances from Sprint 1's `ParquetRecorder`
output. Unlike Sprint 4 Day 3's `kalshi_db.py` (which synthesizes
bid/ask from trade prices), this loader reads **real Kalshi
orderbook snapshots** captured by the live pool. Each recorded tick's
`yes_bid_cents` and `yes_ask_cents` come straight from Kalshi's
orderbook frames — no synthesis.

Storage layout (per Sprint 1's recorder):
    {root}/date=YYYY-MM-DD/market={ticker}/part-NNNNNN.parquet

Schema (per Sprint 1's recorder):
    recorded_at_ms : int64
    conn_id        : string
    market_ticker  : string
    sequence       : int64
    frame_type     : string
    yes_bid_cents  : int32 (nullable)
    yes_ask_cents  : int32 (nullable)
    payload_json   : string

This loader filters out frames with null bid or ask (incomplete
snapshots from the wire), groups remaining frames by ticker, and
constructs one `BacktestWindow` per settled KXBTC market.

Caveat: the loader has nothing to consume until the operator has been
running the live pool long enough to accumulate Parquet data for at
least one full KXBTC settled market. Until then, the loader returns
an empty dataset against any test directory — by design.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import duckdb

from phantom.backtest.harness import BacktestWindow, TickPoint
from phantom.backtest.loaders.binance_historical import DEFAULT_INTERVAL, read_klines
from phantom.backtest.loaders.kalshi_db import datehour_to_close_ms
from phantom.strategy.tickers import parse_btc_threshold
from phantom.strategy.view import ExternalSnapshot

# -------------------- config + meta + dataset --------------------

@dataclass(frozen=True, slots=True)
class ParquetLoaderConfig:
    """Controls live-recorder Parquet loading.

    `window_seconds` matches Kalshi's hourly KXBTC cadence by default.
    `min_ticks_per_window` skips windows with too few real recorded
    snapshots to be meaningful (the live pool may have been off or
    rate-limited during some markets).
    """
    window_seconds: int = 3600
    min_ticks_per_window: int = 3
    binance_symbol: str = "BTCUSDT"
    binance_interval: str = DEFAULT_INTERVAL


@dataclass(frozen=True, slots=True)
class ParquetWindowMeta:
    """Per-window ground truth from real recorder data + Binance."""
    window_index: int
    market_ticker: str
    window_open_ms: int
    window_close_ms: int
    threshold_usd: float
    n_recorded_ticks: int
    initial_btc: float
    final_btc: float
    resolution: Literal["yes", "no"]


@dataclass(frozen=True, slots=True)
class ParquetDataset:
    """A bundle of generated windows + their per-window metadata."""
    windows: tuple[BacktestWindow, ...]
    metas: tuple[ParquetWindowMeta, ...] = field(default_factory=tuple)


# -------------------- main loader --------------------

def generate_parquet_windows(
    parquet_root: Path | str,
    binance_conn: duckdb.DuckDBPyConnection,
    start_ms: int,
    end_ms: int,
    *,
    config: ParquetLoaderConfig | None = None,
) -> ParquetDataset:
    """Build BacktestWindows from Sprint 1's ParquetRecorder output.

    Walks `{parquet_root}/date=*/market=*/part-*.parquet` via a
    temporary in-memory DuckDB connection (DuckDB's `read_parquet` is
    well-suited to globbing Hive-partitioned Parquet). For each market
    with at least `min_ticks_per_window` recorded ticks in `[open_ms,
    close_ms]`:
      1. Parse the ticker via `parse_btc_threshold` (T-prefix only).
      2. Decode datehour → `close_ms`; skip if outside `[start_ms, end_ms]`.
      3. Read ticks (real bid/ask, no nulls); skip if too few.
      4. Build TickPoints directly from recorded bid/ask.
      5. Binance lookup for `external_at_open` + resolution truth.

    Returns an empty dataset for missing/empty `parquet_root` — the
    loader doesn't fail if the operator hasn't been running the live
    pool yet.
    """
    if start_ms > end_ms:
        raise ValueError(f"start_ms ({start_ms}) > end_ms ({end_ms})")
    cfg = config or ParquetLoaderConfig()
    if cfg.window_seconds <= 0:
        raise ValueError(f"window_seconds must be >0, got {cfg.window_seconds}")
    if cfg.min_ticks_per_window < 1:
        raise ValueError(
            f"min_ticks_per_window must be >=1, got {cfg.min_ticks_per_window}"
        )

    root = Path(parquet_root)
    if not root.is_dir():
        return ParquetDataset(windows=(), metas=())

    window_ms = cfg.window_seconds * 1000

    # Read every recorded tick across the date range via a temporary
    # in-memory DuckDB connection. Filter out nulls (incomplete frames)
    # at query time so they never reach the strategy.
    pattern = str(root / "date=*" / "market=*" / "part-*.parquet")
    duck = duckdb.connect(":memory:")
    try:
        rows = duck.execute(
            """
            SELECT market_ticker, recorded_at_ms, sequence,
                   yes_bid_cents, yes_ask_cents
            FROM read_parquet(?, hive_partitioning=true)
            WHERE recorded_at_ms BETWEEN ? AND ?
              AND yes_bid_cents IS NOT NULL
              AND yes_ask_cents IS NOT NULL
              AND yes_bid_cents < yes_ask_cents
            ORDER BY market_ticker, recorded_at_ms
            """,
            [pattern, start_ms, end_ms],
        ).fetchall()
    except duckdb.IOException:
        # No matching files — return empty dataset.
        duck.close()
        return ParquetDataset(windows=(), metas=())
    finally:
        try:
            duck.close()
        except duckdb.Error:
            pass

    # Group rows by market_ticker; preserve insertion order from SQL ORDER BY.
    by_ticker: dict[str, list[tuple[int, int, int, int]]] = defaultdict(list)
    for ticker, ts, seq, bid, ask in rows:
        by_ticker[str(ticker)].append(
            (int(ts), int(seq), int(bid), int(ask))
        )

    windows: list[BacktestWindow] = []
    metas: list[ParquetWindowMeta] = []

    for ticker in sorted(by_ticker.keys()):
        parsed = parse_btc_threshold(ticker)
        if parsed is None:
            continue
        close_ms = datehour_to_close_ms(parsed.datehour)
        if close_ms is None:
            continue
        if not (start_ms <= close_ms <= end_ms):
            continue
        open_ms = close_ms - window_ms

        # Filter ticks to the strategy's notion of "window" (the recorder
        # may have captured frames before open_ms if the market opened earlier).
        window_rows = [
            row for row in by_ticker[ticker]
            if open_ms <= row[0] <= close_ms
        ]
        if len(window_rows) < cfg.min_ticks_per_window:
            continue

        ticks: list[TickPoint] = []
        for ts, seq, bid, ask in window_rows:
            ticks.append(TickPoint(
                ts=ts / 1000.0,
                yes_bid_cents=bid,
                yes_ask_cents=ask,
                sequence=seq,
            ))

        # Binance lookup (same shape as kalshi_db.py).
        binance_bars = read_klines(
            binance_conn, cfg.binance_symbol,
            open_ms - 5 * 60_000,
            close_ms + 5 * 60_000,
            interval=cfg.binance_interval,
        )
        if len(binance_bars) < 2:
            continue
        initial = None
        for b in binance_bars:
            if b.open_ms <= open_ms:
                initial = b
            else:
                break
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
        metas.append(ParquetWindowMeta(
            window_index=len(windows) - 1,
            market_ticker=ticker,
            window_open_ms=open_ms,
            window_close_ms=close_ms,
            threshold_usd=parsed.threshold_usd,
            n_recorded_ticks=len(window_rows),
            initial_btc=initial_btc,
            final_btc=final_btc,
            resolution=resolution,
        ))

    return ParquetDataset(
        windows=tuple(windows),
        metas=tuple(metas),
    )
