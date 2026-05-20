"""Real-Kalshi window generator (Sprint 4 Day 3; Day 8 pivot extends to KXBTC15M).

Builds `BacktestWindow` instances from REAL Kalshi trade data (from the
`backfill_kxbtc.py` cache) paired with real Binance BTC prices (from the
Sprint 3 Binance cache). Unlike Sprint 3's `hybrid.py` (which uses real
BTC + a tanh-synth Kalshi book), this generator uses real Kalshi
*trades* — observed market prices, not synthesized.

Series support:
  - **KXBTC T-prefix** (1-hour): strike and close-time recovered either
    from the `markets` table (when populated by current backfill) or by
    parsing the ticker string (backward compat for old T-prefix DBs that
    predate the markets table).
  - **KXBTC15M** (15-min): strike and close-time MUST come from the
    `markets` table — the ticker doesn't encode them. The per-market
    window is auto-set to 900s regardless of `config.window_seconds`.
  - **KXBTC B-prefix range bins** (Sprint 5 Day 8): a B-prefix market
    has both `strike_usd` (floor) and `cap_strike_usd` (cap) in the
    markets table. Resolution uses the range predicate
    `floor <= S_T < cap` (floor-inclusive, cap-exclusive). The
    window length matches the T-prefix default (1 hour). B-prefix
    markets WITHOUT a markets-table row are skipped — the ticker
    encodes only the bin-floor numeric, not the cap, so the loader
    can't reconstruct the predicate from the ticker alone.

Caveat: the trades table records executed prices only, not orderbook
bid/ask. This loader reconstructs `yes_bid_cents` / `yes_ask_cents` by
widening each trade price by `±spread_cents/2`. The proper bid/ask
loader from Sprint 1's `ParquetRecorder` is Sprint 4 Day 4 work.

Resolution truth: derived from real Binance close vs the per-market
strike (same as Sprint 3 hybrid). Note: KXBTC15M actually settles on
CF Benchmarks BRTI 1-min averages, not Binance BTC close — using
Binance is a proxy; precise replay would require persisting the Kalshi
`result` field to the markets table. Sprint 5+ may switch.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import duckdb

from phantom.backtest.harness import BacktestWindow, TickPoint
from phantom.backtest.loaders.binance_historical import DEFAULT_INTERVAL
from phantom.backtest.loaders.consensus_external import (
    ExternalKlineSource,
    lookup_consensus_at,
    read_consensus_klines,
)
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

    `recent_prices_lookback_minutes` (Sprint 5 Day 8) controls how many
    minutes of consensus 1m closes are loaded into
    `BacktestWindow.external_at_open.recent_prices` for downstream
    realized-vol estimation. Default 30 matches the live-probe lookback
    and BPrefixAlphaStrategy's expectation.
    """
    window_seconds: int = 3600
    spread_cents: int = 2
    min_trades_per_window: int = 3
    binance_symbol: str = "BTCUSDT"
    binance_interval: str = DEFAULT_INTERVAL
    recent_prices_lookback_minutes: int = 30


@dataclass(frozen=True, slots=True)
class RealKalshiWindowMeta:
    """Per-window ground truth from the generator (for diagnostics).

    `cap_strike_usd` (Sprint 5 Day 8) is populated for B-prefix range
    bins; resolution then uses the `threshold_usd <= S_T < cap_strike_usd`
    predicate. For T-prefix / KXBTC15M markets it stays None and the
    legacy `S_T > threshold_usd` predicate applies.
    """
    window_index: int
    market_ticker: str
    window_open_ms: int
    window_close_ms: int
    threshold_usd: float
    n_kalshi_trades: int
    initial_btc: float
    final_btc: float
    resolution: Literal["yes", "no"]
    cap_strike_usd: float | None = None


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


# -------------------- series-aware window seconds --------------------

_KXBTC15M_WINDOW_SECONDS = 900   # 15 minutes


def _window_seconds_for_series(series: str, default: int) -> int:
    """Pick the natural window length for a Kalshi BTC series.

    KXBTC15M is fixed at 900s by the series definition; KXBTC and any
    other shape use the caller-provided default (`cfg.window_seconds`).
    """
    if series == "KXBTC15M":
        return _KXBTC15M_WINDOW_SECONDS
    return default


# -------------------- markets index loader --------------------

