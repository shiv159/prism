"""PRISM Option 2 data package.

Re-exports legacy mock helpers (IST, sample, store, load) until Task 8 cutover
so existing frozen modules and tests continue importing from `prism.data`.
"""

from .legacy import IST, load, sample, store

__all__ = ["IST", "load", "sample", "store"]
