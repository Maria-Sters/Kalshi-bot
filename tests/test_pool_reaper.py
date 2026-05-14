from __future__ import annotations

from dataclasses import dataclass

from phantom.kalshi.pool.config import PoolConfig
from phantom.kalshi.pool.conn import ConnectionState
from phantom.kalshi.pool.reaper import Reaper


@dataclass(slots=True)
class _ConnStub:
    """Minimal ManagedConnection shape for reaper tests — only `.state` matters."""
    state: ConnectionState


def _conn(
    cid: str,
    *,
    started_at: float = 0.0,
    jitter: float | None = None,
    inter: float | None = None,
) -> _ConnStub:
    return _ConnStub(
        state=ConnectionState(
            conn_id=cid, started_at=started_at,
            inter_tick_ema_seconds=inter, jitter_ema_seconds=jitter,
        )
    )


class _Clock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _config(**overrides) -> PoolConfig:
    """A small config sized so cull math is predictable."""
    defaults = dict(
        n_connections=10,
        cull_fraction=0.10,
        max_respawns_per_minute=20,
        max_respawns_per_cycle=2,
        jitter_grace_seconds=8.0,
    )
    defaults.update(overrides)
    return PoolConfig(**defaults)


# -------------------- select_victims --------------------

def test_select_victims_returns_empty_when_no_eligible() -> None:
    clock = _Clock(t=5.0)  # all connections within 8s grace
    reaper = Reaper(_config(), clock=clock)
    conns = {
        "a": _conn("a", started_at=0.0, jitter=0.5),
        "b": _conn("b", started_at=0.0, jitter=0.1),
    }
    assert reaper.select_victims(conns) == []


def test_select_victims_picks_worst_jitter() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(cull_fraction=0.5), clock=clock)
    conns = {
        "low":  _conn("low",  started_at=0.0, jitter=0.01, inter=0.1),
        "mid":  _conn("mid",  started_at=0.0, jitter=0.05, inter=0.1),
        "high": _conn("high", started_at=0.0, jitter=0.50, inter=0.1),
    }
    # 50% of 3 = ceil(1.5) = 2, capped by max_respawns_per_cycle=2.
    victims = reaper.select_victims(conns)
    assert victims == ["high", "mid"]


def test_select_victims_skips_connections_without_jitter_ema() -> None:
    """A conn with state.jitter_ema_seconds=None is not measurable yet."""
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(cull_fraction=0.5), clock=clock)
    conns = {
        "measured": _conn("measured", started_at=0.0, jitter=0.5),
        "young":    _conn("young",    started_at=0.0, jitter=None),
    }
    assert reaper.select_victims(conns) == ["measured"]


def test_select_victims_honors_grace_period() -> None:
    clock = _Clock(t=10.0)  # grace = 8s, so connections started at t=5 are 5s old (within grace)
    reaper = Reaper(_config(jitter_grace_seconds=8.0, cull_fraction=0.5), clock=clock)
    conns = {
        "young": _conn("young", started_at=5.0, jitter=0.99),
        "old":   _conn("old",   started_at=0.0, jitter=0.10),
    }
    # young is at 5s of age (< 8s grace); excluded even though jitter is worst.
    victims = reaper.select_victims(conns)
    assert "young" not in victims
    assert "old" in victims


def test_select_victims_tie_breaks_by_inter_tick_then_id() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(cull_fraction=0.99), clock=clock)
    conns = {
        "a": _conn("a", started_at=0.0, jitter=0.5, inter=0.1),
        "b": _conn("b", started_at=0.0, jitter=0.5, inter=0.2),  # slower -> worse
        "c": _conn("c", started_at=0.0, jitter=0.5, inter=0.2),  # same as b, id-tiebreak
    }
    victims = reaper.select_victims(conns)
    # cull_fraction=0.99 -> ceil(2.97)=3 candidates; capped at per-cycle=2.
    assert victims == ["b", "c"]  # b and c worse than a (slower inter); b<c by id


def test_select_victims_caps_at_max_respawns_per_cycle() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(cull_fraction=0.99, max_respawns_per_cycle=2), clock=clock)
    conns = {f"c{i}": _conn(f"c{i}", started_at=0.0, jitter=float(10 - i)) for i in range(5)}
    victims = reaper.select_victims(conns)
    assert len(victims) == 2  # capped, even though all 5 are eligible


# -------------------- respawn budget --------------------

def test_can_respawn_true_when_under_budget() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(max_respawns_per_minute=5), clock=clock)
    assert reaper.can_respawn() is True


def test_can_respawn_false_when_budget_exhausted() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(max_respawns_per_minute=2), clock=clock)
    reaper.record_respawn(when=99.0)
    reaper.record_respawn(when=99.5)
    assert reaper.can_respawn() is False


def test_old_respawns_outside_60s_window_dont_count() -> None:
    clock = _Clock(t=200.0)
    reaper = Reaper(_config(max_respawns_per_minute=2), clock=clock)
    # Two respawns 80s ago; outside the rolling window.
    reaper.record_respawn(when=120.0)
    reaper.record_respawn(when=130.0)
    assert reaper.respawns_last_minute == 0
    assert reaper.can_respawn() is True


def test_record_respawn_uses_clock_when_no_timestamp_given() -> None:
    clock = _Clock(t=500.0)
    reaper = Reaper(_config(), clock=clock)
    reaper.record_respawn()
    assert reaper._respawn_history[-1] == 500.0


# -------------------- plan_cycle --------------------

def test_plan_cycle_empty_when_no_victims() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(), clock=clock)
    decision = reaper.plan_cycle({})
    assert decision.cull_conn_ids == []
    assert decision.spawn_count == 0
    assert "no eligible" in decision.reason


def test_plan_cycle_zeros_out_when_budget_exhausted() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(max_respawns_per_minute=1, max_respawns_per_cycle=1), clock=clock)
    reaper.record_respawn(when=99.0)  # use up the budget
    conns = {"a": _conn("a", started_at=0.0, jitter=10.0)}
    decision = reaper.plan_cycle(conns)
    assert decision.cull_conn_ids == []
    assert decision.spawn_count == 0
    assert "budget exhausted" in decision.reason


def test_plan_cycle_culls_and_proposes_matching_spawns() -> None:
    clock = _Clock(t=100.0)
    reaper = Reaper(_config(cull_fraction=0.5, max_respawns_per_cycle=2), clock=clock)
    conns = {
        f"c{i}": _conn(f"c{i}", started_at=0.0, jitter=float(i))
        for i in range(4)
    }
    decision = reaper.plan_cycle(conns)
    assert decision.spawn_count == len(decision.cull_conn_ids)
    assert 0 < len(decision.cull_conn_ids) <= 2


def test_plan_cycle_caps_culls_at_remaining_minute_budget() -> None:
    """If 18 of 20 respawns already used, only 2 culls allowed even if cycle cap is higher."""
    clock = _Clock(t=200.0)
    config = _config(
        max_respawns_per_minute=20,
        max_respawns_per_cycle=5,
        cull_fraction=0.99,
    )
    reaper = Reaper(config, clock=clock)
    for i in range(18):
        reaper.record_respawn(when=199.0 - i)
    conns = {f"c{i}": _conn(f"c{i}", started_at=0.0, jitter=float(i)) for i in range(5)}
    decision = reaper.plan_cycle(conns)
    assert len(decision.cull_conn_ids) <= 2  # only 2 of 20/min budget left
