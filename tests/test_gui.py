"""Smoke the real Tk manager on an isolated display and temporary home."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kali_splash import config
from kali_splash.paths import Paths


@unittest.skipUnless(
    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"), "requires Tk display"
)
class ManagerSmokeTests(unittest.TestCase):
    def test_navigation_and_playlist_operations(self):
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("Tk unavailable")
        from kali_splash.display import DisplaySession, Monitor
        from kali_splash.gui import SECTIONS, Manager
        from kali_splash.hardware import HardwareProfile

        try:
            root = tk.Tk(className="KaliSplashPro", baseName="kali-splash-pro")
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        failures = []
        root.report_callback_exception = lambda *args: failures.append(args)
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            paths = Paths(
                home / "config", home / "data", home / "cache", home / "state", home, None
            )
            with (
                patch(
                    "kali_splash.display.detect_displays",
                    return_value=DisplaySession(
                        "x11",
                        (Monitor("DVI-D-0", 1920, 1080, primary=True, refresh=100),),
                        "X11",
                    ),
                ),
                patch("kali_splash.hardware.detect_hardware", return_value=HardwareProfile()),
            ):
                app = Manager(root, paths)
                self.assertEqual((app.app_icon.width(), app.app_icon.height()), (256, 256))
                self.assertEqual((app.app_logo.width(), app.app_logo.height()), (64, 64))
                self.assertEqual(tuple(app.logo_label.cget("image")), (str(app.app_logo),))
                self.assertEqual(root.tk.call("tk", "appname"), "kaliSplashPro")
                source = home / "splash ü.mp4"
                source.touch()

                def exercise() -> None:
                    try:
                        for section in SECTIONS:
                            app.show(section)
                            root.update_idletasks()
                        app.show("Video Library")
                        app.add([str(source), str(source)])
                        self.assertEqual(app.current_playlist()["videos"], [str(source)])
                        app.undo()
                        self.assertEqual(app.current_playlist()["videos"], [])
                        app.redo()
                        self.assertEqual(app.current_playlist()["videos"], [str(source)])
                        dropped = home / "New {fixture} é.mp4"
                        dropped.touch()
                        notes = home / "ignore.txt"
                        notes.touch()
                        filenames = (
                            str(source),
                            str(dropped),
                            str(notes),
                            "https://example.invalid/video.mp4",
                        )
                        payload = root.tk.call("format", "%s", filenames)
                        self.assertEqual(app.accept_drop(payload), "copy")
                        self.assertEqual(app.accept_drop(payload), "copy")
                        saved = config.load(paths.config)["monitors"]["default"]["videos"]
                        self.assertEqual(
                            app.current_playlist()["videos"], [str(source), str(dropped)]
                        )
                        self.assertEqual(saved, [str(source), str(dropped)])
                    except Exception as exc:
                        failures.append(exc)
                    finally:
                        app.close()

                emergency = root.after(5000, root.quit)
                root.after(150, exercise)
                root.mainloop()
                if root.tk.call("info", "commands", "after"):
                    try:
                        root.after_cancel(emergency)
                    except tk.TclError:
                        pass
        self.assertFalse(failures, failures)
