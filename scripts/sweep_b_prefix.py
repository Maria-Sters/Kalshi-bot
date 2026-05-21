"""B-prefix alpha-source sweep: replay the experiment CSV through the gate.

Sprint 5 Day 8 follow-up to the operator validation run. The
`experiment_alpha_source.py` runner emits per-tick (model, market,
outcome) rows; this script replays each row through `evaluate_gate`
from `phantom.strategy.b_prefix_alpha` and reports:

  - Total trades the gate would have taken (one per bin, first
    qualifying tick).
  - Skip-reason histogram (which gate fired, how often).
  - PnL/$ after Kalshi fees, broken down by side.
  - Comparable to `scripts/analyze_alpha_source.py` but using the
    actual `evaluate_gate` code path that the live wrapper will use.

Validates the strategy module produces the same numbers the
HANDOFF's operator-validation analysis reported. Once this matches,
the gate is ready to plug into a live event-driven wrapper.

CLI surface mirrors the GateConfig knobs so the operator can sweep
sensitivities (e.g., raise min_edge to 10c, widen the implied band,
test different time-to-close windows).

Usage:
    uv run python scripts/sweep_b_prefix.py \\
        --csv data/experiments/alpha_source_2026-05-18_2026-05-20.csv

    # Sweep on a tighter edge gate:
    uv run python scripts/sweep_b_prefix.py \\
        --csv data/experiments/alpha_source_2026-05-18_2026-05-20.csv \\
        --min-edge-cents 10
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from phantom.strategy.b_prefix_alpha import (
    SKIP_REASONS,
    GateConfig,
    GateDecision,
    GateSkip,
    evaluate_gate,
)


def _kalshi_fee_per_contract_cents(mid_cents: float) -> float:
    """Kalshi fee: max(0.01, 7 * P * (1-P)) cents per contract."""
    p = max(0.01, min(0.99, mid_cents / 100.0))
    return max(0.01, 7.0 * p * (1.0 - p))


@dataclass(slots=True)
class TradeResult:
    """Outcome of one paper trade entered by the gate."""
    ticker: str
    side: str
    entry_price: int
    settled_yes: int
    fee: float
    payoff_cents: float
    risk_cents: float
    pnl_per_dollar: float


def _simulate_trade(
    decision: GateDecision, settled_yes: int,
) -> TradeResult:
    """Score a single decision against the row's settlement outcome.

    BUY YES: pay ask cents, redeem 100 if YES else 0.
    SELL YES: receive bid cents, owe 100 if YES else 0.
    Fee charged on entry only (held to settlement → no exit fee).
    """
    fee = _kalshi_fee_per_contract_cents(decision.mid_cents)
    if decision.side == "buy_yes":
        ask = decision.entry_price_cents
        payoff = (100 if settled_yes else 0) - ask - fee
        risk = ask
    else:  # sell_yes
        bid = decision.entry_price_cents
        payoff = bid - (100 if settled_yes else 0) - fee
        risk = 100 - bid
    pnl_per_dollar = payoff / max(1.0, risk)
    return TradeResult(
        ticker=decision.side,
        side=decision.side,
        entry_price=decision.entry_price_cents,
        settled_yes=settled_yes,
        fee=fee,
        payoff_cents=payoff,
        risk_cents=risk,
        pnl_per_dollar=pnl_per_dollar,
    )


def _replay(
    csv_path: Path, config: GateConfig,
) -> tuple[list[TradeResult], dict[str, int]]:
    """Replay the experiment CSV through the gate.

    Enforces one-trade-per-bin: only the first qualifying tick for
    each ticker becomes a trade. Subsequent ticks for the same bin
    are skipped silently (counted under 'already_traded').

    Returns (trades, skip_counts) where skip_counts maps each
    SKIP_REASONS string to its tick count, plus 'already_traded'.
    """
    per_bin: dict[str, list[dict]] = defaultdict(list)
    with csv_path.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            per_bin[row["ticker"]].append(row)

    skip_counts: dict[str, int] = {r: 0 for r in SKIP_REASONS}
    skip_counts["already_traded"] = 0
    trades: list[TradeResult] = []

    for ticker, rows in per_bin.items():
        rows.sort(key=lambda r: int(r["tick_ts_ms"]))
        already_traded = False
        for row in rows:
            if already_traded:
                skip_counts["already_traded"] += 1
                continue
            result = evaluate_gate(
                yes_bid_cents=int(row["yes_bid_cents"]),
                yes_ask_cents=int(row["yes_ask_cents"]),
                spot_usd=float(row["spot_usd"]),
                sigma_annualized=float(row["sigma_annualized"]),
                floor_usd=float(row["floor_usd"]),
                cap_usd=float(row["cap_usd"]),
                seconds_to_close=float(row["seconds_to_close"]),
                config=config,
            )
            if isinstance(result, GateSkip):
                skip_counts[result.reason] = skip_counts.get(result.reason, 0) + 1
                continue
            # Decision — simulate the trade and stop processing this bin.
            trade = _simulate_trade(result, int(row["settled_yes"]))
            trade.ticker = ticker  # override the side-only placeholder
            trades.append(trade)
            already_traded = True
    return trades, skip_counts


def _print_report(
    trades: list[TradeResult],
    skip_counts: dict[str, int],
    config: GateConfig,
) -> None:
    print("=== B-prefix alpha-source sweep ===")
    print()
    print("Gate config:")
    print(f"  min_edge_cents:      {config.min_edge_cents}")
    print(
        f"  sec_to_close_short:  "
        f"[{config.sec_to_close_short_lo}, {config.sec_to_close_short_hi})"
    )
    print(
        f"  sec_to_close_long:   "
        f"[{config.sec_to_close_long_lo}, {config.sec_to_close_long_hi}]"
    )
    print(
        f"  implied_prob band:   "
        f"[{config.implied_prob_lo}, {config.implied_prob_hi}]"
    )
    print(f"  max_edge_cents:      {config.max_edge_cents}")
    print(f"  enable_short_band:   {config.enable_short_band}")
    print()

    print("Skip reasons (per tick):")
    total_skipped = sum(skip_counts.values())
    for reason, count in sorted(skip_counts.items(), key=lambda x: -x[1]):
        if count > 0:
            print(f"  {reason:30}  {count:>6}")
    print(f"  {'TOTAL':30}  {total_skipped:>6}")
    print()

    if not trades:
        print("No trades placed.")
        return

    buy = [t for t in trades if t.side == "buy_yes"]
    sell = [t for t in trades if t.side == "sell_yes"]
    print(f"Trades placed: {len(trades)}  ({len(buy)} BUY, {len(sell)} SELL)")

    def _summarize(name: str, subset: list[TradeResult]) -> None:
        if not subset:
            print(f"\n[{name}] empty")
            return
        n = len(subset)
        wins = sum(1 for t in subset if t.payoff_cents > 0)
        win_pct = wins / n
        total_payoff = sum(t.payoff_cents for t in subset)
        total_risk = sum(t.risk_cents for t in subset)
        mean_pnl_per_d = sum(t.pnl_per_dollar for t in subset) / n
        total_fees = sum(t.fee for t in subset)
        print(f"\n[{name}] n={n}")
        print(f"  win rate:                 {win_pct:.1%}  ({wins}/{n})")
        print(f"  mean PnL/$ per trade:     {mean_pnl_per_d:+.4f}")
        print(f"  total payoff (c):         {total_payoff:+,.1f}")
        print(f"  total risk (c):           {total_risk:,.1f}")
        print(f"  total fees (c):           {total_fees:,.1f}")
        if total_risk > 0:
            print(f"  capital-weighted PnL/$:   {total_payoff/total_risk:+.4f}")

    _summarize("BUY YES (edge > 0)", buy)
    _summarize("SELL YES (edge < 0)", sell)
    _summarize("ALL trades", trades)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--csv", type=Path, required=True,
        help="Path to alpha_source CSV from experiment_alpha_source.py.",
    )
    # Gate config overrides (defaults match HANDOFF refined guards).
    p.add_argument("--min-edge-cents", type=float, default=5.0)
    p.add_argument("--sec-to-close-short-lo", type=float, default=300.0)
    p.add_argument("--sec-to-close-short-hi", type=float, default=600.0)
    p.add_argument("--sec-to-close-long-lo", type=float, default=1800.0)
    p.add_argument("--sec-to-close-long-hi", type=float, default=3600.0)
    p.add_argument("--implied-prob-lo", type=float, default=0.1)
    p.add_argument("--implied-prob-hi", type=float, default=0.5)
    p.add_argument("--max-spread-cents", type=int, default=10,
                   help="Reject bins with ask-bid spread above this "
                        "(default 10; backtest synthetic spreads are 2c "
                        "so this is a no-op on backtest CSVs).")
    p.add_argument("--max-edge-cents", type=float, default=None,
                   help="Skip entries with |edge| >= this (cents). Default "
                        "None = no cap. Day 8-9 paper runs found the "
                        ">=20c-edge cohort lost badly (model overshoot).")
    p.add_argument("--disable-short-band", action="store_true",
                   help="Drop the 5-10 min band entirely; accept only the "
                        "30-60 min band (Day 8-9 paper finding: the short "
                        "band was net-negative).")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.csv.is_file():
        print(f"ERROR: CSV not found at {args.csv}", file=sys.stderr)
        return 2
    config = GateConfig(
        min_edge_cents=args.min_edge_cents,
        sec_to_close_short_lo=args.sec_to_close_short_lo,
        sec_to_close_short_hi=args.sec_to_close_short_hi,
        sec_to_close_long_lo=args.sec_to_close_long_lo,
        sec_to_close_long_hi=args.sec_to_close_long_hi,
        implied_prob_lo=args.implied_prob_lo,
        implied_prob_hi=args.implied_prob_hi,
        max_spread_cents=args.max_spread_cents,
        max_edge_cents=args.max_edge_cents,
        enable_short_band=not args.disable_short_band,
    )
    trades, skip_counts = _replay(args.csv, config)
    _print_report(trades, skip_counts, config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
