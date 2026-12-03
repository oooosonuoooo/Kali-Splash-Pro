"""Bounded JSON configuration, legacy playlist migration and profile defaults."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .paths import atomic_write

SCHEMA = 2
CONFIG_LIMIT = 16 * 1024 * 1024
MEDIA_EXTENSIONS = frozenset(
    {
        ".avi",
        ".m2ts",
        ".m4v",
        ".mkv",
        ".mov",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".mts",
        ".ogv",
        ".ts",
        ".webm",
        ".wmv",
    }
)
GPU_MODES = ("strict", "auto", "compatibility")
PLAYLIST_MODES = ("sequential", "random", "smart-shuffle", "weighted")
ASPECTS = ("fit", "fill", "crop", "stretch")
PROFILES: dict[str, dict[str, Any]] = {
    "ultra-lightweight": dict(
        width=960,
        height=540,
        fps=24,
        bitrate_kbps=1800,
        timeout=6,
        audio=False,
        nice=12,
        scaling="bilinear",
    ),
    "performance": dict(
        width=1280,
        height=720,
        fps=30,
        bitrate_kbps=3500,
        timeout=8,
        audio=False,
        nice=8,
        scaling="bilinear",
    ),
    "balanced": dict(
        width=1920,
        height=1080,
        fps=30,
        bitrate_kbps=6000,
        timeout=12,
        audio=False,
        nice=5,
        scaling="bilinear",
    ),
    "high-quality": dict(
        width=2560,
        height=1440,
        fps=60,
        bitrate_kbps=10000,
        timeout=18,
        audio=False,
        nice=4,
        scaling="lanczos",
    ),
    "cinematic": dict(
        width=3840,
        height=2160,
        fps=30,
        bitrate_kbps=16000,
        timeout=25,
        audio=False,
        nice=3,
        scaling="lanczos",
    ),
}
PROFILE_NAMES = (*PROFILES, "automatic", "custom")
CUSTOM_FIELDS = {
    "width": (64, 7680),
    "height": (64, 4320),
    "fps": (1, 120),
    "bitrate_kbps": (128, 100_000),
    "timeout": (1, 120),
    "nice": (0, 19),
}
EDIT_LIMITS = {
    "start": (0, 86400),
    "duration": (0.1, 120),
    "width": (64, 7680),
    "height": (64, 4320),
    "fps": (1, 120),
    "speed": (0.25, 4),
    "brightness": (-1, 1),
    "contrast": (0, 2),
    "saturation": (0, 3),
    "fade_in": (0, 10),
    "fade_out": (0, 10),
    "volume": (0, 2),
}
DECODERS = ("auto", "nvdec", "vaapi", "vulkan", "vdpau", "none")
ENCODERS = ("auto", "h264_nvenc", "h264_vaapi", "h264_qsv", "libx264")


def default_config() -> dict[str, Any]:
    return {
        "version": SCHEMA,
        "profile": "automatic",
        "gpu_mode": "auto",
        "allow_software": False,
        "cache_limit_mib": 1024,
        "concurrency": 1,
        "appearance": "system",
        "monitors": {},
        "library": {},
        "custom": {},
        "synchronized": True,
        "aspect": "fit",
        "speed": 1.0,
        "audio_device": "",
        "preferred_monitor": "",
        "screensaver_video": "",
        "overlay": "",
        "logo": "",
        "playback_history": True,
        "theme": "default",
        "schedules": [],
    }


def media_path(value: Any, *, base: Path | None = None) -> str:
    """Normalize a local filename without dereferencing links or probing the disk."""
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ValueError("Invalid media filename")
    if any(ord(char) < 32 for char in value) or "://" in value or value == "-":
        raise ValueError("Only local media filenames are supported")
    path = Path(value).expanduser()
    if not path.is_absolute():
        if base is None:
            raise ValueError("Media filenames must be absolute")
        path = base / path
    return os.path.normpath(path)


def available_media(value: str) -> Path | None:
    try:
        path = Path(media_path(value)).resolve(strict=True)
        return path if path.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def option(value: Any, choices: tuple[str, ...], default: str) -> str:
    return value if isinstance(value, str) and value in choices else default


def number(value: Any, low: float, high: float, default: Any) -> Any:
    if type(value) not in (int, float):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    return value if low <= value <= high else default


def flag(value: Any, default: bool = False) -> bool:
    return value if isinstance(value, bool) else default


def bounded_text(value: Any, length: int) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(char for char in value[:length] if ord(char) >= 32)


def playlist(value: Any, base: Path | None = None) -> dict[str, Any]:
    if isinstance(value, str):
        value = {"videos": [value]}
    if isinstance(value, list):
        value = {"videos": value}
    if not isinstance(value, dict):
        value = {}
    videos: dict[str, None] = {}
    for path in sequence(value.get("videos")):
        try:
            videos[media_path(path, base=base)] = None
        except (RuntimeError, ValueError):
            continue
    folders: dict[str, None] = {}
    for folder in sequence(value.get("folders"), 100):
        try:
            folders[media_path(folder, base=base)] = None
        except (RuntimeError, ValueError):
            continue
    defaults = "random" if flag(value.get("shuffle")) else "sequential"
    result: dict[str, Any] = {
        "videos": list(videos),
        "mode": option(value.get("mode"), PLAYLIST_MODES, defaults),
        "folders": list(folders),
        "recursive": flag(value.get("recursive")),
    }
    for field, choices in (("aspect", ASPECTS), ("decoder", DECODERS)):
        if value.get(field) in choices:
            result[field] = value[field]
    for field, (low, high) in {
        **CUSTOM_FIELDS,
        "speed": (0.25, 4),
        "fade_in": (0, 10),
        "fade_out": (0, 10),
    }.items():
        val = number(value.get(field), low, high, None)
        if val is not None:
            result[field] = val
    if isinstance(value.get("audio"), bool):
        result["audio"] = value["audio"]
    return result


def sequence(value: Any, limit: int = 100_000) -> list[Any]:
    return value[:limit] if isinstance(value, list) else []


def edit_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    accepted = {}
    for key, bounds in EDIT_LIMITS.items():
        edit = number(value.get(key), *bounds, None)
        if edit is not None:
            accepted[key] = edit
    crop = value.get("crop")
    if (
        isinstance(crop, list)
        and len(crop) == 4
        and all(type(part) is int and 0 <= part <= 16384 for part in crop)
        and min(crop[:2]) >= 2
    ):
        accepted["crop"] = crop
    logo = value.get("logo")
    if isinstance(logo, str) and re.fullmatch(r"[0-9a-f]{64}", logo):
        accepted["logo"] = logo
    background = value.get("background")
    if isinstance(background, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", background):
        accepted["background"] = background.lower()
    return accepted


def normalize(raw: Any, *, legacy_base: Path | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be a JSON object")
    if "version" not in raw and "monitors" not in raw:
        raw = {"monitors": raw}
    if raw.get("version", SCHEMA) != SCHEMA:
        raise ValueError(f"Unsupported configuration schema {raw['version']!r}")
    config = default_config()
    for field, choices in (
        ("profile", PROFILE_NAMES),
        ("gpu_mode", GPU_MODES),
        ("aspect", ASPECTS),
        ("appearance", ("system", "light", "dark")),
    ):
        config[field] = option(raw.get(field), choices, config[field])
    for field in ("allow_software", "synchronized", "playback_history"):
        config[field] = flag(raw.get(field), config[field])
    for field, low, high in (
        ("cache_limit_mib", 64, 65536),
        ("concurrency", 1, 4),
        ("speed", 0.25, 4),
    ):
        config[field] = number(raw.get(field), low, high, config[field])
        if field != "speed":
            config[field] = int(config[field])
    for field, length in (("audio_device", 256), ("overlay", 500), ("theme", 80)):
        config[field] = bounded_text(raw.get(field, config[field]), length)
    config["preferred_monitor"] = bounded_text(raw.get("preferred_monitor"), 120)
    if raw.get("screensaver_video"):
        try:
            config["screensaver_video"] = media_path(raw["screensaver_video"])
        except (ValueError, RuntimeError):
            pass
    logo = raw.get("logo")
    if isinstance(logo, str) and re.fullmatch(r"[0-9a-f]{64}", logo):
        config["logo"] = logo
    monitors = raw.get("monitors")
    if isinstance(monitors, dict):
        config["monitors"] = {
            name: playlist(value, legacy_base)
            for name, value in list(monitors.items())[:128]
            if 0 < len(name) <= 120
            and name == bounded_text(name, 120)
            and isinstance(value, (str, dict, list))
        }
    library = raw.get("library")
    if isinstance(library, dict):
        for key, value in library.items():
            if not isinstance(value, dict):
                continue
            try:
                path = media_path(key, base=legacy_base)
            except (RuntimeError, ValueError):
                continue
            config["library"][path] = {
                "favorite": flag(value.get("favorite")),
                "tags": list(
                    dict.fromkeys(
                        bounded_text(tag, 60) for tag in sequence(value.get("tags"), 30) if tag
                    )
                ),
                "weight": number(value.get("weight"), 0.01, 100, 1),
                "edits": edit_settings(value.get("edits")),
            }
    custom = raw.get("custom")
    if isinstance(custom, dict):
        for field, bounds in CUSTOM_FIELDS.items():
            val = number(custom.get(field), *bounds, None)
            if val is not None:
                config["custom"][field] = int(val)
        config["custom"].update(
            {
                "audio": flag(custom.get("audio")),
                "gpu_api": option(custom.get("gpu_api"), ("opengl", "vulkan"), "opengl"),
                "scaling": option(
                    custom.get("scaling"), ("bilinear", "bicubic", "lanczos"), "bilinear"
                ),
                "decoder": option(custom.get("decoder"), DECODERS, "auto"),
                "encoder": option(custom.get("encoder"), ENCODERS, "auto"),
                "filters": option(custom.get("filters"), ("standard", "hdr-to-sdr"), "standard"),
            }
        )
    for schedule in sequence(raw.get("schedules"), 100):
        if not isinstance(schedule, dict):
            continue
        rule: dict[str, Any] = {
            field: bounded_text(schedule.get(field), 10) for field in ("from", "until", "date")
        }
        rule["weekdays"] = [
            d for d in sequence(schedule.get("weekdays"), 7) if type(d) is int and 0 <= d <= 6
        ]
        rule["profile"] = option(schedule.get("profile"), PROFILE_NAMES, "")
        aliases = schedule.get("monitors")
        if isinstance(aliases, dict):
            rule["monitors"] = {
                key: bounded_text(value, 120)
                for key, value in aliases.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        config["schedules"].append(rule)
    return config


def read_json(path: Path, limit: int = CONFIG_LIMIT) -> Any:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f"File must be a regular JSON file no larger than {limit} bytes")
        contents = handle.read(limit + 1)
    if len(contents) > limit:
        raise ValueError("JSON exceeds the size limit")
    try:
        return json.loads(contents)
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep") from exc


def load(path: Path) -> dict[str, Any]:
    try:
        return normalize(read_json(path), legacy_base=path.parent)
    except FileNotFoundError:
        return default_config()


def save(path: Path, config: dict[str, Any]) -> None:
    data = normalize(config)
    encoded = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    if len(encoded) > CONFIG_LIMIT:
        raise ValueError("Configuration exceeds the size limit")
    atomic_write(path, encoded)


def profile_for(config: dict[str, Any], recommended: str = "balanced") -> dict[str, Any]:
    name = config["profile"]
    if name == "automatic":
        name = option(recommended, tuple(PROFILES), "balanced")
    result = {
        "decoder": "auto",
        "encoder": "auto",
        "filters": "standard",
        **PROFILES.get(name, PROFILES["balanced"]),
        "name": name,
    }
    if name == "custom":
        result.update(config["custom"])
    return result


@contextmanager
def state_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise PermissionError(f"Unsafe application state lock: {path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise RuntimeError("Another operation already owns this application state") from exc
        yield
    finally:
        os.close(fd)
