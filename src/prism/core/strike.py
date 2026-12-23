"""Fixed option strike resolution (P0 Fix #1).

Positive offsets are ALWAYS OTM for both CE and PE:
    strike = atm + side_sign * offset * step
with side_sign = +1 for CE, -1 for PE.
"""

from __future__ import annotations

from typing import Literal


def resolve_option_strike(
    spot_close: float,
    step: int,
    side: Literal["CE", "PE"],
    offset: int,
) -> int:
    """Resolve deterministic option strike from ``decision_bar.close``."""
    side_norm = side.upper()
    if side_norm not in ("CE", "PE"):
        raise ValueError(f"side must be 'CE' or 'PE', got {side!r}")
    if step <= 0:
        raise ValueError(f"step must be positive, got {step}")

    side_sign = 1 if side_norm == "CE" else -1
    # Match OpenAlgo get_atm_strike on a regular grid, including ties to even.
    atm = round(spot_close / step)
    return (int(atm) + side_sign * int(offset)) * int(step)
