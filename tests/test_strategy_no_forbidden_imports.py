"""Contract test: the strategy package must not import runtime-coupled modules.

Architect directive (Sprint 2): strategies must work identically under
live and backtest. The way we enforce this is by forbidding the strategy
module from importing asyncio, the live REST/WS clients, or the pool.
If a strategy can't reach past `MarketView`, it can't depend on real
time or real network.

This walks every .py file in `src/phantom/strategy/` (and `src/phantom/signals/`
since signals are reachable from strategies) and asserts no forbidden
imports appear at module scope.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_MODULES: frozenset[str] = frozenset({
    "asyncio",
    "time",                       # use view.now instead
    "phantom.kalshi.rest",
    "phantom.kalshi.ws",
    "phantom.kalshi.pool",
    "phantom.kalshi.pool.pool",
    "phantom.kalshi.pool.conn",
    "phantom.clock",              # uses time + httpx — runtime-coupled
    "httpx",
    "websockets",
})

# Sub-packages whose modules must abide by the rule.
PROTECTED_PACKAGES = (
    "src/phantom/strategy",
    "src/phantom/signals",
)


def _collect_imports(path: Path) -> set[str]:
    """Return the set of fully-qualified module names imported at module scope."""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module is None:
                continue
            # Capture both the package and the full path.
            imports.add(node.module)
            for alias in node.names:
                imports.add(f"{node.module}.{alias.name}")
    return imports


def _all_python_files() -> list[Path]:
    files: list[Path] = []
    for pkg in PROTECTED_PACKAGES:
        for p in (REPO_ROOT / pkg).rglob("*.py"):
            if p.name.startswith("__") and p.name not in {"__init__.py"}:
                continue
            files.append(p)
    return files


@pytest.mark.parametrize("path", _all_python_files(), ids=lambda p: p.name)
def test_no_forbidden_imports_in_module(path: Path) -> None:
    """Each file in strategy/ and signals/ must not import forbidden modules."""
    imports = _collect_imports(path)
    violations = imports & FORBIDDEN_MODULES
    # Also check the prefix: e.g. importing `phantom.kalshi.pool.frame` is
    # allowed (frame.py is a pure data type), but `phantom.kalshi.pool`
    # (the package init that pulls in everything) is not.
    prefix_violations: set[str] = set()
    for imp in imports:
        for forbidden in FORBIDDEN_MODULES:
            if imp == forbidden:
                prefix_violations.add(imp)
                break
            # Match exact package, not prefix — `phantom.kalshi.pool.frame`
            # is OK because it's the leaf type module.
    assert not (violations | prefix_violations), (
        f"{path.relative_to(REPO_ROOT)} imports forbidden module(s): "
        f"{sorted(violations | prefix_violations)}"
    )


def test_at_least_one_protected_file_exists() -> None:
    """Sanity: the parametrize above should have something to test against."""
    files = _all_python_files()
    assert len(files) >= 5, f"Only found {len(files)} files; check PROTECTED_PACKAGES"


def test_forbidden_list_is_non_trivial() -> None:
    """If someone empties the FORBIDDEN list, this test ensures we notice."""
    assert "asyncio" in FORBIDDEN_MODULES
    assert "phantom.kalshi.rest" in FORBIDDEN_MODULES
    assert "httpx" in FORBIDDEN_MODULES
