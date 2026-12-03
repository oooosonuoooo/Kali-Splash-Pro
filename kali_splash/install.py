"""Versioned user installation, XDG launcher management and release updates."""

from __future__ import annotations

import configparser
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .config import CONFIG_LIMIT, load, normalize, read_json, save, state_lock
from .paths import APP_ID, Paths, atomic_write, private_directory

REPOSITORY = "oooosonuoooo/Kali-Splash-Pro"
RELEASE_ASSET = re.compile(r"kali-splash-pro-[0-9]+\.[0-9]+\.[0-9]+-linux\.tar\.gz\Z")
MANAGED = "X-Kali-Splash-Pro-Managed=true"
MAX_ASSET = 32 * 1024 * 1024
ENTRY_LIMIT = 65_536
PORTABLE_FILES = {
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "install.sh",
    f"tools/{APP_ID}",
    f"tools/{APP_ID}.svg",
}
SOURCE_SUFFIXES = {".py", ".conf", ".glsl", ".lua", ".png"}
BACKUP_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9_]+\Z")


class _DesktopParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def distribution_packages() -> tuple[list[str], list[tuple[str, str]]]:
    try:
        distro = configparser.ConfigParser(interpolation=None)
        distro.read_string("[os]\n" + Path("/etc/os-release").read_text())
        identities = set(
            (distro["os"].get("ID", "") + " " + distro["os"].get("ID_LIKE", ""))
            .replace('"', "")
            .split()
        )
    except (OSError, configparser.Error):
        identities = set()
    checks = {
        "mpv": shutil.which("mpv") is not None,
        "ffmpeg": shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None,
        "tkinter": importlib.util.find_spec("tkinter") is not None,
        "xrandr": shutil.which("xrandr") is not None or not os.environ.get("DISPLAY"),
    }
    manager, packages = [], {}
    if identities & {"debian", "ubuntu", "kali", "linuxmint"}:
        manager = ["sudo", "apt-get", "install", "-y"]
        packages = {"tkinter": "python3-tk", "xrandr": "x11-xserver-utils"}
    elif identities & {"fedora", "rhel"}:
        manager = ["sudo", "dnf", "install", "-y"]
        packages = {"tkinter": "python3-tkinter", "xrandr": "xrandr", "ffmpeg": "ffmpeg-free"}
    elif identities & {"arch", "endeavouros"}:
        manager = ["sudo", "pacman", "-S", "--needed", "--noconfirm"]
        packages = {"tkinter": "tk", "xrandr": "xorg-xrandr"}
    missing = [
        (name, packages.get(name, name)) for name, available in checks.items() if not available
    ]
    return manager, missing


def launch_path(paths: Paths) -> Path:
    user = paths.bin / APP_ID
    if user.is_file() and os.access(user, os.X_OK):
        return user
    system = Path("/usr/bin") / APP_ID
    if system.is_file() and os.access(system, os.X_OK):
        return system
    raise ValueError("Install Kali Splash Pro before configuring desktop integration")


def _quoted_exec(value: Path) -> str:
    term = os.fspath(value)
    if any(ord(char) < 32 for char in term) or "=" in term:
        raise ValueError("Desktop launcher does not support this installation pathname")
    escaped = []
    for char in term:
        if char == "\\":
            escaped.append("\\\\\\\\")
        elif char in '"$`':
            escaped.append("\\\\" + char)
        elif char == "%":
            escaped.append("%%")
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def _entries(path: Path) -> dict[str, str]:
    parser = _DesktopParser(interpolation=None, strict=True)
    try:
        parser.read_string(_read_regular(path, ENTRY_LIMIT).decode("utf-8"))
        return dict(parser["Desktop Entry"])
    except (OSError, configparser.Error, KeyError, ValueError):
        return {}


