"""A bounded, content-identified video cache with interprocess reader leases."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

CACHE_VERSION = 2
DEFAULT_LIMIT = 1 << 30
_KEY = re.compile(r"[a-f0-9]{64}")
_PART = re.compile(r"\.([a-f0-9]{64})\.[a-z0-9_]+\.part\.mp4")
_MIN_FREE_BYTES = 32 * (1 << 20)


class CacheError(RuntimeError):
    """An optimization output cannot safely be stored."""


class CacheSettings(Protocol):
    def cache_fields(self) -> dict[str, object]: ...


@dataclass(frozen=True)
class CacheSource:
    path: str
    device: int
    inode: int
    size: int
    changed_ns: int
    modified_ns: int


def source_identity(path: str | Path) -> CacheSource:
    source = Path(path).expanduser().resolve(strict=True)
    info = source.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Video must be a local, regular file")
    return CacheSource(
        str(source),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_ctime_ns,
        info.st_mtime_ns,
    )


def _read_metadata(path: Path) -> dict[str, object]:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 8192:
                return {}
            payload = json.load(stream)
            return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


class VideoCache:
    def __init__(self, root: Path, limit_bytes: int = DEFAULT_LIMIT):
        self.root = root / f"video-v{CACHE_VERSION}"
        self.limit_bytes = max(0, int(limit_bytes))

    def _prepare(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CacheError("The video cache must be a private, user-owned directory")

    @staticmethod
    def key(source: CacheSource, settings: Mapping[str, object]) -> str:
        identity = asdict(source)
        # A second path to the same inode should reuse the same transcoding result.
        del identity["path"]
        encoded = json.dumps(
            {"version": CACHE_VERSION, "source": identity, "settings": dict(settings)},
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @contextlib.contextmanager
    def _lock(
        self,
        stripe: str,
        *,
        exclusive: bool,
        wait: bool = False,
        cancel: Callable[[], bool] | None = None,
    ) -> Iterator[None]:
        self._prepare()
        descriptor = os.open(
            self.root / f".lock-{stripe}",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            file_info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(file_info.st_mode)
                or file_info.st_uid != os.getuid()
                or file_info.st_nlink != 1
                or file_info.st_mode & 0o077
            ):
                raise CacheError("Unsafe cache lock")
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            while True:
                if cancel and cancel():
                    raise InterruptedError("Optimization cancelled")
                try:
                    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not wait:
                        raise
                    time.sleep(0.1)
            yield
        finally:
            os.close(descriptor)

    def artifact(self, key: str) -> Path:
        if not _KEY.fullmatch(key):
            raise ValueError("Invalid video cache key")
        return self.root / f"{key}.mp4"

    def _metadata_path(self, key: str) -> Path:
        return self.artifact(key).with_suffix(".json")

    def ready(self, key: str, *, touch: bool = True) -> Path | None:
        path = self.artifact(key)
        metadata_path = self._metadata_path(key)
        try:
            info = path.lstat()
            metadata = _read_metadata(metadata_path)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_size <= 0
                or metadata.get("key") != key
                or metadata.get("size") != info.st_size
                or metadata.get("mtime_ns") != info.st_mtime_ns
            ):
                return None
            if touch:
                with contextlib.suppress(OSError):
                    os.utime(metadata_path, None, follow_symlinks=False)
            return path
        except OSError:
            return None

    @contextlib.contextmanager
    def resolve(
        self,
        source: str | Path,
        settings: Mapping[str, object] | CacheSettings,
    ) -> Iterator[Path]:
        """Yield an immutable, leased cache copy or the original without waiting."""
        original = Path(source).expanduser()
        if not self.root.is_dir() or not self.limit_bytes:
            yield original
            return
        with contextlib.ExitStack() as stack:
            try:
                identity = source_identity(original)
                cache_settings: Mapping[str, object]
                if isinstance(settings, Mapping):
                    cache_settings = settings
                else:
                    cache_settings = settings.cache_fields()
                key = self.key(identity, cache_settings)
                stack.enter_context(self._lock(key[:2], exclusive=False))
                result = self.ready(key)
            except (OSError, ValueError, CacheError):
                result = None
            yield result or original

    @contextlib.contextmanager
    def job(
        self,
        key: str,
        *,
        cancel: Callable[[], bool] | None = None,
    ) -> Iterator[None]:
        self.artifact(key)
        with self._lock(key[:2], exclusive=True, wait=True, cancel=cancel):
            yield

    def require_space(self, estimate: int) -> None:
        self._prepare()
        if estimate > self.limit_bytes:
            raise CacheError("The estimated output is larger than the configured cache limit")
        if shutil.disk_usage(self.root).free < estimate + _MIN_FREE_BYTES:
            raise CacheError("Insufficient free storage for video optimization")

    @contextlib.contextmanager
    def temporary(self, key: str) -> Iterator[Path]:
        self.artifact(key)
        descriptor, name = tempfile.mkstemp(
            prefix=f".{key}.",
            suffix=".part.mp4",
            dir=self.root,
        )
        os.close(descriptor)
        path = Path(name)
        try:
            yield path
        finally:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()

    def commit(self, key: str, temporary: Path, source: CacheSource) -> Path:
        """Publish a validated artifact while the caller holds its exclusive job lock."""
        info = temporary.stat()
        target = self.artifact(key)
        if source_identity(source.path) != source:
            raise CacheError("The original video changed during optimization")
        if not info.st_size or info.st_size > self.limit_bytes:
            raise CacheError("The optimized output does not fit in the configured cache")
        with self._lock("admission", exclusive=True, wait=True):
            self._clean_locked(None, False, self.limit_bytes - info.st_size, exclude=key)
            used = sum(
                item.size for item in self._entries() if item.key != key and not item.temporary
            )
            if used + info.st_size > self.limit_bytes:
                raise CacheError("The cache is full and its entries are in use")
            descriptor, name = tempfile.mkstemp(prefix=f".{key}.", suffix=".json", dir=self.root)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(
                        {
                            "key": key,
                            "size": info.st_size,
                            "mtime_ns": info.st_mtime_ns,
                            "source": asdict(source),
                        },
                        stream,
                        ensure_ascii=True,
                        separators=(",", ":"),
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                with temporary.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
                os.replace(name, self._metadata_path(key))
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name)
        return target

    def _entries(self) -> list[_Entry]:
        result: list[_Entry] = []
        if not self.root.exists():
            return result
        self._prepare()
        for item in self.root.iterdir():
            match = _PART.fullmatch(item.name)
            key = match.group(1) if match else item.stem
            if not _KEY.fullmatch(key) or item.suffix != ".mp4":
                continue
            try:
                info = item.lstat()
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    continue
                is_ready = not match and self.ready(key, touch=False) is not None
                accessed = self._metadata_path(key).stat().st_mtime if is_ready else info.st_mtime
            except OSError:
                continue
            result.append(_Entry(key, str(item), info.st_size, accessed, is_ready, bool(match)))
        return result

    def info(self) -> dict[str, object]:
        entries = sorted(self._entries(), key=lambda entry: entry.accessed, reverse=True)
        return {
            "bytes": sum(item.size for item in entries),
            "limit_bytes": self.limit_bytes,
            "entries": [asdict(item) for item in entries],
        }

    def clean(
        self,
        keys: Sequence[str] | None = None,
        *,
        all_entries: bool = False,
    ) -> dict[str, int]:
        if keys is not None and any(not _KEY.fullmatch(key) for key in keys):
            raise ValueError("Invalid video cache key")
        if not self.root.exists():
            return {"entries": 0, "bytes": 0, "active": 0}
        with self._lock("admission", exclusive=True, wait=True):
            return self._clean_locked(
                set(keys) if keys is not None else None,
                all_entries,
                self.limit_bytes,
            )

    def _clean_locked(
        self,
        keys: set[str] | None,
        all_entries: bool,
        limit: int,
        *,
        exclude: str = "",
    ) -> dict[str, int]:
        entries = sorted(self._entries(), key=lambda entry: entry.accessed)
        used = sum(item.size for item in entries if not item.temporary)
        removed = released = active = 0
        for item in entries:
            if item.key == exclude:
                continue
            if keys is not None and not all_entries and item.key not in keys:
                continue
            try:
                with self._lock(item.key[:2], exclusive=True):
                    if not (
                        all_entries
                        or keys is not None
                        or used > limit
                        or not item.valid
                        or self._orphaned(item.key)
                    ):
                        continue
                    # Recheck entries that may have changed since enumeration.
                    actual = Path(item.path)
                    if not item.temporary and self.ready(item.key, touch=False) and not item.valid:
                        continue
                    size = actual.lstat().st_size
                    actual.unlink()
                    if not item.temporary:
                        self._metadata_path(item.key).unlink(missing_ok=True)
                        used -= size
                    removed += 1
                    released += size
            except BlockingIOError:
                active += 1
            except FileNotFoundError:
                continue
        self._clean_metadata()
        return {"entries": removed, "bytes": released, "active": active}

    def _orphaned(self, key: str) -> bool:
        source = _read_metadata(self._metadata_path(key)).get("source")
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            return True
        try:
            return asdict(source_identity(source["path"])) != source
        except (OSError, ValueError):
            return True

    def _clean_metadata(self) -> None:
        for path in self.root.glob("*.json"):
            key = path.stem
            if not _KEY.fullmatch(key):
                match = re.fullmatch(r"\.([a-f0-9]{64})\.[a-z0-9_]+", key)
                if not match:
                    continue
                key = match.group(1)
            try:
                with self._lock(key[:2], exclusive=True):
                    if path.name.startswith(".") or not self.artifact(key).is_file():
                        path.unlink(missing_ok=True)
            except BlockingIOError:
                continue


@dataclass(frozen=True)
class _Entry:
    key: str
    path: str
    size: int
    accessed: float
    valid: bool
    temporary: bool
