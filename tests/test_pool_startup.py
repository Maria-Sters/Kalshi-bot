from __future__ import annotations

import asyncio

import pytest

from phantom.kalshi.pool.startup import staggered_startup


async def _no_op(_i: int) -> None:
    return None


# -------------------- argument validation --------------------

@pytest.mark.parametrize("bad_n", [-1, -5])
async def test_staggered_startup_rejects_negative_n(bad_n: int) -> None:
    with pytest.raises(ValueError, match="n must be"):
        await staggered_startup(bad_n, 1.0, _no_op)


async def test_staggered_startup_rejects_negative_span() -> None:
    with pytest.raises(ValueError, match="span_seconds must be"):
        await staggered_startup(5, -1.0, _no_op)


async def test_staggered_startup_n_zero_returns_empty_list() -> None:
    tasks = await staggered_startup(0, 1.0, _no_op)
    assert tasks == []


# -------------------- behavior --------------------

async def test_staggered_startup_spawns_n_tasks() -> None:
    started: list[int] = []

    async def start(i: int) -> None:
        started.append(i)

    tasks = await staggered_startup(5, span_seconds=0.0, start_one=start)
    await asyncio.gather(*tasks)
    assert started == [0, 1, 2, 3, 4]
    assert len(tasks) == 5


async def test_staggered_startup_uses_injected_sleeper_for_spacing() -> None:
    """Verify that the sleeper is called (n-1) times with `span/n`."""
    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    async def start(_i: int) -> None:
        await asyncio.sleep(0)

    tasks = await staggered_startup(
        n=4, span_seconds=1.0, start_one=start, sleeper=fake_sleep
    )
    await asyncio.gather(*tasks)
    assert sleep_calls == [0.25, 0.25, 0.25]


async def test_staggered_startup_zero_span_skips_sleeps() -> None:
    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    tasks = await staggered_startup(
        n=10, span_seconds=0.0, start_one=_no_op, sleeper=fake_sleep
    )
    await asyncio.gather(*tasks)
    assert sleep_calls == []


async def test_staggered_startup_tasks_run_to_completion() -> None:
    results: dict[int, str] = {}

    async def start(i: int) -> None:
        await asyncio.sleep(0)
        results[i] = "done"

    tasks = await staggered_startup(3, span_seconds=0.0, start_one=start)
    await asyncio.gather(*tasks)
    assert results == {0: "done", 1: "done", 2: "done"}


async def test_staggered_startup_returns_tasks_in_spawn_order() -> None:
    tasks = await staggered_startup(5, span_seconds=0.0, start_one=_no_op)
    await asyncio.gather(*tasks)
    names = [t.get_name() for t in tasks]
    assert names == ["conn-0", "conn-1", "conn-2", "conn-3", "conn-4"]


async def test_staggered_startup_exception_in_one_task_does_not_block_others() -> None:
    """asyncio.create_task isolates exceptions; the caller must collect them."""
    started: list[int] = []

    async def start(i: int) -> None:
        started.append(i)
        if i == 2:
            raise RuntimeError("boom")

    tasks = await staggered_startup(5, span_seconds=0.0, start_one=start)
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert started == [0, 1, 2, 3, 4]
    assert isinstance(results[2], RuntimeError)
    assert all(r is None for i, r in enumerate(results) if i != 2)


async def test_staggered_startup_n_one_spawns_immediately_with_no_sleeps() -> None:
    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    tasks = await staggered_startup(
        n=1, span_seconds=5.0, start_one=_no_op, sleeper=fake_sleep
    )
    await asyncio.gather(*tasks)
    assert sleep_calls == []
    assert len(tasks) == 1
