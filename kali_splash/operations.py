"""Application operations shared by the CLI and desktop manager."""

from __future__ import annotations

import json
import logging
import math
import os
import signal
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, is_dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, library
from .paths import Paths, atomic_write, private_directory

LOG_LIMIT = 256 * 1024


def logger(paths: Paths) -> Callable[[str], None]:
    def log(message: str) -> None:
        try:
            directory = private_directory(paths.state)
            log_path = directory / "playback.log"
            with config.state_lock(directory / "log.lock"):
                if log_path.exists() and log_path.stat().st_size >= LOG_LIMIT:
                    os.replace(log_path, directory / "playback.log.1")
                fd = os.open(
                    log_path,
                    os.O_CREAT
                    | os.O_APPEND
                    | os.O_WRONLY
                    | os.O_NOFOLLOW
                    | os.O_CLOEXEC
                    | os.O_NONBLOCK,
                    0o600,
                )
                with os.fdopen(fd, "ab") as handle:
                    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                    clean = " ".join(str(message)[:5000].splitlines())
                    handle.write(f"{timestamp} {clean}\n".encode(errors="replace"))
        except OSError:
            pass

    return log


def effective_mode(settings: dict[str, Any], hardware: Any) -> str:
    selected = settings["gpu_mode"]
    if (
        settings["profile"] == "automatic"
        and selected == "auto"
        and not settings["allow_software"]
        and hardware is not None
        and getattr(hardware, "decoder", None) not in ("", "none", "auto", None)
    ):
        return "strict"
    return selected


def optimization_settings(
    settings: dict[str, Any], hardware: Any, path: str, monitor: dict[str, Any] | None = None
) -> Any:
    from .media import OptimizationSettings

    recommend = getattr(hardware, "recommended_profile", "balanced")
    quality = config.profile_for(settings, recommend)
    quality.update(monitor or {})
    edits = settings["library"].get(path, {}).get("edits", {})
    edit_keys = (
        "width",
        "height",
        "fps",
        "duration",
        "brightness",
        "contrast",
        "saturation",
        "fade_in",
        "fade_out",
        "volume",
    )
    knobs = {key: edits.get(key, quality[key]) for key in ("width", "height", "fps")}
    knobs.update({key: edits[key] for key in edit_keys[3:] if key in edits})
    for key in ("width", "height"):
        knobs[key] = int(knobs[key]) // 2 * 2
    if "crop" in edits:
        width, height, x, y = edits["crop"]
        knobs["crop"] = (x, y, width, height)
    return OptimizationSettings(
        **knobs,
        bitrate_kbps=int(quality["bitrate_kbps"]),
        remove_audio=not quality["audio"],
        mode=effective_mode(settings, hardware),
        encoder=quality["encoder"],
        scaling=quality["scaling"],
        trim_start=edits.get("start", 0.0),
    )


def _playback_options(
    settings: dict[str, Any],
    hardware: Any,
    values: dict[str, Any],
    *,
    preview: bool,
    fullscreen: bool,
    duration: float | None,
) -> Any:
    from .playback import PlaybackOptions

    quality = config.profile_for(settings, getattr(hardware, "recommended_profile", "balanced"))
    quality.update(values)
    mode = effective_mode(settings, hardware)
    decoder = quality["decoder"]
    if decoder == "none":
        decoder = "no"
    elif decoder == "auto":
        known_decoder = getattr(hardware, "decoder", None)
        decoder = known_decoder or ("no" if mode == "compatibility" else "auto")
    scale = quality["scaling"]
    overlay = _overlay(settings.get("overlay", ""), hardware)
    return PlaybackOptions(
        mode=mode,
        decoder=decoder,
        allow_software=settings["allow_software"],
        max_seconds=duration if duration is not None else float(quality["timeout"]),
        speed=float(values.get("speed", settings["speed"])),
        fit=values.get("aspect", settings["aspect"]),
        fullscreen=fullscreen or not preview,
        mute=not quality["audio"],
        audio_device=settings.get("audio_device") or None,
        scaler="bicubic_fast" if scale == "bicubic" else scale,
        gpu_api=quality.get("gpu_api", "opengl"),
        synchronized=settings["synchronized"],
        renderer="gpu-next" if quality["name"] in ("high-quality", "cinematic") else "gpu",
        deband=quality["name"] in ("high-quality", "cinematic"),
        overlay_text=overlay,
        fade_in=values.get("fade_in", 0.0),
        fade_out=values.get("fade_out", 0.0),
        resource_nice=quality["nice"],
    )


