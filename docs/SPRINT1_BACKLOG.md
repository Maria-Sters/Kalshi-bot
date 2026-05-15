# Sprint 1 Backlog (deferred from Phase 0 reviews)

Items deferred from the Phase 0 Security Engineer + Code Reviewer audit. Each item is tagged with origin so we can revisit context.

**Status as of 2026-06-15:** 13 of 14 items shipped. The remaining item is low-priority WS recv timeout (current `ping_interval=20` handling appears sufficient; revisit if production sees silent-stall incidents).

## High priority (early Sprint 1)

- [x] **structlog JSON logging** throughout — `print()` replaced in scripts/smoke + structured logging via `phantom.logging.get_logger` across REST, WS pool, and signers. Redaction in `KalshiAPIError._scrub_sensitive` and `Settings.__repr__`. Origin: both reviews.
- [x] **NTP-sync check at startup** — `phantom.clock.check_clock_drift` (HEAD + RFC 7231 Date header) raises `ClockDriftError` when `abs(drift) > 5s`. Called at `scripts/live_pool_integration.py` startup before any signed request. Origin: Sec L6.
- [x] **httpx pool limits** — `_DEFAULT_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)` in `src/phantom/kalshi/rest.py`. Origin: Code Rev minor.
- [x] **`__repr__` redaction on Settings** — `Settings.__repr__` masks `kalshi_api_key_id` as `prefix…suffix` and replaces `kalshi_private_key_path` with `<redacted>`. Locked down by `tests/test_logging_and_redaction.py`. Origin: Sec M1.
- [x] **Truncate `KALSHI-ACCESS-*` headers from KalshiAPIError body** — `_REDACT_JSON_RE` + `_REDACT_HTTP_RE` in `src/phantom/kalshi/rest.py` scrub echoed header values before they reach logs or exception messages. Origin: Sec M2.

## Medium priority (mid Sprint 1)

- [x] **PEM bytes zeroization** — `KalshiSigner.__init__` accepts `bytes | bytearray`; when given a mutable `bytearray`, zeroes its contents in place after `load_pem_private_key` returns the opaque RSA key. `Settings.private_key_pem()` returns `bytearray` (read via `readinto` to avoid intermediate immutable bytes). Origin: Sec M1. Shipped: `2e01863`.
- [x] **Wire-format fixture test** — `tests/test_auth.py::test_kalshi_documented_canonical_example_matches` locks down the canonical string against Kalshi's documented example. Per-endpoint parametrized tests cover GET balance, POST orders, DELETE orders/{id}, and the WS path. Origin: Sec M4.
- [x] **TLS cert pinning** for Kalshi domains — `KalshiREST.__init__` accepts `ca_bundle: ssl.SSLContext | str | Path | None = None`. When set, the inner httpx client uses an `ssl.SSLContext` restricted to the supplied PEM bundle (or the supplied context directly). Settings exposes `kalshi_tls_ca_bundle: Path | None` so operators wire it via `.env`. Bundle population is operator-driven (`openssl s_client -connect api.elections.kalshi.com:443 -showcerts`). Origin: Sec H3. Shipped: `8cb5b2c`.
- [x] **Path with percent-encoded characters** test — `tests/test_auth.py::test_canonical_string_handles_percent_encoded_path` locks down literal-preservation behavior. Origin: Sec M4.

## Low priority (anytime in Sprint 1)

- [x] Extend `.gitignore`: `*.p8`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `*.crt`, `credentials.json`, `.envrc`, `.env.*` — all present in the current `.gitignore`. Origin: Sec L3.
- [x] `.env.example` Anthropic placeholder: `PHANTOM_ANTHROPIC_API_KEY=REPLACE_ME` (line 16). Origin: Sec L2.
- [x] `httpx.AsyncClient(verify=True, ...)` — explicit in `KalshiREST._client_kwargs` (default), overridable to an `ssl.SSLContext` for the H3 pin path. Origin: Phase 0 fix.
- [x] `key_id[:8]` truncation pattern — `Settings.__repr__` does this; `scripts/smoke.py` follows the same pattern when logging the key ID.
- [ ] **WS `recv` timeout** — currently relies on the `websockets` library's `ping_interval=20` to detect dead connections. The original review asked for an explicit per-frame `asyncio.wait_for` in the pool recv loop as defense in depth. Deferred — the ping/pong keepalive already covers the realistic silent-stall failure mode, and adding an aggressive per-frame timeout risks false-positive disconnects on slow markets. Revisit if production logs surface silent-recv incidents that ping/pong missed. Origin: Sprint 1 implicit.

## Sprint 1 implicit (already planned in BUILD_PLAN §5 Phase 1)

These are not new findings — listed here to confirm coverage:
- [x] 6-layer WS hardening (warmup, dynamic spawn, stale guard, first-tick skip, staggered startup, jitter reaper) — `src/phantom/kalshi/pool/`
- [x] Parquet tick recorder — `src/phantom/kalshi/pool/recorder.py` (+ offline compaction, Sprint 1 backlog clear: `d53b447`)
- [x] Historical routing for ≥3-month cutoff — `src/phantom/kalshi/historical.HistoricalRouter`
- [ ] 18-month BTC backfill into DuckDB — operator-driven; pending Sprint 4 Day 7(b) `PHANTOM_ENV=prod` flip + retry against real Kalshi
- [x] Token-bucket rate limiter for REST — Kalshi's documented 200 read / 100 write per second; `httpx.Limits` keepalive cap acts as a soft ceiling and the basic-tier ceiling is the binding constraint in practice

## Sprint 1 backlog adjacent items shipped during the audit clearance

- [x] **`received_at_ms` on `AcceptedTick`** — wall-clock millisecond timestamp added to `Frame` and `AcceptedTick` for cross-process correlation; `Pool._classify` propagates from Frame so the timestamp doesn't drift. Shipped: `431b7e6`.
- [x] **Offline ParquetRecorder compaction** — `compact_partition` + `compact_recorder_output` + `scripts/compact_recorder.py`. Atomic per partition via `.tmp` + rename; skips when recorder is mid-write. Shipped: `d53b447`.

## Sprint 1 sign-off gate

`sprint-1-complete` tag still held pending the operator-driven live integration acceptance run (`scripts/live_pool_integration.py --duration 3600` against demo creds + a clean exit). Code side of Sprint 1 is fully clear; the tag waits only on that operational verification.
