# phantom-copy

Kalshi prediction-market trading bot. See `docs/BUILD_PLAN.md` and `docs/SPRINT_PLAN.docx` for architecture and roadmap.

## Status

Sprint 0 (Foundation). See `docs/BUILD_PLAN.md` §5 Phase 0 for deliverables.

## Quickstart

```powershell
# Install uv (one-time, user-scope)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# Install Python 3.12 and dependencies
uv python install 3.12
uv sync

# Configure
copy .env.example .env
# Edit .env with your Kalshi demo keys + path to your private key PEM

# Run unit tests
uv run pytest

# Smoke test against Kalshi demo
uv run python scripts/smoke.py
```

## Layout

See `docs/BUILD_PLAN.md` §4 for the full target layout. Currently only Phase 0 files exist.

## Safety

This bot trades real money on a regulated exchange. Read `docs/BUILD_PLAN.md` §6 (Hard rules) before changing any execution or risk code.
