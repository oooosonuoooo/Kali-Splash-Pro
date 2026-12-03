#!/usr/bin/env python3
"""Compatibility entry point for older XDG desktop files."""

import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT))

from kali_splash.legacy import launch  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(launch(CHECKOUT, "play"))
