"""Live PAPER-trading runner for the B-prefix alpha strategy.

Sprint 5 Day 8 follow-up — the one remaining piece before live
trading. Polls active KXBTC B-prefix bins, runs each through the
validated `evaluate_gate`, and books PAPER trades (no real orders).
On settlement it scores realized PnL and logs running stats.

PAPER ONLY: this script NEVER calls `rest.place_order`. It's a dry
run that proves the live data path + gate + PnL accounting match the
backtest before any capital is risked. A future `--live` mode (with
balance checks + order placement) is intentionally not built here.

Data path (mirrors the proven `scripts/probe_alpha_source.py`):
  - Spot + realized vol: last N minutes of Binance 1m klines via the
    public REST endpoint (live, not the cache). Consensus with
    Coinbase is a future refinement; v1 is Binance-only for spot/vol,
    matching the live probe.
  - B-prefix bins + orderbooks: Kalshi REST (`list_active_markets`
    + `/markets/{ticker}/orderbook`).
  - Settlement: Binance 1m close at/just-before the bin's close_time
    (the consensus-external PROXY used throughout the backtest).
    NOTE: Kalshi actually settles on the CF Benchmarks BRTI 60s
    average — the Binance proxy can disagree near a bin boundary. A
    future version queries Kalshi's `result` field once banked BRTI
    data is available.

Gate config defaults to the sensitivity-sweep optimum (min_edge=10c;
the rest from the refined HANDOFF guards).

Usage:
    # Run until Ctrl-C, scanning every 30s:
    uv run python scripts/paper_trade_b_prefix.py

    # 2-hour session, 10c edge gate, 60s poll:
    uv run python scripts/paper_trade_b_prefix.py \\
        --duration 7200 --poll-interval 60 --min-edge-cents 10
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

import httpx

from phantom.auth import KalshiSigner
from phantom.backtest.loaders.binance_historical import (
    BINANCE_API_BASE,
    BinanceHistoricalClient,
)
from phantom.config import load
from phantom.kalshi.discovery import list_active_markets
from phantom.kalshi.rest import KalshiREST
from phantom.live.paper_book import PaperBook, PaperFill, _RunnerCounters
from phantom.logging import configure_logging, get_logger
from phantom.signals.realized_vol import realized_volatility
from phantom.sources.brti import BRTIClient
from phantom.sources.brti_settlement import (
    DEFAULT_MIN_TICKS as BRTI_DEFAULT_MIN_TICKS,
)
from phantom.sources.brti_settlement import (
    brti_settlement_average,
)
from phantom.strategy.b_prefix_alpha import (
    GateConfig,
    GateDecision,
    GateSkip,
    evaluate_gate,
)

log = get_logger(__name__)


# Keep ~10 minutes of BRTI ticks in memory — far more than the 60s
# settlement window needs (settlement fires at close + grace, so the
# (close-60s, close] window is at most ~3 min old when read).
_BRTI_BUFFER_MAX_AGE_MS = 600_000


class _BrtiBuffer:
    """In-process rolling buffer of recent BRTI (time_ms, value) ticks.

    Filled by `_brti_consumer` from a live BRTIClient stream; read at
    settlement to compute the 60s average via `brti_settlement_average`.
    This avoids the DuckDB single-writer lock that blocks reading the
    file `capture_brti.py` writes — the runner owns its own stream, so
    concurrent live true-settlement just works.

    Prunes ticks older than `max_age_ms` (relative to the newest tick)
    on each add, so memory stays bounded over a long session.
    """

    def __init__(self, max_age_ms: int = _BRTI_BUFFER_MAX_AGE_MS) -> None:
        self._ticks: deque[tuple[int, float]] = deque()
        self._max_age_ms = max_age_ms

    def add(self, time_ms: int, value: float) -> None:
        self._ticks.append((time_ms, value))
        cutoff = self._ticks[-1][0] - self._max_age_ms
        while self._ticks and self._ticks[0][0] < cutoff:
            self._ticks.popleft()

    def recent(self) -> list[tuple[int, float]]:
        return list(self._ticks)

    def __len__(self) -> int:
        return len(self._ticks)


async def _brti_consumer(
    buffer: _BrtiBuffer, *, reconnect_delay: float = 5.0,
) -> None:
    """Stream live BRTI ticks into `buffer`; reconnect on WS close.

    Runs as a background task for the lifetime of a `brti`-settled
    session. Cancelled at shutdown (CancelledError is re-raised so the
    task ends cleanly). Any other error → log + reconnect after a delay.
    """
    while True:
        try:
            async with BRTIClient() as client:
                async for tick in client.subscribe():
                    buffer.add(tick.time_ms, tick.value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("brti_consumer_reconnect", error=str(exc))
            await asyncio.sleep(reconnect_delay)


# ---------- small helpers (mirrors probe_alpha_source) ----------


def _ob_to_best(orderbook_fp: dict) -> tuple[float | None, float | None]:
    """Extract (best_yes_bid, best_yes_ask) in DOLLARS from one bin's
    orderbook_fp block (same shape probe_alpha_source uses)."""
    yes_levels = orderbook_fp.get("yes_dollars") or []
    no_levels = orderbook_fp.get("no_dollars") or []
    yes_bid: float | None = None
    for entry in yes_levels:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                p = float(entry[0])
                if yes_bid is None or p > yes_bid:
                    yes_bid = p
            except (TypeError, ValueError):
                continue
    no_bid: float | None = None
    for entry in no_levels:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                p = float(entry[0])
                if no_bid is None or p > no_bid:
                    no_bid = p
            except (TypeError, ValueError):
                continue
    yes_ask = 1.0 - no_bid if no_bid is not None else None
    return yes_bid, yes_ask


def _close_time_to_ms(iso: str) -> int | None:
    """Parse a Kalshi ISO close_time into epoch ms (UTC)."""
    s = iso[:-1] + "+00:00" if iso.endswith("Z") else iso
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


async def _estimate_spot_sigma(
    client: BinanceHistoricalClient,
    *,
    lookback_minutes: int,
    min_samples: int,
) -> tuple[float, float] | None:
    """Live spot + annualized realized vol from the last N min of Binance
    1m klines. Returns None if too few bars or vol is unestimable."""
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - (lookback_minutes + 5) * 60_000
    try:
        bars = await client.fetch_range("BTCUSDT", start_ms, now_ms, interval="1m")
    except httpx.HTTPError as exc:
        log.warning("binance_fetch_failed", error=str(exc))
        return None
    if len(bars) < min_samples:
        log.warning("binance_too_few_bars", n=len(bars), need=min_samples)
        return None
    closes = [b.close_price for b in bars]
    sigma = realized_volatility(
        closes, interval_seconds=60, min_samples=min_samples,
    )
    if sigma is None or sigma <= 0:
        return None
    return closes[-1], sigma


async def _final_btc_at(
    client: BinanceHistoricalClient, close_ms: int,
) -> float | None:
    """Binance 1m close at/just-before close_ms (settlement proxy)."""
    try:
        bars = await client.fetch_range(
            "BTCUSDT", close_ms - 5 * 60_000, close_ms + 60_000, interval="1m",
        )
    except httpx.HTTPError as exc:
        log.warning("binance_settle_fetch_failed", error=str(exc))
        return None
    eligible = [b for b in bars if b.open_ms <= close_ms]
    if not eligible:
        return None
    return eligible[-1].close_price


def _parse_market_result(raw: dict) -> bool | None:
    """Extract settled_yes from a Kalshi /markets/{ticker} response.

    Returns True/False once the market is FINALIZED (status="finalized"
    with result in {"yes","no"}), else None (not yet settled, or
    unexpected shape). Verified against the live API 2026-05-20: the
    response is {"market": {"status": "finalized", "result": "yes"|"no",
    ...}}.
    """
    market = raw.get("market") if isinstance(raw, dict) else None
    if not isinstance(market, dict):
        return None
    if market.get("status") != "finalized":
        return None
    result = market.get("result")
    if result == "yes":
        return True
    if result == "no":
        return False
    return None


async def _kalshi_result(rest: KalshiREST, ticker: str) -> bool | None:
    """settled_yes from Kalshi's finalized market result, or None if the
    market isn't finalized yet / on error."""
    try:
        raw = await rest._request("GET", f"/markets/{ticker}")
    except Exception as exc:
        log.warning("market_result_fetch_failed", ticker=ticker, error=str(exc))
        return None
    return _parse_market_result(raw if isinstance(raw, dict) else {})


