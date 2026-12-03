#!/usr/bin/env python3
"""Compatibility entry point for the shared terminal development pipeline."""

import sys

from architech_pipeline import legacy

if __name__ == "__main__":
    raise SystemExit(legacy.main())

# Alias the module itself so historical monkeypatches affect function globals.
sys.modules[__name__] = legacy
