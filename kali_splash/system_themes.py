"""Prepare native system appearance files in a marked, disposable staging tree."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import uuid
import zlib
from pathlib import Path
from typing import Any

from .config import read_json, state_lock
from .paths import atomic_write, private_directory

SYSTEM_MODULES = ("grub", "plymouth", "lightdm-gtk", "xfce-lock")
_MARKER = ".kali-splash-system-stage"
_LAYOUT = b"kali-splash-system-stage-v1\n"
_COLOR = re.compile("#[0-9a-fA-F]{6}")
_IDENTIFIER = re.compile("[a-f0-9]{32}")
_FILE_LIMIT = 4 * 1024 * 1024
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_GRUB = "boot/grub/themes/kali-splash-pro"
_PLYMOUTH = "usr/share/plymouth/themes/kali-splash-pro"
_GREETER = "usr/share/backgrounds/kali-splash-pro-greeter.png"
_XFCE_WALLPAPER = "usr/share/backgrounds/kali-splash-pro-xfce-lock.png"
_FILES = {
    "grub": (
        f"{_GRUB}/theme.txt",
        f"{_GRUB}/background.png",
        "etc/default/grub.d/90-kali-splash-pro.cfg",
    ),
    "plymouth": (
        f"{_PLYMOUTH}/kali-splash-pro.plymouth",
        f"{_PLYMOUTH}/kali-splash-pro.script",
    ),
    "lightdm-gtk": (
        _GREETER,
        "etc/lightdm/lightdm-gtk-greeter.conf.d/90-kali-splash-pro.conf",
    ),
    "xfce-lock": (_XFCE_WALLPAPER, "usr/share/doc/kali-splash-pro/xfce-lock-wallpaper.md"),
}


def _rgb(color: str) -> tuple[int, int, int]:
    if not isinstance(color, str) or not _COLOR.fullmatch(color):
        raise ValueError("Theme colors must use six hexadecimal digits, such as #182536")
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _png(top: str, bottom: str) -> bytes:
    first, last = _rgb(top), _rgb(bottom)
    width, height = 1024, 768
    compressor = zlib.compressobj(5)
    encoded = bytearray()

    def chunk(name: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
        )

    for y in range(height):
        row = bytes(
            (start * (height - 1 - y) + end * y) // (height - 1)
            for start, end in zip(first, last, strict=True)
        )
        encoded.extend(compressor.compress(b"\x00" + row * width))
    encoded.extend(compressor.flush())
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        _PNG_HEADER + chunk(b"IHDR", header) + chunk(b"IDAT", bytes(encoded)) + chunk(b"IEND", b"")
    )


def _plymouth(top: str, bottom: str, foreground: str) -> tuple[bytes, bytes]:
    def native(color: str) -> str:
        return ", ".join(f"{channel / 255:.5f}" for channel in _rgb(color))

    descriptor = (
        "[Plymouth Theme]\nName=Kali Splash Pro\n"
        "Description=Static gradient with built-in prompt presentation\nModuleName=script\n\n"
        "[script]\n"
        f"ImageDir=/{_PLYMOUTH}\nScriptFile=/{_PLYMOUTH}/kali-splash-pro.script\n"
    )
    script = f"""Window.SetBackgroundTopColor({native(top)});
Window.SetBackgroundBottomColor({native(bottom)});
prompt_sprite = Sprite();
prompt_sprite.SetOpacity(0);

fun draw_prompt(text) {{
    image = Image.Text(text, {native(foreground)});
    prompt_sprite.SetImage(image);
    prompt_sprite.SetX(Window.GetWidth() / 2 - image.GetWidth() / 2);
    prompt_sprite.SetY(Window.GetHeight() * 0.65);
    prompt_sprite.SetOpacity(1);
}}

fun normal() {{
    prompt_sprite.SetOpacity(0);
}}

fun password(prompt, bullets) {{
    masked = "";
    for (i = 0; i < bullets && i < 64; i++) {{
        masked += "*";
    }}
    draw_prompt(prompt + "  " + masked);
}}

fun question(prompt, entry) {{
    draw_prompt(prompt + "  " + entry);
}}

Plymouth.SetDisplayNormalFunction(normal);
Plymouth.SetDisplayPasswordFunction(password);
Plymouth.SetDisplayQuestionFunction(question);
"""
    return descriptor.encode(), script.encode()


def _render(
    module: str, top: str, bottom: str, foreground: str
) -> tuple[dict[str, bytes], list[str]]:
    if module not in _FILES:
        raise ValueError(f"Choose a system theme module: {', '.join(SYSTEM_MODULES)}")
    for color in (top, bottom, foreground):
        _rgb(color)
    paths = _FILES[module]
    if module == "plymouth":
        descriptor, script = _plymouth(top, bottom, foreground)
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read_string(descriptor.decode())
        if parsed["Plymouth Theme"]["ModuleName"] != "script":
            raise ValueError("Invalid generated Plymouth descriptor")
        return dict(zip(paths, (descriptor, script), strict=True)), [
            "Plymouth descriptor and script layout",
            "Password and question presentation callbacks included",
        ]
    image = _png(top, bottom)
    if module == "xfce-lock":
        instructions = f"""# Xfce desktop and lock background

