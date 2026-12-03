import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kali_splash import wallpaper
from kali_splash.display import Monitor
from kali_splash.mpv import PlaybackOptions, build_command
from kali_splash.playback_control import owned_endpoint, receive_stop


class WallpaperTests(unittest.TestCase):
    def test_embedding_does_not_open_fullscreen_or_inhibit_locking(self):
        command = build_command(
            "/usr/bin/mpv",
            "x11",
            Monitor("DVI-D-0"),
            PlaybackOptions(decoder="nvdec", fullscreen=False),
            4,
            5,
            wallpaper_window=1048576,
        )
        self.assertIn("--wid=1048576", command)
        self.assertIn("--loop-file=inf", command)
        self.assertIn("--stop-screensaver=no", command)
        self.assertIn("--input-vo-keyboard=no", command)
        self.assertIn("--focus-on=never", command)
        self.assertNotIn("--ontop=yes", command)
        self.assertNotIn("--fullscreen=yes", command)
        self.assertIn("--aid=no", command)

    def test_wayland_cannot_activate_x11_wallpaper(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.dict(
                    os.environ,
                    {
                        "XDG_SESSION_TYPE": "wayland",
                        "WAYLAND_DISPLAY": "test-wayland",
                        "DISPLAY": ":0",
                    },
                ),
                patch("kali_splash.wallpaper.shutil.which", return_value="/usr/bin/mpv"),
            ):
                result = wallpaper.status(root)
            self.assertFalse(result["available"])
            self.assertFalse(result["active"])
            self.assertIn("X11", result["reason"])
            self.assertFalse((root / "wallpaper").exists())

    def test_wallpaper_stop_does_not_stop_login_splash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with owned_endpoint(root) as splash, owned_endpoint(root / "wallpaper") as desktop:
                self.assertTrue(wallpaper.stop(root))
                self.assertTrue(receive_stop(desktop))
                self.assertFalse(receive_stop(splash))
            self.assertFalse(wallpaper.stop(root))

    def test_background_color_works_for_current_and_older_mpv(self):
        opts = PlaybackOptions(background_color="#124578")
        current = build_command("/usr/bin/mpv", "x11", Monitor("DVI-D-0"), opts, 4, 5)
        self.assertIn("--background=color", current)
        self.assertIn("--background-color=#124578", current)
        old_options = frozenset(
            option.split("=", 1)[0].removeprefix("--").removeprefix("no-")
            for option in current[1:-2]
            if not option.startswith("--background-color")
        )
        old = build_command(
            "/usr/bin/mpv", "x11", Monitor("DVI-D-0"), opts, 4, 5, available=old_options
        )
        self.assertIn("--background=#124578", old)
        with self.assertRaises(ValueError):
            PlaybackOptions(background_color="image://invalid")
