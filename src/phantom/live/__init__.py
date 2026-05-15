"""Live-runtime adapters bridging the Sprint 1 pool to the Sprint 2 strategy.

Sprint 4 Day 6 ships `PoolStrategyAdapter` — translates the pool's
`AcceptedTick` stream into the strategy's `Event` types (`WindowOpen`,
`Tick`, `WindowClose`). Sprint 5 will compose this with a runner that
also builds `MarketView` and dispatches strategy actions through the
risk validator to the live REST client.

This package is allowed to use asyncio + time + httpx etc. — it lives
*above* the strategy package, not inside it. The strategy package's
contract test still prohibits those imports in `strategy/` and
`signals/`.
"""
from phantom.live.adapter import PoolStrategyAdapter

__all__ = ["PoolStrategyAdapter"]