Open Xfce **Desktop Settings**, select the display, and choose the staged PNG.
From the staging root its relative path is `{_XFCE_WALLPAPER}`. For ongoing
use, keep a copy in your normal user wallpaper folder and select that copy.

Xfce Screensaver derives the lock dialog background from the desktop
wallpaper on the display. This changes both surfaces when you select the file.
Repeat for other displays or workspaces when Xfce stores them separately.
To undo, reselect your previous wallpaper in Desktop Settings.

This stage contains images and these instructions. Configure the wallpaper
in your user session without changing Xfce Screensaver settings.

[Xfce Screensaver lock background source](https://github.com/xfce-mirror/xfce4-screensaver/blob/master/src/gs-lock-plug.c)
""".encode()
        return dict(zip(paths, (image, instructions), strict=True)), [
            "Selectable PNG and standalone Xfce Desktop Settings instructions",
            "Xfce shares the per-display desktop wallpaper with its lock dialog",
        ]
    if module == "lightdm-gtk":
        greeter = f"[greeter]\nbackground=/{_GREETER}\n".encode()
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read_string(greeter.decode())
        if dict(parsed["greeter"]) != {"background": f"/{_GREETER}"}:
            raise ValueError("Invalid generated LightDM GTK appearance configuration")
        return dict(zip(paths, (image, greeter), strict=True)), [
            "PNG gradient and appearance-only LightDM GTK keyfile",
        ]
    theme = f"""title-text: ""
desktop-image: "background.png"
desktop-color: "{top}"
terminal-left: "0"
terminal-top: "0"
terminal-width: "100%"
terminal-height: "100%"
terminal-border: "0"

+ boot_menu {{
  left = 18%
  top = 24%
  width = 64%
  height = 58%
  item_color = "{foreground}"
  selected_item_color = "#85d0ff"
  item_height = 35
  item_padding = 8
  item_spacing = 4
}}

+ label {{
  top = 91%
  left = 20%
  width = 60%
  align = "center"
  id = "__timeout__"
  text = "Booting in %d seconds"
  color = "{foreground}"
}}
""".encode()
    snippet = f'GRUB_THEME="/{_GRUB}/theme.txt"\n'.encode()
    subprocess.run(
        ["/bin/sh", "-n"],
        input=snippet,
        capture_output=True,
        check=True,
        timeout=3,
    )
    return dict(zip(paths, (theme, image, snippet), strict=True)), [
        "GRUB gfxmenu layout and PNG gradient",
        "GRUB defaults snippet passed shell syntax validation",
    ]


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read(path: Path, limit: int = _FILE_LIMIT) -> tuple[bytes, int] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o7022
            or info.st_size > limit
        ):
            raise ValueError(f"Expected a safe, user-owned regular staging file: {path}")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Staging file exceeds the size limit: {path}")
    return data, stat.S_IMODE(info.st_mode)


def _directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError(f"Expected an unshared, user-owned staging directory: {path}")


def _staging_root(root: Path, *, dry_run: bool = False, existing: bool = False) -> Path:
    path = root.expanduser().absolute()
    if os.geteuid() == 0 or path == Path("/") or path != path.resolve():
        raise PermissionError("Use a disposable staging directory owned by your non-root account")
    if not path.exists():
        if existing:
            raise FileNotFoundError(path)
        if dry_run:
            return path
        path.mkdir(mode=0o700)
    _directory(path)
    marker = path / _MARKER
    if marker.exists() or marker.is_symlink():
        private_directory(marker, create=False)
        current = _read(marker / "layout", 256)
        if current is None or current[0] != _LAYOUT:
            raise ValueError("Unrecognized system theme staging layout")
        return path
    if existing or next(path.iterdir(), None) is not None:
        raise ValueError("Choose an empty directory for the initial system theme staging tree")
    if not dry_run:
        private_directory(marker)
        atomic_write(marker / "layout", _LAYOUT)
    return path


def _destination(root: Path, relative: str, *, create: bool = False) -> Path:
    current = root
    for part in Path(relative).parts[:-1]:
        current /= part
        if create:
            current.mkdir(mode=0o755, exist_ok=True)
        try:
            _directory(current)
        except FileNotFoundError:
            if create:
                raise
            break
    return root / relative


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backup(root: Path, module: str, payload: dict[str, bytes]) -> Path:
    parent = private_directory(root / _MARKER / "snapshots")
    backup = parent / uuid.uuid4().hex
    backup.mkdir(mode=0o700)
    manifest: dict[str, Any] = {"module": module, "files": {}}
    for index, (name, data) in enumerate(payload.items()):
        current = _read(_destination(root, name))
        old_hash = None
        mode = None
        if current is not None:
            old_data, mode = current
            old_hash = _digest(old_data)
            atomic_write(backup / str(index), old_data)
        manifest["files"][name] = {"previous": old_hash, "mode": mode, "current": _digest(data)}
    atomic_write(backup / "manifest.json", json.dumps(manifest).encode())
    _sync(parent)
    return backup


def _restore(root: Path, backup: Path) -> tuple[str, list[str]]:
    private_directory(backup, create=False)
    manifest = read_json(backup / "manifest.json", limit=8192)
    module = manifest.get("module") if isinstance(manifest, dict) else None
    entries = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        not isinstance(module, str)
        or module not in _FILES
        or not isinstance(entries, dict)
        or set(entries) != set(_FILES[module])
    ):
        raise ValueError("Invalid system theme backup manifest")
    actions: list[tuple[str, bytes | None, int | None]] = []
    for index, name in enumerate(_FILES[module]):
        entry = entries[name]
        if not isinstance(entry, dict) or set(entry) != {"previous", "mode", "current"}:
            raise ValueError("Invalid system theme backup entry")
        current = _read(_destination(root, name))
        current_hash = _digest(current[0]) if current else None
        if current_hash not in (entry["previous"], entry["current"]):
            raise ValueError(f"Staged file changed after the backup: {name}")
        old = None
        if entry["previous"] is not None:
            original = _read(backup / str(index))
            if (
                original is None
                or _digest(original[0]) != entry["previous"]
                or not isinstance(entry["mode"], int)
                or not 0 <= entry["mode"] <= 0o777
            ):
                raise ValueError("The saved staging file failed integrity validation")
            old = original[0]
        actions.append((name, old, entry["mode"]))
    for name, content, mode in actions:
        if content is None:
            destination = _destination(root, name)
            try:
                destination.unlink()
            except FileNotFoundError:
                continue
            _sync(destination.parent)
        elif mode is not None:
            atomic_write(_destination(root, name, create=True), content, mode=mode)
    return module, list(entries)


def _recover(root: Path) -> None:
    control = root / _MARKER
    journal = _read(control / "transaction", 256)
    if journal is None:
        return
    identifier = journal[0].decode("ascii").strip()
    if not _IDENTIFIER.fullmatch(identifier):
        raise ValueError("Invalid staging transaction backup identifier")
    snapshots = private_directory(control / "snapshots", create=False)
    _restore(root, snapshots / identifier)
    (control / "transaction").unlink()
    _sync(control)


def stage_system_theme(
    root: Path,
    module: str,
    *,
    top: str = "#111827",
    bottom: str = "#25364f",
    foreground: str = "#edf5ff",
    dry_run: bool = False,
) -> dict[str, object]:
    payload, checks = _render(module, top, bottom, foreground)
    stage = _staging_root(root, dry_run=dry_run)
    report = {
        "module": module,
        "root": str(stage),
        "dry_run": dry_run,
        "activated": False,
        "files": [
            {"path": "/" + name, "bytes": len(data), "sha256": _digest(data)}
            for name, data in payload.items()
        ],
        "checks": checks,
    }
    if dry_run:
        return report
    control = stage / _MARKER
    with state_lock(control / "lock"):
        _recover(stage)
        backup = _backup(stage, module, payload)
        atomic_write(control / "transaction", backup.name.encode())
        try:
            for relative, content in payload.items():
                atomic_write(_destination(stage, relative, create=True), content, mode=0o644)
            (control / "transaction").unlink()
            _sync(control)
        except BaseException:
            _recover(stage)
            raise
    return {**report, "backup_id": backup.name}


def restore_system_theme(root: Path, backup_id: str) -> dict[str, object]:
    if not _IDENTIFIER.fullmatch(backup_id):
        raise ValueError("Invalid system theme backup identifier")
    stage = _staging_root(root, existing=True)
    control = stage / _MARKER
    with state_lock(control / "lock"):
        _recover(stage)
        snapshots = private_directory(control / "snapshots", create=False)
        module, files = _restore(stage, snapshots / backup_id)
    return {
        "module": module,
        "root": str(stage),
        "backup_id": backup_id,
        "restored": ["/" + name for name in files],
        "activated": False,
    }
