"""Deprecated — see `memecheck.common.threshold_sweep`.

A second name for the same module, kept so that imports written against it
keep working.

To run a sweep:

    memecheck sweep <tape.csv> <labels.csv>
"""

from __future__ import annotations

from memecheck.common.threshold_sweep import (    # re-export
    SweepPoint,
    format_sweep_table,
    pareto_frontier,
    sweep,
)

__all__ = ["SweepPoint", "format_sweep_table", "pareto_frontier", "sweep"]
