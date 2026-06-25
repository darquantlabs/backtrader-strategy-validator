"""
Strategy Validation Module for Backtrader Strategies

Detects multiple classes of strategy issues:

1. Look-ahead bias:
   - Future bar index access (positive indices like [1], [2])
   - Intrabar high/low usage in decision logic within next()
   - Improper limit order price specifications using current bar data
   - Bracket order usage
   - SL/TP assignment before order execution
   - SL/TP checks using current bar instead of previous bar
   - Indicators that use high/low (ATR, Stochastic, etc.)
   - Open[0] usage for limit orders

2. Data feed validation:
   - Max 3 data feeds (data0, data1, data2)

3. Position management:
   - Simultaneous long/short detection
   - Missing position guard warnings

4. Order routing:
   - Orders (buy/sell/close/order_target_*) must operate ONLY on data0.
     data1, data2, ... are read-only context feeds (higher-timeframe
     filters, trend, etc.). Passing data=self.data1 (or data=self.datas[1],
     etc.) to any order method is forbidden and treated as a CRITICAL error.

Usage:
    from bt_validator import LookAheadDetector

    detector = LookAheadDetector()
    issues = detector.detect(strategy_code)

    if issues:
        for issue in issues:
            print(f"{issue.severity}: {issue.message} at line {issue.line}")

    # Category-specific detection
    from bt_validator import DetectionCategory
    detector = LookAheadDetector(categories=[DetectionCategory.DATA_FEED])
    issues = detector.detect(strategy_code)
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import Enum
from typing import Any, List, Optional, Tuple, Set, Dict


class DetectionCategory(Enum):
    """Categories of validations that can be enabled/disabled."""
    LOOKAHEAD = "lookahead"
    DATA_FEED = "data_feed"
    POSITION_MANAGEMENT = "position_management"
    ORDER_ROUTING = "order_routing"


class BiasType(Enum):
    """Types of issues that can be detected in strategy code."""
    # Look-ahead bias (existing)
    FUTURE_INDEX = "future_index"
    INTRABAR_EXTREME = "intrabar_extreme"
    IMPROPER_LIMIT_PRICE = "improper_limit_price"
    VARIABLE_INDEX = "variable_index"
    BRACKET_ORDER = "bracket_order"
    SLTP_BEFORE_FILL = "sltp_before_fill"
    SLTP_CHECK_CURRENT_BAR = "sltp_check_current_bar"
    INDICATOR_INTRABAR = "indicator_intrabar"
    OPEN_CURRENT_BAR = "open_current_bar"
    HIGHER_TF_CLOSE_ZERO = "higher_tf_close_zero"  # close[0] on data1/data2 = lookahead
    ENTRY_PRICE_LOOKAHEAD = "entry_price_lookahead"  # entry_price set in next()

    # NEW: Extended look-ahead detection
    LINES_POSITIVE_INDEX = "lines_positive_index"  # self.data.lines.close[1]
    CROSS_FEED_LOOKAHEAD = "cross_feed_lookahead"  # data1[0] used in data0 decision
    LOOKBACK_ZERO = "lookback_zero"  #=0
    MULTI_TIMEFRAME_LOOKAHEAD = "multi_timeframe_lookahead"  # data1[data0_idx] pattern
    REPLAYDATE_USAGE = "replaydate_usage"  # Cerebro replaydate
    TRADENAME_USAGE = "tradename_usage"  # Cerebro tradename

    # Data feed validation (new)
    DATA_FEED_LIMIT_EXCEEDED = "data_feed_limit_exceeded"

    # Position management validation (new)
    SIMULTANEOUS_LONG_SHORT = "simultaneous_long_short"
    MISSING_POSITION_CHECK = "missing_position_check"

    # Order routing validation (new)
    ORDER_ON_NON_DATA0 = "order_on_non_data0"  # order sent to data1/data2/...


# Severity weights for scoring - maps BiasType to numeric weight
# Higher weight = more severe = higher penalty
SEVERITY_WEIGHTS: Dict[BiasType, float] = {
    # CRITICAL look-ahead issues (weight: 1.0)
    BiasType.FUTURE_INDEX: 1.0,
    BiasType.CROSS_FEED_LOOKAHEAD: 1.0,
    BiasType.LINES_POSITIVE_INDEX: 1.0,
    BiasType.MULTI_TIMEFRAME_LOOKAHEAD: 1.0,
    BiasType.REPLAYDATE_USAGE: 1.0,
    BiasType.TRADENAME_USAGE: 1.0,
    BiasType.ENTRY_PRICE_LOOKAHEAD: 1.0,
    BiasType.SLTP_BEFORE_FILL: 1.0,
    BiasType.ORDER_ON_NON_DATA0: 1.0,
    BiasType.IMPROPER_LIMIT_PRICE: 0.8,

    # HIGH severity issues (weight: 0.7)
    BiasType.INDICATOR_INTRABAR: 0.7,
    BiasType.LOOKBACK_ZERO: 0.7,
    BiasType.INTRABAR_EXTREME: 0.7,
    BiasType.HIGHER_TF_CLOSE_ZERO: 0.7,

    # MEDIUM severity issues (weight: 0.4)
    BiasType.SLTP_CHECK_CURRENT_BAR: 0.4,
    BiasType.VARIABLE_INDEX: 0.4,
    BiasType.BRACKET_ORDER: 0.4,

    # LOW/WARNING severity issues (weight: 0.2)
    BiasType.OPEN_CURRENT_BAR: 0.2,
    BiasType.DATA_FEED_LIMIT_EXCEEDED: 0.2,
    BiasType.SIMULTANEOUS_LONG_SHORT: 0.2,
    BiasType.MISSING_POSITION_CHECK: 0.1,
}

# Default threshold for is_acceptable() - strategy must score below this
DEFAULT_ACCEPTABLE_THRESHOLD = 0.5


# Mapping from BiasType to DetectionCategory
_BIAS_TYPE_CATEGORY_MAP: Dict[BiasType, DetectionCategory] = {
    # Look-ahead bias types
    BiasType.FUTURE_INDEX: DetectionCategory.LOOKAHEAD,
    BiasType.INTRABAR_EXTREME: DetectionCategory.LOOKAHEAD,
    BiasType.IMPROPER_LIMIT_PRICE: DetectionCategory.LOOKAHEAD,
    BiasType.VARIABLE_INDEX: DetectionCategory.LOOKAHEAD,
    BiasType.BRACKET_ORDER: DetectionCategory.LOOKAHEAD,
    BiasType.SLTP_BEFORE_FILL: DetectionCategory.LOOKAHEAD,
    BiasType.SLTP_CHECK_CURRENT_BAR: DetectionCategory.LOOKAHEAD,
    BiasType.INDICATOR_INTRABAR: DetectionCategory.LOOKAHEAD,
    BiasType.OPEN_CURRENT_BAR: DetectionCategory.LOOKAHEAD,
    BiasType.HIGHER_TF_CLOSE_ZERO: DetectionCategory.LOOKAHEAD,
    BiasType.ENTRY_PRICE_LOOKAHEAD: DetectionCategory.LOOKAHEAD,
    # Data feed types
    BiasType.DATA_FEED_LIMIT_EXCEEDED: DetectionCategory.DATA_FEED,
    # Position management types
    BiasType.SIMULTANEOUS_LONG_SHORT: DetectionCategory.POSITION_MANAGEMENT,
    BiasType.MISSING_POSITION_CHECK: DetectionCategory.POSITION_MANAGEMENT,
    # Order routing types
    BiasType.ORDER_ON_NON_DATA0: DetectionCategory.ORDER_ROUTING,
}


class Severity(Enum):
    """Severity levels for detected issues."""
    ERROR = "error"      # Definite look-ahead bias
    WARNING = "warning"  # Potential look-ahead bias (needs human review)
    INFO = "info"        # Informational (suspicious but may be valid)


@dataclass
class LookAheadIssue:
    """Represents a detected strategy validation issue."""
    bias_type: BiasType
    severity: Severity
    message: str
    line: int
    column: int
    code_snippet: str
    suggestion: str

    @property
    def category(self) -> DetectionCategory:
        """Get the detection category for this issue type."""
        return _BIAS_TYPE_CATEGORY_MAP.get(self.bias_type, DetectionCategory.LOOKAHEAD)


class LookAheadDetector(ast.NodeVisitor):
    """
    AST-based detector for strategy validation issues in Backtrader strategies.

    Analyzes strategy code to find patterns that would not work in live trading
    due to using information that is not available at decision time, or patterns
    that violate platform constraints.

    Detection categories:
    - LOOKAHEAD: Look-ahead bias issues (future data access, intrabar extremes)
    - DATA_FEED: Data feed limit violations (max 3 feeds)
    - POSITION_MANAGEMENT: Position management issues (simultaneous long/short)
    """

    # Data line names that could indicate high/low access
    EXTREME_LINES = {'high', 'low'}

    # Methods that indicate we're in decision-making context
    ORDER_METHODS = {'buy', 'sell', 'buy_bracket', 'sell_bracket', 'close', 'order_target_size',
                     'order_target_value', 'order_target_percent'}

    # Entry order methods (subset that actually opens positions)
    ENTRY_ORDER_METHODS = {'buy', 'sell', 'buy_bracket', 'sell_bracket'}

    # Indicators that internally use high/low
    HIGHLOW_INDICATORS = {'atr', 'truerange', 'stochastic', 'stochasticfast',
                          'stochasticslow', 'williamsr', 'ultimateoscillator',
                          'averagetruerange', 'natr', 'atrp'}

    # Common SL/TP variable names
    SLTP_NAMES = {'stop_loss', 'stoploss', 'stop_price', 'stopprice',
                  'take_profit', 'takeprofit', 'tp_price', 'sl_price',
                  'stop', 'tp', 'sl', 'target_price', 'exit_price'}

    # Maximum allowed data feeds (data0, data1, data2)
    MAX_DATA_FEEDS = 3

    def __init__(self, categories: Optional[List[DetectionCategory]] = None):
        """
        Initialize detector.

        Args:
            categories: List of detection categories to enable.
                       If None, all categories are enabled.
        """
        self.enabled_categories: Set[DetectionCategory] = (
            set(categories) if categories else set(DetectionCategory)
        )
        self.issues: List[LookAheadIssue] = []
        self.source_lines: List[str] = []
        self.current_method: Optional[str] = None
        self.in_condition: bool = False
        self.in_order_call: bool = False
        self.sltp_assignments: List[Tuple[int, str]] = []  # (line, var_name)
        self.order_lines: List[int] = []
        # For position management detection
        self.order_calls_in_next: List[Dict] = []  # Track order calls with context
        self._ast_tree: Optional[ast.AST] = None
        self._has_executed_price_in_notify: bool = False  # notify_order uses order.executed.price

    @staticmethod
    def _check_notify_order_uses_executed_price(code: str) -> bool:
        """Check if notify_order method properly captures order.executed.price."""
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'notify_order':
                # Search for order.executed.price or executed.price in the method body
                for child in ast.walk(node):
                    if isinstance(child, ast.Attribute) and child.attr == 'price':
                        if isinstance(child.value, ast.Attribute) and child.value.attr == 'executed':
                            return True
        return False

    def detect(self, code: str,
               categories: Optional[List[DetectionCategory]] = None) -> List[LookAheadIssue]:
        """
        Analyze strategy code for validation issues.

        Args:
            code: Python source code of a Backtrader strategy
            categories: Override enabled categories for this detection.
                       If None, uses categories from constructor.

        Returns:
            List of detected strategy validation issues
        """
        # Allow per-call category override
        if categories is not None:
            self.enabled_categories = set(categories)

        self.issues = []
        self.source_lines = code.split('\n')
        self.sltp_assignments = []
        self.order_lines = []
        self.order_calls_in_next = []
        self._ast_tree = None
        self._has_executed_price_in_notify = self._check_notify_order_uses_executed_price(code)

        try:
            tree = ast.parse(code)
            self._ast_tree = tree
            self.visit(tree)

            # Post-visit analysis for look-ahead bias
            if DetectionCategory.LOOKAHEAD in self.enabled_categories:
                self._check_sltp_order_sequence()

            # Data feed limit detection (check all nodes for self.data3, etc.)
            if DetectionCategory.DATA_FEED in self.enabled_categories:
                self._check_all_data_feed_references(tree)

            # Position management detection (requires full AST analysis)
            if DetectionCategory.POSITION_MANAGEMENT in self.enabled_categories:
                self._detect_position_management_issues()

        except SyntaxError:
            pass

        return self.issues

    def visit_FunctionDef(self, node: ast.FunctionDef):
        """Track which method we're currently analyzing."""
        old_method = self.current_method
        self.current_method = node.name
        self.generic_visit(node)
        self.current_method = old_method

    def visit_If(self, node: ast.If):
        """Track when we're inside a conditional (decision point)."""
        if self.current_method == 'next':
            old_in_condition = self.in_condition
            self.in_condition = True
            self.visit(node.test)
            self.in_condition = old_in_condition

            for child in node.body + node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_While(self, node: ast.While):
        """Track when we're inside a while loop condition."""
        if self.current_method == 'next':
            old_in_condition = self.in_condition
            self.in_condition = True
            self.visit(node.test)
            self.in_condition = old_in_condition

            for child in node.body + node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign):
        """Detect SL/TP assignments and entry_price in next() before order calls."""
        if self.current_method == 'next':
            for target in node.targets:
                if isinstance(target, ast.Attribute):
                    if isinstance(target.value, ast.Name) and target.value.id == 'self':
                        var_name = target.attr.lower()

                        # Check for SL/TP assignments
                        if any(sltp in var_name for sltp in self.SLTP_NAMES):
                            self.sltp_assignments.append((node.lineno, target.attr))

                        # Check for entry_price assignment in next()
                        if var_name == 'entry_price':
                            # Skip None assignments — just a reset, not bias
                            is_none = (
                                isinstance(node.value, ast.Constant) and node.value.value is None
                            )
                            if not is_none:
                                if self._has_executed_price_in_notify:
                                    # notify_order captures real fill price;
                                    # this fallback is minor (practically unreachable)
                                    self._add_issue(
                                        BiasType.ENTRY_PRICE_LOOKAHEAD,
                                        Severity.INFO,
                                        "entry_price fallback in next() uses current bar price, "
                                        "but notify_order correctly uses order.executed.price.",
                                        node.lineno,
                                        node.col_offset,
                                        "Consider removing this fallback — "
                                        "notify_order already sets the correct fill price."
                                    )
                                else:
                                    # No executed.price capture — real bias
                                    self._add_issue(
                                        BiasType.ENTRY_PRICE_LOOKAHEAD,
                                        Severity.ERROR,
                                        "entry_price set in next() using current bar price. "
                                        "In live trading, fill price is unknown until order executes.",
                                        node.lineno,
                                        node.col_offset,
                                        "Remove entry_price assignment from next(). "
                                        "Use order.executed.price in notify_order() instead."
                                    )

        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        """Detect order calls, bracket orders, indicator issues, and check their price arguments."""
        # Check for indicator calls (bt.indicators.XXX or self.indicators.XXX)
        is_indicator_call = self._is_indicator_call(node)

        if isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == 'self':
                method_name = node.func.attr

                # Track order calls for SL/TP sequence checking
                if method_name in self.ORDER_METHODS:
                    self.order_lines.append(node.lineno)

                    # Orders must operate ONLY on data0 (see ORDER_ROUTING).
                    self._check_order_data_feed(node, method_name)

                    old_in_order = self.in_order_call
                    self.in_order_call = True

                    # Check price= and related keyword arguments
                    for keyword in node.keywords:
                        if keyword.arg in ('price', 'plimit', 'stopprice', 'pricelimit'):
                            self._check_price_argument(keyword.value, node.lineno)

                    self.in_order_call = old_in_order

        # NEW: Check for indicator lookback issues (for both bt.indicators.XXX and self.XXX patterns)
        if is_indicator_call:
            self._check_indicator_lookback(node)

        self.generic_visit(node)

    def _is_indicator_call(self, node: ast.Call) -> bool:
        """Check if a call is a Backtrader indicator call (bt.indicators.XXX or self.XXX).

        Note: this is a heuristic. Besides the explicit ``bt.indicators.XXX`` /
        ``self.indicators.XXX`` patterns, any capitalized ``self.Xxx()`` call is
        treated as an indicator, so unrelated capitalized helpers may yield
        false positives. Used only to gate lookback warnings, which are advisory.
        """
        func = node.func

        # Pattern 1: bt.indicators.XXX / self.indicators.XXX
        # Walk the attribute chain looking for an 'indicators' segment, then
        # check that the chain bottoms out at the 'self' or 'bt' name.
        current = func
        seen_indicators = False

        while isinstance(current, ast.Attribute):
            if current.attr == 'indicators':
                seen_indicators = True
            current = current.value

        # Check if we found bt.indicators or self.indicators pattern
        if seen_indicators and isinstance(current, ast.Name):
            # self.indicators or bt.indicators
            if current.id in ('self', 'bt'):
                return True

        # Also check for self.XXX pattern where XXX might be an indicator (heuristic)
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id == 'self':
                # Heuristic: capitalized name suggests indicator class
                method_name = func.attr
                if method_name[0].isupper() and len(method_name) > 2:
                    return True

        return False

    def _check_indicator_lookback(self, node: ast.Call):
        """Check indicator calls for lookback=0 or lookback=1 (effectively no lookback)."""
        for keyword in node.keywords:
            if keyword.arg in ('lookback', 'period', 'fast', 'slow', 'p'):
                # Check if the value is a constant
                if isinstance(keyword.value, ast.Constant):
                    value = keyword.value.value
                    # lookback=0 or lookback=1 means no historical lookback
                    if isinstance(value, int) and value <= 1:
                        self._add_issue(
                            BiasType.LOOKBACK_ZERO,
                            Severity.WARNING,
                            f"Indicator parameter '{keyword.arg}={value}' is too small. "
                            f"This provides minimal historical data for calculation.",
                            node.lineno,
                            node.col_offset,
                            f"Use a larger value (e.g., {keyword.arg}=14 or higher) "
                            "for meaningful indicator calculations"
                        )

    def _check_order_data_feed(self, node: ast.Call, method_name: str):
        """
        Flag orders routed to a feed other than data0.

        data0 is the only tradable instrument; data1, data2, ... are
        read-only context feeds (higher-timeframe filters, trend, etc.).
        Any order method receiving ``data=self.data1`` (or
        ``self.datas[1]``, etc.) — whether as the ``data=`` keyword or as
        the first positional argument — is a CRITICAL error. The strategy
        must die (weight 1.0, ERROR severity).

        Backtrader's order methods (buy/sell/close/order_target_*) all take
        ``data`` as their first positional parameter, so both call styles
        are covered.
        """
        # The data feed target is the data= keyword, or the first
        # positional argument when no keyword is given.
        target = node.args[0] if node.args else None
        for keyword in node.keywords:
            if keyword.arg == 'data':
                target = keyword.value
                break

        if target is None:
            return

        resolved = self._resolve_order_feed_target(target)
        if resolved is None:
            return

        label, idx = resolved
        self._add_issue(
            BiasType.ORDER_ON_NON_DATA0,
            Severity.ERROR,
            f"Order '{method_name}()' routed to '{label}' (data{idx}). "
            f"Only data0 is tradable; data1, data2, ... are read-only "
            f"context feeds and must never receive orders.",
            node.lineno,
            node.col_offset,
            "Drop the data argument so the order targets data0 (the "
            "default), or pass data=self.data0 explicitly."
        )

    def _resolve_order_feed_target(self, node: ast.AST) -> Optional[Tuple[str, int]]:
        """
        Resolve the data feed an order's data argument points to.

        Returns (label, index) when the target is a non-data0 feed
        (data1, data2, ... or datas[1], datas[2], ...). Returns None when
        the target is data0 / self.data (allowed) or cannot be statically
        resolved (e.g. data=self.getdatabyname(...) or a local variable).
        """
        # Pattern: self.data / self.data0 / self.data1 / self.data2 ...
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == 'self':
                attr = node.attr
                if attr in ('data', 'data0'):
                    return None  # data0 — the only tradable feed
                if attr.startswith('data') and attr != 'datas':
                    suffix = attr[4:]
                    if suffix.isdigit() and int(suffix) > 0:
                        return (f'self.{attr}', int(suffix))
            return None

        # Pattern: self.datas[0] / self.datas[1] / self.datas[2] ...
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Attribute) and node.value.attr == 'datas':
                if isinstance(node.value.value, ast.Name) and node.value.value.id == 'self':
                    if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
                        idx = node.slice.value
                        if idx > 0:
                            return (f'self.datas[{idx}]', idx)
            return None

        return None

    def visit_Compare(self, node: ast.Compare):
        """Detect SL/TP checks using current bar data."""
        if self.current_method == 'next' and self.in_condition:
            # Check both sides of comparison for SL/TP check pattern
            self._check_sltp_comparison(node)

        self.generic_visit(node)

    def _check_sltp_comparison(self, node: ast.Compare):
        """Check if a comparison is checking SL/TP against current bar data."""
        # Look for patterns like: self.data.low[0] <= self.stop_loss
        comparators = [node.left] + list(node.comparators)

        has_sltp_var = False
        has_current_bar_extreme = False
        extreme_line = None

        for comp in comparators:
            # Check for SL/TP variable
            if isinstance(comp, ast.Attribute):
                if isinstance(comp.value, ast.Name) and comp.value.id == 'self':
                    if any(sltp in comp.attr.lower() for sltp in self.SLTP_NAMES):
                        has_sltp_var = True

            # Check for current bar extreme access
            if isinstance(comp, ast.Subscript):
                access_info = self._parse_data_access(comp)
                if access_info:
                    line_name, index_value, _ = access_info
                    if line_name in self.EXTREME_LINES and index_value == 0:
                        has_current_bar_extreme = True
                        extreme_line = line_name

        if has_sltp_var and has_current_bar_extreme:
            self._add_issue(
                BiasType.SLTP_CHECK_CURRENT_BAR,
                Severity.WARNING,
                f"SL/TP check uses current bar's {extreme_line}[0]. "
                f"Cannot know if current bar hit SL/TP until bar closes.",
                node.lineno,
                node.col_offset,
                f"Use {extreme_line}[-1] to check if PREVIOUS bar hit SL/TP"
            )

    def _check_sltp_order_sequence(self):
        """Check if SL/TP is set before order in next() method."""
        for sltp_line, var_name in self.sltp_assignments:
            # Find order calls that come AFTER this SL/TP assignment
            orders_after = [ol for ol in self.order_lines if ol > sltp_line]

            if orders_after:
                # SL/TP set before order - this is suspicious but might be intentional
                # for the NEXT order, so just INFO level
                pass
            else:
                # SL/TP set but no order after it in next() - check if order is before
                orders_before = [ol for ol in self.order_lines if ol < sltp_line]
                if not orders_before:
                    # SL/TP set without corresponding order - could be set in next()
                    # before order, which is wrong
                    for order_line in self.order_lines:
                        if order_line < sltp_line:
                            continue
                        # Found order after SL/TP - this is wrong pattern
                        self._add_issue(
                            BiasType.SLTP_BEFORE_FILL,
                            Severity.WARNING,
                            f"'{var_name}' set at line {sltp_line} before order "
                            f"execution. SL/TP should be set in notify_order() "
                            f"after knowing the actual fill price.",
                            sltp_line,
                            0,
                            "Move SL/TP calculation to notify_order() method "
                            "using order.executed.price"
                        )
                        break

    def visit_Subscript(self, node: ast.Subscript):
        """
        Detect data access patterns with indices.
        """
        # Check for data feed limit (self.datas[3], self.datas[4], etc.)
        if DetectionCategory.DATA_FEED in self.enabled_categories:
            self._detect_data_feed_limit_exceeded(node)

        # NEW: Check for self.data.lines pattern (self.data.lines.close[1])
        self._detect_lines_access(node)

        access_info = self._parse_data_access(node)

        if access_info:
            line_name, index_value, is_variable_index = access_info

            # Type 1: Future index access (positive integer)
            if isinstance(index_value, int) and index_value > 0:
                self._add_issue(
                    BiasType.FUTURE_INDEX,
                    Severity.ERROR,
                    f"Future data access detected: accessing bar [{index_value}] "
                    f"which is {index_value} bar(s) in the future",
                    node.lineno,
                    node.col_offset,
                    f"Change [{index_value}] to [0] for current bar or "
                    f"[-{index_value}] for {index_value} bar(s) ago"
                )

            # Type 2: Variable index (could be positive at runtime)
            elif is_variable_index:
                self._add_issue(
                    BiasType.VARIABLE_INDEX,
                    Severity.WARNING,
                    "Variable index detected in data access. "
                    "Ensure this variable is never positive at runtime.",
                    node.lineno,
                    node.col_offset,
                    "Use explicit negative indices like [-1], [-2] or ensure "
                    "variable is always <= 0"
                )

            # Type 3: Intrabar high/low access in decision context
            elif (self.current_method == 'next' and
                  self.in_condition and
                  line_name in self.EXTREME_LINES and
                  index_value == 0):
                self._add_issue(
                    BiasType.INTRABAR_EXTREME,
                    Severity.WARNING,
                    f"Current bar {line_name}[0] used in condition. "
                    f"The {line_name} of bar [0] is not known until the bar closes.",
                    node.lineno,
                    node.col_offset,
                    f"Use {line_name}[-1] (previous bar) instead, or ensure this "
                    f"check happens after the bar is complete"
                )

            # Type 4: Intrabar extreme in order price
            elif (self.in_order_call and
                  line_name in self.EXTREME_LINES and
                  index_value == 0):
                self._add_issue(
                    BiasType.IMPROPER_LIMIT_PRICE,
                    Severity.ERROR,
                    f"Current bar {line_name}[0] used as order price. "
                    f"Cannot set limit order at current bar's {line_name}.",
                    node.lineno,
                    node.col_offset,
                    f"Use {line_name}[-1] (previous bar) or use market order"
                )

            # Type 5: open[0] in order price (suspicious)
            elif (self.in_order_call and
                  line_name == 'open' and
                  index_value == 0):
                self._add_issue(
                    BiasType.OPEN_CURRENT_BAR,
                    Severity.WARNING,
                    "Current bar open[0] used as order price. "
                    "The bar has already opened - cannot execute at this price.",
                    node.lineno,
                    node.col_offset,
                    "Use market order or open[-1] (previous bar's open)"
                )

            # Type 6: Higher timeframe close[0] - lookahead bias!
            # When trading on a lower timeframe (e.g., 30m), using close[0] on
            # a higher timeframe (e.g., daily) is lookahead because the daily
            # bar may not have closed yet
            elif (self.current_method == 'next' and
                  line_name == 'close' and
                  index_value == 0):
                feed_name = self._get_data_feed_name(node)
                if feed_name and feed_name not in ('data', 'data0'):
                    # data1, data2, etc. are higher timeframes
                    self._add_issue(
                        BiasType.HIGHER_TF_CLOSE_ZERO,
                        Severity.WARNING,
                        f"close[0] used on higher timeframe '{feed_name}'. "
                        f"The {feed_name} bar may not have closed yet when "
                        f"next() is called on the lower timeframe.",
                        node.lineno,
                        node.col_offset,
                        f"Use {feed_name}.close[-1] (previous {feed_name} bar) instead"
                    )

        # Check for indicator access with current bar that uses high/low
        self._check_indicator_access(node)

        self.generic_visit(node)

    def _check_indicator_access(self, node: ast.Subscript):
        """Check for indicators that use high/low being accessed at [0]."""
        if not (self.current_method == 'next' and self.in_condition):
            return

        # Pattern: self.atr[0], self.stochastic[0], etc.
        if isinstance(node.value, ast.Attribute):
            if isinstance(node.value.value, ast.Name) and node.value.value.id == 'self':
                indicator_name = node.value.attr.lower()

                if indicator_name in self.HIGHLOW_INDICATORS:
                    index_value, _ = self._get_index_value(node.slice)
                    if index_value == 0:
                        self._add_issue(
                            BiasType.INDICATOR_INTRABAR,
                            Severity.INFO,
                            f"Indicator '{node.value.attr}[0]' uses high/low internally. "
                            f"Its [0] value includes current bar's unknown extremes.",
                            node.lineno,
                            node.col_offset,
                            f"Consider using {node.value.attr}[-1] for more realistic results"
                        )

    def _parse_data_access(self, node: ast.Subscript) -> Optional[Tuple[str, Any, bool]]:
        """
        Parse a subscript node to determine if it's a data line access.

        Returns:
            Tuple of (line_name, index_value, is_variable_index) or None
        """
        if isinstance(node.value, ast.Attribute):
            line_name = node.value.attr

            if self._is_data_access(node.value.value):
                index_value, is_variable = self._get_index_value(node.slice)
                return (line_name, index_value, is_variable)

            if isinstance(node.value.value, ast.Attribute):
                if self._is_data_access(node.value.value):
                    index_value, is_variable = self._get_index_value(node.slice)
                    return (line_name, index_value, is_variable)

        return None

    def _is_data_access(self, node: ast.AST) -> bool:
        """Check if a node represents data feed access."""
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == 'self':
                return node.attr.startswith('data')
        elif isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Attribute):
                return self._is_data_access(node.value)
        return False

    def _get_data_feed_name(self, node: ast.Subscript) -> Optional[str]:
        """Extract data feed name (data0, data1, data2) from a subscript node.

        Returns 'data0', 'data1', 'data2', etc. or None if not a data access.

        For self.data2.close[0]:
        - node.value = Attribute(attr='close', value=Attribute(attr='data2', value=Name(id='self')))
        - We need to get 'data2' which is node.value.value.attr
        """
        # Pattern 1: self.data0.close[0], self.data1.close[0], self.data2.close[0]
        # node.value is Attribute(attr='close', value=Attribute(attr='dataX', value=Name(id='self')))
        if isinstance(node.value, ast.Attribute):
            if isinstance(node.value.value, ast.Attribute):
                if isinstance(node.value.value.value, ast.Name):
                    if node.value.value.value.id == 'self':
                        # node.value.value.attr is 'data0', 'data1', 'data2', etc.
                        feed_attr = node.value.value.attr
                        if feed_attr.startswith('data'):
                            return feed_attr

        # Pattern 2: self.datas[0].close[0] -> node.value is self.datas[0] (Subscript)
        if isinstance(node.value, ast.Subscript):
            if isinstance(node.value.value, ast.Attribute):
                if node.value.value.attr == 'datas':
                    if isinstance(node.value.value.value, ast.Name):
                        if node.value.value.value.id == 'self':
                            # Get the index from datas[0]
                            if isinstance(node.value.slice, ast.Constant):
                                idx = node.value.slice.value
                                if isinstance(idx, int):
                                    return f'data{idx}'

        return None

    def _get_index_value(self, slice_node: ast.AST) -> Tuple[Any, bool]:
        """Extract index value from a slice node."""
        if isinstance(slice_node, ast.Constant):
            return (slice_node.value, False)

        if isinstance(slice_node, ast.UnaryOp):
            if isinstance(slice_node.op, ast.USub):
                if isinstance(slice_node.operand, ast.Constant):
                    operand_value = slice_node.operand.value
                    if isinstance(operand_value, (int, float)):
                        return (-operand_value, False)

        if isinstance(slice_node, ast.Name):
            return (slice_node.id, True)

        if isinstance(slice_node, ast.Attribute):
            return (ast.unparse(slice_node), True)

        if isinstance(slice_node, ast.BinOp):
            return (ast.unparse(slice_node), True)

        try:
            return (ast.unparse(slice_node), True)
        except Exception:
            return (str(slice_node), True)

    def _check_price_argument(self, node: ast.AST, line: int):
        """Check if a price argument uses current bar's high/low.

        Catches both explicit index access (self.data.low[0]) and implicit
        access (self.data.low) which defaults to [0] in Backtrader.
        """
        # Collect all Attribute nodes that are inside Subscripts (have explicit index)
        # These should not be flagged as implicit access
        attrs_with_explicit_index = set()
        for child in ast.walk(node):
            if isinstance(child, ast.Subscript):
                if isinstance(child.value, ast.Attribute):
                    attrs_with_explicit_index.add(id(child.value))

        for child in ast.walk(node):
            # Check explicit index: self.data.low[0]
            if isinstance(child, ast.Subscript):
                access_info = self._parse_data_access(child)
                if access_info:
                    line_name, index_value, _ = access_info
                    if line_name in self.EXTREME_LINES and index_value == 0:
                        self._add_issue(
                            BiasType.IMPROPER_LIMIT_PRICE,
                            Severity.ERROR,
                            f"Order price uses current bar's {line_name}[0]. "
                            f"This price is unknown when the order is placed.",
                            line,
                            child.col_offset,
                            f"Use {line_name}[-1] or calculate from known values"
                        )

            # Check implicit index: self.data.low (without []) - defaults to [0]
            elif isinstance(child, ast.Attribute):
                # Skip if this attribute is inside a subscript (has explicit index)
                if id(child) in attrs_with_explicit_index:
                    continue

                if child.attr in self.EXTREME_LINES:
                    # Check if this is self.data.high/low or self.datas[x].high/low
                    if self._is_implicit_data_line_access(child):
                        self._add_issue(
                            BiasType.IMPROPER_LIMIT_PRICE,
                            Severity.ERROR,
                            f"Order price uses current bar's {child.attr} (implicit [0]). "
                            f"This price is unknown when the order is placed.",
                            line,
                            child.col_offset,
                            f"Use {child.attr}[-1] or calculate from known values"
                        )
                # Also check 'open' without index
                elif child.attr == 'open':
                    if self._is_implicit_data_line_access(child):
                        self._add_issue(
                            BiasType.OPEN_CURRENT_BAR,
                            Severity.WARNING,
                            "Order price uses current bar's open (implicit [0]). "
                            "The bar has already opened - cannot execute at this price.",
                            line,
                            child.col_offset,
                            "Use market order or open[-1] (previous bar's open)"
                        )

    def _is_implicit_data_line_access(self, node: ast.Attribute) -> bool:
        """Check if an attribute is implicit data line access like self.data.low.

        Returns True for patterns like:
        - self.data.high / self.data.low / self.data.open
        - self.data0.high / self.data1.low
        - self.datas[0].high
        """
        # Pattern: self.data.low -> node.value should be self.data
        if isinstance(node.value, ast.Attribute):
            parent_attr = node.value
            if isinstance(parent_attr.value, ast.Name) and parent_attr.value.id == 'self':
                # self.data.low, self.data0.low, etc.
                return parent_attr.attr.startswith('data')
            # self.datas[0].low
            if isinstance(parent_attr.value, ast.Subscript):
                if isinstance(parent_attr.value.value, ast.Attribute):
                    inner = parent_attr.value.value
                    if isinstance(inner.value, ast.Name) and inner.value.id == 'self':
                        return inner.attr == 'datas'
        # Pattern: self.datas[0].low where parent is subscript
        if isinstance(node.value, ast.Subscript):
            subscript = node.value
            if isinstance(subscript.value, ast.Attribute):
                attr = subscript.value
                if isinstance(attr.value, ast.Name) and attr.value.id == 'self':
                    return attr.attr == 'datas'
        return False

    def _add_issue(self, bias_type: BiasType, severity: Severity,
                   message: str, line: int, column: int, suggestion: str):
        """Add an issue to the list, avoiding duplicates.

        Only adds if the issue's category is in enabled_categories.
        """
        # Check if category is enabled
        category = _BIAS_TYPE_CATEGORY_MAP.get(bias_type, DetectionCategory.LOOKAHEAD)
        if category not in self.enabled_categories:
            return

        code_snippet = ""
        if 0 < line <= len(self.source_lines):
            code_snippet = self.source_lines[line - 1].strip()

        for existing in self.issues:
            if existing.line == line and existing.message == message:
                return

        self.issues.append(LookAheadIssue(
            bias_type=bias_type,
            severity=severity,
            message=message,
            line=line,
            column=column,
            code_snippet=code_snippet,
            suggestion=suggestion
        ))

    # ========================================================================
    # Data Feed Limit Detection
    # ========================================================================

    def _check_all_data_feed_references(self, tree: ast.AST):
        """Walk entire AST to find data feed references beyond the limit."""
        for node in ast.walk(tree):
            # Check self.data3, self.data4, etc.
            if isinstance(node, ast.Attribute):
                if isinstance(node.value, ast.Name) and node.value.id == 'self':
                    attr = node.attr
                    if attr.startswith('data') and attr != 'datas':
                        suffix = attr[4:]  # Remove 'data'
                        if suffix.isdigit():
                            index = int(suffix)
                            if index >= self.MAX_DATA_FEEDS:
                                self._add_issue(
                                    BiasType.DATA_FEED_LIMIT_EXCEEDED,
                                    Severity.ERROR,
                                    f"Data feed 'self.{attr}' exceeds limit. "
                                    f"Only data0, data1, data2 are supported.",
                                    node.lineno,
                                    node.col_offset,
                                    "Use data0, data1, or data2. Restructure strategy "
                                    "if more feeds are needed."
                                )

    def _check_data_feed_limit(self, node: ast.AST) -> Optional[int]:
        """
        Check if node references a data feed beyond the limit.

        Returns the feed index if exceeded, None otherwise.
        """
        # Pattern 1: self.dataX where X >= MAX_DATA_FEEDS
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == 'self':
                attr = node.attr
                if attr.startswith('data') and attr != 'datas':
                    # Extract numeric suffix
                    suffix = attr[4:]  # Remove 'data'
                    if suffix.isdigit():
                        index = int(suffix)
                        if index >= self.MAX_DATA_FEEDS:
                            return index

        # Pattern 2: self.datas[X] where X >= MAX_DATA_FEEDS
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Attribute):
                if node.value.attr == 'datas':
                    if isinstance(node.value.value, ast.Name) and node.value.value.id == 'self':
                        # Get index value
                        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
                            if node.slice.value >= self.MAX_DATA_FEEDS:
                                return node.slice.value

        return None

    def _detect_data_feed_limit_exceeded(self, node: ast.Subscript):
        """Check for data feed access beyond the limit and add issue."""
        feed_index = self._check_data_feed_limit(node)
        if feed_index is not None:
            self._add_issue(
                BiasType.DATA_FEED_LIMIT_EXCEEDED,
                Severity.ERROR,
                f"Data feed index {feed_index} exceeds limit. "
                f"Only data0, data1, data2 are supported (max {self.MAX_DATA_FEEDS} feeds).",
                node.lineno,
                node.col_offset,
                "Use data0, data1, or data2. Restructure strategy if more feeds are needed."
            )

    def _detect_lines_access(self, node: ast.Subscript):
        """
        Detect self.data.lines.* access patterns.

        Pattern: self.data.lines.close[1] or self.data0.lines.high[-1]
        This is rare but represents potential look-ahead when accessing lines directly.
        """
        # Pattern: node.value is Attribute(attr='close', value=Attribute(attr='lines', ...))
        # We need to traverse: node -> value (Attribute) -> value (Attribute) -> check if .data
        if not isinstance(node, ast.Subscript):
            return

        # Get the attribute being accessed (e.g., 'close' in self.data.lines.close[1])
        if not isinstance(node.value, ast.Attribute):
            return

        accessed_line = node.value.attr  # e.g., 'close', 'high', 'low'

        # Check if this is accessed on .lines
        if not isinstance(node.value.value, ast.Attribute):
            return

        if node.value.value.attr != 'lines':
            return

        # Now check what's before .lines - should be self.data or self.data0, etc.
        if not isinstance(node.value.value.value, ast.Attribute):
            return

        data_attr = node.value.value.value  # e.g., Attribute(attr='data', value=Name(id='self'))

        if not isinstance(data_attr.value, ast.Name):
            return

        if data_attr.value.id != 'self':
            return

        # This is self.data.lines.close[X] or self.data0.lines.high[X]
        # Now check the index
        if isinstance(node.slice, ast.Constant):
            index_value = node.slice.value
            if isinstance(index_value, int) and index_value > 0:
                self._add_issue(
                    BiasType.LINES_POSITIVE_INDEX,
                    Severity.ERROR,
                    f"Future index access on self.data.lines.{accessed_line}[{index_value}]. "
                    f"Accessing bar [{index_value}] in the future via lines object.",
                    node.lineno,
                    node.col_offset,
                    f"Use [{index_value - 1}] for previous bar or [-1] for current bar"
                )

    # ========================================================================
    # Position Management Detection
    # ========================================================================

    def _detect_position_management_issues(self):
        """
        Analyze next() method for position management issues.

        Detects:
        1. buy() and sell() both called in next() without proper guards
        2. buy() and sell() in non-mutually-exclusive if branches
        3. Order calls without position guard
        """
        if not self._ast_tree:
            return

        # Find the next() method
        next_method = None
        for node in ast.walk(self._ast_tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'next':
                next_method = node
                break

        if not next_method:
            return

        # Collect all order calls in next() with their context
        order_calls = self._collect_order_calls(next_method)

        if not order_calls:
            return

        # Check for simultaneous long/short potential
        buy_calls = [c for c in order_calls if c['order_type'] == 'buy']
        sell_calls = [c for c in order_calls if c['order_type'] == 'sell']

        if buy_calls and sell_calls:
            # Both buy and sell exist in next() - check if properly guarded
            self._check_simultaneous_orders(buy_calls, sell_calls, next_method)

        # Check for missing position guards on entry orders
        for call in order_calls:
            if not call['has_position_guard']:
                self._add_issue(
                    BiasType.MISSING_POSITION_CHECK,
                    Severity.WARNING,
                    f"Order '{call['order_type']}()' at line {call['line']} has no position guard. "
                    f"Multiple orders may be placed unintentionally.",
                    call['line'],
                    call['column'],
                    "Add 'if not self.position:' guard before placing orders to prevent stacking."
                )

    def _collect_order_calls(self, func_node: ast.FunctionDef) -> List[Dict]:
        """Collect all order calls in a function with their context."""
        order_calls = []

        class OrderCallVisitor(ast.NodeVisitor):
            def __init__(self, detector):
                self.detector = detector
                self.position_guard_depth = 0

            def visit_If(self, node):
                # Check if this is a position guard
                is_position_guard = self._is_position_guard(node.test)

                if is_position_guard:
                    self.position_guard_depth += 1

                # Visit body
                for child in node.body:
                    self.visit(child)

                if is_position_guard:
                    self.position_guard_depth -= 1

                # Visit orelse (elif/else)
                for child in node.orelse:
                    self.visit(child)

            def visit_Call(self, node):
                if isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Name) and node.func.value.id == 'self':
                        method_name = node.func.attr
                        if method_name in self.detector.ENTRY_ORDER_METHODS:
                            order_calls.append({
                                'order_type': method_name,
                                'line': node.lineno,
                                'column': node.col_offset,
                                'has_position_guard': self.position_guard_depth > 0,
                            })
                self.generic_visit(node)

            def _is_position_guard(self, test_node) -> bool:
                """Check if the test is a position guard like 'not self.position'."""
                # Pattern: not self.position
                if isinstance(test_node, ast.UnaryOp) and isinstance(test_node.op, ast.Not):
                    operand = test_node.operand
                    if isinstance(operand, ast.Attribute):
                        if isinstance(operand.value, ast.Name) and operand.value.id == 'self':
                            if operand.attr == 'position':
                                return True
                # Pattern: self.position.size == 0 or similar
                if isinstance(test_node, ast.Compare):
                    left = test_node.left
                    if isinstance(left, ast.Attribute):
                        if isinstance(left.value, ast.Attribute):
                            if isinstance(left.value.value, ast.Name) and left.value.value.id == 'self':
                                if left.value.attr == 'position' and left.attr == 'size':
                                    return True
                return False

        visitor = OrderCallVisitor(self)
        for child in func_node.body:
            visitor.visit(child)

        return order_calls

    def _check_simultaneous_orders(self, buy_calls: List[Dict], sell_calls: List[Dict],
                                   next_method: ast.FunctionDef):
        """Check if buy and sell could execute simultaneously."""
        # Simple heuristic: if both buy and sell exist without position guards, warn
        unguarded_buys = [c for c in buy_calls if not c['has_position_guard']]
        unguarded_sells = [c for c in sell_calls if not c['has_position_guard']]

        if unguarded_buys and unguarded_sells:
            # Both unguarded buy and sell exist - this is a strong signal
            self._add_issue(
                BiasType.SIMULTANEOUS_LONG_SHORT,
                Severity.WARNING,
                "Both buy() and sell() found without position guards. "
                "This may cause simultaneous long/short positions which is not supported.",
                unguarded_buys[0]['line'],
                unguarded_buys[0]['column'],
                "Add 'if not self.position:' guards and use 'elif' to ensure mutually exclusive entry."
            )
            return

        # Check for non-exclusive if branches (if...if instead of if...elif)
        self._check_non_exclusive_branches(next_method, buy_calls, sell_calls)

    def _check_non_exclusive_branches(self, func_node: ast.FunctionDef,
                                      buy_calls: List[Dict], sell_calls: List[Dict]):
        """Check for buy/sell in non-mutually-exclusive if branches."""
        buy_lines = {c['line'] for c in buy_calls}
        sell_lines = {c['line'] for c in sell_calls}

        # Find consecutive if statements (not elif) that contain buy and sell
        prev_if = None
        prev_if_has_buy = False
        prev_if_has_sell = False

        for stmt in func_node.body:
            if isinstance(stmt, ast.If):
                # Check what orders are in this if's body
                current_has_buy = any(self._line_in_node(stmt, line) for line in buy_lines)
                current_has_sell = any(self._line_in_node(stmt, line) for line in sell_lines)

                # If previous was if (not elif connected) and has opposite order type
                if prev_if is not None:
                    if (prev_if_has_buy and current_has_sell) or (prev_if_has_sell and current_has_buy):
                        # Two consecutive ifs with buy in one and sell in other
                        self._add_issue(
                            BiasType.SIMULTANEOUS_LONG_SHORT,
                            Severity.WARNING,
                            "buy() and sell() in consecutive 'if' statements (not 'elif'). "
                            "Both conditions could be true in the same bar.",
                            stmt.lineno,
                            stmt.col_offset,
                            "Use 'elif' instead of 'if' to make conditions mutually exclusive, "
                            "or add position guards."
                        )

                prev_if = stmt
                prev_if_has_buy = current_has_buy
                prev_if_has_sell = current_has_sell
            else:
                # Reset if we see a non-if statement
                prev_if = None
                prev_if_has_buy = False
                prev_if_has_sell = False

    def _line_in_node(self, node: ast.AST, line: int) -> bool:
        """Check if a line number is within an AST node."""
        for child in ast.walk(node):
            if hasattr(child, 'lineno') and child.lineno == line:
                return True
        return False

    # ============================================================================
    # Severity Scoring Methods
    # ============================================================================

    def calculate_severity_score(self) -> float:
        """
        Calculate a numeric severity score for all detected issues.

        The score is computed as:
        1. Sum of severity weights for each issue
        2. Apply scaling for multiple issues: score *= (1 + 0.1 * (issue_count - 1))
           (the first issue does not scale)
        3. Cap at 1.0

        Returns:
            float: Severity score between 0.0 (no issues) and 1.0 (maximum severity)
        """
        if not self.issues:
            return 0.0

        total_score = 0.0

        for issue in self.issues:
            # Get weight for this issue type, default to 0.5 if not found
            weight = SEVERITY_WEIGHTS.get(issue.bias_type, 0.5)

            # Apply severity modifier
            if issue.severity == Severity.ERROR:
                severity_modifier = 1.0
            elif issue.severity == Severity.WARNING:
                severity_modifier = 0.7
            else:  # INFO
                severity_modifier = 0.3

            total_score += weight * severity_modifier

        # Apply exponential scaling for multiple issues
        issue_count = len(self.issues)
        if issue_count > 1:
            total_score *= (1 + 0.1 * (issue_count - 1))

        # Cap at 1.0
        return min(total_score, 1.0)

    def is_acceptable(self, threshold: float = DEFAULT_ACCEPTABLE_THRESHOLD) -> bool:
        """
        Check if the detected issues are acceptable based on a threshold.

        Args:
            threshold: Maximum acceptable severity score. Default: 0.5

        Returns:
            True if severity score is below threshold, False otherwise
        """
        score = self.calculate_severity_score()
        return score < threshold

    def get_severity_breakdown(self) -> Dict[str, float]:
        """
        Get a breakdown of severity by category.

        Returns:
            Dict with 'error', 'warning', 'info', and 'total' counts and weights
        """
        breakdown = {
            'error_count': 0,
            'error_weight': 0.0,
            'warning_count': 0,
            'warning_weight': 0.0,
            'info_count': 0,
            'info_weight': 0.0,
            'total_score': 0.0,
            'issue_count': len(self.issues),
        }

        for issue in self.issues:
            weight = SEVERITY_WEIGHTS.get(issue.bias_type, 0.5)

            if issue.severity == Severity.ERROR:
                breakdown['error_count'] += 1
                breakdown['error_weight'] += weight * 1.0
            elif issue.severity == Severity.WARNING:
                breakdown['warning_count'] += 1
                breakdown['warning_weight'] += weight * 0.7
            else:  # INFO
                breakdown['info_count'] += 1
                breakdown['info_weight'] += weight * 0.3

        breakdown['total_score'] = self.calculate_severity_score()
        return breakdown

    def get_blocking_issues(self) -> List[LookAheadIssue]:
        """
        Get issues that should block evolution.

        Returns:
            List of issues with severity >= WARNING that should block the strategy
        """
        blocking = []
        for issue in self.issues:
            if issue.severity == Severity.ERROR:
                blocking.append(issue)
            elif issue.severity == Severity.WARNING:
                # Only block if the issue type has weight >= 0.5
                weight = SEVERITY_WEIGHTS.get(issue.bias_type, 0.0)
                if weight >= 0.5:
                    blocking.append(issue)
        return blocking