async def _resolve_outcome(
    rest: KalshiREST,
    client: BinanceHistoricalClient,
    fill: PaperFill,
    *,
    settle_source: str,
    allow_proxy: bool,
    brti_buffer: _BrtiBuffer | None = None,
    brti_min_ticks: int = BRTI_DEFAULT_MIN_TICKS,
) -> tuple[bool, str] | None:
    """Resolve (settled_yes, source_label) for a due position, or None if
    it can't be settled yet.

    settle_source semantics (each prefers its faithful source, falling
    back to the Binance proxy only on the session-end final pass via
    `allow_proxy`):
      - "kalshi": Kalshi's finalized market result.
      - "brti":   the simple 60s-average of the in-process BRTI tick
                  buffer vs the bin's [floor, cap) — the same value
                  Kalshi settles on, streamed live (no DuckDB lock).
      - "proxy":  Binance 1m close at/before close (the default).
    """
    if settle_source == "kalshi":
        res = await _kalshi_result(rest, fill.ticker)
        if res is not None:
            return res, "kalshi"
        if not allow_proxy:
            return None  # leave open, retry next cycle
    elif settle_source == "brti":
        if brti_buffer is not None:
            avg = brti_settlement_average(
                brti_buffer.recent(), close_ms=fill.close_ms,
                min_ticks=brti_min_ticks,
            )
            if avg is not None:
                return (fill.floor_usd <= avg < fill.cap_usd), "brti"
        if not allow_proxy:
            return None  # window not streamed yet → retry next cycle
    final_btc = await _final_btc_at(client, fill.close_ms)
    if final_btc is None:
        return None
    return (fill.floor_usd <= final_btc < fill.cap_usd), "proxy"


