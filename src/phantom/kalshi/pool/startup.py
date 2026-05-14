"""L5 Staggered Startup helper.

Spreads N connection-start coroutines evenly over a configurable span so
each connection lands in a different ticker broadcast slot. Without this,
N coroutines started in the same event-loop tick tend to receive the same
broadcast frames first, defeating the purpose of redundancy.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


async def staggered_startup(
    n: int,
    span_seconds: float,
    start_one: Callable[[int], Awaitable[None]],
    *,
    sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> list[asyncio.Task[None]]:
    """Spawn `n` tasks via `start_one(i)`, with each spawn at time `i * step`.

    The step is `span_seconds / n`, so task 0 fires immediately, task 1 at
    `span/n`, task `n-1` at `(n-1)*span/n`. Total wall time of the staggering
    is `(n-1)/n * span_seconds`, which is strictly less than `span_seconds` —
    by design, so the first trading-window tick doesn't overlap with the
    last connection still opening.

    Returns the list of created tasks in spawn order. The caller is
    responsible for awaiting completion or storing the tasks for later
    cancellation. Sprint 1 Days 3-4 will wrap this in an `asyncio.TaskGroup`
    inside `Pool.start()` for structured concurrency; today's tests use
    `asyncio.gather` directly.

    `sleeper` is injectable so tests can advance virtual time without
    blocking. The default is `asyncio.sleep`.

    Args:
        n: number of tasks to spawn. Must be >= 0.
        span_seconds: total time over which to spread the spawns. Must be >= 0.
        start_one: async callable receiving the spawn index 0..n-1. Each call
            should set up one connection and return promptly (it can spawn
            its own background work; we just need the kickoff time spread).
        sleeper: injected async sleep, defaults to asyncio.sleep.

    Raises:
        ValueError: if n < 0 or span_seconds < 0.
    """
    if n < 0:
        raise ValueError(f"n must be >=0, got {n}")
    if span_seconds < 0:
        raise ValueError(f"span_seconds must be >=0, got {span_seconds}")
    if n == 0:
        return []

    step = span_seconds / n if n > 0 else 0.0
    tasks: list[asyncio.Task[None]] = []
    for i in range(n):
        tasks.append(asyncio.create_task(start_one(i), name=f"conn-{i}"))
        if i < n - 1 and step > 0:
            await sleeper(step)
    return tasks
