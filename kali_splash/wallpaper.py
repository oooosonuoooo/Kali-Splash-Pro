"""Opt-in Xfwm4 wallpaper playback on a mouse-transparent desktop window."""

from __future__ import annotations

import ctypes as C
import os
import selectors
import shutil
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Self

from .display import Monitor, detect_displays, session_backend
from .mpv import GPUS, SOFTWARE_OUTPUTS, MpvProcess, PlaybackOptions, end_processes
from .mpv_capabilities import cached_flags
from .playback_control import (
    PlaybackBusy,
    active,
    owned_endpoint,
    receive_stop,
    send_stop,
    signal_receiver,
)

_POINTER = C.c_void_p
_ULONG = C.c_ulong
_INT = C.c_int
_UINT = C.c_uint
_CHAR = C.c_char_p
_ALL_WORKSPACES = 0xFFFFFFFF
_X_ERROR_HANDLER = C.CFUNCTYPE(_INT, _POINTER, _POINTER)
_X_ERROR_LOCK = threading.Lock()


class WallpaperUnavailable(RuntimeError):
    """The graphical session cannot safely host this wallpaper."""


def _xfdesktop_icons_disabled() -> bool:
    try:
        query = subprocess.run(
            ["xfconf-query", "-c", "xfce4-desktop", "-p", "/desktop-icons/style"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=1,
            check=True,
        )
        return query.stdout.strip() == "0"
    except (OSError, subprocess.SubprocessError):
        return False


class _Desktop(AbstractContextManager["_Desktop"]):
    def __enter__(self) -> Self:
        if session_backend() != "x11":
            raise WallpaperUnavailable("Kali Splash Pro wallpaper requires Xfwm4 on X11.")
        try:
            self.xlib = C.CDLL("libX11.so.6")
            self.shape = C.CDLL("libXext.so.6")
        except OSError as error:
            raise WallpaperUnavailable("The X11 and X Shape libraries are required.") from error
        self._bind_api()
        self.display = self.xlib.XOpenDisplay(None)
        if not self.display:
            raise WallpaperUnavailable("Could not connect to the active X11 display.")
        try:
            self.root = int(self.xlib.XDefaultRootWindow(self.display))
            with self._ignore_closed_clients():
                self._verify_desktop()
            return self
        except BaseException:
            self.xlib.XCloseDisplay(self.display)
            raise

    def __exit__(self, *_exc: object) -> None:
        self.xlib.XCloseDisplay(self.display)

    def _bind_api(self) -> None:
        for name, result, args in (
            ("XOpenDisplay", _POINTER, (_CHAR,)),
            ("XCloseDisplay", _INT, (_POINTER,)),
            ("XDefaultRootWindow", _ULONG, (_POINTER,)),
            ("XInternAtom", _ULONG, (_POINTER, _CHAR, _INT)),
            (
                "XCreateSimpleWindow",
                _ULONG,
                (_POINTER, _ULONG, _INT, _INT, _UINT, _UINT, _UINT, _ULONG, _ULONG),
            ),
            (
                "XChangeProperty",
                _INT,
                (_POINTER, _ULONG, _ULONG, _ULONG, _INT, _INT, _POINTER, _INT),
            ),
            (
                "XGetWindowProperty",
                _INT,
                (
                    _POINTER,
                    _ULONG,
                    _ULONG,
                    C.c_long,
                    C.c_long,
                    _INT,
                    _ULONG,
                    C.POINTER(_ULONG),
                    C.POINTER(_INT),
                    C.POINTER(_ULONG),
                    C.POINTER(_ULONG),
                    C.POINTER(_POINTER),
                ),
            ),
            ("XFree", _INT, (_POINTER,)),
            ("XStoreName", _INT, (_POINTER, _ULONG, _CHAR)),
            ("XMapWindow", _INT, (_POINTER, _ULONG)),
            ("XSync", _INT, (_POINTER, _INT)),
            ("XSetErrorHandler", _POINTER, (_POINTER,)),
        ):
            function = getattr(self.xlib, name)
            function.argtypes = args
            function.restype = result
        self.shape.XShapeQueryVersion.argtypes = (_POINTER, C.POINTER(_INT), C.POINTER(_INT))
        self.shape.XShapeQueryVersion.restype = _INT
        self.shape.XShapeCombineRectangles.argtypes = (
            _POINTER,
            _ULONG,
            _INT,
            _INT,
            _INT,
            _POINTER,
            _INT,
            _INT,
            _INT,
        )
        self.shape.XShapeCombineRectangles.restype = None

    @contextmanager
    def _ignore_closed_clients(self) -> Iterator[None]:
        # A window from _NET_CLIENT_LIST can be destroyed before WM_CLASS
        # arrives. Xlib's default handler exits the process on BadWindow.
        previous = None

        @_X_ERROR_HANDLER
        def handler(display: int, event: int) -> int:
            if display != self.display and previous:
                return int(C.cast(previous, _X_ERROR_HANDLER)(display, event))
            return 0

        with _X_ERROR_LOCK:
            previous = self.xlib.XSetErrorHandler(handler)
            try:
                yield
            finally:
                self.xlib.XSetErrorHandler(previous)

    def atom(self, name: str) -> int:
        return int(self.xlib.XInternAtom(self.display, name.encode("ascii"), 0))

    def property(self, window: int, name: str) -> tuple[int, ...] | bytes:
        kind, fmt, count, tail, data = _ULONG(), _INT(), _ULONG(), _ULONG(), _POINTER()
        result = self.xlib.XGetWindowProperty(
            self.display,
            window,
            self.atom(name),
            0,
            1024,
            0,
            0,
            C.byref(kind),
            C.byref(fmt),
            C.byref(count),
            C.byref(tail),
            C.byref(data),
        )
        if not data:
            return b""
        try:
            if result or not kind.value or tail.value:
                return b""
            if fmt.value == 8:
                return C.string_at(data, count.value)
            if fmt.value == 32:
                return tuple(C.cast(data, C.POINTER(_ULONG))[i] for i in range(count.value))
            return b""
        finally:
            self.xlib.XFree(data)

    def _verify_desktop(self) -> None:
        manager = self.property(self.root, "_NET_SUPPORTING_WM_CHECK")
        if (
            not isinstance(manager, tuple)
            or len(manager) != 1
            or self.property(manager[0], "_NET_SUPPORTING_WM_CHECK") != manager
            or self.property(manager[0], "_NET_WM_NAME") != b"Xfwm4"
        ):
            raise WallpaperUnavailable(
                "The active X11 window manager is not supported. Xfwm4 is required."
            )
        features = self.property(self.root, "_NET_SUPPORTED")
        if (
            not isinstance(features, tuple)
            or self.atom("_NET_WM_WINDOW_TYPE_DESKTOP") not in features
        ):
            raise WallpaperUnavailable("The window manager does not expose an EWMH desktop layer.")
        major, minor = _INT(), _INT()
        if not self.shape.XShapeQueryVersion(self.display, C.byref(major), C.byref(minor)) or (
            major.value,
            minor.value,
        ) < (1, 1):
            raise WallpaperUnavailable("X Shape 1.1 is required for mouse transparency.")
        clients = self.property(self.root, "_NET_CLIENT_LIST")
        if isinstance(clients, tuple):
            for window in clients:
                klass = self.property(window, "WM_CLASS")
                if isinstance(klass, bytes) and b"xfdesktop" in klass.lower():
                    if not _xfdesktop_icons_disabled():
                        raise WallpaperUnavailable(
                            "XFDesktop shares a surface with its icons. Wallpaper requires desktop icons already disabled."
                        )
                    break

    def _set32(self, window: int, name: str, kind: str, *values: int) -> None:
        data = (_ULONG * len(values))(*values)
        self.xlib.XChangeProperty(
            self.display, window, self.atom(name), self.atom(kind), 32, 0, data, len(data)
        )

    def new_window(self, monitor: Monitor) -> int:
        window = int(
            self.xlib.XCreateSimpleWindow(
                self.display,
                self.root,
                monitor.x,
                monitor.y,
                monitor.width,
                monitor.height,
                0,
                0,
                0,
            )
        )
        if not window:
            raise WallpaperUnavailable("Could not create the desktop background window.")
        self.xlib.XStoreName(self.display, window, b"Kali Splash Pro Wallpaper")
        self._set32(window, "_NET_WM_WINDOW_TYPE", "ATOM", self.atom("_NET_WM_WINDOW_TYPE_DESKTOP"))
        self._set32(window, "_NET_WM_DESKTOP", "CARDINAL", _ALL_WORKSPACES)
        self._set32(
            window,
            "_NET_WM_STATE",
            "ATOM",
            self.atom("_NET_WM_STATE_STICKY"),
            self.atom("_NET_WM_STATE_SKIP_TASKBAR"),
            self.atom("_NET_WM_STATE_SKIP_PAGER"),
        )
        # ICCCM WM_HINTS input=False; no size, state, icon or window group hints.
        self._set32(window, "WM_HINTS", "WM_HINTS", 1, 0, 0, 0, 0, 0, 0, 0, 0)
        # ShapeInput / ShapeSet, with an empty rectangle list.
        self.shape.XShapeCombineRectangles(self.display, window, 2, 0, 0, None, 0, 0, 0)
        self.xlib.XMapWindow(self.display, window)
        self.xlib.XSync(self.display, 0)
        return window


def _runtime(root: Path) -> Path:
    return root / "wallpaper"


def status(runtime_dir: Path) -> dict[str, object]:
    running = active(_runtime(runtime_dir))
    if not shutil.which("mpv"):
        return {"available": False, "active": running, "reason": "MPV is unavailable."}
    try:
        with _Desktop():
            return {
                "available": True,
                "active": running,
                "reason": "Xfwm4 desktop layer is available.",
            }
    except WallpaperUnavailable as error:
        return {"available": False, "active": running, "reason": str(error)}


def _watch(
    player: MpvProcess,
    monitor: Monitor,
    options: PlaybackOptions,
    control: socket.socket,
    emergency: socket.socket,
    source: Path,
) -> dict[str, object]:
    started = False
    result: dict[str, object] = {}
    with selectors.DefaultSelector() as selector:
        selector.register(control, selectors.EVENT_READ, "control")
        selector.register(emergency, selectors.EVENT_READ, "control")
        selector.register(player.ipc, selectors.EVENT_READ, "ipc")
        selector.register(player.output_fd, selectors.EVENT_READ, "output")
        deadline = time.monotonic() + options.startup_seconds
        while True:
            timeout = None if started else max(0, deadline - time.monotonic())
            for key, _mask in selector.select(timeout):
                if key.data == "control":
                    assert isinstance(key.fileobj, socket.socket)
                    if receive_stop(key.fileobj):
                        return {**result, "ok": True, "reason": "stopped"}
                if key.data == "ipc":
                    for event in player.read_ipc():
                        player.process_event(event)
                if key.data == "output" and not player.read_output():
                    selector.unregister(key.fileobj)
            if player.disconnected or player.ipc_failed or player.end_reason:
                detail = player.failure_detail(source)
                return {"ok": False, "reason": f"Wallpaper MPV exited. {detail}".rstrip()}
            decoder = player.observations.get("hwdec-current")
            renderer = player.observations.get("current-vo")
            names = player.observations.get("display-names", ())
            if not options.permits_software and (decoder == "no" or player.is_software_renderer()):
                return {
                    "ok": False,
                    "reason": "Wallpaper could not use hardware decoding and rendering.",
                }
            if started:
                if monitor.name not in names:
                    return {
                        **result,
                        "ok": False,
                        "reason": "The wallpaper output changed or disconnected.",
                    }
                continue
            gpu_output = renderer in GPUS and (options.permits_software or player.renderer_device)
            software_output = options.permits_software and renderer in SOFTWARE_OUTPUTS
            if (
                player.first_frame_at is not None
                and player.observations.get("vo-configured") is True
                and decoder is not None
                and monitor.name in names
                and (gpu_output or software_output)
            ):
                result = {
                    "monitor": monitor.name,
                    "decoder": decoder,
                    "renderer": renderer,
                    "renderer_device": player.renderer_device,
                }
                if not player.send((("set_property", "pause", False),)):
                    return {"ok": False, "reason": "The wallpaper IPC connection failed."}
                started = True
            elif time.monotonic() >= deadline:
                detail = player.failure_detail(source)
                return {
                    "ok": False,
                    "reason": f"Wallpaper startup verification timed out. {detail}".rstrip(),
                }


def run(
    source: Path,
    *,
    runtime_dir: Path,
    monitor: str | None = None,
    options: PlaybackOptions | None = None,
) -> dict[str, object]:
    """Loop one local video until the caller stops this independent module."""
    if os.geteuid() == 0:
        return {"ok": False, "reason": "Wallpaper playback requires an unprivileged desktop user."}
    executable = shutil.which("mpv")
    if executable is None:
        return {"ok": False, "reason": "MPV is unavailable."}
    options = replace(
        options or PlaybackOptions(),
        fullscreen=False,
        mute=True,
        end=None,
        start=0.0,
        fade_in=0.0,
        fade_out=0.0,
        logo_path=None,
        overlay_text="",
    )
    try:
        source = source.resolve(strict=True)
        if not stat.S_ISREG(source.stat().st_mode):
            return {"ok": False, "reason": "Wallpaper requires a local regular video file."}
        with (
            owned_endpoint(_runtime(runtime_dir)) as control,
            signal_receiver() as emergency,
            _Desktop() as desktop,
        ):
            target = detect_displays().find(monitor)
            if target is None:
                return {"ok": False, "reason": "The wallpaper output is unavailable."}
            available = cached_flags(executable, _runtime(runtime_dir))
            player = MpvProcess.start(
                executable,
                source,
                "x11",
                target,
                options,
                available=available,
                wallpaper_window=desktop.new_window(target),
            )
            try:
                return _watch(player, target, options, control, emergency, source)
            finally:
                player.ipc.close()
                if player.process.stdout:
                    player.process.stdout.close()
                end_processes((player.process,))
    except PlaybackBusy:
        return {"ok": False, "reason": "Wallpaper is already active in this X11 session."}
    except (OSError, ValueError, WallpaperUnavailable) as error:
        return {"ok": False, "reason": str(error)}


def stop(runtime_dir: Path) -> bool:
    return send_stop(_runtime(runtime_dir))