# ============================================================================
# Backward-compatible helper functions (LOOKAHEAD category only)
# ============================================================================

def has_lookahead_bias(code: str) -> bool:
    """Quick check if code has any look-ahead bias errors.

    Only checks the LOOKAHEAD category for backward compatibility.
    """
    detector = LookAheadDetector(categories=[DetectionCategory.LOOKAHEAD])
    issues = detector.detect(code)
    return any(issue.severity == Severity.ERROR for issue in issues)


def get_lookahead_issues(code: str) -> List[LookAheadIssue]:
    """Get all look-ahead bias issues in code.

    Only returns issues from the LOOKAHEAD category for backward compatibility.
    """
    detector = LookAheadDetector(categories=[DetectionCategory.LOOKAHEAD])
    return detector.detect(code)


# ============================================================================
# New category-specific helper functions
# ============================================================================

def has_data_feed_errors(code: str) -> bool:
    """Check if code has data feed limit errors (e.g., using data3, data4)."""
    detector = LookAheadDetector(categories=[DetectionCategory.DATA_FEED])
    issues = detector.detect(code)
    return any(issue.severity == Severity.ERROR for issue in issues)


def get_data_feed_issues(code: str) -> List[LookAheadIssue]:
    """Get all data feed validation issues in code."""
    detector = LookAheadDetector(categories=[DetectionCategory.DATA_FEED])
    return detector.detect(code)


