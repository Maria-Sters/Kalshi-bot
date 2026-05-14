# Sprint 1 Backlog (deferred from Phase 0 reviews)

Items deferred from the Phase 0 Security Engineer + Code Reviewer audit. Each item is tagged with origin so we can revisit context.

## High priority (early Sprint 1)

- [ ] **structlog JSON logging** throughout — replace `print()` in smoke + add to clients. Origin: both reviews.
- [ ] **NTP-sync check at startup** — 401s on clock skew are silent killers; refuse to boot if `time.time() - response_date_header` drifts >5s. Origin: Sec L6.
- [ ] **httpx pool limits** — `httpx.Limits(max_connections=20, max_keepalive_connections=10)` explicit. Origin: Code Rev minor.
- [ ] **`__repr__` redaction on Settings** — currently `repr(settings)` would dump `kalshi_api_key_id` and `kalshi_private_key_path` to logs/exception traces. Origin: Sec M1.
- [ ] **Truncate `KALSHI-ACCESS-*` headers from KalshiAPIError body** — defense in depth in case Kalshi ever echoes request headers in errors. Origin: Sec M2.

## Medium priority (mid Sprint 1)

- [ ] **PEM bytes zeroization** — `ctypes.memset` the PEM byte buffer after `load_pem_private_key`. Best-effort, doesn't survive interpreter copies. Origin: Sec M1.
- [ ] **Wire-format fixture test** — capture a signed request from Kalshi's official Python SDK against a known PEM/timestamp and assert our `canonical_string` produces identical bytes. Origin: Sec M4.
- [ ] **TLS cert pinning** for Kalshi domains — defend against MITM during the replay window. Origin: Sec H3.
- [ ] **Path with percent-encoded characters** test — Kalshi ticker IDs use uppercase + dash; unlikely to need encoding, but lock down behavior in case. Origin: Sec M4.

## Low priority (anytime in Sprint 1)

- [ ] Extend `.gitignore`: `*.p8`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `*.crt`, `credentials.json`, `.envrc`, `.env.*`. Origin: Sec L3.
- [ ] `.env.example` Anthropic placeholder: change `sk-ant-...` to `REPLACE_ME`. Origin: Sec L2.
- [ ] `httpx.AsyncClient(verify=True, ...)` — already default, but make it explicit so a future refactor can't disable silently. Already added in Phase 0 fix.
- [ ] `key_id[:8]` truncation already in smoke.py — apply same pattern anywhere logs include API key IDs.
- [ ] WS `recv` timeout — currently relies on `ping_interval=20`. Add explicit per-frame timeout when used in pool (Sprint 1 by definition).

## Sprint 1 implicit (already planned in BUILD_PLAN §5 Phase 1)

These are not new findings — listed here to confirm coverage:
- 6-layer WS hardening (warmup, dynamic spawn, stale guard, first-tick skip, staggered startup, jitter reaper)
- Parquet tick recorder
- Historical routing for ≥3-month cutoff
- 18-month BTC backfill into DuckDB
- Token-bucket rate limiter for REST (Kalshi: 200 read / 100 write tokens/sec basic tier)
