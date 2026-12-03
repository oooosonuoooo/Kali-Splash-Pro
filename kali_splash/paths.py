"""XDG paths and atomic writes for per-user application state."""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

APP_ID = "kali-splash-pro"


def xdg(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value) if value and Path(value).is_absolute() else default


def private_directory(path: Path, *, create: bool = True) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"Expected a private directory owned by this account: {path}")
    return path


def atomic_write(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Write to this directory and replace the destination entry atomically."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def exclusive_write(path: Path, data: bytes) -> None:
    """Publish a complete file without replacing an existing destination entry."""
    if not path.parent.is_dir():
        raise FileNotFoundError(f"Export directory does not exist: {path.parent}")
    with tempfile.TemporaryDirectory(prefix=".ksp-export-", dir=path.parent) as directory:
        temp = Path(directory) / "export"
        atomic_write(temp, data)
        os.link(temp, path, follow_symlinks=False)


@dataclass(frozen=True)
class Paths:
    config_home: Path
    data_home: Path
    cache_home: Path
    state_home: Path
    home: Path
    runtime_home: Path | None

    @classmethod
    def current(cls) -> Paths:
        home = Path.home()
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        return cls(
            xdg("XDG_CONFIG_HOME", home / ".config"),
            xdg("XDG_DATA_HOME", home / ".local/share"),
            xdg("XDG_CACHE_HOME", home / ".cache"),
            xdg("XDG_STATE_HOME", home / ".local/state"),
            home,
            Path(runtime) if runtime and Path(runtime).is_absolute() else None,
        )

    @property
    def config(self) -> Path:
        return self.config_home / APP_ID / "config.json"

    @property
    def data(self) -> Path:
        return self.data_home / APP_ID

    @property
    def cache(self) -> Path:
        return self.cache_home / APP_ID / "media-v2"

    @property
    def state(self) -> Path:
        return self.state_home / APP_ID

    @property
    def autostart(self) -> Path:
        return self.config_home / "autostart/kali-splash-startup.desktop"

    @property
    def desktop(self) -> Path:
        return self.data_home / "applications/kali-splash-pro.desktop"

    @property
    def bin(self) -> Path:
        return self.home / ".local/bin"

    def runtime(self) -> Path:
        fallback = self.state / "runtime"
        if self.runtime_home is not None:
            try:
                private_directory(self.runtime_home, create=False)
                return private_directory(self.runtime_home / APP_ID)
            except (OSError, ValueError):
                pass
        return private_directory(fallback)