def has_position_management_issues(code: str) -> bool:
    """Check if code has position management issues (simultaneous long/short, etc.)."""
    detector = LookAheadDetector(categories=[DetectionCategory.POSITION_MANAGEMENT])
    issues = detector.detect(code)
    return any(issue.severity in (Severity.ERROR, Severity.WARNING) for issue in issues)


def get_position_management_issues(code: str) -> List[LookAheadIssue]:
    """Get all position management issues in code."""
    detector = LookAheadDetector(categories=[DetectionCategory.POSITION_MANAGEMENT])
    return detector.detect(code)


def has_order_routing_errors(code: str) -> bool:
    """Check if code routes any order to a non-data0 feed (data1, data2, ...)."""
    detector = LookAheadDetector(categories=[DetectionCategory.ORDER_ROUTING])
    issues = detector.detect(code)
    return any(issue.severity == Severity.ERROR for issue in issues)


def get_order_routing_issues(code: str) -> List[LookAheadIssue]:
    """Get all order-routing issues in code (orders on feeds other than data0)."""
    detector = LookAheadDetector(categories=[DetectionCategory.ORDER_ROUTING])
    return detector.detect(code)


def get_all_validation_issues(code: str) -> List[LookAheadIssue]:
    """Get all validation issues across all categories."""
    detector = LookAheadDetector()  # All categories enabled by default
    return detector.detect(code)


