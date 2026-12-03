"""Bounded hardware discovery and a cheap, read-only startup snapshot."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

PROFILE_VERSION = 2
PROFILE_AGE = 24 * 60 * 60
DRM_ROOT = Path("/sys/class/drm")
NVIDIA_VERSION = Path("/proc/driver/nvidia/version")


@dataclass(frozen=True)
class HardwareProfile:
    decoder: str | None = None
    encoder: str | None = None
    decoders: tuple[str, ...] = ()
    encoders: tuple[str, ...] = ()
    recommended_profile: str = "ultra-lightweight"
    nvidia_model: str = ""
    nvidia_driver: str = ""
    vram_total_mib: int | None = None
    vram_free_mib: int | None = None
    cpu: str = ""
    memory_mib: int | None = None
    kernel: str = ""
    display_server: str = ""
    desktop: str = ""
    displays: tuple[str, ...] = ()
    graphics_devices: tuple[str, ...] = ()
    ffmpeg: str = ""
    mpv: str = ""
    opengl: str = ""
    vulkan: tuple[str, ...] = ()
    vulkan_device: int | None = None
    vaapi_device: str | None = None
    qsv_device: str | None = None
    ffmpeg_accels: tuple[str, ...] = ()
    mpv_decoders: tuple[str, ...] = ()
    storage_free_bytes: int | None = None
    notes: tuple[str, ...] = ()
    encoder_devices: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _read(path: Path, cap: int = 32_768) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return stream.read(cap)
    except OSError:
        return ""


def _run(*arguments: str, timeout: float = 4) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def _first(output: str) -> str:
    return output.splitlines()[0] if output else ""


def _drm_nodes() -> list[tuple[str, str]]:
    return [
        (f"/dev/dri/{node.name}", _read(node / "device/vendor", 20).strip())
        for node in sorted(DRM_ROOT.glob("renderD*"))
    ]


def _fingerprint() -> dict[str, object]:
    tools = {}
    for name in ("ffmpeg", "mpv"):
        path = shutil.which(name)
        if path:
            with contextlib.suppress(OSError):
                info = Path(path).stat()
                tools[name] = [path, info.st_size, info.st_mtime_ns]
    return {
        "kernel": platform.release(),
        "tools": tools,
        "nvidia_driver": _read(NVIDIA_VERSION, 512),
        "devices": [list(row) for row in _drm_nodes()],
        "environment": [
            os.environ.get(name) for name in ("LIBVA_DRIVER_NAME", "CUDA_VISIBLE_DEVICES")
        ],
    }


_SEQUENCE_FIELDS = (
    "decoders",
    "encoders",
    "displays",
    "graphics_devices",
    "vulkan",
    "ffmpeg_accels",
    "mpv_decoders",
    "notes",
)


def load_hardware(state_dir: Path) -> HardwareProfile | None:
    """Never spawn discovery tools from this read-only login path."""
    path = state_dir / "hardware-v1.json"
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(handle, encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 100_000:
                return None
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                return None
            payload = json.load(stream)
        if payload["version"] != PROFILE_VERSION or payload["fingerprint"] != _fingerprint():
            return None
        values = payload["profile"]
        for key in _SEQUENCE_FIELDS:
            values[key] = tuple(values[key])
        return HardwareProfile(**values)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _write_profile(state_dir: Path, profile: HardwareProfile) -> None:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".hardware-", dir=state_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "version": PROFILE_VERSION,
                    "fingerprint": _fingerprint(),
                    "profile": profile.as_dict(),
                },
                stream,
                ensure_ascii=True,
                separators=(",", ":"),
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, state_dir / "hardware-v1.json")
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _quick_probe(base: list[str], arguments: list[str]) -> tuple[bool, str]:
    return _run(*base, *arguments, timeout=6)


def _test_video_hardware(
    ffmpeg: str,
    workdir: Path,
    nodes: list[tuple[str, str]],
    nvidia: bool,
    vulkan_device: int | None,
) -> tuple[list[str], dict[str, str], list[str]]:
    decoders: list[str] = []
    encoders: dict[str, str] = {}
    notes = []
    base = [
        ffmpeg,
        "-hide_banner",
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-filter_threads",
        "1",
    ]
    lavfi = ["-f", "lavfi", "-i", "color=s=128x128:r=24:d=0.1"]
    end = ["-threads:v", "1", "-frames:v", "2", "-f", "null", "-"]
    sample = str(workdir / "decoder-test.mp4")
    if nvidia:
        ok, error = _quick_probe(
            base,
            [
                *lavfi,
                "-c:v",
                "h264_nvenc",
                "-frames:v",
                "2",
                sample,
            ],
        )
        if ok:
            encoders["h264_nvenc"] = ""
        else:
            notes.append(f"NVENC initialization failed: {error[-350:]}")
    if not Path(sample).is_file() or not encoders:
        _quick_probe(base, [*lavfi, "-c:v", "libx264", "-threads:v", "1", sample])

    def test_decode(
        backend: str,
        device_options: list[str],
        filters: str,
        *,
        decoder: str | None = None,
    ) -> bool:
        if not Path(sample).is_file():
            return False
        ok, error = _quick_probe(
            base,
            [
                *device_options,
                "-hwaccel",
                backend,
                "-hwaccel_output_format",
                backend,
                "-threads",
                "1",
                *(["-c:v", decoder] if decoder else []),
                "-i",
                sample,
                "-vf",
                filters,
                *end,
            ],
        )
        if not ok:
            notes.append(f"{backend} H.264 hardware decode test failed: {error[-350:]}")
        return ok

    if nvidia and test_decode("cuda", [], "scale_cuda=64:64:format=nv12"):
        decoders.append("nvdec")
    for device, vendor in nodes:
        # NVIDIA's optional decode-only VA-API shim is not a VA-API encoder.
        if vendor not in ("0x8086", "0x1002", "0x1022"):
            continue
        vaapi = ["-init_hw_device", f"vaapi=va:{device}", "-filter_hw_device", "va"]
        ok, error = _quick_probe(
            base,
            [
                *vaapi,
                *lavfi,
                "-vf",
                "format=nv12,hwupload",
                "-c:v",
                "h264_vaapi",
                *end,
            ],
        )
        if ok:
            encoders.setdefault("h264_vaapi", device)
        else:
            notes.append(f"VA-API encoder initialization failed: {error[-350:]}")
        if "vaapi" not in decoders and test_decode(
            "vaapi", [*vaapi, "-hwaccel_device", "va"], "scale_vaapi=w=64:h=64"
        ):
            decoders.append("vaapi")
            encoders.setdefault("vaapi-decode", device)
        if vendor != "0x8086":
            continue
        qsv = [
            "-init_hw_device",
            f"vaapi=va:{device}",
            "-init_hw_device",
            "qsv=qs@va",
            "-filter_hw_device",
            "qs",
        ]
        ok, error = _quick_probe(
            base,
            [
                *qsv,
                *lavfi,
                "-vf",
                "format=nv12,hwupload=extra_hw_frames=16",
                "-c:v",
                "h264_qsv",
                *end,
            ],
        )
        if ok:
            encoders.setdefault("h264_qsv", device)
        else:
            notes.append(f"QSV encoder initialization failed: {error[-350:]}")
        if "qsv" not in decoders and test_decode(
            "qsv",
            [*qsv, "-hwaccel_device", "qs"],
            "vpp_qsv=w=64:h=64",
            decoder="h264_qsv",
        ):
            decoders.append("qsv")
            encoders.setdefault("qsv-decode", device)
    if vulkan_device is not None and test_decode(
        "vulkan",
        [
            "-init_hw_device",
            f"vulkan=vk:{vulkan_device}",
            "-filter_hw_device",
            "vk",
            "-hwaccel_device",
            "vk",
        ],
        "scale_vulkan=w=64:h=64",
    ):
        decoders.append("vulkan")
    return decoders, encoders, notes


def _vulkan_graphics() -> tuple[tuple[str, ...], int | None]:
    if not shutil.which("vulkaninfo"):
        return (), None
    ok, result = _run("vulkaninfo", "--summary")
    if not ok:
        return (), None
    details = tuple(
        line.strip()
        for line in result.splitlines()
        if re.match(r"\s*(apiVersion|deviceName|driverName)\s*=", line)
    )
    candidates = re.split(r"^GPU(\d+):\s*$", result, flags=re.MULTILINE)[1:]
    index = next(
        (
            int(index)
            for index, description in zip(candidates[::2], candidates[1::2])
            if re.search(
                r"deviceType\s*= PHYSICAL_DEVICE_TYPE_(DISCRETE|INTEGRATED)_GPU",
                description,
            )
        ),
        None,
    )
    return details, index


def detect_hardware(state_dir: Path, *, refresh: bool = False) -> HardwareProfile:
    """Discover and test devices only when explicitly requested outside login."""
    from .config import state_lock

    snapshot = state_dir / "hardware-v1.json"

    def revision() -> int | None:
        with contextlib.suppress(OSError):
            return snapshot.stat().st_mtime_ns
        return None

    def fresh_profile() -> HardwareProfile | None:
        saved = revision()
        if saved is not None and 0 <= time.time_ns() - saved < PROFILE_AGE * 1_000_000_000:
            return load_hardware(state_dir)
        return None

    initial = revision()
    if not refresh and (cached := fresh_profile()) is not None:
        return cached
    with state_lock(state_dir / "hardware.lock"):
        if (not refresh or revision() != initial) and (cached := fresh_profile()) is not None:
            return cached
        return _discover_hardware(state_dir)


def _discover_hardware(state_dir: Path) -> HardwareProfile:

    ffmpeg_path = shutil.which("ffmpeg")
    ffmpeg = _first(_run(ffmpeg_path, "-version")[1]) if ffmpeg_path else ""
    mpv = _first(_run("mpv", "--no-config", "--version")[1]) if shutil.which("mpv") else ""
    nodes = _drm_nodes()
    gpu_lines = []
    if shutil.which("nvidia-smi"):
        ok, text = _run(
            "nvidia-smi",
            "--query-gpu=name,driver_version,memory.total,memory.free",
            "--format=csv,noheader,nounits",
        )
        if ok:
            gpu_lines = [[part.strip() for part in line.split(",")] for line in text.splitlines()]
    nvidia_model, driver, total, free = ("", "", "", "")
    if gpu_lines and len(gpu_lines[0]) == 4:
        nvidia_model, driver, total, free = gpu_lines[0]
    decoders: list[str] = []
    devices: dict[str, str] = {}
    notes: list[str] = []
    ffmpeg_accels: tuple[str, ...] = ()
    vulkan, vulkan_device = _vulkan_graphics()
    if ffmpeg_path:
        ok, text = _run(ffmpeg_path, "-hide_banner", "-hwaccels")
        if ok:
            ffmpeg_accels = tuple(text.splitlines()[1:])
        with tempfile.TemporaryDirectory(prefix="ksplash-hardware-") as workdir:
            decoders, devices, notes = _test_video_hardware(
                ffmpeg_path,
                Path(workdir),
                nodes,
                bool(nvidia_model),
                vulkan_device if "vulkan" in ffmpeg_accels else None,
            )
    else:
        notes.append("FFmpeg is unavailable")
    if nodes and not any(vendor == "0x8086" for _, vendor in nodes):
        notes.append("No Intel DRM render device is exposed")
    if nodes and "vaapi" not in decoders:
        notes.append("No usable native VA-API decoder was verified")
    if "vulkan" in ffmpeg_accels:
        notes.append(
            "Vulkan is listed by FFmpeg. Video processing is verified per backend and format"
        )

    opengl = ""
    displays: tuple[str, ...] = ()
    if os.environ.get("DISPLAY"):
        if shutil.which("glxinfo"):
            ok, text = _run("glxinfo", "-B")
            if ok:
                opengl = next(
                    (
                        line.partition(": ")[2]
                        for line in text.splitlines()
                        if line.startswith("OpenGL version string:")
                    ),
                    "",
                )
        if shutil.which("xrandr"):
            ok, text = _run("xrandr", "--current")
            if ok:
                displays = tuple(
                    match.group(0).strip()
                    for match in re.finditer(
                        r"^\S+ connected[^\n]*(?:\n[^\n]*\*)?", text, re.MULTILINE
                    )
                )
    mpv_decoders: tuple[str, ...] = ()
    if mpv:
        ok, text = _run("mpv", "--no-config", "--hwdec=help")
        if ok:
            mpv_decoders = tuple(
                decoder
                for decoder in ("nvdec", "vaapi", "qsv", "vulkan")
                if re.search(rf"^\s+{decoder} \(", text, re.MULTILINE)
            )
    cpu_match = re.search(r"^model name\s*:\s*(.*)$", _read(Path("/proc/cpuinfo")), re.MULTILINE)
    memory_match = re.search(r"^MemTotal:\s*(\d+)", _read(Path("/proc/meminfo")), re.MULTILINE)
    storage_free = None
    with contextlib.suppress(OSError):
        storage_free = shutil.disk_usage(state_dir if state_dir.exists() else Path.home()).free
    encoders = tuple(name for name in ("h264_nvenc", "h264_qsv", "h264_vaapi") if name in devices)
    decoder = next((name for name in decoders if name in mpv_decoders), None)
    profile = HardwareProfile(
        decoder=decoder,
        encoder=encoders[0] if encoders else None,
        decoders=tuple(decoders),
        encoders=encoders,
        recommended_profile=(
            "balanced"
            if (total.isdigit() and int(total) >= 4096) and decoder
            else "performance"
            if decoder
            else "ultra-lightweight"
        ),
        nvidia_model=nvidia_model,
        nvidia_driver=driver,
        vram_total_mib=int(total) if total.isdigit() else None,
        vram_free_mib=int(free) if free.isdigit() else None,
        cpu=cpu_match[1] if cpu_match else platform.machine(),
        memory_mib=int(memory_match[1]) // 1024 if memory_match else None,
        kernel=platform.release(),
        display_server=os.environ.get("XDG_SESSION_TYPE", ""),
        desktop=os.environ.get("XDG_CURRENT_DESKTOP", ""),
        displays=displays,
        graphics_devices=tuple(f"{device} ({vendor or 'unknown'})" for device, vendor in nodes),
        ffmpeg=ffmpeg,
        mpv=mpv,
        opengl=opengl,
        vulkan=vulkan,
        vulkan_device=vulkan_device if "vulkan" in decoders else None,
        vaapi_device=devices.get("vaapi-decode") or devices.get("h264_vaapi"),
        qsv_device=devices.get("qsv-decode") or devices.get("h264_qsv"),
        ffmpeg_accels=ffmpeg_accels,
        mpv_decoders=mpv_decoders,
        storage_free_bytes=storage_free,
        notes=tuple(notes),
        encoder_devices={name: devices[name] for name in encoders},
    )
    _write_profile(state_dir, profile)
    return profile
