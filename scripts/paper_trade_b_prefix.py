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
import json
import sys
import time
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
from phantom.strategy.b_prefix_alpha import (
    GateConfig,
    GateDecision,
    GateSkip,
    evaluate_gate,
)

log = get_logger(__name__)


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
) -> tuple[bool, str] | None:
    """Resolve (settled_yes, source_label) for a due position, or None if
    it can't be settled yet.

    settle_source="kalshi": prefer the real finalized result; if not yet
    finalized, fall back to the Binance proxy ONLY when `allow_proxy`
    (the session-end final pass) — otherwise return None to retry next
    cycle. settle_source="proxy": always use the Binance proxy.
    """
    if settle_source == "kalshi":
        res = await _kalshi_result(rest, fill.ticker)
        if res is not None:
            return res, "kalshi"
        if not allow_proxy:
            return None  # leave open, retry next cycle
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
    grace_seconds: float,
    final_pass: bool,
    trade_log: Path | None,
) -> None:
    """Settle any open paper position whose close_ms + grace has passed.

    In `kalshi` settle_source, positions whose market hasn't finalized
    yet are left open and retried next cycle — UNLESS this is the
    session-end `final_pass`, where they fall back to the Binance proxy
    so nothing is left unsettled.
    """
    now_ms = int(time.time() * 1000)
    allow_proxy = (settle_source == "proxy") or final_pass
    for fill in book.open_fills():
        if now_ms < fill.close_ms + int(grace_seconds * 1000):
            continue
        outcome = await _resolve_outcome(
            rest, client, fill,
            settle_source=settle_source, allow_proxy=allow_proxy,
        )
        if outcome is None:
            continue  # not settleable yet — retry next cycle
        settled_yes, source = outcome
        trade = book.settle(fill.ticker, settled_yes)
        if trade is None:
            continue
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
    print("=" * 60, flush=True)

    settings = load()
    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    async with (
        httpx.AsyncClient(timeout=10.0) as http,
        KalshiREST(settings.rest_base, signer) as rest,
    ):
        binance = BinanceHistoricalClient(http, base_url=BINANCE_API_BASE)
        try:
            while True:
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
                    grace_seconds=args.settle_grace_seconds,
                    final_pass=False,
                    trade_log=args.trade_log,
                )
                if deadline is not None and time.time() >= deadline:
                    break
                await asyncio.sleep(args.poll_interval)
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nInterrupted — settling what we can + summarizing.", flush=True)
        # Final settle pass: proxy-fallback any still-unfinalized positions
        # so the session ends with nothing left open.
        await _settle_due(
            rest, binance, book,
            settle_source=args.settle_source,
            grace_seconds=args.settle_grace_seconds,
            final_pass=True,
            trade_log=args.trade_log,
        )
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
    p.add_argument("--size", type=int, default=1, help="Contracts per paper entry.")
    p.add_argument("--vol-lookback-minutes", type=int, default=30)
    p.add_argument("--min-vol-samples", type=int, default=10)
    p.add_argument("--settle-grace-seconds", type=float, default=120.0,
                   help="Wait this long past close_time before settling "
                        "(lets the settlement bar / finalization materialize).")
    p.add_argument("--settle-source", choices=("proxy", "kalshi"), default="proxy",
                   help="proxy (default): Binance 1m close vs floor/cap — "
                        "matches the backtest, apples-to-apples. kalshi: "
                        "Kalshi's finalized market result (more live-faithful), "
                        "falling back to proxy at session end for any market "
                        "not yet finalized.")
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
