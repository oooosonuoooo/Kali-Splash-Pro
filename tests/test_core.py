"""Configuration, playlist policy and a real isolated user install."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from kali_splash import __version__, config, install, library, theme
from kali_splash.cli import main
from kali_splash.operations import _playback_options
from kali_splash.paths import Paths, atomic_write, private_directory

ROOT = Path(__file__).resolve().parents[1]


def sandbox(home: Path) -> Paths:
    return Paths(home / ".config", home / ".data", home / ".cache", home / ".state", home, None)


class ConfigTests(unittest.TestCase):
    def test_legacy_config_preserves_playlist_order_missing_files_and_shuffled_selection(self):
        migrated = config.normalize(
            {
                "DVI-D-0": "clips/Loop.mp4",
                "HDMI-0": {
                    "videos": ["/clips/1.mp4", "/clips/2 ü.webm", "/clips/1.mp4"],
                    "shuffle": True,
                },
            },
            legacy_base=Path("/legacy root"),
        )
        self.assertEqual(migrated["monitors"]["DVI-D-0"]["videos"], ["/legacy root/clips/Loop.mp4"])
        self.assertEqual(
            migrated["monitors"]["HDMI-0"]["videos"], ["/clips/1.mp4", "/clips/2 ü.webm"]
        )
        self.assertEqual(migrated["monitors"]["HDMI-0"]["mode"], "random")

    def test_defaults_and_invalid_fields_are_bounded(self):
        settings = config.normalize(
            {
                "version": 2,
                "gpu_mode": "magic",
                "allow_software": "yes",
                "speed": float("inf"),
                "cache_limit_mib": 1,
                "concurrency": False,
                "monitors": {
                    "good": ["https://example.invalid/remote", "-", "video.mp4"],
                    "invalid\nmonitor": ["/file"],
                },
                "custom": {"fps": 60, "decoder": "invalid", "timeout": 1800},
                "library": {"/video.mp4": {"tags": ["tag", "tag", "a\n"], "weight": -9}},
            },
            legacy_base=Path("/tmp"),
        )
        self.assertEqual(settings["speed"], 1)
        self.assertEqual(settings["cache_limit_mib"], 1024)
        self.assertFalse(settings["allow_software"])
        self.assertEqual(settings["monitors"]["good"]["videos"], ["/tmp/video.mp4"])
        self.assertEqual(settings["library"]["/video.mp4"]["tags"], ["tag", "a"])
        self.assertNotIn("timeout", settings["custom"])
        self.assertNotIn("invalid\nmonitor", settings["monitors"])
        self.assertEqual(config.profile_for(settings, "performance")["timeout"], 8)

    def test_bad_json_keeps_existing_file_and_bounded_reader_rejects_links(self):
        with tempfile.TemporaryDirectory() as staging:
            directory = Path(staging)
            original = directory / "bad.json"
            original.write_text("[")
            with self.assertRaises(ValueError):
                config.load(original)
            self.assertEqual(original.read_text(), "[")
            link = directory / "linked.json"
            link.symlink_to(original)
            with self.assertRaises(OSError):
                config.read_json(link)
            with self.assertRaises(ValueError):
                config.read_json(original, 0)

    def test_paths_fallback_and_atomic_replace_preserve_private_mode(self):
        with tempfile.TemporaryDirectory() as staging:
            directory = Path(staging)
            with patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": "relative", "XDG_RUNTIME_DIR": str(directory / "absent")},
            ):
                resolved = Paths.current()
                self.assertTrue(resolved.config_home.is_absolute())
            paths = sandbox(directory)
            self.assertEqual(paths.runtime(), paths.state / "runtime")
            directory.chmod(0o755)
            with self.assertRaises(PermissionError):
                private_directory(directory, create=False)
            directory.chmod(0o700)
            config.save(paths.config, config.default_config())
            self.assertEqual(paths.config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config.load(paths.config)["version"], 2)

    def test_unknown_schema_and_bounded_media(self):
        with self.assertRaises(ValueError):
            config.normalize({"version": 5})
        with self.assertRaises(ValueError):
            config.media_path("file://localhost/tmp/x")
        self.assertEqual(
            config.media_path("./ü/../file name.webm", base=Path("/here")), "/here/file name.webm"
        )
        self.assertIsNone(config.available_media("/path/is/missing.webm"))

    def test_library_scan_never_traverses_symlinked_directory(self):
        with tempfile.TemporaryDirectory() as staging:
            root = Path(staging)
            sub = root / "one"
            sub.mkdir()
            alien = root / "else"
            alien.mkdir()
            traversal = sub / "link-to-else"
            traversal.symlink_to(alien)
            (root / "Ä-WIDE.MP4").touch()
            (root / "README").touch()
            (sub / "another file.webm").touch()
            (alien / "there.mkv").touch()
            self.assertEqual(library.scan(root), [str(root / "Ä-WIDE.MP4")])
            self.assertEqual(library.scan(sub, True), [str(sub / "another file.webm")])

    def test_dated_overnight_schedule_applies_to_its_start_date(self):
        raw = config.normalize(
            {
                "version": 2,
                "schedules": [
                    {
                        "date": "2026-12-02",
                        "from": "22:00",
                        "until": "04:00",
                        "profile": "cinematic",
                    },
                ],
            }
        )
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 2, 1))["profile"], "automatic")
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 2, 23))["profile"], "cinematic")
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 3, 1))["profile"], "cinematic")
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 3, 23))["profile"], "automatic")

    def test_compatibility_decoding_and_scaling_reach_mpv_with_valid_names(self):
        settings = config.normalize(
            {
                "version": 2,
                "profile": "custom",
                "gpu_mode": "compatibility",
                "custom": {"decoder": "none", "scaling": "bicubic"},
            }
        )
        options = _playback_options(
            settings, None, {}, preview=True, fullscreen=False, duration=None
        )
        self.assertEqual(options.decoder, "no")
        self.assertEqual(options.scaler, "bicubic_fast")
        self.assertTrue(options.permits_software)
        settings["custom"]["decoder"] = "auto"
        options = _playback_options(
            settings, None, {}, preview=True, fullscreen=False, duration=None
        )
        self.assertEqual(options.decoder, "no")

    def test_schedule_uses_previous_weekday_after_midnight(self):
        raw = config.normalize(
            {
                "version": 2,
                "schedules": [
                    {"from": "23:00", "until": "03:00", "weekdays": [0], "profile": "cinematic"},
                    {"date": "2026-12-01", "profile": "balanced"},
                ],
            }
        )
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 1, 1))["profile"], "cinematic")
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 1, 8))["profile"], "balanced")
        self.assertEqual(library.scheduled(raw, datetime(2026, 12, 2, 8))["profile"], "automatic")

    def test_history_is_bounded_and_shuffle_avoids_repeat(self):
        with tempfile.TemporaryDirectory() as staging:
            history = Path(staging) / "history.json"
            for index in range(51):
                library.record_history(history, {"HDMI-0": str(index)})
            library.record_history(history, {"HDMI-0": "10"})
            recent = library.read_history(history)["HDMI-0"]
            self.assertEqual((recent[0], len(recent)), ("10", 40))
            playlist = {"videos": ["10", "11"], "mode": "smart-shuffle"}
            self.assertEqual(library.ordered(playlist, {}, recent), ["11", "10"])


class ThemeTests(unittest.TestCase):
    def test_theme_import_export_does_not_store_extraneous_fields(self):
        with tempfile.TemporaryDirectory() as staging:
            root = Path(staging)
            original = root / "night.json"
            atomic_write(
                original,
                json.dumps(
                    {
                        "schema": theme.THEME_SCHEMA,
                        "id": "night",
                        "colors": {"accent": "#a1bc25"},
                        "video": "/tmp/other-file",
                        "appearance": "dark",
                    }
                ).encode(),
            )
            destination = root / "themes"
            applied = theme.import_theme(destination, original)
            self.assertNotIn("video", applied)
            self.assertEqual(theme.list_themes(destination), ["night"])
            profile = theme.apply_theme(config.default_config(), destination, "night")
            self.assertEqual(profile["appearance"], "dark")
            export = root / "export.json"
            theme.export_theme(destination, "night", export, profile)
            self.assertEqual(theme.load_theme(destination, "night"), config.read_json(export))

    def test_import_checks_default_theme_identifier_and_color_schema(self):
        with self.assertRaises(ValueError):
            theme.validate({"schema": theme.THEME_SCHEMA, "id": "default"})
        allowed = theme.validate(
            {
                "schema": theme.THEME_SCHEMA,
                "id": "theme",
                "colors": {"accent": "invalid", "background": "#12FAbc"},
            }
        )
        self.assertEqual(allowed["colors"], {"background": "#12FAbc"})


class InstallerTests(unittest.TestCase):
    def test_user_install_uses_stable_paths_migrates_and_rolls_back(self):
        with tempfile.TemporaryDirectory(prefix="KSP home ") as staging:
            home = Path(staging)
            paths = sandbox(home)
            legacy = home / "previous" / "config.json"
            original = b'{"HDMI-0": {"videos": ["vid \\u00e9.mp4"], "shuffle": true}}'
            atomic_write(legacy, original)
            atomic_write(
                paths.autostart,
                b"[Desktop Entry]\nType=Application\n"
                b"Name=Kali Splash Pro\nExec=/usr/bin/python3 legacy-player.py\nHidden=false\n",
            )
            with patch("kali_splash.install.distribution_packages", return_value=([], [])):
                planned = install.install(paths, ROOT, legacy=legacy, dry_run=True)
                self.assertTrue(planned["dry_run"])
                self.assertFalse(paths.config.exists())
                result = install.install(paths, ROOT, legacy=legacy)
            self.assertEqual(legacy.read_bytes(), original)
            self.assertEqual(config.load(paths.config)["monitors"]["HDMI-0"]["mode"], "random")
            self.assertTrue(install.autostart_status(paths)["valid"])
            launched = subprocess.run(
                [paths.bin / "kali-splash-pro", "--version"],
                cwd=home,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(launched.stdout.strip(), __version__)
            if __import__("shutil").which("desktop-file-validate"):
                subprocess.run(
                    ["desktop-file-validate", paths.desktop, paths.autostart], check=True
                )
            install.set_autostart(paths, False)
            self.assertFalse(install.autostart_status(paths)["enabled"])
            rollback = install.rollback(paths, Path(result["backup"]).name)
            self.assertTrue(rollback.is_dir())
            self.assertTrue(install.autostart_status(paths)["legacy"])
            self.assertTrue(paths.config.is_file())

    def test_migration_validation_fails_before_launcher_changes(self):
        with tempfile.TemporaryDirectory() as staging:
            home = Path(staging)
            paths = sandbox(home)
            bad = home / "config.json"
            atomic_write(bad, b"{")
            with patch("kali_splash.install.distribution_packages", return_value=([], [])):
                with self.assertRaises(ValueError):
                    install.install(paths, ROOT, legacy=bad)
            self.assertFalse(paths.autostart.exists())
            self.assertFalse(paths.config.exists())

    def test_uninstall_and_restore_preserve_user_media(self):
        with tempfile.TemporaryDirectory() as staging:
            home = Path(staging)
            paths = sandbox(home)
            media = home / "video.mp4"
            media.write_bytes(b"original video")
            config.save(paths.config, config.normalize({"HDMI-0": str(media)}))
            with patch("kali_splash.install.distribution_packages", return_value=([], [])):
                install.install(paths, ROOT, enable=False)
            backup = install.uninstall(paths)
            self.assertTrue(backup.is_dir())
            self.assertFalse(paths.desktop.exists())
            self.assertTrue(paths.config.exists())
            self.assertEqual(media.read_bytes(), b"original video")
            install.rollback(paths)
            self.assertTrue(paths.desktop.exists())
            self.assertTrue((paths.bin / "kali-splash-pro").exists())

    def test_command_errors_are_meaningful(self):
        with tempfile.TemporaryDirectory() as staging:
            with patch("kali_splash.cli.Paths.current", return_value=sandbox(Path(staging))):
                with patch("sys.stdout") as stdout:
                    self.assertEqual(main(["cache", "clean", "--all", "--json"]), 1)
                    self.assertIn(
                        "Confirm clearing", "".join(x.args[0] for x in stdout.write.call_args_list)
                    )
                self.assertEqual(
                    subprocess.run(
                        [sys.executable, "-m", "kali_splash", "--version"],
                        check=False,
                        capture_output=True,
                    ).returncode,
                    0,
                )