# ---------- scan + settle ----------


def _gate_inputs_from_orderbook(orderbook_fp: dict) -> tuple[int | None, int | None]:
    """Convert the dollar-denominated best bid/ask into integer cents."""
    yes_bid_d, yes_ask_d = _ob_to_best(orderbook_fp)
    yes_bid = round(yes_bid_d * 100) if yes_bid_d is not None else None
    yes_ask = round(yes_ask_d * 100) if yes_ask_d is not None else None
    return yes_bid, yes_ask


async def _scan_once(
    rest: KalshiREST,
    client: BinanceHistoricalClient,
    book: PaperBook,
    counters: _RunnerCounters,
    *,
    config: GateConfig,
    series: str,
    size_per_entry: int,
    vol_lookback_minutes: int,
    min_vol_samples: int,
    trade_log: Path | None,
) -> None:
    """One scan cycle: refresh spot/sigma, evaluate every active B-prefix
    bin, book paper entries on gate decisions."""
    counters.scans += 1
    state = await _estimate_spot_sigma(
        client,
        lookback_minutes=vol_lookback_minutes,
        min_samples=min_vol_samples,
    )
    if state is None:
        log.warning("scan_skipped_no_spot_sigma")
        return
    spot, sigma = state

    cands = await list_active_markets(rest, series_ticker=series, limit=200)
    bins = [c for c in cands if c.cap_strike is not None and c.floor_strike is not None]
    now_ms = int(time.time() * 1000)

    for c in bins:
        counters.bins_seen += 1
        if book.has_position(c.ticker):
            continue
        close_ms = _close_time_to_ms(c.close_time)
        if close_ms is None or close_ms <= now_ms:
            continue
        seconds_to_close = (close_ms - now_ms) / 1000.0
        try:
            raw = await rest._request("GET", f"/markets/{c.ticker}/orderbook")
        except Exception as exc:
            log.warning("orderbook_fetch_failed", ticker=c.ticker, error=str(exc))
            continue
        ob = raw.get("orderbook_fp") if isinstance(raw, dict) else None
        if not isinstance(ob, dict):
            continue
        yes_bid, yes_ask = _gate_inputs_from_orderbook(ob)

        result = evaluate_gate(
            yes_bid_cents=yes_bid,
            yes_ask_cents=yes_ask,
            spot_usd=spot,
            sigma_annualized=sigma,
            floor_usd=c.floor_strike,
            cap_usd=c.cap_strike,
            seconds_to_close=seconds_to_close,
            config=config,
        )
        if isinstance(result, GateSkip):
            counters.add_skip(result.reason)
            continue
        # GateDecision — book a paper fill.
        decision: GateDecision = result
        kalshi_side = "yes" if decision.side == "buy_yes" else "no"
        # entry price in Kalshi terms: buy_yes at ask; sell_yes = buy NO at 100-bid.
        entry_price = (
            decision.entry_price_cents
            if decision.side == "buy_yes"
            else 100 - decision.entry_price_cents
        )
        if not 1 <= entry_price <= 99:
            counters.add_skip(f"invalid_entry_price={entry_price}")
            continue
        fill = PaperFill(
            ticker=c.ticker,
            gate_side=decision.side,
            kalshi_side=kalshi_side,  # type: ignore[arg-type]
            entry_price_cents=entry_price,
            count=size_per_entry,
            edge_cents=decision.edge_cents,
            implied_prob=decision.implied_prob,
            spot_usd=spot,
            sigma_annualized=sigma,
            seconds_to_close=seconds_to_close,
            floor_usd=c.floor_strike,
            cap_usd=c.cap_strike,
            entered_at_ms=now_ms,
            close_ms=close_ms,
        )
        if book.record_fill(fill):
            counters.decisions += 1
            log.info(
                "paper_entry",
                ticker=c.ticker, side=kalshi_side,
                entry_cents=entry_price, edge=round(decision.edge_cents, 2),
                implied=round(decision.implied_prob, 4),
                sec_to_close=round(seconds_to_close, 0),
            )
            print(
                f"[PAPER ENTRY] {c.ticker}  side={kalshi_side}  "
                f"price={entry_price}c  edge={decision.edge_cents:+.1f}c  "
                f"implied={decision.implied_prob:.3f}  "
                f"sec={seconds_to_close:.0f}",
                flush=True,
            )
            _append_jsonl(trade_log, {"event": "entry", **_fill_to_dict(fill)})


