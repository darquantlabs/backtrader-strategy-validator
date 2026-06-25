# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-06-24

### Added
- Initial release of the AST-based Backtrader strategy validator.
- Four detection categories: look-ahead bias, data-feed limits, position
  management, and order routing.
- Severity scoring (`calculate_severity_score`, `is_acceptable`,
  `get_severity_breakdown`, `get_blocking_issues`).
- High-level helpers: `get_validation_summary`, `is_strategy_acceptable`,
  `get_severity_score`, `has_any_validation_errors`, and per-category helpers.
- `format_issues_for_llm` for feeding findings back into an LLM prompt.
- `src/` package layout, test suite, and CI matrix (Python 3.9 / 3.11 / 3.13).

### Changed
- Extracted from a standalone `lookahead_detector.py` module into the
  `bt_validator` package.
- Replaced builtin `any` with `typing.Any` in internal type hints.
- Removed dead code (`SAFE_LINES`, commented-out bracket-order handling) and
  corrected the `calculate_severity_score` docstring.