def has_any_validation_errors(code: str) -> bool:
    """Check if code has any ERROR-level validation issues across all categories."""
    detector = LookAheadDetector()  # All categories enabled
    issues = detector.detect(code)
    return any(issue.severity == Severity.ERROR for issue in issues)


def is_strategy_acceptable(code: str, threshold: float = DEFAULT_ACCEPTABLE_THRESHOLD) -> bool:
    """
    Check if a strategy's detected issues are below the acceptable threshold.

    Args:
        code: Strategy source code
        threshold: Maximum acceptable severity score (default 0.5)

    Returns:
        True if strategy is acceptable (score < threshold), False otherwise
    """
    detector = LookAheadDetector()
    detector.detect(code)
    return detector.is_acceptable(threshold)


def get_severity_score(code: str) -> float:
    """
    Calculate the severity score for all detected issues in strategy code.

    Args:
        code: Strategy source code

    Returns:
        Severity score between 0.0 (no issues) and 1.0 (maximum severity)
    """
    detector = LookAheadDetector()
    detector.detect(code)
    return detector.calculate_severity_score()


def get_validation_summary(code: str) -> Dict:
    """
    Get a comprehensive validation summary for strategy code.

    Args:
        code: Strategy source code

    Returns:
        Dict with keys: is_acceptable, score, issue_count, breakdown, issues
    """
    detector = LookAheadDetector()
    issues = detector.detect(code)

    return {
        'is_acceptable': detector.is_acceptable(),
        'score': detector.calculate_severity_score(),
        'issue_count': len(issues),
        'breakdown': detector.get_severity_breakdown(),
        'blocking_issues': [i.message for i in detector.get_blocking_issues()],
        'issues': [
            {
                'type': i.bias_type.value,
                'severity': i.severity.value,
                'message': i.message,
                'line': i.line,
                'suggestion': i.suggestion,
            }
            for i in issues
        ]
    }


