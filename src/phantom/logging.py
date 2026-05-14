"""structlog configuration for phantom-copy.

Process entrypoints (scripts/smoke.py, scripts/dry_run_live.py, etc.) call
`configure_logging()` once at startup. Library modules (`auth.py`,
`kalshi/rest.py`, `kalshi/ws.py`, `kalshi/pool/...`) only call
`get_logger(__name__)` — never configure.

Output format selection:
- TTY stdout (interactive run) -> pretty ConsoleRenderer with colors.
- Non-TTY (systemd/pipe/redirect) -> JSON one-line-per-event for journald.

Override either way with `force_json=True` or env var `PHANTOM_LOG_JSON=1`.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any

import structlog


def configure_logging(
    level: str = "INFO",
    *,
    force_json: bool | None = None,
) -> None:
    """Configure structlog for the process. Call once at startup.

    Subsequent calls are no-ops on the structlog side but will reset the
    level filter — useful in tests, harmless in prod.

    Args:
        level: log level name (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        force_json: if not None, override TTY detection. True forces JSON,
            False forces console. Default = detect from sys.stdout.isatty()
            with env var PHANTOM_LOG_JSON=1 as an extra override.
    """
    if force_json is None:
        env_force = os.environ.get("PHANTOM_LOG_JSON", "").strip().lower()
        if env_force in {"1", "true", "yes"}:
            use_json = True
        elif env_force in {"0", "false", "no"}:
            use_json = False
        else:
            use_json = not sys.stdout.isatty()
    else:
        use_json = force_json

    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
    ]

    renderer: Any
    if use_json:
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=True)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a logger. `name` is conventionally `__name__` from the caller."""
    return structlog.get_logger(name)


def bind_context(**kwargs: Any) -> None:
    """Bind values to the contextvars for all subsequent log lines in this task.

    Use at request boundaries (e.g., on WS connect, set conn_id). Clears on
    task end via contextvars.
    """
    structlog.contextvars.bind_contextvars(**kwargs)


def clear_context() -> None:
    """Clear all context vars bound by `bind_context`."""
    structlog.contextvars.clear_contextvars()
