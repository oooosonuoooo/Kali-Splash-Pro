"""Optional X11 renderer embedded and supervised by Xfce’s own screensaver."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

from .config import available_media, load
from .display import session_backend
from .hardware import load_hardware
from .operations import effective_mode
from .paths import Paths

WINDOW = re.compile(r"(?:0x[0-9a-fA-F]{1,8}|[1-9][0-9]{0,9})\Z")
LOCKER = frozenset({"/usr/bin/xfce4-screensaver", "/usr/bin/xfce4-screensaver-preferences"})
MODULE = Path("/usr/libexec/xfce4-screensaver/kali-splash-pro")
_FORMATS = "mov,matroska,webm,avi,mpegts,mpeg,m4v,h264,hevc,ogg,flv,asf,ivf,rm,vc1"


def window_id(value: str) -> int:
    number = int(value, 16 if value.startswith("0x") else 10) if WINDOW.fullmatch(value) else 0
    if not 0 < number < 1 << 32:
        raise ValueError("Xfce did not supply a valid embedded X11 screensaver window")
    return number


def capabilities(executable: str) -> set[str]:
    checked = subprocess.run(
        [executable, "--no-config", "--list-options"],
        capture_output=True,
        text=True,
        check=True,
        timeout=3,
    )
    return set(re.findall(r"^\s+--([a-z][a-z0-9-]*)\s", checked.stdout, re.MULTILINE))


def render_command(
    executable: str, source: Path, xwindow: int, *, decoder: str, software: bool, options: set[str]
) -> list[str]:
    if not 0 < xwindow < 1 << 32 or not source.is_absolute():
        raise ValueError("An embedded X11 window and a local file are required")
    required = {
        "wid",
        "vo",
        "hwdec",
        "stop-screensaver",
        "demuxer-lavf-o",
        "load-scripts",
        "input-default-bindings",
        "input-vo-keyboard",
        "autoload-files",
        "access-references",
        "load-unsafe-playlists",
    }
    if not required <= options:
        raise ValueError("MPV is missing X11 embedding or media isolation options")
    command = [
        executable,
        "--no-config",
        "--load-scripts=no",
        "--terminal=no",
        "--autoload-files=no",
        "--access-references=no",
        "--load-unsafe-playlists=no",
        "--input-default-bindings=no",
        "--input-vo-keyboard=no",
        "--osc=no",
        "--osd-level=0",
        "--stop-screensaver=no",
        "--aid=no",
        "--sid=no",
        "--no-sub-auto",
        "--keep-open=no",
        "--loop-file=inf",
        f"--wid={xwindow}",
        "--gpu-api=opengl",
        "--demuxer-lavf-o=protocol_whitelist=[file],format_whitelist=[" + _FORMATS + "]",
    ]
    optional = {
        "input-cursor": "--input-cursor=no",
        "cursor-autohide": "--cursor-autohide=always",
        "load-stats-overlay": "--load-stats-overlay=no",
        "load-osd-console": "--load-osd-console=no",
        "load-auto-profiles": "--load-auto-profiles=no",
        "load-select": "--load-select=no",
        "load-positioning": "--load-positioning=no",
        "load-ytdl": "--load-ytdl=no",
        "ytdl": "--ytdl=no",
        "pause-on-minimize": "--pause-on-minimize=no",
        "input-builtin-dragging": "--input-builtin-dragging=no",
        "window-dragging": "--window-dragging=no",
    }
    command.extend(flag for key, flag in optional.items() if key in options)
    if software:
        command.extend(
            ("--vo=gpu,xv,x11", "--gpu-sw=yes", "--vd-lavc-threads=2", f"--hwdec={decoder}")
        )
    else:
        if decoder in ("no", "none") or "gpu-sw" not in options:
            raise ValueError("This MPV build cannot enforce hardware-only screensaver rendering")
        fallback = next(
            (
                name
                for name in ("hwdec-software-fallback", "vd-lavc-software-fallback")
                if name in options
            ),
            None,
        )
        if not fallback:
            raise ValueError("This MPV build cannot disable software decoding fallback")
        command.extend(("--vo=gpu", "--gpu-sw=no", f"--hwdec={decoder}", f"--{fallback}=no"))
    return [*command, "--", str(source)]


def status(paths: Paths) -> dict[str, Any]:
    settings = load(paths.config)
    return {
        "theme_installed": MODULE.is_file() and os.access(MODULE, os.X_OK),
        "x11": session_backend() == "x11",
        "xfce_locker_installed": Path("/usr/bin/xfce4-screensaver").is_file(),
        "configured_video": bool(settings.get("screensaver_video")),
    }


def render(paths: Paths) -> None:
    if os.geteuid() == 0 or session_backend() != "x11":
        raise ValueError("This screensaver engine requires an unprivileged X11 desktop")
    parent = Path(f"/proc/{os.getppid()}/exe").resolve()
    if str(parent) not in LOCKER:
        raise ValueError("Open this background engine from Xfce Screensaver Preferences")
    window = window_id(os.environ.get("XSCREENSAVER_WINDOW", ""))
    settings = load(paths.config)
    source = available_media(settings.get("screensaver_video", ""))
    if source is None:
        raise ValueError("No available screensaver video is configured")
    hardware = load_hardware(paths.state)
    mode = effective_mode(settings, hardware)
    software = mode == "compatibility" or (mode == "auto" and settings["allow_software"])
    preferred = hardware.decoder if hardware else None
    decoder = preferred if preferred else "auto" if software else "auto-safe"
    executable = shutil.which("mpv")
    if not executable:
        raise ValueError("MPV is required to render a screensaver")
    options = capabilities(executable)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("The screensaver source is not a regular local file")
        os.set_inheritable(fd, True)
        command = render_command(
            executable,
            Path(f"/proc/self/fd/{fd}"),
            window,
            decoder=decoder,
            software=software,
            options=options,
        )
        try:
            os.nice(8)
        except OSError:
            pass
        os.execv(executable, command)
    finally:
        os.close(fd)
