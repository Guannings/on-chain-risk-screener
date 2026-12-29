"""Pure formatting helpers — no side effects, no I/O."""

from __future__ import annotations

import math
import re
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


def total(values: Any) -> float:
    """The sum of `raw_number` values, added in order as 0.7.2's arithmetic added them.

    Whole numbers are added exactly. Where a whole number too large for a float
    meets a float (0.7.2 ended in a traceback there), it counts as infinity.
    The result is a float; it can be infinite, or not-a-number when infinities
    of both signs met.
    """
    running: Any = 0
    for value in values:
        try:
            running = running + value
        except OverflowError:
            running = as_float(running) + as_float(value)
    return as_float(running)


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
