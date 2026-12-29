"""Verdict thresholds and decision functions.

All thresholds live here so they can be reviewed in one place and overridden
from CLI flags or the future monitor config.
"""

from __future__ import annotations

from typing import Any, Optional

# Verdict thresholds — tweak here, document in README.
HARD_PASS_FLAG_COUNT: int = 4         # >= this many flags => HARD PASS
THIN_LIQ_USD: float = 20_000.0        # below this is "thin"
LOW_LIQ_MC_RATIO: float = 0.03        # liq/mc under this is "tiny float"
WASH_VOL_LIQ_RATIO: float = 50.0      # 24h vol / liq above this hints at wash
DEAD_VOL_LIQ_RATIO: float = 0.05      # 24h vol / liq below this is "dead"
DEAD_VOL_LIQ_TRUST_CEILING: float = 2_000_000.0  # only trust 'dead' under this liq
NEW_TOKEN_HOURS: float = 24.0         # younger than this => peak rug window
SELL_PRESSURE_RATIO: float = 1.5      # sells/buys above this => distribution
LP_LOCKED_FLOOR_PCT: float = 50.0     # LP locked under this => dev can pull
TOP10_CONCENTRATION_PCT: float = 50.0 # top10 above this => one-dump risk
INSIDER_CONCENTRATION_PCT: float = 15.0
SELL_TAX_CEILING_PCT: float = 10.0    # sell tax above this is a flag

# Exit-liquidity simulator thresholds (only fire when --buy-size is given).
EXIT_SLIPPAGE_FLAG_PCT: float = 5.0      # round-trip above this gets a flag
EXIT_SLIPPAGE_SEVERE_PCT: float = 20.0   # above this is a severe flag


# Exit codes of `scan` (and of `prep`, which adds the plan's own level on top).
EXIT_CLEAN: int = 0        # every check ran and none raised a flag
EXIT_FLAGS: int = 1        # RISKY or HARD PASS
EXIT_HONEYPOT: int = 2     # honeypot detected
EXIT_INCOMPLETE: int = 3   # no flags, but checks did not run (or nothing was found at all)


def make_verdict(
    all_flags: list[str],
    honeypot_metrics: Optional[dict[str, Any]],
    not_checked: Optional[list[str]] = None,
    market_data: bool = True,
) -> str:
    """The verdict line.

    A clean verdict means every check ran and none raised a flag. When no flag was
    raised but a source did not answer, or an answer lacked what a check needs, the
    verdict says so instead: a check that did not run has cleared nothing.

    `not_checked` lists the checks that did not run; `market_data` is False when no
    pool was found for the address at all.
    """
    if honeypot_metrics and honeypot_metrics.get("is_honeypot"):
        return "HONEYPOT — do not buy"
    if len(all_flags) >= HARD_PASS_FLAG_COUNT:
        return "HARD PASS"
    if all_flags:
        return "RISKY — proceed only with money already written off"
    if not market_data:
        return "NO DATA — no pool was found for this address, so nothing clears it. Not a clean result."
    if not_checked:
        n = len(not_checked)
        return (
            f"INCOMPLETE — no red flags in what could be checked, but {n} "
            f"check{'s' if n != 1 else ''} did not run. Not a clean result."
        )
    return "No automatic red flags — but 'no flags' != 'good bet'. Narrative/timing still decide it."


def is_incomplete(verdict: str) -> bool:
    """True for the two verdicts that mean 'could not tell'."""
    return verdict.startswith("NO DATA") or verdict.startswith("INCOMPLETE")


def exit_code_for(verdict: str, all_flags: list[str]) -> int:
    if verdict.startswith("HONEYPOT"):
        return EXIT_HONEYPOT
    if verdict.startswith("HARD PASS") or verdict.startswith("RISKY"):
        return EXIT_FLAGS
    if is_incomplete(verdict):
        return EXIT_INCOMPLETE
    return EXIT_CLEAN
