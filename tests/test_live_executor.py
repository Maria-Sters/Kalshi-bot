"""Tests for phantom.execution.live_executor — the live order money path.

The single most safety-critical property: a real `place_order` is reached
ONLY when all four gates pass (armed + human verdict + live breakers +
RiskValidator). Every other path must return None WITHOUT calling
place_order. The fake client records every place_order call, so an empty
`place_calls` list is the proof of "stayed disarmed".
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from phantom.execution.live_executor import (
    LiveExecutionGuard,
    LiveOrderIntent,
    PaperValidationVerdict,
    load_verdict,
    order_intent_from_gate,
    write_verdict,
)
from phantom.execution.risk_validator import RiskValidator
from phantom.kalshi.rest import Balance, PlacedOrder
from phantom.strategy.b_prefix_alpha import GateDecision

# -------------------- fakes / helpers --------------------


class _FakeREST:
    """Records place_order calls; never touches the network."""

    def __init__(self, *, balance_cents: int = 100_000, raise_on_balance: bool = False):
        self.balance_cents = balance_cents
        self.raise_on_balance = raise_on_balance
        self.place_calls: list[dict] = []

    async def get_balance(self) -> Balance:
        if self.raise_on_balance:
            raise RuntimeError("balance API down")
        return Balance(balance_cents=self.balance_cents, payout_cents=0)

    async def place_order(
        self, ticker, side, action, count, price_cents, *, client_order_id=None,
    ) -> PlacedOrder:
        self.place_calls.append({
            "ticker": ticker, "side": side, "action": action,
            "count": count, "price_cents": price_cents,
            "client_order_id": client_order_id,
        })
        return PlacedOrder(
            order_id="ORD-1", client_order_id=client_order_id or "cid",
            status="resting", raw={},
        )


def _intent(*, count: int = 1, price_cents: int = 24) -> LiveOrderIntent:
    return LiveOrderIntent(
        ticker="KXBTC-26MAY2117-B77150", side="yes", action="buy",
        count=count, price_cents=price_cents, client_order_id="cid-1",
    )


def _write_passing(path: Path, *, settled: int = 35, cap: float = 0.21) -> None:
    write_verdict(path, PaperValidationVerdict(
        passed=True, settled_trades=settled, cap_weighted_return=cap,
        approved_by="operator", approved_at="2026-05-21T00:00:00Z", note="ok",
    ))


def _guard(tmp_path: Path, client: _FakeREST, *, verdict: str = "v.json", **kw):
    return LiveExecutionGuard(
        client=client, risk_validator=RiskValidator(),
        verdict_path=tmp_path / verdict, **kw,
    )


def _run(coro):
    return asyncio.run(coro)


# -------------------- Gate 0: arming --------------------


def test_dry_run_when_not_armed_never_places(tmp_path: Path) -> None:
    client = _FakeREST()
    _write_passing(tmp_path / "v.json")  # even with a valid verdict...
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=False))
    assert out is None
    assert client.place_calls == []  # disarmed: no order


# -------------------- Gate 1: human verdict --------------------


def test_armed_but_no_verdict_file_blocks(tmp_path: Path) -> None:
    client = _FakeREST()
    guard = _guard(tmp_path, client)  # no verdict written
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None
    assert client.place_calls == []


def test_armed_verdict_not_passed_blocks(tmp_path: Path) -> None:
    client = _FakeREST()
    write_verdict(tmp_path / "v.json", PaperValidationVerdict(
        passed=False, settled_trades=99, cap_weighted_return=0.5,
    ))
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None
    assert client.place_calls == []


def test_armed_too_few_settled_blocks(tmp_path: Path) -> None:
    client = _FakeREST()
    _write_passing(tmp_path / "v.json", settled=10)  # < 30
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None
    assert client.place_calls == []


def test_armed_cap_weighted_below_bar_blocks(tmp_path: Path) -> None:
    client = _FakeREST()
    _write_passing(tmp_path / "v.json", cap=0.04)  # < 0.10
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None
    assert client.place_calls == []


# -------------------- Gate 2: live breakers --------------------


def test_balance_below_floor_blocks(tmp_path: Path) -> None:
    client = _FakeREST(balance_cents=1_000)  # $10 < $20 floor
    _write_passing(tmp_path / "v.json")
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None
    assert client.place_calls == []


def test_balance_api_error_fails_closed(tmp_path: Path) -> None:
    client = _FakeREST(raise_on_balance=True)
    _write_passing(tmp_path / "v.json")
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None  # unknown balance => unsafe
    assert client.place_calls == []


def test_daily_loss_cap_blocks(tmp_path: Path) -> None:
    client = _FakeREST()
    _write_passing(tmp_path / "v.json")
    rv = RiskValidator(max_daily_loss_usd=50.0)
    rv.record_loss_cents(5_000)  # $50 realized loss == cap
    guard = LiveExecutionGuard(
        client=client, risk_validator=rv, verdict_path=tmp_path / "v.json",
    )
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert out is None
    assert client.place_calls == []


# -------------------- Gate 3: RiskValidator --------------------


def test_risk_validator_rejects_oversized_position(tmp_path: Path) -> None:
    client = _FakeREST()
    _write_passing(tmp_path / "v.json")
    # 24c * 300 = $72 exposure > default max_position_usd $50.
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(
        _intent(count=300, price_cents=24), is_live_armed=True,
    ))
    assert out is None
    assert client.place_calls == []


# -------------------- Happy path: all four gates pass --------------------


def test_all_gates_pass_places_order(tmp_path: Path) -> None:
    client = _FakeREST(balance_cents=100_000)
    _write_passing(tmp_path / "v.json")
    guard = _guard(tmp_path, client)
    out = _run(guard.execute_live_decision(_intent(), is_live_armed=True))
    assert isinstance(out, PlacedOrder)
    assert out.order_id == "ORD-1"
    assert len(client.place_calls) == 1
    call = client.place_calls[0]
    assert call["ticker"] == "KXBTC-26MAY2117-B77150"
    assert call["side"] == "yes"
    assert call["action"] == "buy"
    assert call["count"] == 1
    assert call["price_cents"] == 24
    assert call["client_order_id"] == "cid-1"


def test_verify_safety_breakers_happy_returns_true(tmp_path: Path) -> None:
    client = _FakeREST(balance_cents=50_000)
    guard = _guard(tmp_path, client)
    assert _run(guard.verify_safety_breakers()) is True


# -------------------- order_intent_from_gate translation --------------------


def _decision(side: str, entry: int) -> GateDecision:
    return GateDecision(
        side=side,  # type: ignore[arg-type]
        entry_price_cents=entry, edge_cents=15.0, implied_prob=0.4,
        mid_cents=50.0, yes_bid_cents=20, yes_ask_cents=24,
    )


def test_intent_from_gate_buy_yes() -> None:
    intent = order_intent_from_gate(
        "TICK", _decision("buy_yes", 24), count=2, client_order_id="c",
    )
    assert intent.side == "yes"
    assert intent.action == "buy"
    assert intent.price_cents == 24  # buy YES at the ask
    assert intent.count == 2


def test_intent_from_gate_sell_yes_buys_no_at_complement() -> None:
    intent = order_intent_from_gate(
        "TICK", _decision("sell_yes", 64), count=1, client_order_id="c",
    )
    assert intent.side == "no"
    assert intent.action == "buy"
    assert intent.price_cents == 36  # buy NO at 100 - 64


# -------------------- verdict load/write --------------------


def test_load_verdict_missing_returns_none(tmp_path: Path) -> None:
    assert load_verdict(tmp_path / "nope.json") is None


def test_load_verdict_malformed_returns_none(tmp_path: Path) -> None:
    p = tmp_path / "bad.json"
    p.write_text("{not valid json", encoding="utf-8")
    assert load_verdict(p) is None
    p.write_text(json.dumps({"passed": True}), encoding="utf-8")  # missing keys
    assert load_verdict(p) is None


def test_write_then_load_verdict_round_trips(tmp_path: Path) -> None:
    p = tmp_path / "v.json"
    _write_passing(p, settled=42, cap=0.18)
    v = load_verdict(p)
    assert v is not None
    assert v.passed is True
    assert v.settled_trades == 42
    assert abs(v.cap_weighted_return - 0.18) < 1e-9
