"""Tests for the KXBTC backfill orchestration.

Live Kalshi API calls are NOT made — the HistoricalRouter is mocked. The
focus is on the DuckDB plumbing: chunking, idempotency, resume logic.
"""
from __future__ import annotations

# Import the backfill module functions. The script is in scripts/ which is
# not a package, so import via the file path.
import importlib.util
from pathlib import Path

import duckdb

from phantom.kalshi.historical import Trade


def _load_backfill_module():
    """Dynamically import scripts/backfill_kxbtc.py.

    The script lives outside the package tree so we can't `import` it
    normally. We register it in `sys.modules` BEFORE exec_module so
    @dataclass introspection of the module's globals works correctly
    (dataclasses.py looks up cls.__module__ in sys.modules).
    """
    import sys
    here = Path(__file__).parent.parent / "scripts" / "backfill_kxbtc.py"
    spec = importlib.util.spec_from_file_location("backfill_kxbtc", here)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["backfill_kxbtc"] = mod
    spec.loader.exec_module(mod)
    return mod


bf = _load_backfill_module()


def test_plan_chunks_splits_range_into_days() -> None:
    chunks = bf.plan_chunks(
        "M", start_ms=0, end_ms=(3 * 86400 - 1) * 1000, chunk_seconds=86400,
    )
    assert len(chunks) == 3
    assert chunks[0].start_ms == 0
    assert chunks[-1].end_ms == (3 * 86400 - 1) * 1000


def test_plan_chunks_empty_when_start_equals_end() -> None:
    assert bf.plan_chunks("M", 1000, 1000) == []


def test_plan_chunks_empty_when_start_after_end() -> None:
    assert bf.plan_chunks("M", 2000, 1000) == []


def test_plan_chunks_resume_skips_already_fetched() -> None:
    """When last_fetched_ms is set, chunks before it are skipped."""
    chunks = bf.plan_chunks(
        "M", start_ms=0, end_ms=(3 * 86400) * 1000,
        chunk_seconds=86400,
        last_fetched_ms=(2 * 86400) * 1000,
    )
    # Resume from the 2-day mark onwards.
    assert all(c.start_ms >= (2 * 86400) * 1000 for c in chunks)


def test_plan_chunks_resume_past_end_returns_empty() -> None:
    chunks = bf.plan_chunks(
        "M", start_ms=0, end_ms=100,
        last_fetched_ms=10_000,
    )
    assert chunks == []


def test_open_duckdb_creates_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "test.duckdb"
    conn = bf.open_duckdb(db_path)
    try:
        tables = conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
        ).fetchall()
        names = {t[0] for t in tables}
        assert "trades" in names
        assert "backfill_progress" in names
        assert "markets" in names  # Day 8 pivot: needed for KXBTC15M loader path
    finally:
        conn.close()


def test_upsert_market_inserts_kxbtc15m_record(tmp_path: Path) -> None:
    """KXBTC15M strike + close_time come from the market record, not the ticker."""
    from phantom.strategy.tickers import KalshiBtcMarket
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        m = KalshiBtcMarket(
            ticker="KXBTC15M-26MAY160830-30",
            series="KXBTC15M",
            strike_usd=78039.08,
            close_time_ms=1778934600000,
        )
        bf.upsert_market(conn, m)
        rows = conn.execute(
            "SELECT ticker, series, strike_usd, close_time_ms FROM markets",
        ).fetchall()
        assert rows == [(
            "KXBTC15M-26MAY160830-30",
            "KXBTC15M",
            78039.08,
            1778934600000,
        )]
    finally:
        conn.close()


def test_upsert_market_is_idempotent(tmp_path: Path) -> None:
    """Re-upserting the same ticker leaves a single row."""
    from phantom.strategy.tickers import KalshiBtcMarket
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        m = KalshiBtcMarket(
            ticker="KXBTC-26MAY1417-T90749.99",
            series="KXBTC",
            strike_usd=90749.99,
            close_time_ms=1778778000000,
        )
        bf.upsert_market(conn, m)
        bf.upsert_market(conn, m)
        # Second upsert with updated strike (e.g., Kalshi corrects a value).
        updated = KalshiBtcMarket(
            ticker="KXBTC-26MAY1417-T90749.99",
            series="KXBTC",
            strike_usd=90750.00,
            close_time_ms=1778778000000,
        )
        bf.upsert_market(conn, updated)
        rows = conn.execute(
            "SELECT strike_usd FROM markets WHERE ticker = ?",
            ["KXBTC-26MAY1417-T90749.99"],
        ).fetchall()
        assert rows == [(90750.00,)]
    finally:
        conn.close()


