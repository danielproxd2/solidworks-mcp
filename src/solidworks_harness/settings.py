"""Environment settings, plus the names this project used before its rename.

Until the rename the project was called ``MCP_CAD``. Its variables, and the
files it left on a user's machine, keep working under the old names for now.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PREFIX = "SOLIDWORKS_HARNESS_"
LEGACY_PREFIX = "MCP_CAD_"

_warned: set[str] = set()


def setting(name: str, default: str = "") -> str:
    """Value of ``SOLIDWORKS_HARNESS_<name>``, else of ``MCP_CAD_<name>``."""
    value = os.environ.get(PREFIX + name)
    if value is not None:
        return value
    value = os.environ.get(LEGACY_PREFIX + name)
    if value is None:
        return default
    if name not in _warned:
        _warned.add(name)
        # stderr: stdout carries the MCP protocol.
        print(
            f"solidworks-harness: {LEGACY_PREFIX}{name} is deprecated; "
            f"use {PREFIX}{name}.",
            file=sys.stderr,
        )
    return value


def prefer_existing(current: Path, legacy: Path) -> Path:
    """``legacy`` if only that file exists, so an upgrade never strands data."""
    return legacy if legacy.exists() and not current.exists() else current