async def _settle_due(
    rest: KalshiREST,
    client: BinanceHistoricalClient,
    book: PaperBook,
    *,
    settle_source: str,
    brti_buffer: _BrtiBuffer | None,
    brti_min_ticks: int,
    grace_seconds: float,
    final_pass: bool,
    trade_log: Path | None,
) -> None:
    """Settle any open paper position whose close_ms + grace has passed.

    For the `kalshi` / `brti` sources, positions whose faithful value
    isn't available yet (market not finalized / BRTI window not streamed)
    are left open and retried next cycle — UNLESS this is the session-end
    `final_pass`, where they fall back to the Binance proxy so nothing
    is left unsettled.
    """
    now_ms = int(time.time() * 1000)
    allow_proxy = (settle_source == "proxy") or final_pass
    grace_ms = int(grace_seconds * 1000)
    due = [f for f in book.open_fills() if now_ms >= f.close_ms + grace_ms]
    for fill in due:
        outcome = await _resolve_outcome(
            rest, client, fill,
            settle_source=settle_source, allow_proxy=allow_proxy,
            brti_buffer=brti_buffer, brti_min_ticks=brti_min_ticks,
        )
        if outcome is None:
            continue  # not settleable yet — retry next cycle
        settled_yes, source = outcome
        _emit_settlement(book, fill, settled_yes, source, trade_log)


def _emit_settlement(
    book: PaperBook,
    fill: PaperFill,
    settled_yes: bool,
    source: str,
    trade_log: Path | None,
) -> None:
    """Settle one position in the book and log it. Shared by the loop +
    final-pass settle paths."""
    trade = book.settle(fill.ticker, settled_yes)
    if trade is None:
        return
    log.info(
        "paper_settle",
        ticker=fill.ticker, settled_yes=settled_yes, won=trade.won,
        source=source, pnl_cents=round(trade.pnl_cents, 2),
    )
    print(
        f"[PAPER SETTLE] {fill.ticker}  "
        f"{'YES' if settled_yes else 'NO'} ({source})  "
        f"{'WON' if trade.won else 'LOST'}  "
        f"pnl={trade.pnl_cents:+.1f}c",
        flush=True,
    )
    _append_jsonl(trade_log, {
        "event": "settle",
        "ticker": fill.ticker,
        "settled_yes": settled_yes,
        "won": trade.won,
        "settle_source": source,
        "pnl_cents": trade.pnl_cents,
        "risk_cents": trade.risk_cents,
        "fee_cents": trade.fee_cents,
    })


