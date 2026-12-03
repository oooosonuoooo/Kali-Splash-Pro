"""Construct isolated mpv processes and read their bounded JSON IPC streams."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .display import Monitor

_FILES = Path(__file__).parent
_MAX_IPC_LINE = 65_536
_MAX_LOG_BYTES = 4_096
_GL_RENDERER = re.compile(r"\bGL_RENDERER=['\"]([^'\"\r\n]+)")
_VK_RENDERER = re.compile(
    r"(?:Vulkan )?(?:Selected device|Device Name):\s*([^\r\n]+)", re.IGNORECASE
)
_SOFTWARE_RENDERERS = (
    "llvmpipe",
    "softpipe",
    "lavapipe",
    "swrast",
    "swiftshader",
    "software rasterizer",
)
STOP_EXIT = 42
GPUS = {"gpu", "gpu-next"}
SOFTWARE_OUTPUTS = {"x11", "wlshm"}
_LOGO_REQUEST = 3065
_LOGO_DIMENSIONS = "osd-dimensions"
_MAX_LOGO_EDGE = 512
_UNITY_VOLUME = 100
_MAX_AUDIO_GAIN = 2.0
_MAX_VOLUME = _UNITY_VOLUME * math.cbrt(_MAX_AUDIO_GAIN)
_REQUIRED_OPTIONS = frozenset(
    {
        "config",
        "load-scripts",
        "autoload-files",
        "access-references",
        "load-unsafe-playlists",
        "demuxer-lavf-o",
        "input-terminal",
        "input-ipc-client",
        "input-conf",
        "input-default-bindings",
        "hwdec",
        "vo",
        "gpu-api",
        "gpu-context",
        "pause",
        "vd-lavc-o",
        "stop-screensaver",
    }
)
OBSERVED_PROPERTIES = (
    "hwdec-current",
    "current-vo",
    "vo-configured",
    "display-names",
    "frame-drop-count",
    "decoder-frame-drop-count",
    "duration",
)


@dataclass(frozen=True)
class PlaybackOptions:
    mode: str = "strict"
    decoder: str = "auto"
    allow_software: bool = False
    max_seconds: float = 15.0
    start: float = 0.0
    end: float | None = None
    speed: float = 1.0
    fit: str = "fill"
    crop: str | None = None
    fullscreen: bool = True
    mute: bool = True
    volume: float = _UNITY_VOLUME
    audio_device: str | None = None
    scaler: str = "bilinear"
    gpu_api: str = "opengl"
    synchronized: bool = True
    overlay_text: str = ""
    fade_in: float = 0.0
    fade_out: float = 0.0
    logo_path: Path | None = None
    logo_width: int = 0
    logo_height: int = 0
    logo_padding: int = 24
    background_color: str | None = None
    brightness: int = 0
    contrast: int = 0
    saturation: int = 0
    resource_nice: int = 0
    startup_seconds: float = 4.0
    renderer: str = "gpu"
    deband: bool = False

    def __post_init__(self) -> None:
        if self.mode not in {"strict", "auto", "automatic", "compatibility"}:
            raise ValueError("Unknown hardware acceleration mode.")
        if self.decoder not in {
            "auto",
            "auto-safe",
            "nvdec",
            "nvdec-copy",
            "vaapi",
            "vaapi-copy",
            "vulkan",
            "vulkan-copy",
            "vdpau",
            "vdpau-copy",
            "no",
        }:
            raise ValueError("Unknown mpv hardware decoder.")
        if self.fit not in {"fill", "fit", "crop", "stretch"}:
            raise ValueError("Unknown playback fit mode.")
        if self.gpu_api not in {"opengl", "vulkan"} or self.renderer not in GPUS:
            raise ValueError("Unknown GPU renderer.")
        if self.scaler not in {
            "bilinear",
            "bicubic_fast",
            "lanczos",
            "spline36",
            "ewa_lanczos",
            "ewa_lanczossharp",
        }:
            raise ValueError("Unknown scaling filter.")
        numeric: tuple[tuple[str, float, float, float], ...] = (
            ("maximum playback", self.max_seconds, 0.2, 300.0),
            ("maximum startup", self.startup_seconds, 0.2, 15.0),
            ("start", self.start, 0.0, 7 * 24 * 3600.0),
            ("speed", self.speed, 0.25, 4.0),
            ("volume", self.volume, 0, _MAX_VOLUME),
            ("fade in", self.fade_in, 0.0, 30.0),
            ("fade out", self.fade_out, 0.0, 30.0),
            ("brightness", self.brightness, -100, 100),
            ("contrast", self.contrast, -100, 100),
            ("saturation", self.saturation, -100, 100),
            ("process priority", self.resource_nice, 0, 19),
        )
        for name, value, lower, upper in numeric:
            if not math.isfinite(value) or not lower <= value <= upper:
                raise ValueError(f"Invalid {name}. Expected {lower:g}–{upper:g}.")
        if self.end is not None and not self.start < self.end <= 7 * 24 * 3600:
            raise ValueError("The trim end must be later than the start.")
        if self.crop is not None and not re.fullmatch(
            r"[1-9]\d{0,4}x[1-9]\d{0,4}\+\d{1,5}\+\d{1,5}", self.crop
        ):
            raise ValueError("Crop must be WIDTHxHEIGHT+X+Y in source pixels.")
        if self.audio_device and (len(self.audio_device) > 512 or "\0" in self.audio_device):
            raise ValueError("Invalid audio output device.")
        if len(self.overlay_text) > 2_000 or "\0" in self.overlay_text:
            raise ValueError("The text overlay is too long or contains an invalid character.")
        if self.logo_path is not None and (
            not self.logo_path.is_absolute()
            or type(self.logo_width) is not int
            or type(self.logo_height) is not int
            or type(self.logo_padding) is not int
            or not 1 <= self.logo_width <= _MAX_LOGO_EDGE
            or not 1 <= self.logo_height <= _MAX_LOGO_EDGE
            or not 0 <= self.logo_padding < _MAX_LOGO_EDGE
        ):
            raise ValueError("Invalid app-managed logo bitmap, dimensions or padding.")
        if self.background_color is not None and not re.fullmatch(
            r"#[\da-fA-F]{6}", self.background_color, flags=re.ASCII
        ):
            raise ValueError("Playback background color must be #RRGGBB.")
        if not self.permits_software and self.decoder == "no":
            raise ValueError("This mode requires a hardware decoder.")

    @property
    def permits_software(self) -> bool:
        return self.mode == "compatibility" or self.mode != "strict" and self.allow_software


def _audio_options(
    options: PlaybackOptions, available: frozenset[str] | None
) -> tuple[list[str], str | None]:
    muted = ["--mute=yes", "--aid=no"]
    if options.mute:
        return muted, None
    if options.audio_device and (
        available is None
        or "audio-device" not in available
        or "audio-fallback-to-null" not in available
    ):
        return muted, "MPV cannot safely use the configured audio device. Playback is muted."
    if available is not None and "volume" not in available:
        return muted, "MPV cannot set audio volume. Playback is muted."

    volume = options.volume
    warning = None
    args = ["--audio-file-auto=no"]
    if volume > _UNITY_VOLUME:
        if available is None or "volume-max" in available:
            args.append(f"--volume-max={_MAX_VOLUME:.8g}")
        else:
            volume = _UNITY_VOLUME
            warning = "MPV cannot set an explicit amplification limit. Playback uses 1× audio gain."
    args.append(f"--volume={volume:.8g}")
    if options.audio_device:
        args.extend((f"--audio-device={options.audio_device}", "--audio-fallback-to-null=yes"))
    return args, warning


def build_command(
    executable: str,
    display: str,
    monitor: Monitor,
    options: PlaybackOptions,
    ipc_fd: int,
    media_fd: int,
    *,
    available: frozenset[str] | None = None,
    wallpaper_window: int | None = None,
) -> list[str]:
    def supports(name: str) -> bool:
        return available is None or name in available

    fallback = "hwdec-software-fallback"
    if not supports(fallback):
        fallback = "vd-lavc-software-fallback"
    required = _REQUIRED_OPTIONS | {fallback}
    if display == "x11":
        required |= {"screen-name"}
    if options.fullscreen and monitor.name != "default":
        required |= {"fs-screen-name"}
    if wallpaper_window is not None:
        required |= {"wid", "loop-file", "stop-screensaver", "input-vo-keyboard"}
    audio_args, _audio_warning = _audio_options(options, available)
    if "--aid=no" in audio_args:
        required |= {"aid"}
    missing = sorted(name for name in required if not supports(name))
    if missing:
        raise ValueError(f"Installed MPV lacks required playback options: {', '.join(missing)}.")
    if options.crop and not supports("video-crop"):
        raise ValueError("This MPV version cannot apply source cropping. Use an optimized copy.")
    context = {
        ("x11", "opengl"): "x11egl",
        ("x11", "vulkan"): "x11vk",
        ("wayland", "opengl"): "wayland",
        ("wayland", "vulkan"): "waylandvk",
    }[display, options.gpu_api]
    use_fade = options.fade_in > 0 or options.fade_out > 0
    if use_fade and not all(
        supports(name) for name in ("glsl-shader-opts", "hwdec-software-fallback")
    ):
        raise ValueError(
            "GPU fades require MPV 0.40 or later. Use an optimized copy on this version."
        )
    # gpu-next supplies media timestamps to the shader directly. This needs no
    # periodic Python work, per-frame IPC updates, or download from the GPU.
    output = "gpu-next" if use_fade else options.renderer
    if options.permits_software:
        output += ",x11" if display == "x11" else ",wlshm"
    # libplacebo chooses its log level from the parent GPU module when it is
    # created. Vulkan exposes the actual selected device through that stream.
    gpu_log = "vo/gpu=v" if options.gpu_api == "vulkan" else "vo/gpu/opengl=v"
    if display == "wayland" and options.gpu_api == "opengl":
        gpu_log += ",vo/gpu/wayland=v"
    cmd = [
        executable,
        "--no-config",
        "--load-scripts=no",
        "--load-stats-overlay=no",
        "--autoload-files=no",
        "--access-references=no",
        "--load-unsafe-playlists=no",
        "--demuxer-lavf-o=protocol_whitelist=file",
        "--no-osc",
        "--input-terminal=no",
        "--input-default-bindings=no",
        "--input-builtin-bindings=no",
        "--input-media-keys=no",
        "--input-builtin-dragging=no",
        "--drag-and-drop=no",
        f"--input-conf={_FILES / 'splash-input.conf'}",
        f"--input-ipc-client=fd://{ipc_fd}",
        "--terminal=yes",
        "--msg-module=yes",
        "--msg-color=no",
        f"--msg-level=all=warn,{gpu_log},vo/gpu-next=v",
        f"--vo={output}",
        f"--gpu-api={options.gpu_api}",
        f"--gpu-context={context}",
        f"--hwdec={options.decoder}",
        f"--{fallback}={'yes' if options.permits_software else 'no'}",
        "--vd-lavc-threads=1",
        "--vd-lavc-o=threads=1,max_pixels=16777216",
        "--demuxer-max-bytes=32MiB",
        "--demuxer-max-back-bytes=2MiB",
        "--demuxer-readahead-secs=0.5",
        "--sid=no",
        "--audio-display=no",
        "--stop-screensaver=no",
        "--pause=yes",
        f"--loop-file={'inf' if wallpaper_window is not None else 'no'}",
        "--keep-open=no",
        "--resume-playback=no",
        f"--speed={options.speed:g}",
        f"--start={options.start:g}",
        f"--scale={options.scaler}",
        f"--dscale={options.scaler}",
        "--cscale=bilinear",
        f"--brightness={options.brightness}",
        f"--contrast={options.contrast}",
        f"--saturation={options.saturation}",
        f"--deband={'yes' if options.deband else 'no'}",
        "--framedrop=vo",
        f"--title={'Kali Splash Pro' if options.fullscreen else 'Kali Splash Pro Preview'}",
    ]
    if display == "x11":
        cmd += [
            "--x11-name=kali-splash-pro",
            "--x11-bypass-compositor=no",
            f"--screen-name={monitor.name}",
        ]
    else:
        cmd += ["--wayland-app-id=org.kalisplashpro.Player"]
    if wallpaper_window is not None:
        cmd += [
            f"--wid={wallpaper_window}",
            "--fullscreen=no",
            "--input-vo-keyboard=no",
            "--no-border",
            "--focus-on=never",
            "--focus-on-open=no",
        ]
        if supports("focus-on"):
            cmd.remove("--focus-on-open=no")
    elif options.fullscreen:
        cmd += ["--fullscreen=yes", "--ontop=yes", "--border=no"]
        if monitor.name != "default":
            cmd.append(f"--fs-screen-name={monitor.name}")
    else:
        cmd += ["--fullscreen=no", "--autofit=75%x75%"]
    cmd.extend(audio_args)
    if options.fit == "stretch":
        cmd += ["--keepaspect=no", "--keepaspect-window=no"]
    elif options.fit in {"fill", "crop"}:
        cmd.append("--panscan=1")
    if options.crop:
        cmd.append(f"--video-crop={options.crop}")
    if options.end is not None:
        cmd.append(f"--end={options.end:g}")
    if options.background_color is not None:
        if not supports("background"):
            raise ValueError("This MPV binary does not support a custom playback background.")
        if supports("background-color"):
            cmd.extend(("--background=color", f"--background-color={options.background_color}"))
        else:
            cmd.append(f"--background={options.background_color}")
    if use_fade:
        cmd.append(f"--glsl-shader={_FILES / 'splash-fade.glsl'}")
        cmd.append(f"--glsl-shader-opts={fade_parameters(options, None)}")
    if available is not None:
        cmd = [
            executable,
            *(
                arg
                for arg in cmd[1:]
                if supports(arg.split("=", 1)[0].removeprefix("--").removeprefix("no-"))
            ),
        ]
    if options.resource_nice and (nice := shutil.which("nice")):
        cmd = [nice, "-n", str(options.resource_nice), *cmd]
    return [*cmd, "--", f"fdclose://{media_fd}"]


def fade_parameters(options: PlaybackOptions, duration: float | None) -> str:
    end = options.end if options.end is not None else duration
    longest = options.start + options.max_seconds * options.speed
    end = min(end, longest) if end is not None else longest
    return ",".join(
        (
            f"splash_start={options.start:g}",
            f"splash_end={end:g}",
            f"splash_fade_in={options.fade_in * options.speed:g}",
            f"splash_fade_out={options.fade_out * options.speed:g}",
        )
    )


@contextmanager
def _logo_snapshot(options: PlaybackOptions) -> Iterator[tuple[int | None, str | None]]:
    """Share only a private, read-only copy of managed pixels with mpv."""
    if options.logo_path is None:
        yield None, None
        return
    snapshot = None
    try:
        size = options.logo_width * options.logo_height * 4
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            with os.fdopen(os.open(options.logo_path, flags), "rb") as asset:
                info = os.fstat(asset.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022
                    or info.st_size != size
                ):
                    raise ValueError
                pixels = asset.read(size + 1)
            if len(pixels) != size:
                raise ValueError
            with tempfile.TemporaryFile() as bitmap:
                bitmap.write(pixels)
                bitmap.flush()
                # The source has no disk pathname. After the writable handle
                # closes, this independent read-only descriptor survives.
                snapshot = os.open(f"/proc/self/fd/{bitmap.fileno()}", os.O_RDONLY | os.O_CLOEXEC)
        except (OSError, ValueError):
            yield None, "The logo bitmap was unavailable or failed validation."
        else:
            yield snapshot, None
    finally:
        if snapshot is not None:
            os.close(snapshot)


@dataclass
class MpvProcess:
    process: subprocess.Popen[bytes]
    ipc: socket.socket
    output_fd: int
    started_at: float
    buffer: bytes = b""
    output: bytes = b""
    renderer_device: str | None = None
    observations: dict[str, Any] = field(default_factory=dict)
    end_reason: str | None = None
    error: str = ""
    first_frame_at: float | None = None
    playing_at: float | None = None
    disconnected: bool = False
    ipc_failed: bool = False
    placement_verified: bool = False
    logo_fd: int | None = None
    logo_error: str | None = None
    logo_position: tuple[int, int] | None = None
    logo_applied: bool = False
    audio_warning: str | None = None

    @classmethod
    def start(
        cls,
        executable: str,
        source: Path,
        display: str,
        monitor: Monitor,
        options: PlaybackOptions,
        *,
        available: frozenset[str] | None = None,
        wallpaper_window: int | None = None,
    ) -> MpvProcess:
        local, remote = socket.socketpair()
        try:
            with remote, _logo_snapshot(options) as (logo_fd, logo_error):
                media_fd = os.open(
                    source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                )
                try:
                    if not stat.S_ISREG(os.fstat(media_fd).st_mode):
                        raise ValueError("Only local regular video files are allowed.")
                    cmd = build_command(
                        executable,
                        display,
                        monitor,
                        options,
                        remote.fileno(),
                        media_fd,
                        available=available,
                        wallpaper_window=wallpaper_window,
                    )
                    pass_fds: tuple[int, ...] = (remote.fileno(), media_fd)
                    if logo_fd is not None:
                        pass_fds += (logo_fd,)
                    started_at = time.monotonic()
                    process = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        pass_fds=pass_fds,
                    )
                finally:
                    os.close(media_fd)
            assert process.stdout is not None
            fd = process.stdout.fileno()
            os.set_blocking(fd, False)
            local.setblocking(False)
            _, audio_warning = _audio_options(options, available)
            player = cls(
                process,
                local,
                fd,
                started_at,
                logo_fd=logo_fd,
                logo_error=logo_error,
                audio_warning=audio_warning,
            )
            properties: tuple[str, ...] = OBSERVED_PROPERTIES
            if logo_fd is not None:
                properties += (_LOGO_DIMENSIONS,)
            player.send(
                ("observe_property", index, name) for index, name in enumerate(properties, 1)
            )
            return player
        except BaseException:
            local.close()
            if "process" in locals():
                end_processes((process,))
                if process.stdout is not None:
                    process.stdout.close()
            raise

    def send(self, commands: Iterable[tuple[object, ...]], *, request_id: int = 0) -> bool:
        message = b"".join(
            json.dumps({"command": command, "request_id": request_id}, ensure_ascii=True).encode(
                "ascii"
            )
            + b"\n"
            for command in commands
        )
        try:
            self.ipc.sendall(message)
            return True
        except OSError:
            self.ipc_failed = True
            return False

    def read_ipc(self) -> Iterator[dict[str, Any]]:
        try:
            chunk = self.ipc.recv(16_384)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.disconnected = True
            return
        self.buffer += chunk
        lines = self.buffer.split(b"\n")
        self.buffer = lines.pop()
        if len(self.buffer) > _MAX_IPC_LINE:
            self.ipc_failed = True
            return
        for line in lines:
            if len(line) > _MAX_IPC_LINE:
                self.ipc_failed = True
                return
            try:
                message = json.loads(line)
            except (ValueError, UnicodeError):
                self.ipc_failed = True
                return
            if isinstance(message, dict):
                yield message

    def read_output(self) -> bool:
        try:
            chunk = os.read(self.output_fd, _MAX_LOG_BYTES)
        except BlockingIOError:
            return True
        except OSError:
            return False
        if not chunk:
            return False
        # The driver's renderer line can straddle reads. Keep a bounded tail
        # and retain the result for telemetry, independent of subsequent logs.
        window = self.output[-512:] + chunk
        matches = _GL_RENDERER.search(window.decode(errors="replace")) or _VK_RENDERER.search(
            window.decode(errors="replace")
        )
        if matches:
            self.renderer_device = matches[1].strip()
        self.output = (self.output + chunk)[-_MAX_LOG_BYTES:]
        return True

    def process_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "property-change":
            name, value = event.get("name"), event.get("data")
            if (name in OBSERVED_PROPERTIES or name == _LOGO_DIMENSIONS) and value is not None:
                self.observations[name] = value
        elif kind == "playback-restart" and self.first_frame_at is None:
            self.first_frame_at = time.monotonic()
        elif kind == "end-file":
            self.end_reason = event.get("reason")
            self.error = event.get("file_error", "")
        elif event.get("request_id") == _LOGO_REQUEST:
            self.logo_applied = event.get("error") == "success" and self.logo_position is not None
            if event.get("error") != "success":
                self.logo_error = "MPV could not draw the logo overlay."

    def update_logo(self, options: PlaybackOptions) -> None:
        if self.logo_fd is None or self.logo_error:
            return
        dimensions = self.observations.get(_LOGO_DIMENSIONS)
        if not isinstance(dimensions, dict):
            return
        canvas_width, canvas_height = dimensions.get("w"), dimensions.get("h")
        if not isinstance(canvas_width, int) or not isinstance(canvas_height, int):
            return
        width, height, padding = options.logo_width, options.logo_height, options.logo_padding
        if canvas_width < width or canvas_height < height:
            if self.logo_position is not None:
                self.logo_position = None
                self.send((("overlay-remove", 0),), request_id=_LOGO_REQUEST)
            return
        position = (max(0, canvas_width - width - padding), min(padding, canvas_height - height))
        if position != self.logo_position:
            self.logo_position = position
            command = (
                "overlay-add",
                0,
                *position,
                f"@{self.logo_fd}",
                0,
                "bgra",
                width,
                height,
                width * 4,
            )
            self.send((command,), request_id=_LOGO_REQUEST)

    def is_software_renderer(self) -> bool:
        renderer = (self.renderer_device or "").lower()
        return any(marker in renderer for marker in _SOFTWARE_RENDERERS)

    def failure_detail(self, source: Path) -> str:
        messages = []
        for line in self.output.decode(errors="replace").splitlines():
            if re.search(
                r"error|fail|unsupported|incompatible|could not|cannot|not supported|invalid",
                line,
                re.I,
            ):
                if not re.search(r"^\s*ipc:", line):
                    messages.append(line.strip())
        detail = " ".join(filter(None, (self.error, *messages[-2:])))
        for private_name in (str(source), source.name):
            detail = detail.replace(private_name, "[video]")
        return " ".join(detail.split())[:250]


def end_processes(processes: Iterable[subprocess.Popen[bytes]]) -> None:
    """Reap MPV children with shared deadlines, even with several monitors."""
    pending = [process for process in processes if process.poll() is None]
    deadline = time.monotonic() + 0.25
    for process in pending:
        with suppress(subprocess.TimeoutExpired):
            process.wait(max(0, deadline - time.monotonic()))
    pending = [process for process in pending if process.poll() is None]
    for process in pending:
        with suppress(ProcessLookupError):
            process.terminate()
    deadline = time.monotonic() + 0.25
    for process in pending:
        with suppress(subprocess.TimeoutExpired):
            process.wait(max(0, deadline - time.monotonic()))
    for process in pending:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                process.kill()
    for process in pending:
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=0.25)