def test_candidate_to_record_round_trips_to_kalshi_btc_market() -> None:
    """The synthetic dict bridge MarketCandidate <-> from_market_record works
    for both KXBTC T-prefix (floor_strike=None) and KXBTC15M paths."""
    from phantom.kalshi.discovery import MarketCandidate
    from phantom.strategy.tickers import from_market_record

    # T-prefix path: floor_strike absent on candidate, strike comes from ticker.
    t_cand = MarketCandidate(
        ticker="KXBTC-26MAY1417-T90749.99", status="settled",
        volume=0, open_interest=0,
        close_time="2026-05-14T17:00:00Z",
    )
    t_market = from_market_record(bf._candidate_to_record(t_cand))
    assert t_market is not None
    assert t_market.series == "KXBTC"
    assert t_market.strike_usd == 90749.99

    # KXBTC15M path: floor_strike on candidate, ticker tail is opaque.
    m_cand = MarketCandidate(
        ticker="KXBTC15M-26MAY160830-30", status="settled",
        volume=0, open_interest=0,
        close_time="2026-05-16T12:30:00Z",
        floor_strike=78039.08,
    )
    m_market = from_market_record(bf._candidate_to_record(m_cand))
    assert m_market is not None
    assert m_market.series == "KXBTC15M"
    assert m_market.strike_usd == 78039.08


def test_upsert_market_writes_cap_strike_for_b_prefix(tmp_path: Path) -> None:
    """Sprint 5 Day 7: B-prefix range bins persist both strikes."""
    from phantom.strategy.tickers import KalshiBtcMarket
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        m = KalshiBtcMarket(
            ticker="KXBTC-26MAY1917-B86125",
            series="KXBTC",
            strike_usd=86000.0,
            cap_strike_usd=86249.99,
            close_time_ms=1779570000000,
        )
        bf.upsert_market(conn, m)
        rows = conn.execute(
            "SELECT ticker, series, strike_usd, close_time_ms, cap_strike_usd "
            "FROM markets",
        ).fetchall()
        assert rows == [(
            "KXBTC-26MAY1917-B86125",
            "KXBTC",
            86000.0,
            1779570000000,
            86249.99,
        )]
    finally:
        conn.close()


def test_upsert_market_writes_null_cap_for_single_threshold(
    tmp_path: Path,
) -> None:
    """T-prefix and KXBTC15M markets persist cap_strike_usd as NULL."""
    from phantom.strategy.tickers import KalshiBtcMarket
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        m = KalshiBtcMarket(
            ticker="KXBTC-26MAY1417-T90749.99",
            series="KXBTC",
            strike_usd=90749.99,
            close_time_ms=1778778000000,
        )
        bf.upsert_market(conn, m)
        rows = conn.execute(
            "SELECT cap_strike_usd FROM markets WHERE ticker = ?",
            ["KXBTC-26MAY1417-T90749.99"],
        ).fetchall()
        assert rows == [(None,)]
    finally:
        conn.close()


def test_candidate_to_record_round_trips_b_prefix() -> None:
    """B-prefix candidate -> record -> KalshiBtcMarket with cap_strike."""
    from phantom.kalshi.discovery import MarketCandidate
    from phantom.strategy.tickers import from_market_record

    cand = MarketCandidate(
        ticker="KXBTC-26MAY1917-B86125", status="active",
        volume=0, open_interest=0,
        close_time="2026-05-19T21:00:00Z",
        floor_strike=86000.0,
        cap_strike=86249.99,
        strike_type="between",
    )
    m = from_market_record(bf._candidate_to_record(cand))
    assert m is not None
    assert m.series == "KXBTC"
    assert m.strike_usd == 86000.0
    assert m.cap_strike_usd == 86249.99


def test_open_duckdb_adds_cap_strike_column_to_existing_db(
    tmp_path: Path,
) -> None:
    """Backward compat: an old DB without cap_strike_usd gets the column."""
    db_path = tmp_path / "legacy.duckdb"
    # Create an old-schema markets table by hand (no cap_strike_usd).
    legacy = duckdb.connect(str(db_path))
    try:
        legacy.execute(
            """
            CREATE TABLE markets (
                ticker TEXT PRIMARY KEY,
                series TEXT NOT NULL,
                strike_usd DOUBLE NOT NULL,
                close_time_ms BIGINT NOT NULL
            )
            """
        )
        legacy.execute(
            "INSERT INTO markets VALUES (?, ?, ?, ?)",
            ["KXBTC-OLD", "KXBTC", 90000.0, 1779570000000],
        )
    finally:
        legacy.close()

    # Now re-open via the backfill's open_duckdb — the ALTER should add the column.
    conn = bf.open_duckdb(db_path)
    try:
        rows = conn.execute(
            "SELECT ticker, cap_strike_usd FROM markets",
        ).fetchall()
        assert rows == [("KXBTC-OLD", None)]
    finally:
        conn.close()


def test_candidate_to_record_rejects_kxbtc15m_without_floor_strike() -> None:
    """A KXBTC15M candidate missing floor_strike is unstrategied."""
    from phantom.kalshi.discovery import MarketCandidate
    from phantom.strategy.tickers import from_market_record
    cand = MarketCandidate(
        ticker="KXBTC15M-26MAY160830-30", status="settled",
        volume=0, open_interest=0,
        close_time="2026-05-16T12:30:00Z",
        # floor_strike defaults None
    )
    assert from_market_record(bf._candidate_to_record(cand)) is None