def autostart_status(paths: Paths) -> dict[str, Any]:
    values = _entries(paths.autostart)
    try:
        command = _quoted_exec(launch_path(paths)) + " play --login"
    except ValueError:
        command = ""
    valid = (
        bool(command)
        and values.get("Exec") == command
        and values.get("X-Kali-Splash-Pro-Managed") == "true"
    )
    try_exec = values.get("TryExec", "").strip()
    try:
        command_words = shlex.split(values.get("Exec", ""), posix=True)
    except ValueError:
        command_words = []
    executable = valid or (
        bool(command_words) and shutil.which(command_words[0].replace("%%", "%")) is not None
    )
    desktops = set(os.environ.get("XDG_CURRENT_DESKTOP", "").split(":")) - {""}
    only = set(values.get("OnlyShowIn", "").split(";")) - {""}
    excluded = set(values.get("NotShowIn", "").split(";")) - {""}
    enabled = (
        values.get("Type") == "Application"
        and executable
        and (not try_exec or shutil.which(try_exec) is not None)
        and (not only or bool(only & desktops))
        and not (excluded & desktops)
        and values.get("Hidden", "false").lower() != "true"
        and values.get("X-GNOME-Autostart-enabled", "true").lower() != "false"
    )
    return {"enabled": enabled, "valid": valid, "legacy": enabled and not valid}


def _desktop_file(executable: Path, *, autostart: bool, enabled: bool = True) -> bytes:
    action = "play --login" if autostart else "gui"
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        "Name=Kali Splash Pro",
        "Comment=Configure and play a video splash when you sign in",
        f"Exec={_quoted_exec(executable)} {action}",
        "Terminal=false",
        MANAGED,
    ]
    if autostart:
        lines += [
            f"Hidden={'false' if enabled else 'true'}",
            "NoDisplay=true",
            f"X-GNOME-Autostart-enabled={'true' if enabled else 'false'}",
        ]
    else:
        lines += [
            "Icon=kali-splash-pro",
            "Categories=Settings;",
            "StartupNotify=true",
            "StartupWMClass=KaliSplashPro",
        ]
    return ("\n".join(lines) + "\n").encode()


def _refresh_icon_cache(paths: Paths, *, force: bool = False) -> None:
    """Refresh only this account's hicolor cache when the managed icon changes."""
    theme_dir = paths.data_home / "icons" / "hicolor"
    icon = theme_dir / "scalable/apps/kali-splash-pro.svg"
    cache = theme_dir / "icon-theme.cache"
    try:
        info = theme_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return
        try:
            cache_info = cache.lstat()
        except FileNotFoundError:
            cache_info = None
        if cache_info is not None and (
            not stat.S_ISREG(cache_info.st_mode) or cache_info.st_uid != os.getuid()
        ):
            return
        if not force:
            icon_info = icon.lstat()
            if not stat.S_ISREG(icon_info.st_mode) or icon_info.st_uid != os.getuid():
                return
            if cache_info is not None and cache_info.st_mtime_ns >= icon_info.st_mtime_ns:
                return
        updater = shutil.which("gtk-update-icon-cache")
        if updater:
            subprocess.run(
                [updater, "--force", "--ignore-theme-index", str(theme_dir)],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        return


def set_autostart(paths: Paths, enabled: bool) -> None:
    with state_lock(paths.state / "install.lock"):
        _recover_interrupted(paths)
        atomic_write(
            paths.autostart, _desktop_file(launch_path(paths), autostart=True, enabled=enabled)
        )


def ensure_shortcuts(paths: Paths, *, enable: bool | None = None) -> None:
    state = autostart_status(paths)
    executable = launch_path(paths)
    atomic_write(paths.desktop, _desktop_file(executable, autostart=False))
    atomic_write(
        paths.autostart,
        _desktop_file(
            executable, autostart=True, enabled=state["enabled"] if enable is None else enable
        ),
    )
    _refresh_icon_cache(paths)


def _legacy_configs(paths: Paths, root: Path, supplied: Path | None) -> list[Path]:
    return list(
        dict.fromkeys(
            item
            for item in (
                supplied,
                root / "config.json",
                paths.home / "Applications/Kali-Splash-Pro/config.json",
                paths.home / "KaliSplashPro/config.json",
            )
            if item is not None
        )
    )


def _read_regular(path: Path, limit: int) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f"Expected a regular file no larger than {limit} bytes: {path}")
        contents = stream.read(limit + 1)
    if len(contents) > limit:
        raise ValueError(f"File exceeds the limit of {limit} bytes: {path}")
    return contents


