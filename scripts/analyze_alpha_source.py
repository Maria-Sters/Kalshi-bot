"""Post-experiment analysis on the alpha-source CSV.

Sprint 5 Day 8 follow-up. The experiment runner emits per-tick rows
plus a basic bucketed summary. This script reads the CSV and adds the
decision-relevant metrics:

  - Fee-adjusted edge per bucket. The runner's edge_cents is raw —
    `implied_prob * 100 - mid_cents`. Trading the edge means paying
    Kalshi's per-contract fee (~7 * P * (1-P) cents per leg) and
    crossing the spread on entry. Net edge = raw edge - half_spread
    - entry_fee - (1 - p) * loss_fee_proxy.
  - Per-bucket PnL projection if we bet $1 per qualifying tick: the
    expected PnL is (actual_yes_rate * (100 - mid_cents) - (1 -
    actual_yes_rate) * mid_cents) / 100 minus fees, scaled to $1.
  - 95% confidence interval on the actual_yes_rate (Wilson interval
    so small buckets aren't misread).
  - Headline verdict heuristic: count how many edge buckets have
    actual_yes_rate consistently above the market mid (vs below) AND
    net PnL positive after fees, weighted by row count.

Usage:
    uv run python scripts/analyze_alpha_source.py \\
        --csv data/experiments/alpha_source_2026-05-13_2026-05-20.csv

Prints a single decision table + a verdict line. No file outputs;
reads only.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from dataclasses import dataclass
from pathlib import Path

# Same edge bands as the experiment runner for direct comparison.
EDGE_BUCKETS = [
    (-100.0, -20.0, "<=-20"),
    (-20.0, -10.0, "(-20,-10]"),
    (-10.0, -5.0, "(-10,-5]"),
    (-5.0, -2.0, "(-5,-2]"),
    (-2.0, 0.0, "(-2,0)"),
    (0.0, 2.0, "[0,2)"),
    (2.0, 5.0, "[2,5)"),
    (5.0, 10.0, "[5,10)"),
    (10.0, 20.0, "[10,20)"),
    (20.0, 100.0, ">=20"),
]


@dataclass(slots=True)
class Row:
    ticker: str
    floor_usd: float
    cap_usd: float
    seconds_to_close: float
    spot_usd: float
    sigma: float
    implied_prob: float
    yes_bid: int
    yes_ask: int
    mid_cents: float
    edge_cents: float
    settled_yes: int


def _bucket_label(edge: float) -> str:
    for lo, hi, label in EDGE_BUCKETS:
        if lo <= edge < hi:
            return label
    if edge >= EDGE_BUCKETS[-1][1]:
        return EDGE_BUCKETS[-1][2]
    return EDGE_BUCKETS[0][2]


def _kalshi_fee_per_contract_cents(mid_cents: float) -> float:
    """Kalshi's per-contract fee: max(0.01, 7 * P * (1-P)) cents, P=mid/100."""
    p = max(0.01, min(0.99, mid_cents / 100.0))
    return max(0.01, 7.0 * p * (1.0 - p))