# ============================================================================
# Formatting helpers
# ============================================================================

def format_issues_for_llm(issues: List[LookAheadIssue]) -> str:
    """Format issues as text suitable for including in an LLM prompt."""
    if not issues:
        return ""

    # Group issues by category
    lookahead_issues = [i for i in issues if i.category == DetectionCategory.LOOKAHEAD]
    datafeed_issues = [i for i in issues if i.category == DetectionCategory.DATA_FEED]
    position_issues = [i for i in issues if i.category == DetectionCategory.POSITION_MANAGEMENT]
    order_routing_issues = [i for i in issues if i.category == DetectionCategory.ORDER_ROUTING]

    lines = []

    if lookahead_issues:
        lines.append("Look-ahead bias issues detected:")
        for i, issue in enumerate(lookahead_issues, 1):
            lines.append(f"\n{i}. {issue.severity.value.upper()}: {issue.message}")
            lines.append(f"   Line {issue.line}: {issue.code_snippet}")
            lines.append(f"   Fix: {issue.suggestion}")

    if datafeed_issues:
        if lines:
            lines.append("\n")
        lines.append("Data feed validation issues detected:")
        for i, issue in enumerate(datafeed_issues, 1):
            lines.append(f"\n{i}. {issue.severity.value.upper()}: {issue.message}")
            lines.append(f"   Line {issue.line}: {issue.code_snippet}")
            lines.append(f"   Fix: {issue.suggestion}")

    if position_issues:
        if lines:
            lines.append("\n")
        lines.append("Position management issues detected:")
        for i, issue in enumerate(position_issues, 1):
            lines.append(f"\n{i}. {issue.severity.value.upper()}: {issue.message}")
            lines.append(f"   Line {issue.line}: {issue.code_snippet}")
            lines.append(f"   Fix: {issue.suggestion}")

    if order_routing_issues:
        if lines:
            lines.append("\n")
        lines.append("Order routing issues detected:")
        for i, issue in enumerate(order_routing_issues, 1):
            lines.append(f"\n{i}. {issue.severity.value.upper()}: {issue.message}")
            lines.append(f"   Line {issue.line}: {issue.code_snippet}")
            lines.append(f"   Fix: {issue.suggestion}")

    return "\n".join(lines)