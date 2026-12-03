"""Bounded offline compatibility records consumed by the login fast path."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .paths import atomic_write, private_directory

if TYPE_CHECKING:
    from sqlite3 import Connection

    from .hardware import HardwareProfile

LIMIT = 8192


def _key(source: Path, hardware: HardwareProfile, decoder: str) -> str:
    info = source.stat()
    device = (
        hardware.nvidia_model,
        hardware.nvidia_driver,
        hardware.ffmpeg,
        hardware.graphics_devices,
        hardware.vaapi_device,
        hardware.kernel,
    )
    fields = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, decoder, device)
    return hashlib.blake2s(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()


def offline_preflight(source: Path, hardware: HardwareProfile, decoder: str) -> dict[str, Any]:
    from .media import MediaError, compatibility, probe_media

    detected = decoder if decoder not in ("none", "auto") else hardware.decoder
    try:
        fingerprint = _key(source, hardware, detected) if detected else None
        info = probe_media(source)
        if detected and fingerprint != _key(source, hardware, detected):
            return {
                "status": "changed",
                "reason": "File changed while its metadata was being checked",
            }
    except (OSError, ValueError, MediaError) as exc:
        return {"status": "probe-failed", "reason": str(exc)[:250]}
    reason = compatibility(info, hardware, decoder=detected) if detected else None
    return {
        "_fingerprint": fingerprint,
        "status": "unsupported" if reason else "candidate",
        "reason": reason or "",
        "codec": info.codec,
        "profile": info.profile,
        "pixel_format": info.pixel_format,
        "width": info.width,
        "height": info.height,
        "fps": info.fps,
        "duration": info.duration,
    }


@contextmanager
def index_reader(directory: Path) -> Iterator[Connection | None]:
    try:
        private_directory(directory, create=False)
        index = directory / "preflight-v1.sqlite3"
        if not index.is_file() or index.is_symlink():
            yield None
            return
    except OSError:
        yield None
        return
    import sqlite3

    try:
        connection = sqlite3.connect(
            "file:" + quote(str(index), safe="/") + "?mode=ro", uri=True, timeout=0.04
        )
    except sqlite3.Error:
        yield None
        return
    try:
        yield connection
    finally:
        connection.close()


def unsupported(
    index: Connection | None, source: Path, hardware: HardwareProfile, decoder: str
) -> str | None:
    if index is None or decoder in ("", "auto", "none"):
        return None
    import sqlite3

    try:
        row = index.execute(
            "SELECT reason FROM media WHERE key = ? AND status = 'unsupported'",
            (_key(source, hardware, decoder),),
        ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    return row[0] if row else None


def store(
    directory: Path, checked: Iterable[tuple[Path, HardwareProfile, str, dict[str, Any]]]
) -> None:
    import sqlite3

    from .config import state_lock

    private_directory(directory)
    index = directory / "preflight-v1.sqlite3"
    with state_lock(directory / "preflight-v1.lock"):
        if not index.exists() and not index.is_symlink():
            atomic_write(index, b"")
        if index.is_symlink() or not index.is_file():
            raise ValueError("Unsafe compatibility index")
        try:
            conn = sqlite3.connect(index, timeout=1)
        except sqlite3.Error as exc:
            raise ValueError("Could not open the preflight index") from exc
        try:
            with conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS media (key TEXT PRIMARY KEY, status TEXT NOT NULL,"
                    " reason TEXT NOT NULL, checked INTEGER NOT NULL)"
                )
                rows = []
                for source, hw, backend, result in checked:
                    if backend in ("", "none", "auto"):
                        continue
                    try:
                        key = _key(source, hw, backend)
                    except OSError:
                        continue
                    if result.get("_fingerprint") == key:
                        rows.append((key, result["status"], result["reason"]))
                conn.executemany("INSERT OR REPLACE INTO media VALUES (?, ?, ?, unixepoch())", rows)
                conn.execute(
                    "DELETE FROM media WHERE key IN (SELECT key FROM media ORDER BY checked DESC,"
                    " rowid DESC LIMIT -1 OFFSET ?)",
                    (LIMIT,),
                )
        except sqlite3.Error as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                conn.close()
                atomic_write(index, b"")
                raise ValueError(
                    "Rebuilt the damaged preflight index. Run the check again."
                ) from exc
            raise ValueError("Could not write the preflight index") from exc
        finally:
            conn.close()