def _fill_to_dict(fill: PaperFill) -> dict[str, object]:
    return {
        "ticker": fill.ticker,
        "gate_side": fill.gate_side,
        "kalshi_side": fill.kalshi_side,
        "entry_price_cents": fill.entry_price_cents,
        "count": fill.count,
        "edge_cents": fill.edge_cents,
        "implied_prob": fill.implied_prob,
        "spot_usd": fill.spot_usd,
        "sigma_annualized": fill.sigma_annualized,
        "seconds_to_close": fill.seconds_to_close,
        "floor_usd": fill.floor_usd,
        "cap_usd": fill.cap_usd,
        "entered_at_ms": fill.entered_at_ms,
        "close_ms": fill.close_ms,
    }


def _append_jsonl(path: Path | None, row: dict[str, object]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def _print_summary(book: PaperBook, counters: _RunnerCounters) -> None:
    print()
    print("=== Paper-trading session summary ===")
    print(f"  scans:            {counters.scans}")
    print(f"  bins seen:        {counters.bins_seen}")
    print(f"  paper entries:    {counters.decisions}")
    print(f"  cycle errors:     {counters.cycle_errors}")
    s = book.summary()
    print(f"  settled:          {int(s['settled'])}")
    print(f"  open (unsettled): {int(s['open'])}")
    print(f"  wins:             {int(s['wins'])}")
    print(f"  win rate:         {s['win_rate']:.1%}")
    print(f"  total PnL:        {s['total_pnl_cents']:+,.1f}c "
          f"(${s['total_pnl_cents'] / 100:+,.2f})")
    print(f"  capital at risk:  {s['total_risk_cents']:,.1f}c")
    print(f"  cap-weighted ret: {s['capital_weighted_return']:+.4f}")
    if counters.skips_by_reason:
        print("  skip reasons:")
        for reason, n in sorted(
            counters.skips_by_reason.items(), key=lambda x: -x[1],
        ):
            print(f"    {reason:30} {n}")


async def run_paper(args: argparse.Namespace) -> int:
    config = GateConfig(
        min_edge_cents=args.min_edge_cents,
        implied_prob_lo=args.implied_prob_lo,
        implied_prob_hi=args.implied_prob_hi,
        max_spread_cents=args.max_spread_cents,
        enable_short_band=not args.disable_short_band,
    )
    book = PaperBook()
    counters = _RunnerCounters()
    deadline = time.time() + args.duration if args.duration > 0 else None

    print("=" * 60, flush=True)
    print("B-PREFIX ALPHA — PAPER TRADING (no real orders placed)", flush=True)
    print(f"  series={args.series}  min_edge={args.min_edge_cents}c  "
          f"implied=[{args.implied_prob_lo},{args.implied_prob_hi}]  "
          f"size={args.size}", flush=True)
    print(f"  poll={args.poll_interval}s  "
          f"duration={'infinite' if args.duration <= 0 else f'{args.duration}s'}  "
          f"settle={args.settle_source}",
          flush=True)
    bands = "30-60min ONLY" if args.disable_short_band else "5-10min + 30-60min"
    print(f"  time-bands={bands}", flush=True)
    if args.settle_source == "brti":
        print("  BRTI: streaming live in-process (rolling 60s-avg buffer); "
              "no DuckDB needed.", flush=True)
    print("=" * 60, flush=True)

    # In-memory BRTI stream for `brti` settlement — owned by this process,
    # so it never contends with capture_brti.py for the DuckDB lock.
    brti_buffer: _BrtiBuffer | None = None
    brti_task: asyncio.Task[None] | None = None
    if args.settle_source == "brti":
        brti_buffer = _BrtiBuffer()
        brti_task = asyncio.create_task(_brti_consumer(brti_buffer))

    settings = load()
    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    try:
        async with (
            httpx.AsyncClient(timeout=10.0) as http,
            KalshiREST(settings.rest_base, signer) as rest,
        ):
            binance = BinanceHistoricalClient(http, base_url=BINANCE_API_BASE)
            try:
                while True:
                    # Per-cycle guard: a transient API error (Kalshi 5xx,
                    # network blip) must NOT crash a multi-hour unattended
                    # run. Log it, count it, and retry next poll. Only the
                    # clean-shutdown signals propagate.
                    try:
                        await _scan_once(
                            rest, binance, book, counters,
                            config=config, series=args.series,
                            size_per_entry=args.size,
                            vol_lookback_minutes=args.vol_lookback_minutes,
                            min_vol_samples=args.min_vol_samples,
                            trade_log=args.trade_log,
                        )
                        await _settle_due(
                            rest, binance, book,
                            settle_source=args.settle_source,
                            brti_buffer=brti_buffer,
                            brti_min_ticks=args.brti_min_ticks,
                            grace_seconds=args.settle_grace_seconds,
                            final_pass=False,
                            trade_log=args.trade_log,
                        )
                    except (KeyboardInterrupt, asyncio.CancelledError):
                        raise
                    except Exception as exc:  # resilience boundary
                        counters.cycle_errors += 1
                        log.warning("scan_cycle_error", error=str(exc))
                        print(f"[WARN] cycle error (continuing): {exc}",
                              flush=True)
                    if deadline is not None and time.time() >= deadline:
                        break
                    await asyncio.sleep(args.poll_interval)
            except (KeyboardInterrupt, asyncio.CancelledError):
                print("\nInterrupted — settling what we can + summarizing.",
                      flush=True)
            # Final settle pass: proxy-fallback any still-unsettled positions
            # so the session ends with nothing left open. Guarded so the
            # end-of-run summary always prints even if this pass errors.
            try:
                await _settle_due(
                    rest, binance, book,
                    settle_source=args.settle_source,
                    brti_buffer=brti_buffer,
                    brti_min_ticks=args.brti_min_ticks,
                    grace_seconds=args.settle_grace_seconds,
                    final_pass=True,
                    trade_log=args.trade_log,
                )
            except Exception as exc:  # keep the end-of-run summary reachable
                log.warning("final_settle_error", error=str(exc))
                print(f"[WARN] final settle error: {exc}", flush=True)
    finally:
        if brti_task is not None:
            brti_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await brti_task
    _print_summary(book, counters)
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--series", default="KXBTC")
    p.add_argument("--duration", type=float, default=0.0,
                   help="Seconds to run (default 0 = infinite, Ctrl-C to stop).")
    p.add_argument("--poll-interval", type=float, default=30.0)
    p.add_argument("--min-edge-cents", type=float, default=10.0,
                   help="Edge gate (default 10c per the sensitivity sweep).")
    p.add_argument("--implied-prob-lo", type=float, default=0.1)
    p.add_argument("--implied-prob-hi", type=float, default=0.5)
    p.add_argument("--max-spread-cents", type=int, default=10,
                   help="Reject illiquid bins with ask-bid spread above this "
                        "(default 10). Guards against the wide-spread "
                        "negative-EV trap found in the Day 8 wall-clock run.")
    p.add_argument("--disable-short-band", action="store_true",
                   help="Drop the 5-10 min pre-close band; trade ONLY the "
                        "30-60 min band. Default off (dual-band, matching the "
                        "active runs). Day 8-9 finding: the short band was "
                        "net-negative live, and dropping it improved the "
                        "backtest (+0.21 -> +0.28). Set this for the live A/B.")
    p.add_argument("--size", type=int, default=1, help="Contracts per paper entry.")
    p.add_argument("--vol-lookback-minutes", type=int, default=30)
    p.add_argument("--min-vol-samples", type=int, default=10)
    p.add_argument("--settle-grace-seconds", type=float, default=120.0,
                   help="Wait this long past close_time before settling "
                        "(lets the settlement bar / finalization materialize).")
    p.add_argument("--settle-source", choices=("proxy", "kalshi", "brti"),
                   default="proxy",
                   help="proxy (default): Binance 1m close vs floor/cap — "
                        "matches the backtest, apples-to-apples. kalshi: "
                        "Kalshi's finalized market result. brti: the simple "
                        "60s-average of a LIVE in-process BRTI stream (the "
                        "exact value Kalshi settles on; no DuckDB, so it runs "
                        "concurrently without lock contention). kalshi/brti "
                        "fall back to proxy at session end when their value "
                        "isn't available.")
    p.add_argument("--brti-min-ticks", type=int, default=BRTI_DEFAULT_MIN_TICKS,
                   help="Min BRTI ticks required in the 60s window to trust "
                        f"the average (default {BRTI_DEFAULT_MIN_TICKS}).")
    p.add_argument("--trade-log", type=Path, default=None,
                   help="JSONL path for entries + settlements "
                        "(default data/paper_trades/<timestamp>.jsonl).")
    p.add_argument("--log-level", default="INFO")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    configure_logging(level=args.log_level)
    if args.trade_log is None:
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        args.trade_log = Path(f"data/paper_trades/paper_{stamp}.jsonl")
    try:
        return asyncio.run(run_paper(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
