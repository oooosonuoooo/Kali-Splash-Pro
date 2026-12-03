"""Offline folder discovery, scheduled playlists and bounded playback history."""

from __future__ import annotations

import json
import os
import random
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .config import MEDIA_EXTENSIONS, media_path, read_json, state_lock
from .paths import atomic_write

HISTORY_LIMIT = 40
SCAN_LIMIT = 100_000


def scan(folder: Path, recursive: bool = False, cancel: threading.Event | None = None) -> list[str]:
    """Yield a sorted snapshot. Symlinked directories aren't traversed."""
    found = []
    directories = [folder]
    count = 0
    while directories:
        with os.scandir(directories.pop()) as entries:
            for entry in entries:
                if cancel is not None and cancel.is_set():
                    return []
                count += 1
                if count > SCAN_LIMIT:
                    raise ValueError(f"Folder scan reached its {SCAN_LIMIT:,}-entry limit")
                if recursive and entry.is_dir(follow_symlinks=False):
                    directories.append(Path(entry.path))
                if Path(entry.name).suffix.lower() in MEDIA_EXTENSIONS and entry.is_file():
                    found.append(media_path(entry.path))
    return sorted(found, key=str.casefold)


def _active(rule: dict[str, Any], now: datetime) -> bool:
    try:
        start = time.fromisoformat(rule["from"]) if rule["from"] else time.min
        end = time.fromisoformat(rule["until"]) if rule["until"] else time.max
    except ValueError:
        return False
    current = now.time()
    if start.tzinfo is not None or end.tzinfo is not None:
        return False
    schedule_date = now.date()
    if start > end and current <= end:
        if schedule_date == date.min:
            return False
        schedule_date -= timedelta(days=1)
    if rule["date"] and rule["date"] != schedule_date.isoformat():
        return False
    if rule["weekdays"] and schedule_date.weekday() not in rule["weekdays"]:
        return False
    return start <= current <= end if start <= end else current >= start or current <= end


def scheduled(config: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now()
    for rule in config["schedules"]:
        if _active(rule, now):
            return {
                **config,
                "profile": rule["profile"] or config["profile"],
                "monitors": {
                    **config["monitors"],
                    **{
                        name: config["monitors"][source]
                        for name, source in rule.get("monitors", {}).items()
                        if source in config["monitors"]
                    },
                },
            }
    return config


def ordered(playlist: dict[str, Any], annotations: dict[str, Any], recent: list[str]) -> list[str]:
    values = list(playlist.get("videos", []))
    mode = playlist.get("mode", "sequential")
    last = recent[0] if recent else None
    if mode == "sequential" and last in values:
        index = values.index(last) + 1
        return values[index:] + values[:index]
    if mode in ("random", "smart-shuffle"):
        random.shuffle(values)
    if mode == "smart-shuffle":
        recency = {path: len(recent) - index for index, path in enumerate(recent)}
        values.sort(key=lambda path: recency.get(path, 0))
    if mode == "weighted":
        values.sort(key=lambda path: random.expovariate(annotations.get(path, {}).get("weight", 1)))
    if mode != "sequential" and len(values) > 1 and values[0] == last:
        values.append(values.pop(0))
    return values


def read_history(path: Path) -> dict[str, list[str]]:
    try:
        raw = read_json(path, 4 * 1024 * 1024)
        if isinstance(raw, dict):
            return {
                key: [name for name in values[:HISTORY_LIMIT] if isinstance(name, str)]
                for key, values in list(raw.items())[:128]
                if isinstance(values, list)
            }
    except (OSError, ValueError):
        pass
    return {}


def record_history(path: Path, played: dict[str, str]) -> None:
    if not played:
        return
    with state_lock(path.with_suffix(".lock")):
        history = read_history(path)
        for monitor, value in played.items():
            entries = [value, *(entry for entry in history.get(monitor, []) if entry != value)]
            history[monitor] = entries[:HISTORY_LIMIT]
        atomic_write(path, (json.dumps(history, ensure_ascii=False) + "\n").encode())
