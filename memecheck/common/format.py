"""Pure formatting helpers — no side effects, no I/O."""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any, Optional


def number(x: Any) -> Optional[float]:
    """x as a float when it is a finite number, or a string holding one; else None.

    Answers from the data sources are untrusted JSON: a figure can arrive as a
    number, as a string ("12.5"), as null, or as something else entirely. A
    boolean is not a number here.
    """
    if x is None or isinstance(x, bool):
        return None
    try:
        value = float(x)
    except (TypeError, ValueError, OverflowError):   # OverflowError: an integer of hundreds of digits
        return None
    return value if math.isfinite(value) else None


# What a figure too large to hold is read as by `measure`.
HUGE: float = 1e300


def measure(x: Any) -> Optional[float]:
    """A figure that is going to be compared with a threshold.

    Like `number`, with two differences, both so that no flag 0.7.2 raised is lost:

      * a value too large to hold ("1e999", an integer of hundreds of digits,
        JSON's Infinity) is read as plus or minus 1e300, for direct threshold
        comparisons. Up to 0.7.2 such a value was
        infinity and raised the flag a huge figure raises;
      * true and false are read as 1 and 0, as arithmetic read them up to 0.7.2
        (a pool whose liquidity came as `true` was flagged as thin). The analyzers
        also list such a figure as not checked: see `booleans_as_figures`.

    Not-a-number stays None.
    """
    value = raw_measure(x)
    return None if value is None else max(-HUGE, min(HUGE, value))


def raw_measure(x: Any) -> Optional[float]:
    """For ordering and arithmetic only. Limit the result with measure before output.

    Two large operands can have a small ratio. Clipping both first makes
    them equal and can hide a warning. Keep overflow distinct from every
    finite value, as float arithmetic did in 0.7.2.
    """
    if x is None:
        return None
    try:
        value = float(x)
    except OverflowError:
        return (math.inf if x > 0 else -math.inf) if isinstance(x, int) else None
    except (TypeError, ValueError):
        return None
    return None if math.isnan(value) else value


def raw_number(x: Any) -> Any:
    """x as the number JSON gave it, for adding up: a whole number stays whole.

    Python adds whole numbers exactly, however large, and 0.7.2 added the pools'
    figures as they came. Two counts of plus and minus 10**400 therefore cancelled
    there; turned into floats first they are infinity minus infinity, which is
    not a number, and the flag the sum raised is lost. Returns an int, a float
    (never not-a-number) or None. true and false are 1 and 0, as they were.
    """
    if x is None:
        return None
    if isinstance(x, bool):
        return int(x)
    if isinstance(x, int):
        return x
    return raw_measure(x)


def total(values: Any) -> Any:
    """The sum of `raw_number` values, as 0.7.2's `sum(x or 0 ...)` gave it.

    Python's own `sum` is used, so whole numbers are added exactly and floats are
    added the way this Python adds them (with compensation from 3.12 on, which
    decides whether four pools of $20,000.00 in all come to 19999.999999999996).
    A figure of zero counts as the whole number 0 whatever it was written as,
    as it did in 0.7.2: one pool reporting `0.0` does not turn a sum of whole
    numbers into a float. The result is a whole number when every other figure
    was one, otherwise a float; it can be infinite, or not-a-number when
    infinities of both signs met.

    Where a whole number too large for a float meets a float, `sum` raises and
    0.7.2 ended in a traceback. There the figures are added one at a time with
    that whole number as infinity.
    """
    values = [value or 0 for value in values]
    try:
        return sum(values)
    except OverflowError:
        running: Any = 0
        for value in values:
            try:
                running = running + value
            except OverflowError:
                running = as_float(running) + as_float(value)
        return running


def ratio(a: Any, b: Any) -> Optional[float]:
    """a / b on the figures as given, as 0.7.2 divided them. None when b is zero.

    Whole numbers are divided exactly: 34587645138205406 / 1152921504606846977 is
    just under 0.03, where the floats of the two divide to 0.03 itself. Where the
    division cannot be done on the figures as given (a whole number too large for
    a float, and 0.7.2 ended in a traceback), their floats are divided.
    """
    try:
        return float(a / b)
    except ZeroDivisionError:
        return None
    except OverflowError:
        try:
            return as_float(a) / as_float(b)
        except ZeroDivisionError:
            return None