def _backup(paths: Paths, tracked: dict[str, Path]) -> Path:
    parent = private_directory(paths.state / "install-backups")
    prefix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    manifest: dict[str, dict[str, str | int] | None] = {}
    for name, file in tracked.items():
        if file.is_symlink():
            manifest[name] = {"link": os.readlink(file)}
        elif file.is_file():
            atomic_write(directory / name, _read_regular(file, CONFIG_LIMIT))
            manifest[name] = {"file": name, "mode": stat.S_IMODE(file.stat().st_mode)}
        elif file.exists():
            raise ValueError(f"Installation destination is not a file: {file}")
        else:
            manifest[name] = None
    atomic_write(directory / "manifest.json", (json.dumps(manifest) + "\n").encode())
    _sync_directory(parent)
    return directory


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_symlink(destination: Path, target: str | Path) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ksp-link-", dir=destination.parent) as workspace:
        link = Path(workspace) / "link"
        link.symlink_to(target)
        os.replace(link, destination)
    _sync_directory(destination.parent)


def _matches_file(path: Path, data: bytes) -> bool:
    try:
        return _read_regular(path, len(data)) == data
    except (OSError, ValueError):
        return False


def _tracked(paths: Paths) -> dict[str, Path]:
    return {
        "current": paths.data / "current",
        "launcher": paths.bin / APP_ID,
        "desktop": paths.desktop,
        "autostart": paths.autostart,
        "config": paths.config,
        "icon": paths.data_home / "icons/hicolor/scalable/apps/kali-splash-pro.svg",
    }


def _restore(directory: Path, paths: Paths, *, restore_config: bool) -> None:
    manifest = read_json(directory / "manifest.json", ENTRY_LIMIT)
    tracked = _tracked(paths)
    if not isinstance(manifest, dict) or set(manifest) != set(tracked):
        raise ValueError("Incomplete rollback backup manifest")
    actions: list[tuple[Path, str | bytes | None, int | None]] = []
    for name, destination in tracked.items():
        if name == "config" and not restore_config:
            continue
        entry = manifest[name]
        if entry is None:
            actions.append((destination, None, None))
        elif isinstance(entry, dict) and set(entry) == {"link"} and isinstance(entry["link"], str):
            actions.append((destination, entry["link"], None))
        elif (
            isinstance(entry, dict)
            and entry.get("file") == name
            and isinstance(entry.get("mode"), int)
            and 0 <= entry["mode"] <= 0o777
        ):
            actions.append(
                (destination, _read_regular(directory / name, CONFIG_LIMIT), entry["mode"])
            )
        else:
            raise ValueError(f"Invalid rollback backup entry: {name}")
    for destination, value, mode in actions:
        if value is None:
            destination.unlink(missing_ok=True)
        elif isinstance(value, str):
            _atomic_symlink(destination, value)
        elif mode is not None:
            atomic_write(destination, value, mode=mode)


def _backup_identifier(path: Path) -> str:
    name = _read_regular(path, 128).decode("ascii").strip()
    if not BACKUP_NAME.fullmatch(name):
        raise ValueError("Invalid rollback backup identifier")
    return name


def _recover_interrupted(paths: Paths) -> None:
    pending = paths.state / "install-transaction"
    try:
        name = _backup_identifier(pending)
    except FileNotFoundError:
        return
    try:
        committed = _backup_identifier(paths.state / "last-install-backup") == name
    except FileNotFoundError:
        committed = False
    if not committed:
        directory = private_directory(paths.state / "install-backups" / name, create=False)
        _restore(directory, paths, restore_config=True)
    pending.unlink(missing_ok=True)


def _begin_transaction(paths: Paths, tracked: dict[str, Path]) -> Path:
    backup = _backup(paths, tracked)
    atomic_write(paths.state / "install-transaction", (backup.name + "\n").encode())
    return backup


def _commit_transaction(paths: Paths, backup: Path) -> None:
    atomic_write(paths.state / "last-install-backup", (backup.name + "\n").encode())
    (paths.state / "install-transaction").unlink(missing_ok=True)


def _source_files(source: Path) -> dict[str, Path]:
    package = source / "kali_splash"
    if package.is_symlink() or not package.is_dir():
        raise ValueError("Installation source has no regular kali_splash directory")
    files = {
        f"kali_splash/{path.name}": path
        for path in package.iterdir()
        if path.suffix in SOURCE_SUFFIXES and not path.name.startswith(".")
    }
    launcher = source / "tools/kali-splash-pro"
    if launcher.parent.is_symlink():
        raise ValueError("Installation tools directory may not be a symbolic link")
    if not launcher.is_file():
        launcher = source / APP_ID
    files[APP_ID] = launcher
    icon = source / "tools/kali-splash-pro.svg"
    if not icon.is_file():
        icon = source / "kali-splash-pro.svg"
    if icon.is_file():
        files["kali-splash-pro.svg"] = icon
    if "kali_splash/cli.py" not in files or not launcher.is_file():
        raise ValueError("Incomplete installation source")
    if any(path.is_symlink() or not path.is_file() for path in files.values()):
        raise ValueError("Installation files must be regular files")
    return files


