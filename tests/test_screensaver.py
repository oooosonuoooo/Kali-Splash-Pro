"""Policy and actual X11 embedding for the optional Xfce background renderer."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from kali_splash import screensaver


class ScreensaverTests(unittest.TestCase):
    def test_window_id_rejects_root_and_negative_values(self):
        self.assertEqual(screensaver.window_id("0x400017"), 4194327)
        for unsupported in ("0", "0x0", "-1", "0x100000000", "foreign", "50 60"):
            with self.assertRaises(ValueError):
                screensaver.window_id(unsupported)

    def test_missing_required_isolation_or_strict_gpu_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "isolation"):
            screensaver.render_command(
                "mpv", Path("/tmp/sample.mp4"), 123, decoder="nvdec", software=False, options=set()
            )
        opts = {
            "wid",
            "vo",
            "hwdec",
            "stop-screensaver",
            "demuxer-lavf-o",
            "load-scripts",
            "input-default-bindings",
            "input-vo-keyboard",
            "autoload-files",
            "access-references",
            "load-unsafe-playlists",
            "gpu-sw",
        }
        with self.assertRaisesRegex(ValueError, "fallback"):
            screensaver.render_command(
                "mpv", Path("/tmp/sample.mp4"), 123, decoder="nvdec", software=False, options=opts
            )
        opts.add("vd-lavc-software-fallback")
        command = screensaver.render_command(
            "mpv", Path("/tmp/sample.mp4"), 123, decoder="nvdec", software=False, options=opts
        )
        self.assertIn("--vd-lavc-software-fallback=no", command)
        self.assertIn("--stop-screensaver=no", command)
        self.assertIn("--aid=no", command)
        self.assertEqual(command[-2:], ["--", "/tmp/sample.mp4"])

    @unittest.skipUnless(
        os.environ.get("DISPLAY")
        and all(shutil.which(app) for app in ("mpv", "ffmpeg", "xwininfo")),
        "requires an X server, MPV, FFmpeg and xwininfo",
    )
    def test_compatibility_renderer_is_a_child_of_the_supplied_window(self):
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("Tk unavailable")
        root = tk.Tk()
        root.geometry("320x200")
        frame = tk.Frame(root)
        frame.pack(fill="both", expand=True)
        root.update()
        player = None
        try:
            with tempfile.TemporaryDirectory() as temporary:
                source = Path(temporary) / "Screen saver ü.mp4"
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-nostdin",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc2=s=160x90:r=24",
                        "-t",
                        "0.7",
                        "-threads",
                        "1",
                        "-c:v",
                        "libx264",
                        "-y",
                        str(source),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=10,
                )
                executable = shutil.which("mpv")
                command = screensaver.render_command(
                    executable,
                    source,
                    frame.winfo_id(),
                    decoder="no",
                    software=True,
                    options=screensaver.capabilities(executable),
                )
                player = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 5
                registered = False
                while time.monotonic() < deadline and player.poll() is None:
                    root.update()
                    tree = subprocess.run(
                        ["xwininfo", "-id", hex(frame.winfo_id()), "-children"],
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=2,
                    )
                    if "1 child" in tree.stdout or "2 children" in tree.stdout:
                        registered = True
                        break
                    time.sleep(0.05)
                self.assertTrue(registered, "MPV did not embed under the supplied parent window")
                frame.destroy()
                root.update()
                player.wait(timeout=5)
        finally:
            if player and player.poll() is None:
                player.kill()
                player.wait(timeout=2)
            root.destroy()