def test_insert_trades_basic(tmp_path: Path) -> None:
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        trades = [
            Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes"),
            Trade(ticker="M", ts_ms=2, price_cents=51, count=1, taker_side="yes"),
        ]
        n = bf.insert_trades(conn, trades)
        assert n == 2
        count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        assert count == 2
    finally:
        conn.close()


def test_insert_trades_idempotent_on_duplicate(tmp_path: Path) -> None:
    """Re-inserting the same trade should not double-count."""
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        t = Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes")
        bf.insert_trades(conn, [t])
        n_second = bf.insert_trades(conn, [t])
        assert n_second == 0
        count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        assert count == 1
    finally:
        conn.close()


def test_insert_trades_empty_returns_zero(tmp_path: Path) -> None:
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        assert bf.insert_trades(conn, []) == 0
    finally:
        conn.close()


def test_progress_upsert_then_read(tmp_path: Path) -> None:
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        assert bf.get_last_fetched_ms(conn, "M") is None
        bf.upsert_progress(conn, "M", 12345)
        assert bf.get_last_fetched_ms(conn, "M") == 12345
        bf.upsert_progress(conn, "M", 99999)  # update existing
        assert bf.get_last_fetched_ms(conn, "M") == 99999
    finally:
        conn.close()


class _FakeRouter:
    def __init__(self, trades_per_call: list[list[Trade]]) -> None:
        self._trades = list(trades_per_call)
        self.call_count = 0

    async def get_trades(self, ticker: str, start_ms: int, end_ms: int) -> list[Trade]:
        if self.call_count >= len(self._trades):
            return []
        out = self._trades[self.call_count]
        self.call_count += 1
        return out


async def test_backfill_one_ticker_writes_and_records_progress(tmp_path: Path) -> None:
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        router = _FakeRouter([
            [Trade("M", 1, 50, 1, "yes")],
            [Trade("M", 86_400_001, 51, 1, "yes")],
        ])
        n = await bf.backfill_one_ticker(
            router, conn, "M",
            start_ms=0, end_ms=2 * 86400 * 1000, chunk_seconds=86400,
        )
        assert n == 2
        count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        assert count == 2
        # Progress should record the last fetched chunk's end.
        last = bf.get_last_fetched_ms(conn, "M")
        assert last is not None and last > 0
    finally:
        conn.close()


async def test_backfill_skips_already_done(tmp_path: Path) -> None:
    conn = bf.open_duckdb(tmp_path / "test.duckdb")
    try:
        bf.upsert_progress(conn, "M", 1_000_000_000)
        router = _FakeRouter([[Trade("M", 1, 50, 1, "yes")]])
        n = await bf.backfill_one_ticker(
            router, conn, "M",
            start_ms=0, end_ms=500_000_000, chunk_seconds=86400,
        )
        assert n == 0
        assert router.call_count == 0  # no router calls — already up to date
    finally:
        conn.close()


def test_parse_args_defaults() -> None:
    args = bf._parse_args([])
    assert args.series == "KXBTC"
    assert args.months == 18


def test_parse_args_custom() -> None:
    args = bf._parse_args(["--series", "KXSPX", "--months", "6"])
    assert args.series == "KXSPX"
    assert args.months == 6


# -------------------- Sprint 4: close_time date-range filter --------------------

def test_parse_close_time_ms_iso() -> None:
    # 2026-04-01T17:00:00Z
    ms = bf._parse_close_time_ms("2026-04-01T17:00:00Z")
    assert ms is not None and ms > 0


def test_parse_close_time_ms_with_offset() -> None:
    ms = bf._parse_close_time_ms("2026-04-01T17:00:00+00:00")
    assert ms is not None and ms > 0


def test_parse_close_time_ms_empty_and_garbage() -> None:
    assert bf._parse_close_time_ms("") is None
    assert bf._parse_close_time_ms("not-a-date") is None


def test_within_range_uses_close_time() -> None:
    from phantom.kalshi.discovery import MarketCandidate
    in_range = MarketCandidate(
        ticker="IN", status="settled", volume=0, open_interest=0,
        close_time="2026-04-15T17:00:00Z",
    )
    out_of_range = MarketCandidate(
        ticker="OUT", status="settled", volume=0, open_interest=0,
        close_time="2027-01-01T00:00:00Z",
    )
    no_time = MarketCandidate(
        ticker="NONE", status="settled", volume=0, open_interest=0,
        close_time="",
    )
    start_ms = bf._parse_close_time_ms("2026-04-01T00:00:00Z")
    end_ms = bf._parse_close_time_ms("2026-05-01T00:00:00Z")
    assert start_ms is not None and end_ms is not None
    assert bf._within_range(in_range, start_ms, end_ms) is True
    assert bf._within_range(out_of_range, start_ms, end_ms) is False
    # Missing close_time excludes the candidate.
    assert bf._within_range(no_time, start_ms, end_ms) is False
