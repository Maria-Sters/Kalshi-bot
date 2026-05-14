from __future__ import annotations

import pytest

from phantom.kalshi.pool.dedupe import SeqDedupe


def test_accept_first_time_returns_true() -> None:
    d = SeqDedupe()
    assert d.accept("M", 1) is True
    assert ("M", 1) in d
    assert len(d) == 1


def test_accept_duplicate_returns_false_without_mutation() -> None:
    d = SeqDedupe()
    d.accept("M", 1)
    assert d.accept("M", 1) is False
    assert len(d) == 1


def test_same_seq_different_market_treated_independently() -> None:
    """Kalshi seq is per-market; (KXBTC-X, 5) and (KXSPX-Y, 5) are distinct."""
    d = SeqDedupe()
    assert d.accept("KXBTC-X", 5) is True
    assert d.accept("KXSPX-Y", 5) is True
    assert len(d) == 2


def test_capacity_eviction_fifo() -> None:
    d = SeqDedupe(capacity=3)
    d.accept("M", 1)
    d.accept("M", 2)
    d.accept("M", 3)
    assert len(d) == 3
    # Fourth insert evicts the oldest (M, 1).
    assert d.accept("M", 4) is True
    assert len(d) == 3
    assert ("M", 1) not in d
    assert ("M", 4) in d
    assert d.evicted_count == 1


def test_eviction_does_not_revive_old_keys() -> None:
    """Once evicted, (M, 1) is treated as 'never seen' on next encounter."""
    d = SeqDedupe(capacity=2)
    d.accept("M", 1)
    d.accept("M", 2)
    d.accept("M", 3)  # evicts (M, 1)
    # Now (M, 1) is gone; accepting it again should return True (new!).
    assert d.accept("M", 1) is True
    assert d.evicted_count == 2  # (M,1) was evicted, then (M,2) when re-adding


def test_capacity_must_be_positive() -> None:
    with pytest.raises(ValueError, match="capacity"):
        SeqDedupe(capacity=0)
    with pytest.raises(ValueError, match="capacity"):
        SeqDedupe(capacity=-1)


def test_clear_resets_state() -> None:
    d = SeqDedupe(capacity=10)
    for i in range(5):
        d.accept("M", i)
    d.clear()
    assert len(d) == 0
    assert d.evicted_count == 0
    assert d.accept("M", 0) is True  # previously seen, now fresh


def test_duplicate_does_not_advance_eviction_pointer() -> None:
    """A duplicate hit must not refresh the key's position in the FIFO order."""
    d = SeqDedupe(capacity=3)
    d.accept("M", 1)
    d.accept("M", 2)
    d.accept("M", 3)
    # Hit (M, 1) again — should NOT move it to the end.
    assert d.accept("M", 1) is False
    # Adding (M, 4) should evict (M, 1) because it stayed at the head.
    d.accept("M", 4)
    assert ("M", 1) not in d


def test_repeated_eviction_count_accumulates() -> None:
    d = SeqDedupe(capacity=2)
    d.accept("M", 1)
    d.accept("M", 2)
    d.accept("M", 3)  # evicts (M, 1)
    d.accept("M", 4)  # evicts (M, 2)
    d.accept("M", 5)  # evicts (M, 3)
    assert d.evicted_count == 3
    assert len(d) == 2


@pytest.mark.parametrize("n", [1, 10, 100, 1000])
def test_capacity_respected_at_various_sizes(n: int) -> None:
    d = SeqDedupe(capacity=n)
    for i in range(n * 2):
        d.accept("M", i)
    assert len(d) == n
    assert d.evicted_count == n


def test_no_awaits_anywhere() -> None:
    """Sanity check: SeqDedupe.accept is synchronous (architect directive).

    If anyone ever changes it to `async def`, this test will fail to compile.
    """
    import inspect
    assert not inspect.iscoroutinefunction(SeqDedupe.accept)
    assert not inspect.iscoroutinefunction(SeqDedupe.__contains__)
    assert not inspect.iscoroutinefunction(SeqDedupe.clear)
