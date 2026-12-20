"""PRISM Option 2 pure Spot core package.

Re-exports legacy symbols (Bar, Orb, Signal, exit_reason, option_strike) until
Task 8 cutover so frozen mock modules and tests continue importing from `prism.core`.
"""

from .legacy import Bar, Orb, Signal, exit_reason, option_strike
from .orb import SpotSignal, evaluate_orb
from .strike import resolve_option_strike

__all__ = [
    "Bar",
    "Orb",
    "Signal",
    "SpotSignal",
    "evaluate_orb",
    "exit_reason",
    "option_strike",
    "resolve_option_strike",
]
