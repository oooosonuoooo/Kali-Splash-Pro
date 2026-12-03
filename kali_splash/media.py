"""Offline FFmpeg optimization with verified hardware paths and bounded supervision."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from .cache import VideoCache, source_identity
from .hardware import HardwareProfile

_FILE_FORMATS = "mov,matroska,webm,avi,mpegts,mpeg,m4v,h264,hevc,ogg,flv,asf,ivf,rm,vc1"
_LOCAL_MEDIA = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    _FILE_FORMATS,
    "-max_streams",
    "64",
]
_MODES = {"strict", "auto", "compatibility"}
_ENCODERS = {"auto", "h264_nvenc", "h264_vaapi", "h264_qsv", "libx264"}
_H264_PROFILES = {
    "baseline",
    "constrained baseline",
    "main",
    "high",
    "constrained high",
}
_NVDEC_CODECS = {
    "h264",
    "hevc",
    "vp9",
    "vp8",
    "mpeg2video",
    "mpeg4",
    "vc1",
    "mjpeg",
    "av1",
}
_GPU_DECODERS = {"nvdec", "vaapi", "qsv", "vulkan"}


class MediaError(RuntimeError):
    """An unavailable, unsafe, invalid, or unsupported media operation."""


@dataclass(frozen=True)
class MediaInfo:
    codec: str
    profile: str
    pixel_format: str
    width: int
    height: int
    fps: float
    bitrate: int
    duration: float
    has_audio: bool
    video_index: int = 0
    sample_aspect: str = "1:1"
    color_transfer: str = ""
    rotation: int = 0
    color_primaries: str = ""
    color_space: str = ""
    format_name: str = ""

    @property
    def hdr(self) -> bool:
        return self.color_transfer in ("smpte2084", "arib-std-b67")


@dataclass(frozen=True)
class OptimizationSettings:
    width: int = 1920
    height: int = 1080
    fps: float = 30.0
    bitrate_kbps: int = 5000
    remove_audio: bool = True
    duration: float | None = None
    mode: str = "strict"
    encoder: str = "auto"
    trim_start: float = 0.0
    crop: tuple[int, ...] | list[int] | None = None
    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    fade_in: float = 0.0
    fade_out: float = 0.0
    volume: float = 1.0
    scaling: str = "bilinear"
    threads: int = 1

    def __post_init__(self) -> None:
        for field, low, high in (
            ("width", 64, 8192),
            ("height", 64, 8192),
            ("bitrate_kbps", 100, 150_000),
            ("threads", 1, 4),
        ):
            value = getattr(self, field)
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                raise ValueError(f"{field} must be an integer from {low} to {high}")
        for field, low, high in (
            ("fps", 1, 240),
            ("trim_start", 0, 86_400),
            ("brightness", -1, 1),
            ("contrast", 0, 2),
            ("saturation", 0, 3),
            ("fade_in", 0, 120),
            ("fade_out", 0, 120),
            ("volume", 0, 4),
        ):
            _number(getattr(self, field), field, low, high)
        if self.duration is not None:
            _number(self.duration, "duration", 0.1, 86_400)
        if not isinstance(self.remove_audio, bool):
            raise TypeError("remove_audio must be a boolean")
        if self.mode not in _MODES:
            raise ValueError("Invalid hardware mode")
        if self.encoder not in _ENCODERS:
            raise ValueError("Invalid H.264 encoder")
        if self.scaling not in {"nearest", "bilinear", "bicubic", "lanczos"}:
            raise ValueError("Invalid scaling algorithm")
        if self.crop is not None:
            if (
                not isinstance(self.crop, (list, tuple))
                or len(self.crop) != 4
                or any(
                    not isinstance(item, int) or isinstance(item, bool) or item < 0
                    for item in self.crop
                )
                or min(self.crop[2:]) < 2
            ):
                raise ValueError("Crop requires nonnegative integer x, y, width and height values")
            object.__setattr__(self, "crop", tuple(self.crop))

    def cache_fields(self) -> dict[str, object]:
        fields = asdict(self)
        fields.pop("threads")  # scheduling policy, rather than a target output property
        for key in (
            "fps",
            "duration",
            "trim_start",
            "brightness",
            "contrast",
            "saturation",
            "fade_in",
            "fade_out",
            "volume",
        ):
            if fields[key] is not None:
                fields[key] = float(fields[key])
        return fields


@dataclass(frozen=True)
class Progress:
    percent: float | None
    eta_seconds: float | None
    elapsed_seconds: float
    encoded_seconds: float


@dataclass(frozen=True)
class OptimizationResult:
    source: Path
    path: Path
    status: str
    encoder: str | None = None
    decoder: str | None = None
    elapsed_seconds: float = 0.0


@dataclass(frozen=True)
class BatchResult:
    source: str | Path
    result: OptimizationResult | None = None
    error: str | None = None


@dataclass(frozen=True)
class _EncodePlan:
    encoder: str
    decoder: str
    device: tuple[str, ...]
    input_options: tuple[str, ...]
    filters: tuple[str, ...]


def _number(value: object, name: str, low: float, high: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"{name} must be from {low} to {high}")


def _float(value: object) -> float:
    try:
        result = float(str(value))
        return result if math.isfinite(result) and result > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _fraction(value: object) -> float:
    try:
        return _float(float(Fraction(str(value))))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _line_error(output: str, default: str) -> str:
    return output.strip()[:1000] or default


def _ffprobe(source: Path) -> dict[str, object]:
    executable = shutil.which("ffprobe")
    if not executable:
        raise MediaError("FFprobe is required to inspect media")
    command = [
        executable,
        "-v",
        "error",
        "-max_alloc",
        "268435456",
        *_LOCAL_MEDIA,
        "-probesize",
        "12000000",
        "-analyzeduration",
        "6000000",
        "-show_entries",
        (
            "stream=index,codec_type,codec_name,profile,pix_fmt,width,height,avg_frame_rate,"
            "r_frame_rate,bit_rate,duration,sample_aspect_ratio,color_transfer,color_primaries,"
            "color_space:stream_disposition=attached_pic:stream_side_data=rotation:"
            "format=duration,bit_rate,format_name"
        ),
        "-of",
        "json",
        str(source),
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
            text=True,
            errors="replace",
        )
        if result.returncode:
            raise MediaError(_line_error(result.stderr, "FFprobe could not read the video"))
        payload = json.loads(result.stdout)
        if isinstance(payload, dict):
            return payload
        raise MediaError("FFprobe returned invalid metadata")
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        raise MediaError(f"Could not inspect video: {error}") from error


def probe_media(path: str | Path) -> MediaInfo:
    source = Path(source_identity(path).path)
    payload = _ffprobe(source)
    streams = payload.get("streams")
    container = payload.get("format")
    if not isinstance(streams, list) or not isinstance(container, dict):
        raise MediaError("Media has no readable video streams")
    try:
        video = next(
            item
            for item in streams
            if item.get("codec_type") == "video"
            and not item.get("disposition", {}).get("attached_pic")
        )
        width, height = int(video["width"]), int(video["height"])
        if not 0 < width <= 16_384 or not 0 < height <= 16_384:
            raise MediaError("Media dimensions are missing or exceed 16,384 pixels")
        rotation = next(
            (
                round(float(item["rotation"])) % 360
                for item in video.get("side_data_list", ())
                if "rotation" in item
            ),
            0,
        )
        return MediaInfo(
            codec=str(video.get("codec_name", "")),
            profile=str(video.get("profile", "")),
            pixel_format=str(video.get("pix_fmt", "")),
            width=width,
            height=height,
            fps=_fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate")),
            bitrate=int(_float(video.get("bit_rate")) or _float(container.get("bit_rate"))),
            duration=_float(video.get("duration")) or _float(container.get("duration")),
            has_audio=any(item.get("codec_type") == "audio" for item in streams),
            video_index=int(video["index"]),
            sample_aspect=str(video.get("sample_aspect_ratio", "1:1")),
            color_transfer=str(video.get("color_transfer", "")),
            rotation=rotation,
            color_primaries=str(video.get("color_primaries", "")),
            color_space=str(video.get("color_space", "")),
            format_name=str(container.get("format_name", "")),
        )
    except (StopIteration, KeyError, TypeError, ValueError) as error:
        raise MediaError("Media has no readable video streams") from error


def _pascal(hardware: HardwareProfile) -> bool:
    return bool(
        re.search(
            r"\b(?:gtx 10\d{2}|gt 1030|titan x[p]?)\b",
            hardware.nvidia_model,
            re.IGNORECASE,
        )
    )


def compatibility(
    info: MediaInfo,
    hardware: HardwareProfile,
    *,
    decoder: str | None = None,
) -> str | None:
    """Evaluate a conservative compatibility check. Playback still verifies live decoding."""
    backend = decoder or hardware.decoder
    if not backend:
        return "No verified hardware decoder was found"
    if info.codec == "h264":
        if info.pixel_format not in {"yuv420p", "yuvj420p", "nv12"}:
            return f"H.264 pixel format {info.pixel_format or 'unknown'} is outside the tested 8-bit 4:2:0 set"
        if info.profile.lower() not in _H264_PROFILES:
            return f"H.264 profile {info.profile or 'unknown'} is outside the supported profile set"
        if backend == "nvdec" and _pascal(hardware) and (info.width > 4096 or info.height > 4096):
            return "Pascal H.264 inputs must fit within 4096 × 4096"
    elif backend == "nvdec":
        if info.codec not in _NVDEC_CODECS:
            return f"{info.codec.upper() or 'Unknown codec'} is outside the NVDEC playback set"
        if _pascal(hardware):
            if info.codec == "av1":
                return "Pascal NVDEC cannot decode AV1"
            if info.codec in ("hevc", "vp9") and (
                info.width > 8192
                or info.height > 8192
                or info.pixel_format
                not in {
                    "yuv420p",
                    "yuvj420p",
                    "yuv420p10le",
                    "yuv420p12le",
                    "nv12",
                    "p010le",
                }
            ):
                return (
                    f"The {info.codec.upper()} dimensions or pixel format exceed the Pascal profile"
                )
    return None


def _dimensions(info: MediaInfo, settings: OptimizationSettings) -> tuple[int, int]:
    width, height = info.width, info.height
    if settings.crop:
        x, y, width, height = settings.crop
        crop_limit = (
            (info.height, info.width)
            if info.rotation in (90, 270)
            else (
                info.width,
                info.height,
            )
        )
        if x + width > crop_limit[0] or y + height > crop_limit[1]:
            raise MediaError("The crop extends outside the selected video")
    elif info.rotation in (90, 270):
        width, height = height, width
    aspect = _fraction(info.sample_aspect.replace(":", "/")) or 1.0
    if info.rotation in (90, 270):
        aspect = 1 / aspect
    width = max(2, round(width * aspect))
    ratio = min(1.0, settings.width / width, settings.height / height)
    return max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)


def _duration(info: MediaInfo, settings: OptimizationSettings) -> float:
    if info.duration:
        duration = info.duration - settings.trim_start
        if duration <= 0:
            raise MediaError("The trim start is after the end of the video")
        return min(duration, settings.duration) if settings.duration else duration
    return settings.duration or 0.0


def _video_edits(settings: OptimizationSettings) -> bool:
    return bool(
        settings.crop
        or settings.brightness != 0
        or settings.contrast != 1
        or settings.saturation != 1
        or settings.fade_in
        or settings.fade_out
    )


def _already_optimized(
    info: MediaInfo,
    settings: OptimizationSettings,
    hardware: HardwareProfile,
) -> bool:
    width, height = _dimensions(info, settings)
    return (
        not compatibility(info, hardware)
        and info.codec in {"h264", "hevc", "vp9", "av1"}
        and info.fps > 0
        and info.fps <= settings.fps + 0.05
        and info.bitrate > 0
        and info.bitrate <= settings.bitrate_kbps * 1100
        and info.width == width
        and info.height == height
        and not (settings.remove_audio and info.has_audio)
        and not (info.hdr or settings.trim_start or settings.duration or _video_edits(settings))
        and (settings.remove_audio or settings.volume == 1)
    )


def _device_options(encoder: str, hardware: HardwareProfile) -> tuple[str, ...]:
    specific = hardware.encoder_devices.get(encoder)
    if encoder == "h264_vaapi":
        device = specific or hardware.vaapi_device
        if not device:
            raise MediaError("A verified VA-API device was not found")
        return "-init_hw_device", f"vaapi=va:{device}", "-filter_hw_device", "va"
    if encoder == "h264_qsv":
        device = specific or hardware.qsv_device
        if not device:
            raise MediaError("A verified Intel Quick Sync device was not found")
        return (
            "-init_hw_device",
            f"vaapi=va:{device}",
            "-init_hw_device",
            "qsv=qs@va",
            "-filter_hw_device",
            "qs",
        )
    return ()


def _software_filters(
    info: MediaInfo,
    settings: OptimizationSettings,
    size: tuple[int, int],
    duration: float,
) -> list[str]:
    width, height = size
    filters = []
    if settings.crop:
        x, y, crop_width, crop_height = settings.crop
        filters.append(f"crop={crop_width}:{crop_height}:{x}:{y}:exact=1")
    if info.hdr:
        # Operates only on the explicitly authorized software processing path.
        filters += [
            "zscale=t=linear:npl=100",
            "format=gbrpf32le",
            "zscale=p=bt709",
            "tonemap=tonemap=mobius:desat=1",
            "zscale=t=bt709:m=bt709:r=tv",
        ]
    interpolation = "neighbor" if settings.scaling == "nearest" else settings.scaling
    filters += [f"scale={width}:{height}:flags={interpolation}", "setsar=1"]
    if settings.brightness != 0 or settings.contrast != 1 or settings.saturation != 1:
        filters.append(
            f"eq=brightness={settings.brightness}:contrast={settings.contrast}"
            f":saturation={settings.saturation}",
        )
    if settings.fade_in:
        filters.append(f"fade=t=in:d={settings.fade_in}")
    if settings.fade_out:
        if not duration:
            raise MediaError("Fade out needs a known video duration or an explicit trim length")
        filters.append(
            f"fade=t=out:st={max(0, duration - settings.fade_out)}:d={settings.fade_out}"
        )
    return filters


def _gpu_plan(
    info: MediaInfo,
    settings: OptimizationSettings,
    hardware: HardwareProfile,
    encoder: str,
    size: tuple[int, int],
) -> _EncodePlan:
    backend = {"h264_nvenc": "nvdec", "h264_vaapi": "vaapi", "h264_qsv": "qsv"}.get(encoder)
    if backend is None:
        raise MediaError("GPU processing needs a hardware encoder")
    if backend not in hardware.decoders:
        raise MediaError(f"{backend.upper()} did not pass its decoder initialization test")
    issue = compatibility(info, hardware, decoder=backend)
    if issue:
        raise MediaError(issue)
    if info.rotation or settings.fade_in or settings.fade_out:
        raise MediaError("This rotation or fade needs authorized offline software processing")
    width, height = size
    device = _device_options(encoder, hardware)
    color = settings.brightness != 0 or settings.contrast != 1 or settings.saturation != 1
    if backend == "nvdec":
        if info.hdr or color:
            raise MediaError(
                "This HDR or color adjustment needs authorized offline software processing"
            )
        input_options = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        if settings.crop:
            x, y, crop_width, crop_height = settings.crop
            if any(part % 2 for part in settings.crop):
                raise MediaError("CUDA crop needs even coordinates and dimensions")
            # CUVID cropping occurs before the CUDA scaler. No system-memory frames.
            if info.codec not in {"h264", "hevc", "av1", "vp8", "vp9", "mpeg2video"}:
                raise MediaError("CUDA crop is unavailable for this codec")
            input_options += [
                "-c:v",
                f"{info.codec}_cuvid",
                "-crop",
                f"{y}x{info.height - y - crop_height}x{x}x{info.width - x - crop_width}",
            ]
        filters = [
            f"scale_cuda={width}:{height}:format=nv12:interp_algo={settings.scaling}",
            "setsar=1",
        ]
    elif backend == "vaapi":
        if settings.crop:
            raise MediaError("VA-API cropping needs authorized offline software processing")
        mode = "fast" if settings.scaling in ("nearest", "bilinear") else "hq"
        input_options = [
            "-hwaccel",
            "vaapi",
            "-hwaccel_device",
            "va",
            "-hwaccel_output_format",
            "vaapi",
        ]
        filters = []
        if info.hdr:
            filters.append("tonemap_vaapi=format=nv12:matrix=bt709:primaries=bt709:transfer=bt709")
        if color:
            filters.append(
                f"procamp_vaapi=brightness={100 * settings.brightness}:contrast={settings.contrast}"
                f":saturation={settings.saturation}",
            )
        filters += [
            f"scale_vaapi=w={width}:h={height}:format=nv12:mode={mode}",
            "setsar=1",
        ]
    else:
        if info.hdr:
            raise MediaError(
                "Quick Sync HDR tone mapping needs authorized offline software processing"
            )
        input_options = [
            "-hwaccel",
            "qsv",
            "-hwaccel_device",
            "qs",
            "-hwaccel_output_format",
            "qsv",
            "-c:v",
            f"{info.codec}_qsv",
        ]
        vpp = f"vpp_qsv=w={width}:h={height}:format=nv12"
        if settings.crop:
            x, y, crop_width, crop_height = settings.crop
            vpp += f":cx={x}:cy={y}:cw={crop_width}:ch={crop_height}"
        if color:
            vpp += (
                f":procamp=1:brightness={settings.brightness * 100}:"
                f"contrast={settings.contrast}:saturation={settings.saturation}"
            )
        filters = [vpp, "setsar=1"]
    return _EncodePlan(encoder, backend, device, tuple(input_options), tuple(filters))


def _software_plan(
    info: MediaInfo,
    settings: OptimizationSettings,
    hardware: HardwareProfile,
    encoder: str,
    size: tuple[int, int],
    duration: float,
) -> _EncodePlan:
    filters = _software_filters(info, settings, size, duration)
    if encoder == "h264_nvenc":
        filters += ["format=nv12", "hwupload_cuda"]
    elif encoder == "h264_vaapi":
        filters += ["format=nv12", "hwupload"]
    elif encoder == "h264_qsv":
        filters += ["format=nv12", "hwupload=extra_hw_frames=32"]
    else:
        filters.append("format=yuv420p")
    return _EncodePlan(encoder, "software", _device_options(encoder, hardware), (), tuple(filters))


def _vulkan_plan(
    info: MediaInfo,
    settings: OptimizationSettings,
    hardware: HardwareProfile,
    encoder: str,
    size: tuple[int, int],
) -> _EncodePlan | None:
    if (
        encoder != "h264_nvenc"
        or hardware.vulkan_device is None
        or info.rotation
        or settings.crop
        or settings.fade_in
        or settings.fade_out
        or (info.codec == "av1" and _pascal(hardware))
        or compatibility(info, hardware, decoder="vulkan")
    ):
        return None
    width, height = size
    placebo = (
        f"libplacebo=w={width}:h={height}:format=nv12:reset_sar=true:"
        f"brightness={settings.brightness}:contrast={settings.contrast}:"
        f"saturation={settings.saturation}"
    )
    if info.hdr:
        placebo += (
            ":colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv:tonemapping=mobius"
        )
    return _EncodePlan(
        encoder,
        "vulkan",
        (
            "-init_hw_device",
            f"vulkan=vk:{hardware.vulkan_device}",
            "-filter_hw_device",
            "vk",
        ),
        (
            "-hwaccel",
            "vulkan",
            "-hwaccel_device",
            "vk",
            "-hwaccel_output_format",
            "vulkan",
        ),
        (
            # libplacebo also accepts software frames. The first filter rejects decoder fallback.
            "scale_vulkan=w=iw:h=ih",
            placebo,
            # CUDA and Vulkan devices cannot share these decoder surfaces through FFmpeg.
            "hwdownload",
            "format=nv12",
            "hwupload_cuda",
        ),
    )


def _encode_command(
    ffmpeg: str,
    source: Path,
    output: Path,
    info: MediaInfo,
    settings: OptimizationSettings,
    plan: _EncodePlan,
    max_bytes: int,
) -> list[str]:
    command = [
        ffmpeg,
        "-hide_banner",
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-xerror",
        "-max_alloc",
        "268435456",
        "-filter_threads",
        str(settings.threads),
        "-abort_on",
        "empty_output",
        "-progress",
        "pipe:1",
        "-nostats",
        *plan.device,
        "-threads",
        str(settings.threads),
        *_LOCAL_MEDIA,
        *plan.input_options,
    ]
    if plan.decoder in _GPU_DECODERS:
        command.append("-noautorotate")
    if settings.trim_start:
        command += ["-ss", str(settings.trim_start)]
    command += [
        "-i",
        str(source),
        "-map",
        f"0:{info.video_index}",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-sn",
        "-dn",
        "-vf",
        ",".join(plan.filters),
        "-c:v",
        plan.encoder,
        "-threads:v",
        str(settings.threads),
        "-profile:v",
        "high",
        "-fpsmax",
        str(settings.fps),
        "-fps_mode",
        "cfr",
    ]
    if plan.encoder == "h264_nvenc":
        command += ["-preset", "p4", "-tune", "hq", "-rc:v", "vbr"]
    elif plan.encoder == "libx264":
        command += ["-preset", "veryfast"]
    command += [
        "-b:v",
        f"{settings.bitrate_kbps}k",
        "-maxrate",
        f"{settings.bitrate_kbps}k",
        "-bufsize",
        f"{settings.bitrate_kbps * 2}k",
    ]
    if settings.remove_audio or not info.has_audio:
        command.append("-an")
    else:
        command += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-threads:a", "1"]
        if settings.volume != 1:
            command += ["-af", f"volume={settings.volume}"]
    if settings.duration:
        command += ["-t", str(settings.duration)]
    if info.hdr:
        command += [
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
        ]
    command += [
        "-fs",
        str(max_bytes),
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    ]
    return command


def _low_priority(command: list[str]) -> list[str]:
    nice = shutil.which("nice")
    if nice:
        command = [nice, "-n", "19", *command]
    ionice = shutil.which("ionice")
    if ionice:
        command = [ionice, "-c", "3", "--", *command]
    return command


def _run_transcode(
    command: list[str],
    expected_duration: float,
    *,
    cancel: Callable[[], bool] | None,
    progress: Callable[[Progress], None] | None,
    pause: Callable[[], bool] | None,
) -> None:
    proc = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("_media_exec.py")),
            str(os.getpid()),
            *_low_priority(command),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
    )
    start = time.monotonic()
    deadline = start + min(7200, max(40, expected_duration * 10 if expected_duration else 1200))
    process_paused: float | None = None
    pause_seconds = 0.0
    error_output = b""
    carry = b""
    assert proc.stdout is not None and proc.stderr is not None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, "progress")
            selector.register(proc.stderr, selectors.EVENT_READ, "error")
            while selector.get_map() or proc.poll() is None:
                now = time.monotonic()
                if cancel and cancel():
                    raise InterruptedError("Optimization cancelled")
                if pause and pause() and proc.poll() is None:
                    if process_paused is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGSTOP)
                        process_paused = now
                elif process_paused is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGCONT)
                    pause_seconds += now - process_paused
                    deadline += now - process_paused
                    process_paused = None
                if process_paused is None and now > deadline:
                    raise MediaError("Video optimization exceeded its processing deadline")
                for key, _mask in selector.select(0.2):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.data == "error":
                        error_output = (error_output + chunk)[:1600]
                        continue
                    lines = (carry + chunk).split(b"\n")
                    carry = lines.pop()[-1024:]
                    for line in lines:
                        if progress and line.startswith(b"out_time_us="):
                            encoded = _float(line.partition(b"=")[2].decode("ascii", "ignore"))
                            encoded /= 1_000_000
                            elapsed = max(0.0, time.monotonic() - start - pause_seconds)
                            ratio = encoded / expected_duration if expected_duration else 0
                            percent = min(99.0, ratio * 100) if expected_duration else None
                            eta = max(0.0, elapsed * (1 / ratio - 1)) if ratio > 0 else None
                            progress(Progress(percent, eta, elapsed, encoded))
        if proc.wait():
            raise MediaError(
                _line_error(
                    error_output.decode("utf-8", "replace"),
                    "FFmpeg did not complete the encode",
                )
            )
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGCONT)
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def _validate_output(
    output: Path,
    expected_size: tuple[int, int],
    expected_duration: float,
    max_bytes: int,
) -> None:
    if not 0 < output.stat().st_size <= max_bytes:
        raise MediaError("FFmpeg's output is empty or exceeds the permitted output size")
    produced = probe_media(output)
    if (
        produced.codec != "h264"
        or produced.pixel_format != "yuv420p"
        or (produced.width, produced.height) != expected_size
        or produced.hdr
    ):
        raise MediaError("Optimized video failed H.264 format validation")
    if expected_duration and produced.duration < expected_duration - max(
        0.12, 1 / max(1, produced.fps)
    ):
        raise MediaError("The optimized output ended before the expected duration")


def optimize_video(
    path: str | Path,
    cache: VideoCache,
    settings: OptimizationSettings,
    hardware: HardwareProfile,
    *,
    allow_cpu: bool = False,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[Progress], None] | None = None,
    pause: Callable[[], bool] | None = None,
) -> OptimizationResult:
    """Optimize outside the login path. Software assistance requires explicit policy."""
    start = time.monotonic()
    source = source_identity(path)
    original = Path(source.path)
    key = cache.key(source, settings.cache_fields())
    encoder = settings.encoder if settings.encoder != "auto" else hardware.encoder

    def result(
        result_path: Path,
        status: str,
        used_encoder: str | None = None,
        used_decoder: str | None = None,
    ) -> OptimizationResult:
        return OptimizationResult(
            original,
            result_path,
            status,
            used_encoder,
            used_decoder,
            time.monotonic() - start,
        )

    if cancel and cancel():
        raise InterruptedError("Optimization cancelled")
    with cache.job(key, cancel=cancel):
        ready = cache.ready(key)
        if ready:
            return result(ready, "cached")
        info = probe_media(original)
        if _already_optimized(info, settings, hardware):
            return result(original, "unchanged")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise MediaError("FFmpeg is required for video optimization")
        duration = _duration(info, settings)
        dimensions = _dimensions(info, settings)
        estimate = max(1 << 16, int(duration * (settings.bitrate_kbps + 128) * 125 * 1.02))
        if encoder and encoder != "libx264" and encoder not in hardware.encoders:
            raise MediaError(f"{encoder} did not pass the hardware encoder initialization test")
        if settings.mode == "strict" and (not encoder or encoder == "libx264"):
            raise MediaError("Strict GPU mode requires a verified hardware encoder")
        cpu_allowed = allow_cpu or settings.mode == "compatibility"
        if not encoder:
            if not cpu_allowed:
                raise MediaError("No verified hardware encoder. Authorize offline CPU optimization")
            encoder = "libx264"
        if encoder == "libx264" and not cpu_allowed:
            raise MediaError("Software encoding requires authorization")
        cache.require_space(estimate)
        plans = []
        last_hardware_error = ""
        if encoder != "libx264":
            try:
                plans.append(_gpu_plan(info, settings, hardware, encoder, dimensions))
            except MediaError as error:
                last_hardware_error = str(error)
            vulkan_plan = _vulkan_plan(info, settings, hardware, encoder, dimensions)
            if vulkan_plan:
                plans.append(vulkan_plan)
            if not plans and not cpu_allowed:
                raise MediaError(
                    f"{last_hardware_error}. Choose a compatible source or explicitly authorize offline CPU assistance",
                )
        if cpu_allowed:
            plans.append(_software_plan(info, settings, hardware, encoder, dimensions, duration))
            if encoder != "libx264" and settings.mode != "strict" and settings.encoder == "auto":
                plans.append(
                    _software_plan(info, settings, hardware, "libx264", dimensions, duration)
                )
        for plan in plans:
            if cancel and cancel():
                raise InterruptedError("Optimization cancelled")
            try:
                with cache.temporary(key) as temporary:
                    limit = cache.limit_bytes
                    command = _encode_command(
                        ffmpeg, original, temporary, info, settings, plan, limit
                    )
                    _run_transcode(command, duration, cancel=cancel, progress=progress, pause=pause)
                    _validate_output(temporary, dimensions, duration, limit)
                    final = cache.commit(key, temporary, source)
                if progress:
                    progress(Progress(100.0, 0.0, time.monotonic() - start, duration))
                return result(final, "optimized", plan.encoder, plan.decoder)
            except MediaError as error:
                last_hardware_error = f"{plan.decoder} / {plan.encoder}: {error}"
        raise MediaError(last_hardware_error or "No permitted optimization pipeline is available")


def optimize_batch(
    paths: Iterable[str | Path],
    cache: VideoCache,
    settings: OptimizationSettings,
    hardware: HardwareProfile,
    *,
    concurrency: int = 1,
    allow_cpu: bool = False,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[str | Path, Progress], None] | None = None,
    pause: Callable[[], bool] | None = None,
) -> Iterator[BatchResult]:
    """Bound both concurrent FFmpeg processes and queued futures."""
    if not 1 <= concurrency <= 4:
        raise ValueError("Optimization concurrency must be from 1 to 4")
    remaining = iter(paths)

    def run(source: str | Path) -> BatchResult:
        try:
            callback = None
            if progress:

                def callback(value: Progress) -> None:
                    progress(source, value)

            return BatchResult(
                source,
                optimize_video(
                    source,
                    cache,
                    settings,
                    hardware,
                    allow_cpu=allow_cpu,
                    cancel=cancel,
                    progress=callback,
                    pause=pause,
                ),
            )
        except (OSError, RuntimeError, ValueError) as error:
            return BatchResult(source, error=str(error))

    pending: deque[Future[BatchResult]] = deque()
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        for _ in range(concurrency):
            try:
                pending.append(executor.submit(run, next(remaining)))
            except StopIteration:
                break
        while pending:
            yield pending.popleft().result()
            if cancel and cancel():
                continue
            try:
                pending.append(executor.submit(run, next(remaining)))
            except StopIteration:
                continue
