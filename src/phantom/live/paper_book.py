"""Paper-trading position book for the B-prefix alpha runner.

Pure, synchronous, network-free position tracking + settlement PnL.
The async runner (`scripts/paper_trade_b_prefix.py`) feeds gate
decisions in via `record_fill` and settlement outcomes in via
`settle`; this module owns the accounting so it can be unit-tested
without a live connection.

Position model (unified "buy a contract that pays 100c if its side
wins"):
  - A `buy_yes` gate decision → buy YES at the ask. Wins (pays 100c)
    if the bin settles YES.
  - A `sell_yes` gate decision → buy NO at (100 - yes_bid). Wins
    (pays 100c) if the bin settles NO.

So every paper position is a long contract bought at
`entry_price_cents` that redeems 100c iff its side wins, else 0c.
Fee is charged once at entry (held-to-settlement → no exit fee),
using the shared `KalshiFeeModel`.

One-trade-per-bin discipline is enforced here: `record_fill`
returns False (and does nothing) if the ticker already has an open
position.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from phantom.execution.fee_model import DEFAULT_FEE_MODEL, KalshiFeeModel


@dataclass(frozen=True, slots=True)
class PaperFill:
    """One paper entry recorded from a gate decision."""
    ticker: str
    gate_side: Literal["buy_yes", "sell_yes"]
    kalshi_side: Literal["yes", "no"]
    entry_price_cents: int
    count: int
    edge_cents: float
    implied_prob: float
    spot_usd: float
    sigma_annualized: float
    seconds_to_close: float
    floor_usd: float
    cap_usd: float
    entered_at_ms: int
    close_ms: int


@dataclass(frozen=True, slots=True)
class SettledTrade:
    """A settled paper position with realized PnL."""
    fill: PaperFill
    settled_yes: bool
    won: bool
    fee_cents: float
    pnl_cents: float        # total across `count` contracts, after fee
    risk_cents: float       # capital at risk = entry_price * count


class PaperBook:
    """In-memory paper-trade book. One open position per ticker."""

    def __init__(self, *, fee_model: KalshiFeeModel | None = None) -> None:
        self._fee_model = fee_model or DEFAULT_FEE_MODEL
        self._open: dict[str, PaperFill] = {}
        self._settled: list[SettledTrade] = []

    # ---- entry ----

    def has_position(self, ticker: str) -> bool:
        return ticker in self._open

    def record_fill(self, fill: PaperFill) -> bool:
        """Record a paper entry. Returns False if the bin already has an
        open position (one-trade-per-bin discipline) or was already
        settled this session — in both cases nothing is recorded."""
        if fill.ticker in self._open:
            return False
        if any(s.fill.ticker == fill.ticker for s in self._settled):
            return False
        self._open[fill.ticker] = fill
        return True

    # ---- settlement ----

    def settle(self, ticker: str, settled_yes: bool) -> SettledTrade | None:
        """Settle the open position for `ticker` against the outcome.

        Returns the SettledTrade (also appended to the settled list), or
        None if there's no open position for the ticker.
        """
        fill = self._open.pop(ticker, None)
        if fill is None:
            return None
        # The position wins iff its side matches the outcome.
        won = settled_yes if fill.kalshi_side == "yes" else (not settled_yes)
        fee = self._fee_model.per_contract_cents(fill.entry_price_cents) * fill.count
        payoff = (100 if won else 0) * fill.count
        cost = fill.entry_price_cents * fill.count
        pnl = payoff - cost - fee
        trade = SettledTrade(
            fill=fill,
            settled_yes=settled_yes,
            won=won,
            fee_cents=fee,
            pnl_cents=pnl,
            risk_cents=cost,
        )
        self._settled.append(trade)
        return trade

    # ---- inspection ----

    def open_fills(self) -> list[PaperFill]:
        return list(self._open.values())

    @property
    def settled_trades(self) -> list[SettledTrade]:
        return list(self._settled)

    @property
    def open_count(self) -> int:
        return len(self._open)

    @property
    def settled_count(self) -> int:
        return len(self._settled)

    @property
    def total_pnl_cents(self) -> float:
        return sum(t.pnl_cents for t in self._settled)

    @property
    def total_risk_cents(self) -> float:
        return sum(t.risk_cents for t in self._settled)

    @property
    def total_fees_cents(self) -> float:
        return sum(t.fee_cents for t in self._settled)

    @property
    def win_rate(self) -> float:
        if not self._settled:
            return 0.0
        return sum(1 for t in self._settled if t.won) / len(self._settled)

    @property
    def capital_weighted_return(self) -> float:
        """Total PnL / total capital-at-risk across settled trades."""
        risk = self.total_risk_cents
        if risk <= 0:
            return 0.0
        return self.total_pnl_cents / risk

    def summary(self) -> dict[str, float]:
        """Compact stats dict for logging / dashboards."""
        return {
            "open": float(self.open_count),
            "settled": float(self.settled_count),
            "wins": float(sum(1 for t in self._settled if t.won)),
            "win_rate": self.win_rate,
            "total_pnl_cents": self.total_pnl_cents,
            "total_risk_cents": self.total_risk_cents,
            "total_fees_cents": self.total_fees_cents,
            "capital_weighted_return": self.capital_weighted_return,
        }


@dataclass(slots=True)
class _RunnerCounters:
    """Diagnostic counters for one runner session (not used by PaperBook;
    lives here so the runner + tests share one definition)."""
    scans: int = 0
    bins_seen: int = 0
    decisions: int = 0
    skips_by_reason: dict[str, int] = field(default_factory=dict)
    # Transient scan/settle-cycle errors the loop caught and survived
    # (network blips, API 5xx). Non-zero is fine for a long unattended
    # run; a fast-climbing count signals a persistent problem.
    cycle_errors: int = 0

    def add_skip(self, reason: str) -> None:
        self.skips_by_reason[reason] = self.skips_by_reason.get(reason, 0) + 1
