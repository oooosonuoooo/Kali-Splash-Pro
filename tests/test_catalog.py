"""Compatibility evidence is invalidated by either media or GPU drift."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from kali_splash import catalog
from kali_splash.hardware import HardwareProfile
from kali_splash.media import MediaInfo


class IndexTests(unittest.TestCase):
    def test_scan_records_real_compatibility_policy_for_a_specific_file_and_driver(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "May need offline optimization.mkv"
            source.write_bytes(b"1")
            profile = HardwareProfile(
                decoder="nvdec",
                nvidia_model="NVIDIA GeForce GTX 1050 Ti",
                nvidia_driver="550.163.01",
            )
            info = MediaInfo("av1", "Main", "yuv420p", 1920, 1080, 30, 5000000, 3, False)
            with patch("kali_splash.media.probe_media", return_value=info):
                item = catalog.offline_preflight(source, profile, "nvdec")
            self.assertEqual(item["status"], "unsupported")
            state = directory / "state with Unicode ü"
            catalog.store(state, [(source, profile, "nvdec", item)])
            with catalog.index_reader(state) as connection:
                self.assertIn("AV1", catalog.unsupported(connection, source, profile, "nvdec"))
                self.assertIsNone(
                    catalog.unsupported(
                        connection, source, replace(profile, nvidia_driver="new"), "nvdec"
                    )
                )
                self.assertIsNone(catalog.unsupported(connection, source, profile, "auto"))
                source.write_bytes(b"changed")
                self.assertIsNone(catalog.unsupported(connection, source, profile, "nvdec"))

    def test_corrupt_index_does_not_fail_login_and_can_be_rebuilt(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            (state / "preflight-v1.sqlite3").write_bytes(b"nondatabase " * 100)
            source = state / "video.mp4"
            source.touch()
            hardware = HardwareProfile(decoder="nvdec")
            with catalog.index_reader(state) as connection:
                self.assertIsNone(catalog.unsupported(connection, source, hardware, "nvdec"))
            with self.assertRaisesRegex(ValueError, "Rebuilt"):
                catalog.store(state, [])
            catalog.store(state, [])
            with catalog.index_reader(state) as connection:
                self.assertIsNotNone(connection)
