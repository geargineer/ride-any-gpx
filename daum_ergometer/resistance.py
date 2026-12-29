"""Resistance calculation: gear rollout -> speed, and a safe power formula.

The user can enter a formula using ``m`` (rider mass in kg), ``v`` (current
speed in **m/s**, converted internally from the km/h speed derived from the
selected gear and cadence) and ``p`` (current slope/grade in percent), e.g.::

    m * 9.81 * v * (p/100) + m * 9.81 * 0.003 * v + 0.5 * 1.225 * 0.32 * v * v * v

Only a small arithmetic subset of Python expressions is allowed; no attribute
access, imports, lambdas or arbitrary built-ins. Results are clamped to a safe
25..800 W envelope and rounded to the 5 W Daum step, and never 0 W.
"""

from __future__ import annotations

import ast
import math
from typing import Any

DEFAULT_FORMULA = (
    "m * 9.81 * v * (p/100) + m * 9.81 * 0.003 * v "
    "+ 0.5 * 1.225 * 0.32 * v * v * v"
)

# Unfolding / rollout in metres per crank revolution for gears 1..10.
DEFAULT_GEAR_ROLLOUTS_M: tuple[float, ...] = (
    1.50, 2.00, 2.50, 3.00, 3.60, 4.30, 5.10, 6.00, 7.10, 8.40,
)
DEFAULT_START_GEAR = 5
GEAR_COUNT = 10

# Distance window (metres) for Gaussian-weighted grade averaging along a GPX
# route.  Averaging grade over a longer stretch prevents resistance jumps on
# short/noisy elevation artefacts or gear shifts.
DEFAULT_GRADE_WINDOW_M = 500.0
MIN_GRADE_WINDOW_M = 100.0
MAX_GRADE_WINDOW_M = 3000.0

# First-order low-pass on speed v so a gear shift ramps smoothly instead of
# jumping in power.  -20 dB after 3 s means only 10% of the step remains after
# 3 s: exp(-3 / tau) = 0.1  ->  tau = 3 / ln(10) ~= 1.30 s.
SPEED_LOWPASS_SETTLE_S = 3.0
SPEED_LOWPASS_TAU_S = SPEED_LOWPASS_SETTLE_S / math.log(10.0)


def lowpass_speed(current: float, target: float, dt: float,
                  tau: float = SPEED_LOWPASS_TAU_S) -> float:
    """First-order low-pass filter for speed in km/h.

    ``dt`` is the elapsed time in seconds since ``current`` was computed.
    With the default ``tau`` the filter covers 90% of a step in 3 s
    (-20 dB remaining error).
    """
    if dt <= 0.0 or tau <= 0.0:
        return float(target)
    alpha = 1.0 - math.exp(-dt / tau)
    return float(current) + alpha * (float(target) - float(current))

# Safe resistance envelope (never 0 W, and within the cockpit's 5 W steps).
MIN_RESISTANCE_WATTS = 25
MAX_RESISTANCE_WATTS = 800

_ALLOWED_NAMES = frozenset({"m", "v", "p", "pi", "e"})
_ALLOWED_FUNCS = frozenset({
    "abs", "min", "max", "sqrt", "sin", "cos", "tan",
    "exp", "log", "log10", "pow", "round",
})
_ALLOWED_BINOPS = (
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
)
_ALLOWED_UNARYOPS = (ast.UAdd, ast.USub)
MAX_FORMULA_CHARS = 400


class FormulaError(ValueError):
    """Raised when a resistance formula cannot be parsed or evaluated."""


def speed_from_gear(rollout_m: float, cadence_rpm: float) -> float:
    """Speed in km/h from gear rollout (m/rev) and cadence (rev/min)."""
    rollout = max(0.0, float(rollout_m or 0.0))
    cadence = max(0.0, float(cadence_rpm or 0.0))
    return rollout * cadence * 60.0 / 1000.0


def speed_kmh_to_ms(speed_kmh: float) -> float:
    """Convert displayed speed in km/h to m/s for the resistance formula."""
    return max(0.0, float(speed_kmh or 0.0)) / 3.6