def _matches_payload(root: Path, payload: dict[str, bytes]) -> bool:
    if (
        root.is_symlink()
        or (root / "kali_splash").is_symlink()
        or not os.access(root / APP_ID, os.X_OK)
    ):
        return False
    try:
        return all(
            _read_regular(root / name, len(content)) == content for name, content in payload.items()
        )
    except (OSError, ValueError):
        return False


def install(
    paths: Paths,
    source: Path,
    *,
    legacy: Path | None = None,
    enable: bool | None = None,
    dry_run: bool = False,
    with_dependencies: bool = False,
) -> dict[str, Any]:
    dependency_command, missing = distribution_packages()
    files = _source_files(source)
    digest = hashlib.sha256()
    payload: dict[str, bytes] = {}
    remaining = MAX_ASSET
    for name, file in sorted(files.items()):
        data = _read_regular(file, remaining)
        remaining -= len(data)
        digest.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
        payload[name] = data
    revision = f"{__version__}-{digest.hexdigest()[:12]}"
    version_root = paths.data / "versions"
    final = version_root / revision
    tracked = _tracked(paths)
    detected_legacy = next(
        (
            path
            for path in _legacy_configs(paths, source, legacy)
            if path.is_file() and not path.is_symlink()
        ),
        None,
    )
    report = {
        "version": __version__,
        "installation": str(final),
        "missing_dependencies": missing,
        "legacy_config": str(detected_legacy) if detected_legacy else "",
        "dry_run": dry_run,
    }
    if dry_run:
        return report
    if missing:
        if not with_dependencies or not dependency_command:
            raise ValueError(
                "Missing dependencies: "
                + ", ".join(name for name, package in missing)
                + ". Run the installer with --dependencies or use your package manager."
            )
        subprocess.run(dependency_command + [package for name, package in missing], check=True)
        if distribution_packages()[1]:
            raise ValueError("Some required dependencies are still unavailable")
    with state_lock(paths.state / "install.lock"):
        _recover_interrupted(paths)
        private_directory(paths.data)
        private_directory(version_root)
        if not _matches_payload(final, payload):
            final = next(
                (
                    candidate
                    for candidate in sorted(version_root.glob(f"{revision}-*"))
                    if _matches_payload(candidate, payload)
                ),
                final,
            )
        if not _matches_payload(final, payload):
            with tempfile.TemporaryDirectory(prefix=".stage-", dir=version_root) as directory:
                stage = Path(directory) / "app"
                stage.mkdir(mode=0o700)
                for name, data in payload.items():
                    atomic_write(stage / name, data, mode=0o755 if name == APP_ID else 0o644)
                check = subprocess.run(
                    ["/usr/bin/python3", "-I", stage / APP_ID, "--version"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                if check.stdout.strip() != __version__:
                    raise ValueError("Staged application reported an unexpected version")
                if final.exists() or final.is_symlink():
                    # Keep the existing version in place until the repaired copy is ready.
                    final = version_root / f"{revision}-{Path(directory).name[7:]}"
                os.replace(stage, final)
                _sync_directory(version_root)
        config = None
        if paths.config.exists() or paths.config.is_symlink():
            load(paths.config)
        elif detected_legacy is not None:
            config = normalize(
                read_json(detected_legacy, CONFIG_LIMIT), legacy_base=detected_legacy.parent
            )
        old_status = autostart_status(paths)
        enabled = old_status["enabled"] if enable is None else enable
        current_target = Path("versions") / final.name
        launcher_target = paths.data / "current" / APP_ID
        icon = payload.get("kali-splash-pro.svg")
        if (
            config is None
            and tracked["current"].is_symlink()
            and Path(os.readlink(tracked["current"])) == current_target
            and tracked["launcher"].is_symlink()
            and Path(os.readlink(tracked["launcher"])) == launcher_target
            and _matches_file(paths.desktop, _desktop_file(paths.bin / APP_ID, autostart=False))
            and _matches_file(
                paths.autostart, _desktop_file(paths.bin / APP_ID, autostart=True, enabled=enabled)
            )
            and (icon is None or _matches_file(tracked["icon"], icon))
        ):
            previous = paths.state / "last-install-backup"
            prior_backup = (
                str(paths.state / "install-backups" / _backup_identifier(previous))
                if previous.is_file()
                else None
            )
            _refresh_icon_cache(paths)
            return {
                **report,
                "installation": str(final),
                "backup": prior_backup,
                "autostart": old_status,
                "unchanged": True,
            }
        backup = _begin_transaction(paths, tracked)
        try:
            if config is not None:
                save(paths.config, config)
            _atomic_symlink(tracked["current"], current_target)
            _atomic_symlink(tracked["launcher"], launcher_target)
            if icon is not None:
                atomic_write(tracked["icon"], icon, mode=0o644)
            ensure_shortcuts(paths, enable=enabled)
            _commit_transaction(paths, backup)
        except BaseException:
            _recover_interrupted(paths)
            raise
    return {
        **report,
        "installation": str(final),
        "backup": str(backup),
        "autostart": autostart_status(paths),
    }


def rollback(paths: Paths, backup: str | None = None, *, restore_config: bool = False) -> Path:
    with state_lock(paths.state / "install.lock"):
        _recover_interrupted(paths)
        name = backup or _backup_identifier(paths.state / "last-install-backup")
        if not BACKUP_NAME.fullmatch(name):
            raise ValueError("Invalid rollback backup identifier")
        directory = private_directory(paths.state / "install-backups" / name, create=False)
        previous = _begin_transaction(paths, _tracked(paths))
        try:
            _restore(directory, paths, restore_config=restore_config)
            _commit_transaction(paths, previous)
        except BaseException:
            _recover_interrupted(paths)
            raise
        _refresh_icon_cache(paths, force=True)
        return directory


def uninstall(paths: Paths, *, remove_config: bool = False) -> Path:
    with state_lock(paths.state / "install.lock"):
        _recover_interrupted(paths)
        tracked = _tracked(paths)
        backup = _begin_transaction(paths, tracked)
        try:
            for field in ("desktop", "autostart"):
                destination = tracked[field]
                if _entries(destination).get("X-Kali-Splash-Pro-Managed") == "true":
                    destination.unlink(missing_ok=True)
            current = tracked["current"]
            launcher = tracked["launcher"]
            if launcher.is_symlink() and Path(os.readlink(launcher)) == current / APP_ID:
                launcher.unlink()
            if current.is_symlink() and Path(os.readlink(current)).parent == Path("versions"):
                try:
                    installed_icon = _read_regular(current / f"{APP_ID}.svg", ENTRY_LIMIT)
                    if _read_regular(tracked["icon"], ENTRY_LIMIT) == installed_icon:
                        tracked["icon"].unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
                current.unlink()
            if remove_config:
                tracked["config"].unlink(missing_ok=True)
            _commit_transaction(paths, backup)
        except BaseException:
            _recover_interrupted(paths)
            raise
        _refresh_icon_cache(paths, force=True)
        return backup


def repair_shortcuts(paths: Paths) -> None:
    """Recover interrupted installation and regenerate the managed desktop entries."""
    with state_lock(paths.state / "install.lock"):
        _recover_interrupted(paths)
        status = autostart_status(paths)
        launcher = launch_path(paths)
        if _matches_file(paths.desktop, _desktop_file(launcher, autostart=False)) and _matches_file(
            paths.autostart,
            _desktop_file(launcher, autostart=True, enabled=status["enabled"]),
        ):
            _refresh_icon_cache(paths)
            return
        _begin_transaction(paths, _tracked(paths))
        try:
            ensure_shortcuts(paths)
            # A shortcut repair must keep the rollback pointer for the last app release.
            (paths.state / "install-transaction").unlink()
            _sync_directory(paths.state)
        except BaseException:
            _recover_interrupted(paths)
            raise


def _gh(*arguments: str, timeout: int = 45) -> str:
    return subprocess.run(
        ["gh", *arguments], text=True, capture_output=True, timeout=timeout, check=True
    ).stdout


def _extract_release(archive: Path, directory: Path, expected: str) -> Path:
    if archive.stat().st_size > MAX_ASSET:
        raise ValueError("Release download exceeds the size limit")
    with tarfile.open(archive, "r:gz") as bundle:
        count = total = 0
        destinations = set()
        for member in bundle:
            relative = Path(member.name)
            payload = Path(*relative.parts[1:])
            count += 1
            total += member.size
            if (
                count > 400
                or total > MAX_ASSET
                or relative.is_absolute()
                or ".." in relative.parts
                or not relative.parts
                or relative.parts[0] != expected
                or not (member.isdir() or member.isfile())
                or relative in destinations
            ):
                raise ValueError("Invalid release archive member")
            if member.isdir():
                if payload.as_posix() not in (".", "kali_splash", "tools"):
                    raise ValueError("Unexpected directory in release archive")
            elif payload.as_posix() not in PORTABLE_FILES and not (
                len(payload.parts) == 2
                and payload.parts[0] == "kali_splash"
                and payload.suffix in SOURCE_SUFFIXES
                and re.fullmatch(r"[a-zA-Z0-9_-]+\.[a-z]+", payload.name)
            ):
                raise ValueError("Unexpected file in release archive")
            destinations.add(relative)
            target = directory / relative
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                stream = bundle.extractfile(member)
                if stream is None:
                    raise ValueError("Unreadable release archive member")
                with stream:
                    contents = stream.read(member.size + 1)
                if len(contents) != member.size:
                    raise ValueError("Incomplete release archive member")
                atomic_write(target, contents)
    required = {"kali_splash/__init__.py", "kali_splash/cli.py", f"tools/{APP_ID}"}
    if any(Path(expected) / path not in destinations for path in required):
        raise ValueError("Incomplete release archive")
    return directory / expected


def update(paths: Paths, *, check: bool = False) -> dict[str, Any]:
    release = json.loads(
        _gh(
            "release",
            "view",
            "--repo",
            REPOSITORY,
            "--json",
            "tagName,isPrerelease,isDraft,url,assets",
        )
    )
    tag = release["tagName"]
    if (
        release["isPrerelease"]
        or release["isDraft"]
        or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag)
    ):
        raise ValueError("Latest release is not a recognized stable version")
    candidate = tuple(map(int, tag[1:].split(".")))
    current = tuple(map(int, __version__.split(".")))
    if check or candidate <= current:
        return {
            "current": __version__,
            "latest": tag[1:],
            "available": candidate > current,
            "release": release["url"],
        }
    launcher = paths.bin / APP_ID
    if not launcher.is_symlink() or Path(os.readlink(launcher)) != paths.data / "current" / APP_ID:
        raise ValueError("Use your system package manager to update this system installation")
    folder = f"kali-splash-pro-{tag[1:]}-linux"
    asset = f"{folder}.tar.gz"
    if not RELEASE_ASSET.fullmatch(asset):
        raise ValueError("Unrecognized release artifact name")
    asset_size = next(
        (item.get("size") for item in release["assets"] if item.get("name") == asset),
        None,
    )
    if not isinstance(asset_size, int) or not 0 < asset_size <= MAX_ASSET:
        raise ValueError("The release has no portable archive of a supported size")
    with tempfile.TemporaryDirectory(prefix="ksp-release-") as temporary:
        root = Path(temporary)
        _gh(
            "release",
            "download",
            tag,
            "--repo",
            REPOSITORY,
            "--pattern",
            asset,
            "--dir",
            temporary,
            timeout=120,
        )
        archive = root / asset
        if archive.stat().st_size != asset_size:
            raise ValueError("Downloaded archive size does not match the release metadata")
        _gh(
            "attestation",
            "verify",
            str(archive),
            "--repo",
            REPOSITORY,
            "--signer-workflow",
            f"{REPOSITORY}/.github/workflows/release.yml",
            "--source-ref",
            f"refs/tags/{tag}",
            "--deny-self-hosted-runners",
        )
        source = _extract_release(archive, root, folder)
        command = ["/usr/bin/python3", "-I", str(source / "tools" / APP_ID)]
        version = subprocess.run(
            [*command, "--version"],
            cwd=source,
            check=True,
            text=True,
            capture_output=True,
            timeout=15,
        )
        if version.stdout.strip() != tag[1:]:
            raise ValueError("Attested release contents disagree with the requested version")
        result = subprocess.run(
            [*command, "install", "--json"],
            cwd=source,
            check=True,
            text=True,
            capture_output=True,
            timeout=120,
        )
        return {
            "previous": __version__,
            "installed": tag[1:],
            "release": release["url"],
            "installer_output": result.stdout.strip(),
        }