def _wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson confidence interval on a proportion.

    Stable for small n, unlike the normal-approximation interval.
    Returns (lo, hi) in [0, 1].
    """
    if n == 0:
        return 0.0, 1.0
    p = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2 * n)) / denom
    rad = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    return max(0.0, center - rad), min(1.0, center + rad)


def _load_rows(csv_path: Path) -> list[Row]:
    out: list[Row] = []
    with csv_path.open("r", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for r in reader:
            out.append(Row(
                ticker=r["ticker"],
                floor_usd=float(r["floor_usd"]),
                cap_usd=float(r["cap_usd"]),
                seconds_to_close=float(r["seconds_to_close"]),
                spot_usd=float(r["spot_usd"]),
                sigma=float(r["sigma_annualized"]),
                implied_prob=float(r["implied_prob"]),
                yes_bid=int(r["yes_bid_cents"]),
                yes_ask=int(r["yes_ask_cents"]),
                mid_cents=float(r["mid_cents"]),
                edge_cents=float(r["edge_cents"]),
                settled_yes=int(r["settled_yes"]),
            ))
    return out


@dataclass(slots=True)
class BucketStats:
    label: str
    n: int
    mean_edge: float
    mean_implied: float
    mean_mid_pct: float
    actual_yes_rate: float
    actual_yes_lo: float
    actual_yes_hi: float
    mean_spread: float
    mean_fee: float
    # Net edge per contract in cents (after half-spread + fee).
    net_edge: float
    # Hypothetical PnL/$ assuming we bet $1 per qualifying row at the ask.
    pnl_per_dollar: float


def _bucket_stats(rows: list[Row], label: str) -> BucketStats | None:
    members = [r for r in rows if _bucket_label(r.edge_cents) == label]
    if not members:
        return None
    n = len(members)
    mean_edge = sum(r.edge_cents for r in members) / n
    mean_implied = sum(r.implied_prob for r in members) / n
    mean_mid_pct = sum(r.mid_cents for r in members) / n / 100.0
    successes = sum(r.settled_yes for r in members)
    actual = successes / n
    lo, hi = _wilson_interval(successes, n)
    mean_spread = sum(r.yes_ask - r.yes_bid for r in members) / n
    mean_fee = sum(_kalshi_fee_per_contract_cents(r.mid_cents) for r in members) / n
    # Net edge after half-spread (entry cost) + fee (one-leg for held-to-resolution).
    # If we BUY YES and hold to settlement: pay ask, redeem 100 if YES else 0.
    # Implied edge in cents = mean_edge. Net = mean_edge - half_spread - fee.
    net_edge = mean_edge - 0.5 * mean_spread - mean_fee
    # PnL/$ for buying at ask + holding to settlement:
    #   per-contract PnL = (100 if YES else 0) - ask - fee
    #   per-$ PnL = per-contract PnL / ask (since $1 buys 100/ask contracts).
    # Average across the bucket using actual yes rate.
    pnl_per_dollar = 0.0
    for r in members:
        ask = r.yes_ask
        fee = _kalshi_fee_per_contract_cents(r.mid_cents)
        payoff = (100.0 if r.settled_yes else 0.0) - ask - fee
        # Skip degenerate asks (shouldn't happen but defensive)
        if ask <= 0:
            continue
        pnl_per_dollar += payoff / ask
    pnl_per_dollar /= n
    return BucketStats(
        label=label, n=n,
        mean_edge=mean_edge, mean_implied=mean_implied,
        mean_mid_pct=mean_mid_pct,
        actual_yes_rate=actual, actual_yes_lo=lo, actual_yes_hi=hi,
        mean_spread=mean_spread, mean_fee=mean_fee,
        net_edge=net_edge, pnl_per_dollar=pnl_per_dollar,
    )


def _print_table(rows: list[Row]) -> list[BucketStats]:
    print()
    print("=== Per-bucket calibration (raw model + fee-adjusted) ===")
    print(
        f"  {'bucket':12} {'n':>6} {'mean_edge':>10} {'mid_pct':>8} "
        f"{'actual':>7} {'95%_lo':>7} {'95%_hi':>7} "
        f"{'spread':>7} {'fee':>6} {'net_edge':>9} {'PnL/$':>8}"
    )
    all_stats: list[BucketStats] = []
    for _, _, label in EDGE_BUCKETS:
        s = _bucket_stats(rows, label)
        if s is None:
            continue
        all_stats.append(s)
        print(
            f"  {s.label:12} {s.n:>6d} {s.mean_edge:>+10.2f} {s.mean_mid_pct:>8.4f} "
            f"{s.actual_yes_rate:>7.4f} {s.actual_yes_lo:>7.4f} {s.actual_yes_hi:>7.4f} "
            f"{s.mean_spread:>7.2f} {s.mean_fee:>6.2f} {s.net_edge:>+9.2f} "
            f"{s.pnl_per_dollar:>+8.4f}"
        )
    return all_stats


def _print_headline(rows: list[Row], stats: list[BucketStats]) -> None:
    print()
    print("=== Headline verdict ===")
    print(f"  Total rows analyzed: {len(rows)}")
    bins = {r.ticker for r in rows}
    print(f"  Distinct bins:       {len(bins)}")

    # Positive-edge subset
    pos = [r for r in rows if r.edge_cents >= 2.0]
    neg = [r for r in rows if r.edge_cents <= -2.0]
    print()
    print(f"  edge >= +2c rows: {len(pos)}")
    if pos:
        actual = sum(r.settled_yes for r in pos) / len(pos)
        market = sum(r.mid_cents for r in pos) / len(pos) / 100.0
        lo, hi = _wilson_interval(sum(r.settled_yes for r in pos), len(pos))
        print(f"    market mean mid_pct: {market:.4f}")
        print(f"    actual yes rate:     {actual:.4f}  (95% CI [{lo:.4f}, {hi:.4f}])")
        print(f"    delta (actual-mid):  {actual - market:+.4f}")
        # Per-$ PnL if we bet every pos-edge row at the ask.
        pnl = sum(
            ((100.0 if r.settled_yes else 0.0) - r.yes_ask
             - _kalshi_fee_per_contract_cents(r.mid_cents)) / r.yes_ask
            for r in pos if r.yes_ask > 0
        ) / len(pos)
        print(f"    PnL/$ after fees:    {pnl:+.4f}  (positive = profit)")

    print()
    print(f"  edge <= -2c rows: {len(neg)}")
    if neg:
        actual = sum(r.settled_yes for r in neg) / len(neg)
        market = sum(r.mid_cents for r in neg) / len(neg) / 100.0
        lo, hi = _wilson_interval(sum(r.settled_yes for r in neg), len(neg))
        print(f"    market mean mid_pct: {market:.4f}")
        print(f"    actual yes rate:     {actual:.4f}  (95% CI [{lo:.4f}, {hi:.4f}])")
        print(f"    delta (actual-mid):  {actual - market:+.4f}")
        # Sell YES = bet against, model says overpriced. Per-$ PnL: short
        # the YES at bid (we get bid up front, owe 100 if YES wins).
        pnl = sum(
            (r.yes_bid - (100.0 if r.settled_yes else 0.0)
             - _kalshi_fee_per_contract_cents(r.mid_cents)) / (100 - r.yes_bid)
            for r in neg if r.yes_bid < 100
        ) / len(neg)
        print(f"    PnL/$ (sell YES):    {pnl:+.4f}  (positive = profit)")

    # Overall verdict
    print()
    pos_profitable = pos and (
        sum(((100.0 if r.settled_yes else 0.0) - r.yes_ask
             - _kalshi_fee_per_contract_cents(r.mid_cents)) / r.yes_ask
            for r in pos if r.yes_ask > 0) / len(pos) > 0
    )
    neg_profitable = neg and (
        sum((r.yes_bid - (100.0 if r.settled_yes else 0.0)
             - _kalshi_fee_per_contract_cents(r.mid_cents)) / (100 - r.yes_bid)
            for r in neg if r.yes_bid < 100) / len(neg) > 0
    )
    if pos_profitable and neg_profitable:
        verdict = "BUILD: model signals work on both sides after fees."
    elif pos_profitable or neg_profitable:
        verdict = "MARGINAL: signal exists on one side only; needs deeper investigation."
    else:
        verdict = "PIVOT: raw edges do not translate to net positive PnL after fees."
    print(f"  VERDICT: {verdict}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--csv", type=Path, required=True, help="Path to the alpha-source CSV.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.csv.is_file():
        print(f"ERROR: CSV not found at {args.csv}", file=sys.stderr)
        return 2
    rows = _load_rows(args.csv)
    if not rows:
        print("ERROR: CSV has no rows", file=sys.stderr)
        return 2
    stats = _print_table(rows)
    _print_headline(rows, stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