def _load_markets_index(
    conn: duckdb.DuckDBPyConnection,
) -> dict[str, tuple[str, float, int, float | None]]:
    """Read the entire `markets` table into a `ticker -> (series, strike, close_ms, cap)` dict.

    The fourth tuple element is `cap_strike_usd`: None for T-prefix /
    KXBTC15M markets, a positive float for B-prefix range bins (in
    which case `strike` is the bin floor and `cap` is the cap).

    Schema fallback ladder:
      1. `markets` with `cap_strike_usd` column (Sprint 5 Day 7+): full
         four-tuple.
      2. `markets` without `cap_strike_usd` (Sprint 4 Day 8 schema):
         every row gets `cap=None`.
      3. No `markets` table (oldest DBs): return {}. The main loop's
         fallback then parses T-prefix tickers via `parse_btc_threshold`.
    """
    # 1. Try the new schema (with cap_strike_usd column).
    try:
        rows = conn.execute(
            "SELECT ticker, series, strike_usd, close_time_ms, cap_strike_usd "
            "FROM markets",
        ).fetchall()
        return {
            str(r[0]): (
                str(r[1]), float(r[2]), int(r[3]),
                float(r[4]) if r[4] is not None else None,
            )
            for r in rows
        }
    except duckdb.CatalogException:
        # No markets table at all.
        return {}
    except duckdb.BinderException:
        # markets table exists but lacks cap_strike_usd column (old schema).
        pass

    # 2. Old schema: read without cap_strike_usd, every row gets cap=None.
    try:
        rows = conn.execute(
            "SELECT ticker, series, strike_usd, close_time_ms FROM markets",
        ).fetchall()
    except duckdb.CatalogException:
        return {}
    return {
        str(r[0]): (str(r[1]), float(r[2]), int(r[3]), None)
        for r in rows
    }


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
    external_sources: list[ExternalKlineSource] | None = None,
) -> RealKalshiDataset:
    """Build BacktestWindows from real Kalshi trades + real BTC external.

    Iterates every distinct ticker in the Kalshi `trades` table whose
    close-time falls within `[start_ms, end_ms]`. For each:

      1. Look up strike + close-time in the `markets` table. If present:
         use those values; the series determines the natural window
         length (900s for KXBTC15M, otherwise `config.window_seconds`).
         If absent (old T-prefix DB without `markets` table): fall back
         to parsing the ticker string via `parse_btc_threshold`.
      2. `window_open_ms = window_close_ms - window_seconds * 1000`.
      3. Read trades for the ticker; if fewer than
         `min_trades_per_window`, skip.
      4. Build one `TickPoint` per trade with synthesized bid/ask
         (`_bid_ask_from_price`).
      5. Look up the consensus external BTC price at `window_open_ms`
         (mean across all `external_sources`) for `external_at_open`.
         `disagreement_bps` on the snapshot records cross-source spread.
      6. Look up the consensus at `window_close_ms` for resolution
         truth (final BTC vs strike).

    External-source semantics:
      - If `external_sources` is provided, it's used directly. This is
        the Sprint 5 Step B path: pass `[binance, coinbase]` for a
        BRTI-proxy consensus.
      - If `external_sources` is None (backward compat), the loader
        builds a 1-element list from `binance_conn` + `config.binance_*`.
        Identical behavior to the v1 single-source loader.

    Windows where NO external source has data at open or close are
    skipped silently — same convention as Sprint 3's `hybrid.py`.
    Windows where SOME sources are missing but at least one is present
    still resolve (mean across available sources).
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
    if cfg.recent_prices_lookback_minutes < 0:
        raise ValueError(
            "recent_prices_lookback_minutes must be >=0, got "
            f"{cfg.recent_prices_lookback_minutes}"
        )

    # Backward compat: if no external_sources passed, derive from
    # binance_conn + config (the v1 single-source path).
    if external_sources is None:
        external_sources = [
            ExternalKlineSource(
                conn=binance_conn,
                symbol=cfg.binance_symbol,
                interval=cfg.binance_interval,
                name="binance",
            ),
        ]
    if not external_sources:
        raise ValueError(
            "external_sources must be non-empty (or omitted to use binance_conn)"
        )

    markets_index = _load_markets_index(kalshi_conn)

    # Enumerate distinct tickers that have at least one trade in the range.
    ticker_rows = kalshi_conn.execute(
        "SELECT DISTINCT ticker FROM trades WHERE ts_ms BETWEEN ? AND ? ORDER BY ticker",
        [start_ms, end_ms],
    ).fetchall()

    windows: list[BacktestWindow] = []
    metas: list[RealKalshiWindowMeta] = []

    for (ticker,) in ticker_rows:
        info = markets_index.get(ticker)
        cap_strike_usd: float | None
        if info is not None:
            series, strike_usd, close_ms, cap_strike_usd = info
            # Defensive: cap must be a positive number strictly above the
            # floor for the range predicate to make sense. If a row was
            # corrupted (cap <= floor or cap <= 0), treat it as a non-range
            # market — fall back to threshold resolution.
            if cap_strike_usd is not None and cap_strike_usd <= strike_usd:
                cap_strike_usd = None
        else:
            # Fallback: parse the ticker string (T-prefix only; KXBTC15M
            # and B-prefix range bins cannot be reconstructed from ticker
            # alone — they require a markets-table row).
            parsed = parse_btc_threshold(ticker)
            if parsed is None:
                continue
            close_ms_synth = datehour_to_close_ms(parsed.datehour)
            if close_ms_synth is None:
                continue
            series = "KXBTC"
            strike_usd = parsed.threshold_usd
            close_ms = close_ms_synth
            cap_strike_usd = None

        if not (start_ms <= close_ms <= end_ms):
            continue
        window_ms = _window_seconds_for_series(series, cfg.window_seconds) * 1000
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

        # Consensus external lookup at window-open and window-close.
        # When >1 external source contributes, `price` is the mean and
        # `disagreement_bps` records max source-to-mean deviation, so a
        # strategy can choose to skip windows with wide divergence.
        initial_lookup = lookup_consensus_at(external_sources, open_ms)
        final_lookup = lookup_consensus_at(external_sources, close_ms)
        if initial_lookup is None or final_lookup is None:
            continue

        initial_btc = initial_lookup.price
        final_btc = final_lookup.price
        # Resolution forks on market shape:
        #   - Range bin (cap_strike_usd present): YES iff
        #     floor <= S_T < cap (floor-inclusive, cap-exclusive — matches
        #     Kalshi's range-bin predicate and bin_probability.py).
        #   - Single threshold (cap None): YES iff S_T > strike (legacy
        #     T-prefix / KXBTC15M behavior; intentionally unchanged in
        #     this commit even though Kalshi's actual predicate is `>=`).
        resolution: Literal["yes", "no"]
        if cap_strike_usd is not None:
            resolution = (
                "yes" if strike_usd <= final_btc < cap_strike_usd else "no"
            )
        else:
            resolution = "yes" if final_btc > strike_usd else "no"

        # Populate recent_prices with consensus 1m closes ending at
        # window_open_ms. BPrefixAlphaStrategy uses these to estimate
        # realized vol at window open. The +5min pad lets the bar at the
        # lookback edge be included even if its open_ms straddles the
        # boundary (matches `read_consensus_klines` semantics).
        recent_prices: tuple[float, ...] = ()
        if cfg.recent_prices_lookback_minutes > 0:
            lookback_ms = (cfg.recent_prices_lookback_minutes + 5) * 60_000
            recent_bars = read_consensus_klines(
                external_sources, open_ms - lookback_ms, open_ms,
            )
            recent_prices = tuple(b.close_price for b in recent_bars)

        external = ExternalSnapshot(
            price=initial_btc,
            ts=open_ms / 1000.0,
            recent_prices=recent_prices,
            disagreement_bps=initial_lookup.disagreement_bps,
            healthy=True,
        )

        windows.append(BacktestWindow(
            market_ticker=ticker,
            window_open_at=open_ms / 1000.0,
            window_close_at=close_ms / 1000.0,
            ticks=tuple(ticks),
            external_at_open=external,
            resolution=resolution,
            strike_usd=strike_usd,
            cap_strike_usd=cap_strike_usd,
        ))
        metas.append(RealKalshiWindowMeta(
            window_index=len(windows) - 1,
            market_ticker=ticker,
            window_open_ms=open_ms,
            window_close_ms=close_ms,
            threshold_usd=strike_usd,
            n_kalshi_trades=len(trade_rows),
            initial_btc=initial_btc,
            final_btc=final_btc,
            resolution=resolution,
            cap_strike_usd=cap_strike_usd,
        ))

    return RealKalshiDataset(
        windows=tuple(windows),
        metas=tuple(metas),
    )
