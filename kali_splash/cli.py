"""Command-line entry point. Desktop dependencies are imported on demand."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from . import __version__, config
from .paths import Paths, exclusive_write


def _json_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print machine-readable JSON"
    )


def _seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Enter a duration between 0.2 and 120 seconds") from exc
    if not 0.2 <= seconds <= 120:
        raise argparse.ArgumentTypeError("Enter a duration between 0.2 and 120 seconds")
    return seconds


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="kali-splash-pro", description="GPU-aware desktop login splash and video manager"
    )
    root.add_argument("--version", action="version", version=__version__)
    _json_option(root)
    commands = root.add_subparsers(dest="command")
    descriptions = {
        "gui": "open the desktop manager",
        "status": "show application, startup and configuration status",
        "enable": "enable splash playback at sign-in",
        "disable": "disable splash playback at sign-in",
        "play": "play configured splash videos",
        "stop": "stop this session’s splash playback",
        "preview": "preview a splash or a local video",
        "optimize": "build optimized copies offline",
        "preflight": "scan local video compatibility before login",
        "benchmark": "measure verified playback of a local video",
        "gpu-info": "inspect GPU and codec capabilities",
        "cache": "inspect or clean optimized copies",
        "doctor": "diagnose dependencies and configuration",
        "repair": "repair the application shortcut and startup entry",
        "theme": "import, export, list or apply an appearance profile",
        "system-theme": "prepare a native desktop or boot theme in an offline staging directory",
        "wallpaper": "start or stop an opt-in animated wallpaper",
        "screensaver": "configure Xfce’s optional video screensaver engine",
        "playlist": "import, export, or rescan playlists",
        "update": "check or install a verified GitHub release",
        "install": "install this copy for the current account",
        "uninstall": "remove the installation and its desktop entries",
        "rollback": "restore a previous installation and desktop entries",
    }
    for command, help_text in descriptions.items():
        child = commands.add_parser(command, help=help_text, description=help_text.capitalize())
        _json_option(child)
        if command in ("play", "preview", "benchmark"):
            child.add_argument(
                "file", nargs="?" if command != "benchmark" else None, help="local video filename"
            )
            child.add_argument("--monitor", help="display connector name")
            child.add_argument("--duration", type=_seconds, help="maximum playback seconds")
            if command != "play":
                child.add_argument("--fullscreen", action="store_true")
            if command == "play":
                child.add_argument("--login", action="store_true", help=argparse.SUPPRESS)
        if command in ("optimize", "preflight"):
            child.add_argument("files", nargs="*", help="local video filenames")
            child.add_argument("--all", action="store_true", help="include every library item")
        if command == "optimize":
            child.add_argument(
                "--allow-cpu", action="store_true", help="permit offline CPU decoding or processing"
            )
            child.add_argument(
                "--retry", action="store_true", help="resume unfinished queue entries"
            )
            child.add_argument("--monitor", help="use a display playlist’s optimization settings")
        if command in ("gpu-info", "doctor"):
            child.add_argument("--refresh", action="store_true", help="rerun hardware probes")
        if command == "cache":
            child.add_argument("action", choices=("info", "clean"))
            choices = child.add_mutually_exclusive_group()
            choices.add_argument("--key", action="append", help="remove the specified cache key(s)")
            choices.add_argument("--all", action="store_true", help="remove every inactive entry")
            child.add_argument("--yes", action="store_true", help="confirm removing all entries")
        if command == "theme":
            sub = child.add_subparsers(dest="action", required=True)
            for action in ("import", "export", "list", "apply"):
                cmd = sub.add_parser(action)
                _json_option(cmd)
                if action in ("import", "export"):
                    cmd.add_argument("file", type=Path)
                if action in ("apply", "export"):
                    cmd.add_argument("--name", default="default")
        if command == "system-theme":
            from .system_themes import SYSTEM_MODULES

            sub = child.add_subparsers(dest="action", required=True)
            for action in ("stage", "plan", "restore"):
                cmd = sub.add_parser(action)
                _json_option(cmd)
                cmd.add_argument("root", type=Path, help="private offline staging directory")
                if action == "restore":
                    cmd.add_argument("backup_id")
                else:
                    cmd.add_argument("module", choices=SYSTEM_MODULES)
                    cmd.add_argument("--top", default="#111827")
                    cmd.add_argument("--bottom", default="#25364f")
                    cmd.add_argument("--foreground", default="#edf5ff")
        if command == "wallpaper":
            sub = child.add_subparsers(dest="action", required=True)
            for action in ("status", "start", "stop"):
                cmd = sub.add_parser(action)
                _json_option(cmd)
                if action == "start":
                    cmd.add_argument("file", type=Path)
                    cmd.add_argument("--monitor")
                    cmd.add_argument("--allow-software", action="store_true")
        if command == "screensaver":
            sub = child.add_subparsers(dest="action", required=True)
            for action in ("status", "set", "clear", "render"):
                cmd = sub.add_parser(action)
                _json_option(cmd)
                if action == "set":
                    cmd.add_argument("file")
        if command == "playlist":
            sub = child.add_subparsers(dest="action", required=True)
            for action in ("import", "export", "sync"):
                cmd = sub.add_parser(action)
                _json_option(cmd)
                cmd.add_argument("--monitor", default="default")
                if action != "sync":
                    cmd.add_argument("file", type=Path)
        if command == "install":
            child.add_argument(
                "--legacy-config", type=Path, help="import a legacy config on first install"
            )
            child.add_argument("--dry-run", action="store_true")
            child.add_argument(
                "--dependencies", action="store_true", help="install missing system packages"
            )
            switches = child.add_mutually_exclusive_group()
            switches.add_argument("--enable", dest="enable", action="store_true", default=None)
            switches.add_argument("--disable", dest="enable", action="store_false")
        if command == "update":
            child.add_argument("--check", action="store_true", help="only check the latest release")
        if command == "uninstall":
            child.add_argument(
                "--remove-config",
                action="store_true",
                help="remove saved settings after backing up",
            )
            child.add_argument(
                "--remove-cache", action="store_true", help="remove inactive optimized copies"
            )
            child.add_argument(
                "--yes", action="store_true", help="confirm optional config or cache removal"
            )
        if command == "rollback":
            child.add_argument("--backup", help="use a specific install-backup identifier")
            child.add_argument(
                "--restore-config",
                action="store_true",
                help="also replace settings with the backup",
            )
    return root


def _status(paths: Paths, *, verify: bool = False, refresh: bool = False) -> dict[str, Any]:
    from .display import detect_displays
    from .hardware import detect_hardware, load_hardware
    from .install import autostart_status, distribution_packages
    from .operations import effective_mode, serialize
    from .playback import is_playing

    errors = []
    try:
        user_config = config.load(paths.config)
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
        user_config = config.default_config()
    hardware = (
        detect_hardware(paths.state, refresh=refresh) if verify else load_hardware(paths.state)
    )
    settings = config.profile_for(user_config, getattr(hardware, "recommended_profile", "balanced"))
    state = {
        "version": __version__,
        "config": str(paths.config),
        "startup": autostart_status(paths),
        "mode": effective_mode(user_config, hardware),
        "profile": settings["name"],
        "configured_videos": sum(len(item["videos"]) for item in user_config["monitors"].values()),
        "errors": errors,
        "hardware": hardware.as_dict() if hardware else None,
    }
    try:
        state["playing"] = is_playing(paths.runtime())
    except (ValueError, OSError):
        state["playing"] = False
    if verify:
        _, missing = distribution_packages()
        state.update(
            {
                "display": serialize(detect_displays(timeout=2)),
                "missing": missing,
                "log": str(paths.state / "playback.log"),
            }
        )
    return state


def _theme(args: argparse.Namespace, paths: Paths) -> dict[str, Any]:
    from . import theme

    directory = paths.data / "themes"
    settings = config.load(paths.config)
    action = args.action
    if action == "list":
        return {
            "available": ["default", *theme.list_themes(directory)],
            "active": settings["theme"],
        }
    if action == "import":
        return theme.import_theme(directory, args.file)
    if action == "export":
        theme.export_theme(directory, args.name, args.file, settings)
        return {"exported": str(args.file)}
    settings = theme.apply_theme(settings, directory, args.name)
    config.save(paths.config, settings)
    return {"theme": settings["theme"]}


def _playlist(args: argparse.Namespace, paths: Paths) -> dict[str, Any]:
    from .library import scan

    settings = config.load(paths.config)
    playlists = settings["monitors"]
    current = playlists.get(args.monitor, config.playlist({}))
    if args.action == "import":
        raw = config.read_json(args.file)
        if not isinstance(raw, (dict, list)) or (isinstance(raw, dict) and "videos" not in raw):
            raise ValueError("A playlist must contain a video list")
        current = config.playlist(raw, args.file.absolute().parent)
    elif args.action == "export":
        if args.file.exists() or args.file.is_symlink():
            raise ValueError("Export destination already exists")
        exclusive_write(
            args.file, (json.dumps(current, ensure_ascii=False, indent=2) + "\n").encode()
        )
        return {"exported": str(args.file), "videos": len(current["videos"])}
    else:
        paths_in_playlist = dict.fromkeys(current["videos"])
        for folder in current["folders"]:
            paths_in_playlist.update(dict.fromkeys(scan(Path(folder), current["recursive"])))
        current["videos"] = list(paths_in_playlist)
    playlists[args.monitor] = current
    config.save(paths.config, settings)
    return {"monitor": args.monitor, "videos": len(current["videos"])}


def dispatch(args: argparse.Namespace, paths: Paths) -> tuple[Any, int]:
    command = args.command or "gui"
    if command == "gui":
        from .gui import run

        run(paths)
        return None, 0
    if command in ("status", "doctor"):
        state = _status(paths, verify=command == "doctor", refresh=getattr(args, "refresh", False))
        return state, int(bool(state["errors"] or state.get("missing")))
    if command == "gpu-info":
        from .hardware import detect_hardware

        return detect_hardware(paths.state, refresh=args.refresh).as_dict(), 0
    if command in ("enable", "disable", "repair", "install", "uninstall", "update", "rollback"):
        from . import install

        if command in ("enable", "disable"):
            install.set_autostart(paths, command == "enable")
        elif command == "repair":
            install.repair_shortcuts(paths)
            return _status(paths, verify=True), 0
        elif command == "install":
            source = Path(__file__).resolve().parents[1]
            return install.install(
                paths,
                source,
                legacy=args.legacy_config,
                enable=args.enable,
                dry_run=args.dry_run,
                with_dependencies=args.dependencies,
            ), 0
        elif command == "uninstall":
            if (args.remove_cache or args.remove_config) and not args.yes:
                raise ValueError("Confirm optional cache or configuration removal with --yes")
            if args.remove_cache:
                from .cache import VideoCache

                VideoCache(paths.cache).clean(all_entries=True)
            return {"backup": str(install.uninstall(paths, remove_config=args.remove_config))}, 0
        elif command == "update":
            return install.update(paths, check=args.check), 0
        elif command == "rollback":
            return {
                "backup_restored": str(
                    install.rollback(paths, args.backup, restore_config=args.restore_config)
                )
            }, 0
        return install.autostart_status(paths), 0
    if command in ("play", "preview", "benchmark"):
        from .operations import play

        result = play(
            paths,
            monitor=args.monitor,
            file=args.file,
            preview=command != "play",
            fullscreen=getattr(args, "fullscreen", False),
            duration=args.duration,
            login=getattr(args, "login", False),
        )
        return result, 0 if result["ok"] else 1
    if command == "stop":
        from .playback import stop

        stopped = stop(paths.runtime())
        return {"stopped": stopped}, 0 if stopped else 1
    if command == "preflight":
        from .operations import cancel_on_signal, preflight

        canceled = threading.Event()
        with cancel_on_signal(canceled):
            result = preflight(paths, args.files, all_videos=args.all, cancel=canceled)
        return result, int(result["canceled"])
    if command == "optimize":
        from .operations import cancel_on_signal, optimize

        canceled = threading.Event()

        def progress(name: str, report: Any) -> None:
            if not getattr(args, "json", False) and sys.stderr.isatty():
                percent = report.percent
                value = f"{percent:.0f}%" if percent is not None else "working"
                print(f"\r{Path(name).name[:40]}  {value:>9}", end="", file=sys.stderr, flush=True)

        with cancel_on_signal(canceled):
            result = optimize(
                paths,
                filenames=args.files,
                all_videos=args.all,
                allow_cpu=args.allow_cpu,
                cancel=canceled,
                progress=progress,
                retry=args.retry,
                monitor=args.monitor,
            )
        if sys.stderr.isatty() and not getattr(args, "json", False):
            print(file=sys.stderr)
        return result, 0 if result["ok"] else 1
    if command == "cache":
        from .cache import VideoCache

        settings = config.load(paths.config)
        cache = VideoCache(paths.cache, int(settings["cache_limit_mib"]) * 1024 * 1024)
        if args.action == "info":
            return cache.info(), 0
        if args.all and not args.yes:
            raise ValueError("Confirm clearing the cache with --all --yes")
        return cache.clean(args.key, all_entries=args.all), 0
    if command == "theme":
        return _theme(args, paths), 0
    if command == "system-theme":
        from .system_themes import restore_system_theme, stage_system_theme

        if args.action == "restore":
            return restore_system_theme(args.root, args.backup_id), 0
        return stage_system_theme(
            args.root,
            args.module,
            top=args.top,
            bottom=args.bottom,
            foreground=args.foreground,
            dry_run=args.action == "plan",
        ), 0
    if command == "wallpaper":
        from . import wallpaper
        from .hardware import load_hardware
        from .mpv import PlaybackOptions

        if args.action == "status":
            return wallpaper.status(paths.runtime()), 0
        if args.action == "stop":
            stopped = wallpaper.stop(paths.runtime())
            return {"stopped": stopped}, int(not stopped)
        media = config.available_media(config.media_path(str(args.file), base=Path.cwd()))
        if media is None:
            raise ValueError("The wallpaper video is not available")
        hardware = load_hardware(paths.state)
        decoder = hardware.decoder if hardware else None
        options = PlaybackOptions(
            mode="compatibility" if args.allow_software else "strict",
            allow_software=args.allow_software,
            decoder=decoder or "auto",
            mute=True,
            resource_nice=8,
        )
        result = wallpaper.run(
            media, runtime_dir=paths.runtime(), monitor=args.monitor, options=options
        )
        return result, int(not result["ok"])
    if command == "screensaver":
        from . import screensaver

        if args.action == "render":
            screensaver.render(paths)
            return None, 0
        if args.action == "status":
            return screensaver.status(paths), 0
        settings = config.load(paths.config)
        source = config.media_path(args.file, base=Path.cwd()) if args.action == "set" else ""
        if source and config.available_media(source) is None:
            raise ValueError("The screensaver video is not available")
        settings["screensaver_video"] = source
        config.save(paths.config, settings)
        return screensaver.status(paths), 0
    if command == "playlist":
        return _playlist(args, paths), 0
    raise ValueError(f"Unknown command {command}")


def _print(result: Any, machine_readable: bool) -> None:
    if result is None:
        return
    if machine_readable:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif isinstance(result, dict):
        for label, value in result.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, indent=2, ensure_ascii=False)
            print(f"{label.replace('_', ' ').capitalize()}: {value}")
    else:
        print(result)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if os.geteuid() == 0:
        print("Run Kali Splash Pro from the desktop user account.", file=sys.stderr)
        return 2
    try:
        result, status = dispatch(args, Paths.current())
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() if exc.stderr else f"Command returned exit {exc.returncode}"
        result, status = {"error": detail}, 1
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        result, status = {"error": str(exc)}, 1
    if getattr(args, "login", False) and status == 0 and not getattr(args, "json", False):
        return 0
    _print(result, getattr(args, "json", False))
    return status
