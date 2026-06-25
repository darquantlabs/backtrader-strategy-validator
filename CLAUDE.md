# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`backtrader-strategy-validator` is a single-purpose static-analysis library: it parses Backtrader
strategy source code **as text** (stdlib `ast` only) and flags look-ahead bias and rule violations
*without ever importing or running `backtrader`*. This zero-runtime-dependency, no-execution design is
the central constraint — it exists so the validator can run safely inside a strategy-generation /
evolution loop (generate → validate → regenerate) before a candidate is ever backtested. Do not add a
`backtrader` dependency or any code that executes/imports the analyzed strategy.

Results are **heuristic, not a proof**: a clean result means "no known red flags", not "verified correct".

## Commands

```bash
pip install -e ".[dev]"          # install with dev tooling (pytest, pytest-cov, ruff, mypy)

pytest                            # run all tests
pytest tests/test_lookahead.py    # run one test file
pytest tests/test_scoring.py::test_no_issues_scores_zero   # run a single test
pytest --cov=bt_validator --cov-report=term-missing        # with coverage (as CI runs it)

ruff check .                      # lint (line-length 100)
mypy src                          # type-check
```

CI (`.github/workflows/ci.yml`) runs `ruff check .`, `mypy src`, then the coverage `pytest` on Python
3.9 / 3.11 / 3.13. Code must support Python 3.9+ (note `from __future__ import annotations` is used).

## Architecture

Effectively all logic lives in `src/bt_validator/detector.py` (~1600 lines); `__init__.py` only
re-exports the public API. Tests are grouped by category under `tests/`.

The pipeline, all driven from `LookAheadDetector.detect(code)`:

1. Parse `code` with `ast.parse`. A `SyntaxError` is swallowed and yields an empty issue list (callers
   treat unparseable code as "no issues found", not an error).
2. `LookAheadDetector` is an `ast.NodeVisitor`. The `visit_*` methods carry running context state —
   `current_method` (only patterns inside `next()` matter for many checks), `in_condition` (inside an
   `if`/`while` test), and `in_order_call` (inside an order method's arguments). Most false-positive
   avoidance depends on these flags, so preserve the save/restore pattern when editing visitors.
3. Some detections need the whole tree and run as post-visit passes: SL/TP-before-order sequencing,
   data-feed-limit scan, and position-management analysis (which uses a nested `OrderCallVisitor` to
   track position-guard nesting depth).

### Four detection categories (`DetectionCategory`)

`LOOKAHEAD`, `DATA_FEED`, `POSITION_MANAGEMENT`, `ORDER_ROUTING`. The constructor takes a `categories`
list (default: all); `detect(code, categories=...)` can override per call. `_add_issue` silently drops
any issue whose category is not enabled, so checks may run unconditionally and still be filtered.

Key domain rule encoded throughout: **only `data0` is tradable**. `data1`, `data2` are read-only
higher-timeframe / context feeds — routing an order to them (`ORDER_ON_NON_DATA0`) is a critical error,
and `close[0]` on them is look-ahead (the higher-TF bar may not have closed). More than 3 feeds
(`data3`+) violates `DATA_FEED_LIMIT_EXCEEDED`.

### Three related enums — keep them in sync

When adding a new check you almost always touch all of these in `detector.py`:

- `BiasType` — the specific issue identifier (the stable string in `get_validation_summary`).
- `SEVERITY_WEIGHTS: Dict[BiasType, float]` — per-type weight (1.0 critical → 0.1 minor). A `BiasType`
  missing here defaults to weight `0.5` in scoring.
- `_BIAS_TYPE_CATEGORY_MAP: Dict[BiasType, DetectionCategory]` — maps the type to its category. A
  `BiasType` missing here defaults to `LOOKAHEAD` (via `LookAheadIssue.category`), which also means it
  can never be filtered out by category selection — so always add the mapping.

`Severity` (`ERROR`/`WARNING`/`INFO`) is separate from weight: it supplies a multiplier in scoring
(1.0 / 0.7 / 0.3).

### Scoring

`calculate_severity_score()` = Σ(`weight × severity_modifier`), then a mild multi-issue penalty
`× (1 + 0.1·(count−1))` (the *first* issue does not scale), capped at `1.0`. `is_acceptable(threshold)`
is strict `score < threshold` (default threshold `DEFAULT_ACCEPTABLE_THRESHOLD = 0.5`).
`get_blocking_issues()` returns all ERRORs plus WARNINGs whose weight ≥ 0.5.

### Public API surface

Two layers, both re-exported from `bt_validator`:

- **Class**: `LookAheadDetector(...).detect(code)` → `List[LookAheadIssue]`, plus `calculate_severity_score`,
  `is_acceptable`, `get_severity_breakdown`, `get_blocking_issues`.
- **Helpers**: `get_validation_summary(code)` (returns the full dict — the main entry point), plus
  thin wrappers `is_strategy_acceptable`, `get_severity_score`, `has_any_validation_errors`, and
  per-category `has_*`/`get_*` functions. `format_issues_for_llm(issues)` renders findings as plain
  text to feed back into an LLM prompt (the generate→validate→regenerate use case).

The `has_lookahead_bias` / `get_lookahead_issues` helpers are scoped to the `LOOKAHEAD` category only,
for backward compatibility — don't "fix" them to span all categories.

## Conventions

- Heuristics are intentionally conservative and documented inline (e.g. `_is_indicator_call` treats any
  capitalized `self.Xxx()` as an indicator and may false-positive; this only gates advisory warnings).
- When adding a detection, add a test in the matching `tests/test_*.py` using the same pattern as
  existing tests: an inline `class S(bt.Strategy)` code string asserting the expected `BiasType` /
  `Severity` appears. Update `CHANGELOG.md` (Keep a Changelog format, SemVer).
