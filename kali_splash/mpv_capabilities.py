"""Cache the installed mpv's supported option names for safe cross-version use."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

_OPTION = re.compile(r"^\s+--([a-z0-9-]+)(?:\s|$)", re.MULTILINE)
_CACHE_BYTES = 64 * 1024
_OPTIONS_PROBE_TIMEOUT_SECONDS = 10


def _fingerprint(executable: str) -> list[int]:
    info = Path(executable).stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _from_cache(cache: Path, fingerprint: list[int]) -> frozenset[str] | None:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(cache, flags), encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_size > _CACHE_BYTES
            ):
                return None
            data = json.loads(stream.read(_CACHE_BYTES + 1))
        if data["binary"] == fingerprint and isinstance(data["flags"], list):
            return frozenset(flag for flag in data["flags"] if isinstance(flag, str))
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _save(cache: Path, fingerprint: list[int], options: frozenset[str]) -> None:
    payload = json.dumps({"binary": fingerprint, "flags": sorted(options)}, separators=(",", ":"))
    if len(payload) > _CACHE_BYTES:
        return
    fd, name = tempfile.mkstemp(prefix=".mpv-options-", dir=cache.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(name, cache)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)


def cached_flags(executable: str, runtime_dir: Path) -> frozenset[str]:
    """Query each binary once per runtime directory without modifying mpv settings."""
    fingerprint = _fingerprint(executable)
    cache = runtime_dir / "mpv-options-v1.json"
    if cached := _from_cache(cache, fingerprint):
        return cached
    try:
        result = subprocess.run(
            [executable, "--no-config", "--list-options"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=_OPTIONS_PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.SubprocessError as error:
        raise ValueError("Could not verify the installed MPV options.") from error
    options = frozenset(_OPTION.findall(result.stdout))
    if not options:
        raise ValueError("MPV did not report its available options.")
    with suppress(OSError):
        _save(cache, fingerprint, options)
    return options