def exceeds(a: Any, b: Any, times: float = 1.0) -> bool:
    """a > b * times, compared as Python compares the figures as given.

    Whole numbers are compared exactly, also against floats: 13510798882111489
    is above 1.5 times 9007199254740992, though the two sides are the same
    float. Where b is a whole number too large to multiply by a float (0.7.2
    ended in a traceback there), the product is worked out exactly.
    """
    try:
        return bool(a > b * times)
    except OverflowError:
        try:
            return bool(a > b * Fraction(times))
        except (OverflowError, ValueError, TypeError):      # `times` itself is not a finite number
            return as_float(a) > as_float(b) * times


def as_float(x: Any) -> float:
    """float(x), with a whole number too large to hold as plus or minus infinity."""
    try:
        return float(x)
    except OverflowError:
        return math.inf if x > 0 else -math.inf


def booleans_as_figures(node: Any, keys: frozenset, _depth: int = 0) -> int:
    """How many true/false values sit under one of `keys`, where a figure belongs."""
    if _depth > 8:
        return 0
    if isinstance(node, dict):
        return sum(
            1 if (k in keys and isinstance(v, bool)) else booleans_as_figures(v, keys, _depth + 1)
            for k, v in node.items()
        )
    if isinstance(node, list):
        return sum(booleans_as_figures(v, keys, _depth + 1) for v in node[:5000])
    return 0


def held(x: Any, limit: float = 1e15) -> Optional[float]:
    """`measure(x)` held within plus and minus `limit`, which is beyond any market.

    For a figure that is printed, written to a log or compared ONCE with a
    threshold. Not for a figure that is divided by another afterwards: two held
    figures divide to 1, where infinity over infinity is nothing at all.
    """
    value = measure(x)
    return None if value is None else max(-limit, min(limit, value))


# A label nested deeper than this is not printed as it is. The scan's own result
# is under ten levels deep, and `json.dumps` gives up somewhere before a thousand.
_NESTED_TOO_DEEPLY = 64


def json_safe(x: Any) -> Any:
    """x with every float that is not finite replaced by None.

    `json.dumps` writes NaN and Infinity, which are not JSON; a label copied from
    a source as it came (a token symbol that was the number infinity) put them
    into `scan --json`. Such a label can also be a list nested a thousand deep,
    so the walk keeps its own stack and cannot run out of the interpreter's, and
    what is nested deeper than anything real is replaced by a note saying so.
    """
    if not isinstance(x, (dict, list, tuple)):
        return None if isinstance(x, float) and not math.isfinite(x) else x
    root: Any = {} if isinstance(x, dict) else []
    todo: list[tuple[Any, Any, int]] = [(x, root, 1)]
    while todo:
        source, target, depth = todo.pop()
        for key, value in (source.items() if isinstance(source, dict) else enumerate(source)):
            if isinstance(value, (dict, list, tuple)):
                if depth >= _NESTED_TOO_DEEPLY:
                    value = "(nested too deeply to show)"
                else:
                    inner: Any = {} if isinstance(value, dict) else []
                    todo.append((value, inner, depth + 1))
                    value = inner
            elif isinstance(value, float) and not math.isfinite(value):
                value = None
            if isinstance(target, dict):
                target[key] = value
            else:
                target.append(value)
    return root


def obj(x: Any) -> dict[str, Any]:
    """x when it is a JSON object, otherwise an empty one."""
    return x if isinstance(x, dict) else {}


def is_solana_address(addr: str) -> bool:
    """EVM = 0x + 40 hex; Solana = base58, ~32-44 chars, no 0x."""
    return not addr.startswith("0x") and bool(
        re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", addr)
    )


def fmt_usd(x: Any) -> str:
    if x is None:
        return "n/a"
    try:
        x = float(x)
    except (TypeError, ValueError, OverflowError):
        return "n/a"
    if x != x:
        return "n/a"
    if abs(x) >= 1e15:                  # beyond any real market: do not print hundreds of digits
        return f"${x:.3g}"
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(x) >= div:
            return f"${x/div:.2f}{unit}"
    return f"${x:,.2f}"


def pct(x: Any) -> str:
    if x is None:
        return "n/a"
    return fmt_num(float(x), ".1f") + "%"


def fmt_num(x: float, spec: str) -> str:
    """format(x, spec), except that a figure beyond any real one is not printed in full.

    A junk value read as 1e300 would otherwise put three hundred digits on a line.
    """
    return f"{x:.3g}" if abs(x) >= 1e15 else format(x, spec)