def _edit_options(options: Any, edits: dict[str, Any], *, optimized: bool) -> Any:
    knobs = {"speed": edits.get("speed", options.speed)}
    if "background" in edits:
        knobs["background_color"] = edits["background"]
    if not optimized:
        start = edits.get("start", options.start)
        crop = edits.get("crop")
        knobs.update(
            start=start,
            end=start + edits["duration"] if "duration" in edits else options.end,
            brightness=round(100 * edits.get("brightness", 0.0)),
            contrast=round(100 * (edits.get("contrast", 1.0) - 1.0)),
            saturation=min(100, round(100 * (edits.get("saturation", 1.0) - 1.0))),
            # mpv cubes the normalized mixer level. The editor and FFmpeg
            # recipes instead express volume as a linear sample multiplier.
            volume=100 * math.cbrt(edits.get("volume", 1.0)),
            fade_in=edits.get("fade_in", options.fade_in),
            fade_out=edits.get("fade_out", options.fade_out),
        )
        if crop:
            knobs["crop"] = f"{crop[0]}x{crop[1]}+{crop[2]}+{crop[3]}"
    return replace(options, **knobs)


def _overlay(template: str, hardware: Any) -> str:
    if not template:
        return ""
    import getpass
    import socket

    now = datetime.now()
    hw = hardware.as_dict() if hardware is not None else {}
    values = {
        "username": getpass.getuser(),
        "hostname": socket.gethostname(),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M"),
        "cpu": str(hw.get("cpu", "")),
        "gpu": str(hw.get("nvidia_model", "")),
        "ram": str(hw.get("memory_mib", "")),
        "status": "Desktop session ready",
    }
    if "{uptime}" in template:
        try:
            total = int(float(Path("/proc/uptime").read_text().split()[0]))
            values["uptime"] = f"{total // 3600}h {(total // 60) % 60:02d}m"
        except (OSError, ValueError, IndexError):
            values["uptime"] = ""
    for token, value in values.items():
        template = template.replace("{" + token + "}", value)
    return template[:500]


