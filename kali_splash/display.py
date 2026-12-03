"""Read-only monitor discovery for the current graphical session."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace

_X11_OUTPUT = re.compile(
    r"^(\S+) connected (primary )?(\d+)x(\d+)([+-]\d+)([+-]\d+)"
    r"(?: (normal|left|right|inverted))?(?: |$)"
)
_X11_REFRESH = re.compile(r"\b(\d+(?:\.\d+)?)\*")
_TRANSFORMS = {
    "0": "normal",
    "1": "left",
    "2": "inverted",
    "3": "right",
    "4": "flipped",
    "5": "flipped-left",
    "6": "flipped-inverted",
    "7": "flipped-right",
    "90": "left",
    "180": "inverted",
    "270": "right",
    "flipped-90": "flipped-left",
    "flipped-180": "flipped-inverted",
    "flipped-270": "flipped-right",
}


@dataclass(frozen=True)
class Monitor:
    name: str
    width: int = 0
    height: int = 0
    x: int = 0
    y: int = 0
    primary: bool = False
    rotation: str = "normal"
    refresh: float | None = None


@dataclass(frozen=True)
class DisplaySession:
    backend: str
    monitors: tuple[Monitor, ...] = ()
    detail: str = ""

    def find(self, name: str | None) -> Monitor | None:
        if name in {None, "", "default"}:
            return next(
                (monitor for monitor in self.monitors if monitor.primary),
                self.monitors[0] if self.monitors else None,
            )
        return next((monitor for monitor in self.monitors if monitor.name == name), None)


def session_backend(environ: Mapping[str, str] | None = None) -> str:
    if environ is None:
        environ = os.environ
    display_type = environ.get("XDG_SESSION_TYPE", "").lower()
    if display_type == "wayland":
        return "wayland" if environ.get("WAYLAND_DISPLAY") else "none"
    if display_type == "x11":
        return "x11" if environ.get("DISPLAY") else "none"
    if environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    return "x11" if environ.get("DISPLAY") else "none"


def session_key(environ: Mapping[str, str] | None = None) -> str:
    """Hash the inherited session values, which never become path components."""
    if environ is None:
        environ = os.environ
    backend = session_backend(environ)
    display = environ.get("WAYLAND_DISPLAY" if backend == "wayland" else "DISPLAY", "")
    if backend == "x11":
        display = re.sub(r"(?<=:\d)\.\d+$", "", display)
    raw_key = f"{environ.get('XDG_SESSION_ID', '')}\0{backend}\0{display}"
    return hashlib.blake2s(raw_key.encode(errors="surrogateescape"), digest_size=8).hexdigest()


def parse_xrandr(output: str) -> tuple[Monitor, ...]:
    """Read active connector geometry, rotation and refresh from xrandr --current."""
    monitors: list[Monitor] = []
    active = False
    for line in output.splitlines():
        match = _X11_OUTPUT.match(line)
        if match:
            name, primary, width, height, x, y, rotation = match.groups()
            monitors.append(
                Monitor(
                    name,
                    int(width),
                    int(height),
                    int(x),
                    int(y),
                    bool(primary),
                    rotation or "normal",
                )
            )
            active = True
        elif line and not line[0].isspace():
            active = False
        elif active and (refresh := _X11_REFRESH.search(line)):
            monitors[-1] = replace(monitors[-1], refresh=float(refresh[1]))
    return tuple(monitors)


def _query(command: list[str], timeout: float) -> str:
    env = {**os.environ, "LC_ALL": "C"}
    result = subprocess.run(
        command,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )
    return result.stdout


def _sway_monitors(output: str) -> tuple[Monitor, ...]:
    monitors = []
    for item in json.loads(output):
        if not item.get("active") or item.get("non_desktop"):
            continue
        rect = item["rect"]
        refresh = (item.get("current_mode") or {}).get("refresh")
        transform = item.get("transform", "normal")
        monitors.append(
            Monitor(
                item["name"],
                int(rect["width"]),
                int(rect["height"]),
                int(rect["x"]),
                int(rect["y"]),
                rotation=_TRANSFORMS.get(transform, transform),
                refresh=float(refresh) / 1000 if refresh else None,
            )
        )
    return tuple(monitors)


def _hyprland_monitors(output: str) -> tuple[Monitor, ...]:
    monitors = []
    for item in json.loads(output):
        if item.get("disabled") or item.get("mirrorOf", "none") != "none":
            continue
        width, height = int(item["width"]), int(item["height"])
        transform = int(item.get("transform", 0))
        if transform % 2:
            width, height = height, width
        scale = float(item.get("scale", 1))
        monitors.append(
            Monitor(
                item["name"],
                round(width / scale),
                round(height / scale),
                int(item["x"]),
                int(item["y"]),
                rotation=_TRANSFORMS.get(str(transform), "normal"),
                refresh=float(item["refreshRate"]),
            )
        )
    return tuple(monitors)


def _detect_wayland(timeout: float) -> DisplaySession:
    queries = (
        ("SWAYSOCK", ["swaymsg", "-r", "-t", "get_outputs"], _sway_monitors),
        ("HYPRLAND_INSTANCE_SIGNATURE", ["hyprctl", "-j", "monitors"], _hyprland_monitors),
    )
    for marker, command, parser in queries:
        if os.environ.get(marker):
            try:
                monitors = parser(_query(command, timeout))
                if monitors:
                    return DisplaySession(
                        "wayland", monitors, "Fullscreen placement is compositor managed."
                    )
            except (
                OSError,
                subprocess.SubprocessError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                break
    return DisplaySession(
        "wayland",
        (Monitor("default", primary=True),),
        "Only the compositor-selected output is available.",
    )


def detect_displays(timeout: float = 1.5) -> DisplaySession:
    backend = session_backend()
    if backend == "wayland":
        return _detect_wayland(timeout)
    if backend == "none":
        return DisplaySession(backend, detail="No graphical session is available.")

    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            output = _query(["xrandr", "--current"], remaining)
            monitors = parse_xrandr(output)
            return DisplaySession("x11", monitors, "" if monitors else "No active X11 monitors.")
        except FileNotFoundError:
            return DisplaySession("x11", detail="xrandr is required to detect X11 monitors.")
        except (OSError, subprocess.SubprocessError):
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(remaining, 0.1))
    return DisplaySession("x11", detail="The X11 display did not respond in time.")
