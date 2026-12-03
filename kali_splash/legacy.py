"""Compatibility entry points for version-one desktop files."""

from __future__ import annotations

import sys
from pathlib import Path

from . import config
from .paths import Paths


def migrate_if_needed(checkout: Path, paths: Paths) -> None:
    legacy = checkout / "config.json"
    if paths.config.exists() or not legacy.is_file():
        return
    with config.state_lock(paths.state / "migration.lock"):
        if not paths.config.exists():
            migration = config.normalize(config.read_json(legacy), legacy_base=legacy.parent)
            config.save(paths.config, migration)


def launch(checkout: Path, command: str) -> int:
    from .cli import main

    try:
        migrate_if_needed(checkout, Paths.current())
    except (OSError, ValueError) as exc:
        print(f"Could not migrate the legacy splash configuration: {exc}", file=sys.stderr)
        return 1
    return main([command, *sys.argv[1:]])