def serialize(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, dict):
        return {key: serialize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set)):
        return [serialize(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return value


def play(
    paths: Paths,
    *,
    monitor: str | None = None,
    file: str | None = None,
    preview: bool = False,
    fullscreen: bool = False,
    duration: float | None = None,
    login: bool = False,
) -> dict[str, Any]:
    from .artwork import HEIGHT, WIDTH, managed_asset
    from .cache import VideoCache
    from .catalog import index_reader, unsupported
    from .display import detect_displays
    from .hardware import load_hardware
    from .playback import PlaybackTarget
    from .playback import play as run_playback

    settings = library.scheduled(config.load(paths.config))
    history_path = paths.state / "history.json"
    history = library.read_history(history_path) if settings["playback_history"] else {}
    entries = dict(sorted(settings["monitors"].items(), key=lambda item: item[0] == "default"))
    if not file and not any(item.get("videos") for item in entries.values()):
        return {"ok": bool(login), "reason": "No videos are configured", "results": []}
    hardware = load_hardware(paths.state)
    session = detect_displays(timeout=3 if login else 2)
    primary = next((item.name for item in session.monitors if item.primary), None)
    if primary is None and session.monitors:
        primary = session.monitors[0].name
    preferred = settings.get("preferred_monitor")
    if preferred and session.find(preferred):
        primary = preferred
    if monitor and session.find(monitor) is None:
        return {
            "ok": False,
            "reason": f"Display {monitor} is disconnected or unassignable",
            "results": [],
        }
    if file or monitor or preview:
        target_monitor = monitor or primary
        if (
            not file
            and monitor is None
            and "default" not in entries
            and target_monitor not in entries
        ):
            target_monitor = next(
                (item.name for item in session.monitors if item.name in entries), target_monitor
            )
        if file:
            input_path = config.media_path(file, base=Path.cwd())
            entries = {target_monitor or "default": {"videos": [input_path]}}
        else:
            entries = {
                target_monitor or "default": entries.get(target_monitor, entries.get("default", {}))
            }
    default_options = _playback_options(
        settings, hardware, {}, preview=preview, fullscreen=fullscreen, duration=duration
    )
    cache = VideoCache(paths.cache, int(settings["cache_limit_mib"]) * 1024 * 1024)
    targets = []
    originals: dict[tuple[str, Path], str] = {}
    log = logger(paths)

    class PlaybackLog(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log(record.getMessage())

    playback_log = logging.Logger("kali-splash-pro")
    playback_log.addHandler(PlaybackLog())

    with ExitStack() as leases:
        media_index = leases.enter_context(index_reader(paths.state)) if hardware else None
        for name, entry in entries.items():
            if name != "default" and session.find(name) is None:
                log(f"Skipping disconnected or unassignable display {name}")
                continue
            candidate_paths = []
            candidate_options = []
            choices = _playback_options(
                settings, hardware, entry, preview=preview, fullscreen=fullscreen, duration=duration
            )
            for filename in library.ordered(entry, settings["library"], history.get(name, [])):
                source = config.available_media(filename)
                if source is None:
                    continue
                # Resolve optimizations built for either the display override or the global profile.
                candidate = source
                try:
                    if cache.root.is_dir():
                        tuned = optimization_settings(settings, hardware, filename, entry)
                        candidate = leases.enter_context(cache.resolve(source, tuned))
                        if candidate == source:
                            fallback = optimization_settings(settings, hardware, filename)
                            if fallback != tuned:
                                candidate = leases.enter_context(cache.resolve(source, fallback))
                except (ValueError, OSError):
                    log(f"Could not resolve optimized media for {name}. Trying the original.")
                candidate = Path(candidate)
                if (
                    candidate == source
                    and hardware
                    and not file
                    and (
                        choices.mode == "strict"
                        or (choices.mode == "auto" and not choices.allow_software)
                    )
                ):
                    reason = unsupported(media_index, source, hardware, choices.decoder)
                    if reason:
                        log(f"Skipping incompatible media on {name}: {reason}")
                        continue
                originals[(name, candidate)] = filename
                candidate_paths.append(candidate)
                edits = settings["library"].get(filename, {}).get("edits", {})
                edited = _edit_options(choices, edits, optimized=candidate != source)
                logo = managed_asset(
                    paths.data / "overlays", edits.get("logo", settings.get("logo", ""))
                )
                if logo:
                    edited = replace(edited, logo_path=logo, logo_width=WIDTH, logo_height=HEIGHT)
                candidate_options.append(edited)
                if len(candidate_paths) == 12:
                    break
            if candidate_paths:
                assignment = (primary if preferred else None) if name == "default" else name
                if preview and not fullscreen and monitor is None and session.backend == "wayland":
                    assignment = None
                targets.append(
                    PlaybackTarget(
                        assignment, tuple(candidate_paths), choices, tuple(candidate_options)
                    )
                )
        if not targets:
            message = "No configured local video is available for playback"
            log(message)
            return {"ok": False, "reason": message, "results": []}
        report = run_playback(
            targets,
            default_options,
            runtime_dir=paths.runtime(),
            session=session,
            logger=playback_log,
        )
        result = report.as_dict()
        log(f"Playback finished. Reason: {result.get('reason', '')}")
        for item in result.get("results", []):
            log(
                " ".join(
                    f"{field}={item[field]}"
                    for field in (
                        "monitor",
                        "decoder",
                        "renderer",
                        "first_frame_seconds",
                        "frame_drops",
                        "reason",
                    )
                    if field in item
                )
            )
        if settings["playback_history"] and not preview:
            played = {}
            for item in report.results:
                recorded = item.source
                name = item.monitor or "default"
                if recorded and item.ok and item.first_frame_seconds is not None:
                    original = originals.get((name, recorded)) or originals.get(
                        ("default", recorded)
                    )
                    if original:
                        played[name if name in entries else "default"] = original
            try:
                library.record_history(history_path, played)
            except OSError as exc:
                log(f"Could not record history: {exc}")
    return result


def preflight(
    paths: Paths,
    filenames: list[str],
    *,
    all_videos: bool = False,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    from .catalog import offline_preflight, store
    from .hardware import detect_hardware

    settings = config.load(paths.config)
    hardware = detect_hardware(paths.state)
    profile = config.profile_for(settings, hardware.recommended_profile)
    checks = dict.fromkeys(
        (config.media_path(name, base=Path.cwd()), profile["decoder"]) for name in filenames
    )
    if all_videos:
        for playlist in settings["monitors"].values():
            checks.update(
                dict.fromkeys(
                    (name, playlist.get("decoder", profile["decoder"]))
                    for name in playlist["videos"]
                )
            )
        configured = {name for name, _ in checks}
        checks.update(
            dict.fromkeys(
                (name, profile["decoder"]) for name in settings["library"] if name not in configured
            )
        )
    if not checks:
        raise ValueError("Select local media or use --all")
    results = []
    records = []
    for name, decoder in checks:
        if cancel and cancel.is_set():
            break
        source = config.available_media(name)
        if source is None:
            row = {"status": "missing", "reason": "Source is missing or not a regular file"}
        else:
            backend = (hardware.decoder or "none") if decoder == "auto" else decoder
            row = offline_preflight(source, hardware, backend)
            records.append((source, hardware, backend, row))
            if len(records) >= 128:
                store(paths.state, records)
                records.clear()
        report = {key: value for key, value in row.items() if not key.startswith("_")}
        results.append({"file": name, "decoder": decoder, **report})
    if records:
        store(paths.state, records)
    return {
        "results": results,
        "checked": len(results),
        "canceled": bool(cancel and cancel.is_set()),
    }


@contextmanager
def cancel_on_signal(event: threading.Event):
    originals = {}
    for name in (signal.SIGINT, signal.SIGTERM):
        originals[name] = signal.getsignal(name)
        signal.signal(name, lambda signum, frame: event.set())
    try:
        yield
    finally:
        for name, handler in originals.items():
            signal.signal(name, handler)


def optimize(
    paths: Paths,
    *,
    filenames: list[str],
    all_videos: bool,
    allow_cpu: bool,
    cancel: threading.Event,
    pause: threading.Event | None = None,
    progress: Callable[[str, Any], None] | None = None,
    retry: bool = False,
    monitor: str | None = None,
) -> dict[str, Any]:
    from .cache import VideoCache
    from .hardware import detect_hardware
    from .media import optimize_video

    settings = config.load(paths.config)
    hardware = detect_hardware(paths.state)
    cache = VideoCache(paths.cache, int(settings["cache_limit_mib"]) * 1024 * 1024)
    queue = paths.state / "optimization-queue.json"
    entry = settings["monitors"].get(monitor, {}) if monitor else {}
    if monitor and not entry:
        raise ValueError("Unknown playlist for optimization")
    items = dict.fromkeys(config.media_path(name, base=Path.cwd()) for name in filenames)
    if all_videos:
        items.update(dict.fromkeys(settings["library"]))
        for playlist in settings["monitors"].values():
            items.update(dict.fromkeys(playlist["videos"]))
    if retry:
        try:
            pending = config.read_json(queue)
            if isinstance(pending, list):
                items.update(dict.fromkeys(config.media_path(name) for name in pending))
        except FileNotFoundError:
            pass
    if not items:
        raise ValueError("Select local media or use --all")
    valid: dict[str, Path] = {}
    results = []
    for name in items:
        path = config.available_media(name)
        if path is None:
            results.append(
                {"file": name, "error": "Source file is missing or is not a regular file"}
            )
        else:
            valid[name] = path
    if not valid:
        return {"ok": False, "results": results}
    private_directory(paths.state)
    with config.state_lock(paths.state / "optimization-queue.lock", blocking=False):
        atomic_write(queue, (json.dumps(list(valid), ensure_ascii=False) + "\n").encode())

        def process(name: str) -> dict[str, Any]:
            candidate = valid[name]
            if cancel.is_set():
                return {"file": name, "error": "Canceled"}
            try:
                target = optimization_settings(settings, hardware, name, entry)
                callback = (lambda report: progress(name, report)) if progress is not None else None
                result = optimize_video(
                    candidate,
                    cache,
                    target,
                    hardware,
                    allow_cpu=allow_cpu,
                    cancel=cancel.is_set,
                    progress=callback,
                    pause=pause.is_set if pause else None,
                )
                return {"file": name, **serialize(result)}
            except (ValueError, OSError, RuntimeError) as exc:
                return {"file": name, "error": str(exc)}

        with ThreadPoolExecutor(
            max_workers=int(settings["concurrency"]), thread_name_prefix="ksp-optimizer"
        ) as pool:
            todo = iter(valid)
            from concurrent.futures import FIRST_COMPLETED, wait

            pending_jobs = {}
            for name in todo:
                pending_jobs[pool.submit(process, name)] = name
                if len(pending_jobs) >= int(settings["concurrency"]):
                    break
            while pending_jobs:
                finished, _ = wait(pending_jobs, return_when=FIRST_COMPLETED)
                for task in finished:
                    pending_jobs.pop(task)
                    results.append(task.result())
                    name = next(todo, None) if not cancel.is_set() else None
                    if name is not None:
                        pending_jobs[pool.submit(process, name)] = name
        attempted = {
            item["file"] for item in results if not item.get("error") and item.get("ok", True)
        }
        failed = [name for name in valid if name not in attempted]
        atomic_write(queue, (json.dumps(failed, ensure_ascii=False) + "\n").encode())
    return {
        "ok": not failed and not any(item.get("error") for item in results),
        "results": results,
        "pending": len(failed),
    }