def _safe_pow(base: Any, exp: Any) -> float:
    try:
        e = float(exp)
    except (TypeError, ValueError) as exc:
        raise FormulaError("invalid exponent") from exc
    if e > 10.0 or e < -10.0:
        raise FormulaError("exponent must be between -10 and 10")
    return float(base) ** e


def validate_formula(expr: str):
    """Validate a formula and return its compiled code object."""
    text = str(expr or "").strip()
    if not text:
        raise FormulaError("formula is empty")
    if len(text) > MAX_FORMULA_CHARS:
        raise FormulaError(f"formula too long (max {MAX_FORMULA_CHARS} characters)")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise FormulaError(f"syntax error: {exc.msg}") from exc

    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression,) + _ALLOWED_BINOPS + _ALLOWED_UNARYOPS + (ast.Load,)):
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            continue
        if isinstance(node, ast.Name) and node.id in _ALLOWED_NAMES:
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, _ALLOWED_BINOPS):
            if isinstance(node.op, ast.Pow):
                right = node.right
                if (not isinstance(right, ast.Constant)
                        or not isinstance(right.value, (int, float))
                        or abs(float(right.value)) > 10.0):
                    raise FormulaError("exponent must be a constant between -10 and 10")
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, _ALLOWED_UNARYOPS):
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
                raise FormulaError("unsupported function in formula")
            if any(isinstance(arg, ast.Starred) for arg in node.args) or node.keywords:
                raise FormulaError("keyword/star arguments are not supported")
            continue
        raise FormulaError(f"unsupported expression: {type(node).__name__}")

    try:
        return compile(tree, "<resistance_formula>", "eval")
    except Exception as exc:
        raise FormulaError(f"could not compile formula: {exc}") from exc


def evaluate_compiled_formula(
    code,
    mass_kg: float,
    speed_kmh: float,
    grade_pct: float,
    min_watts: float = MIN_RESISTANCE_WATTS,
    max_watts: float = MAX_RESISTANCE_WATTS,
) -> int:
    """Evaluate a validated formula with m, v (m/s) and p (%); clamp and round.

    ``speed_kmh`` is converted to m/s internally before it is exposed as ``v``.
    """
    env: dict[str, Any] = {
        "m": float(mass_kg),
        "v": speed_kmh_to_ms(speed_kmh),
        "p": float(grade_pct),
        "pi": math.pi,
        "e": math.e,
        "__builtins__": {},
        "abs": abs, "min": min, "max": max,
        "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
        "exp": math.exp, "log": math.log, "log10": math.log10,
        "pow": _safe_pow, "round": round,
    }
    try:
        value = eval(code, env, env)  # noqa: S307 - AST validated, no builtins
    except FormulaError:
        raise
    except ZeroDivisionError as exc:
        raise FormulaError("division by zero") from exc
    except (ValueError, TypeError, OverflowError, NameError, MemoryError) as exc:
        raise FormulaError(str(exc)) from exc
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise FormulaError("formula did not return a number") from exc
    if not math.isfinite(result):
        raise FormulaError("formula result is not finite")

    lo = max(float(MIN_RESISTANCE_WATTS), float(min_watts))
    hi = max(lo, min(float(MAX_RESISTANCE_WATTS), float(max_watts)))
    watts = max(lo, min(hi, result))
    rounded = int(round(watts / 5.0) * 5)
    return max(MIN_RESISTANCE_WATTS, rounded)


def evaluate_formula(
    expr: str,
    mass_kg: float,
    speed_kmh: float,
    grade_pct: float,
    min_watts: float = MIN_RESISTANCE_WATTS,
    max_watts: float = MAX_RESISTANCE_WATTS,
) -> int:
    """Validate/evaluate ``expr`` with m, v (m/s) and p (%), clamp and round."""
    code = validate_formula(expr)
    return evaluate_compiled_formula(
        code, mass_kg, speed_kmh, grade_pct, min_watts, max_watts
    )
