"""Regression coverage for hardware gating, conversion and cache ownership."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest import mock

from kali_splash.cache import CacheError, VideoCache, source_identity
from kali_splash.hardware import HardwareProfile, _write_profile, detect_hardware, load_hardware
from kali_splash.media import (
    MediaError,
    MediaInfo,
    OptimizationSettings,
    _fraction,
    _gpu_plan,
    _run_transcode,
    _validate_output,
    compatibility,
    optimize_batch,
    optimize_video,
    probe_media,
)

PASCAL = HardwareProfile(
    decoder="nvdec",
    encoder="h264_nvenc",
    decoders=("nvdec",),
    encoders=("h264_nvenc",),
    nvidia_model="NVIDIA GeForce GTX 1050 Ti",
)
H264 = MediaInfo("h264", "High", "yuv420p", 1920, 1080, 29.97, 900_000, 0.75, False)


class HardwarePolicyTests(unittest.TestCase):
    def test_pascal_rejects_av1_h264_444_and_high10(self):
        self.assertIn("AV1", compatibility(replace(H264, codec="av1"), PASCAL) or "")
        self.assertIn("4:2:0", compatibility(replace(H264, pixel_format="yuv444p"), PASCAL) or "")
        self.assertIn("profile", compatibility(replace(H264, profile="High 10"), PASCAL) or "")
        self.assertIsNone(compatibility(H264, PASCAL))

    def test_pascal_accepts_hevc_main10_and_vp9(self):
        self.assertIsNone(
            compatibility(
                replace(
                    H264,
                    codec="hevc",
                    profile="Main 10",
                    pixel_format="yuv420p10le",
                ),
                PASCAL,
            )
        )
        self.assertIsNone(compatibility(replace(H264, codec="vp9"), PASCAL))

    def test_gpu_plan_never_removes_hardware_frame_gate(self):
        plan = _gpu_plan(H264, OptimizationSettings(), PASCAL, "h264_nvenc", (1920, 1080))
        self.assertIn("cuda", plan.input_options)
        self.assertTrue(plan.filters[0].startswith("scale_cuda="))

    def test_media_constants_and_config_validation(self):
        self.assertAlmostEqual(_fraction("30000/1001"), 29.97003, places=5)
        self.assertEqual(_fraction("0/0"), 0)
        self.assertEqual(OptimizationSettings(crop=[0, 0, 100, 200]).crop, (0, 0, 100, 200))
        for settings in (
            {"crop": [-1, 0, 15, 10]},
            {"fps": float("nan")},
            {"threads": 8},
            {"encoder": "shell"},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                OptimizationSettings(**settings)

    def test_missing_profile_does_not_launch_tool(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch(
                "kali_splash.hardware.subprocess.run",
                side_effect=AssertionError("no subprocesses during startup"),
            ),
        ):
            self.assertIsNone(load_hardware(Path(temp)))

    def test_parallel_first_use_shares_the_verified_hardware_profile(self):
        entered = threading.Event()
        allow_finish = threading.Event()

        def inspect(state_dir):
            entered.set()
            if not allow_finish.wait(2):
                raise TimeoutError("hardware fixture did not release")
            _write_profile(state_dir, PASCAL)
            return PASCAL

        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch("kali_splash.hardware._discover_hardware", side_effect=inspect) as probe,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            state_dir = Path(temp)
            first = workers.submit(detect_hardware, state_dir)
            self.assertTrue(entered.wait(2))
            second = workers.submit(detect_hardware, state_dir)
            allow_finish.set()
            self.assertEqual(first.result(timeout=3), PASCAL)
            self.assertEqual(second.result(timeout=3), PASCAL)
            probe.assert_called_once_with(state_dir)

    def test_software_optimization_requires_authorization(self):
        path = __file__
        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch(
                "kali_splash.media.probe_media",
                return_value=replace(H264, codec="av1"),
            ),
            mock.patch("kali_splash.media.shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            cache = VideoCache(Path(temp))
            with self.assertRaisesRegex(MediaError, "Pascal NVDEC cannot decode AV1"):
                optimize_video(path, cache, OptimizationSettings(), PASCAL)
            with self.assertRaisesRegex(MediaError, "Strict GPU mode requires"):
                optimize_video(
                    path, cache, OptimizationSettings(), HardwareProfile(), allow_cpu=True
                )

    def test_unchanged_video_skips_conversion(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch(
                "kali_splash.media.probe_media",
                return_value=H264,
            ),
            mock.patch("kali_splash.media._run_transcode", side_effect=AssertionError("encode")),
        ):
            result = optimize_video(
                __file__, VideoCache(Path(temp)), OptimizationSettings(), PASCAL
            )
            self.assertEqual(result.status, "unchanged")

    def test_failed_hardware_encode_retries_only_with_authorization(self):
        options = OptimizationSettings(width=1280, height=720)

        def transcode(command, *_args, **_kwargs):
            Path(command[-1]).write_bytes(b"partial")
            if "-hwaccel" in command:
                raise MediaError("hardware path failed")
            Path(command[-1]).write_bytes(b"validated output")

        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch("kali_splash.media.probe_media", return_value=H264),
            mock.patch("kali_splash.media.shutil.which", return_value="/usr/bin/ffmpeg"),
            mock.patch("kali_splash.media._run_transcode", side_effect=transcode) as worker,
            mock.patch("kali_splash.media._validate_output"),
        ):
            cache = VideoCache(Path(temp))
            with self.assertRaisesRegex(MediaError, "nvdec / h264_nvenc: hardware path failed"):
                optimize_video(__file__, cache, options, PASCAL)
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(cache.info()["entries"], [])
            result = optimize_video(__file__, cache, options, PASCAL, allow_cpu=True)
            self.assertEqual((result.decoder, result.encoder), ("software", "h264_nvenc"))
            self.assertEqual(worker.call_count, 3)

    def test_cancelled_partial_encode_is_never_published(self):
        def cancel(command, *_args, **_kwargs):
            Path(command[-1]).write_bytes(b"uncommitted")
            raise InterruptedError("cancelled")

        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch("kali_splash.media.probe_media", return_value=H264),
            mock.patch("kali_splash.media.shutil.which", return_value="/usr/bin/ffmpeg"),
            mock.patch("kali_splash.media._run_transcode", side_effect=cancel),
        ):
            cache = VideoCache(Path(temp))
            with self.assertRaisesRegex(InterruptedError, "cancelled"):
                optimize_video(__file__, cache, OptimizationSettings(width=1280), PASCAL)
            self.assertEqual(cache.info()["entries"], [])

    def test_output_validation_rejects_codec_and_duration_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "candidate.mp4"
            output.write_bytes(b"candidate")
            with mock.patch(
                "kali_splash.media.probe_media", return_value=replace(H264, codec="av1")
            ):
                with self.assertRaisesRegex(MediaError, "format validation"):
                    _validate_output(output, (1920, 1080), 1.0, 100)
            with mock.patch(
                "kali_splash.media.probe_media", return_value=replace(H264, duration=0.2)
            ):
                with self.assertRaisesRegex(MediaError, "expected duration"):
                    _validate_output(output, (1920, 1080), 1.0, 100)

    def test_batch_is_bounded_and_preserves_input_order(self):
        active = 0
        peak = 0
        guard = threading.Lock()

        def fake_optimize(source, *_args, **_kwargs):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            threading.Event().wait(0.03)
            with guard:
                active -= 1
            raise MediaError(str(source))

        with (
            tempfile.TemporaryDirectory() as temp,
            mock.patch(
                "kali_splash.media.optimize_video",
                side_effect=fake_optimize,
            ),
        ):
            paths = ["a", "b", "c", "d"]
            results = list(
                optimize_batch(
                    paths,
                    VideoCache(Path(temp)),
                    OptimizationSettings(),
                    PASCAL,
                    concurrency=2,
                )
            )
            self.assertEqual([result.error for result in results], paths)
            self.assertEqual(peak, 2)

    def test_supervisor_cancels_paused_process(self):
        start = time.monotonic()
        executable = sys.executable
        with self.assertRaisesRegex(InterruptedError, "cancelled"):
            _run_transcode(
                [executable, "-c", "import time; time.sleep(30)"],
                1.0,
                cancel=lambda: time.monotonic() - start > 0.25,
                pause=lambda: True,
                progress=None,
            )
        self.assertLess(time.monotonic() - start, 3)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = VideoCache(self.root / "cache", limit_bytes=100)
        self.source = self.root / "Source with spaces ☀.mp4"
        self.source.write_bytes(b"original")
        self.settings = OptimizationSettings()

    def write_artifact(self, settings, content=b"0123456789"):
        original = source_identity(self.source)
        key = self.cache.key(original, settings.cache_fields())
        with self.cache.job(key), self.cache.temporary(key) as output:
            output.write_bytes(content)
            return key, self.cache.commit(key, output, original)

    def test_reader_lease_blocks_selective_eviction(self):
        key, expected = self.write_artifact(self.settings)
        with self.cache.resolve(self.source, self.settings) as resolved:
            self.assertEqual(resolved, expected)
            report = self.cache.clean([key])
            self.assertEqual(report, {"entries": 0, "bytes": 0, "active": 1})
            self.assertTrue(expected.is_file())
        self.assertEqual(self.cache.clean([key])["entries"], 1)
        self.assertFalse(expected.exists())
        self.assertEqual(self.source.read_bytes(), b"original")

    def test_cache_invalidation_follows_source_identity_and_output_stat(self):
        key, expected = self.write_artifact(self.settings)
        self.source.write_bytes(b"replacement")
        with self.cache.resolve(self.source, self.settings) as resolved:
            self.assertEqual(resolved, self.source)
        self.assertEqual(self.cache.clean()["entries"], 1)
        self.assertFalse(expected.exists())
        self.assertFalse(self.cache.artifact(key).exists())

        _key, expected = self.write_artifact(self.settings)
        expected.write_bytes(b"damaged")
        with self.cache.resolve(self.source, self.settings) as resolved:
            self.assertEqual(resolved, self.source)
        self.assertEqual(self.cache.clean()["entries"], 1)

    def test_cache_limits_and_lru_eviction(self):
        old_key, old = self.write_artifact(self.settings, b"a" * 70)
        marker = self.cache.artifact(old_key).with_suffix(".json")
        os.utime(marker, (10, 10))
        second = replace(self.settings, fps=27)
        while (
            self.cache.key(source_identity(self.source), second.cache_fields())[:2] == old_key[:2]
        ):
            second = replace(second, fps=second.fps - 1)
        _recent_key, recent = self.write_artifact(second, b"b" * 65)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertLessEqual(self.cache.info()["bytes"], 100)
        with self.assertRaisesRegex(CacheError, "larger"):
            self.cache.require_space(101)

    def test_active_reader_cannot_be_evicted_to_admit_another_copy(self):
        old_key, old = self.write_artifact(self.settings, b"a" * 70)
        updated = replace(self.settings, fps=27)
        identity = source_identity(self.source)
        while self.cache.key(identity, updated.cache_fields())[:2] == old_key[:2]:
            updated = replace(updated, fps=updated.fps - 1)
        with self.cache.resolve(self.source, self.settings):
            with self.assertRaisesRegex(CacheError, "in use"):
                self.write_artifact(updated, b"b" * 60)
        self.assertEqual(old.read_bytes(), b"a" * 70)
        self.assertEqual(len(self.cache.info()["entries"]), 1)

    def test_cache_rejects_output_when_original_changes_mid_encode(self):
        identity = source_identity(self.source)
        key = self.cache.key(identity, self.settings.cache_fields())
        with self.cache.job(key), self.cache.temporary(key) as output:
            output.write_bytes(b"encode")
            self.source.write_bytes(b"new original contents")
            with self.assertRaisesRegex(CacheError, "changed during optimization"):
                self.cache.commit(key, output, identity)
        self.assertEqual(self.cache.info()["entries"], [])

    def test_missing_space_reports_failure(self):
        usage = shutil._ntuple_diskusage(500, 500, 0)
        with mock.patch("kali_splash.cache.shutil.disk_usage", return_value=usage):
            with self.assertRaisesRegex(CacheError, "free storage"):
                self.cache.require_space(50)

    def test_rejects_nonregular_paths(self):
        fifo = self.root / "fifo.mp4"
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            source_identity(fifo)
        with self.assertRaises(ValueError):
            self.cache.clean(["../../outside"])

    def test_abandoned_temp_removed_and_active_temp_retained(self):
        key = self.cache.key(source_identity(self.source), self.settings.cache_fields())
        with self.cache.job(key), self.cache.temporary(key) as output:
            self.assertEqual(self.cache.clean(all_entries=True)["active"], 1)
            self.assertTrue(output.exists())
            abandoned = output.with_name(f".{key}.leftover.part.mp4")
            output.rename(abandoned)
        self.assertEqual(self.cache.clean()["entries"], 1)
        self.assertFalse(abandoned.exists())

    def test_cache_does_not_resolve_symlink_artifacts(self):
        _key, expected = self.write_artifact(self.settings)
        expected.unlink()
        expected.symlink_to(self.source)
        with self.cache.resolve(self.source, self.settings) as resolved:
            self.assertEqual(resolved, self.source)
        self.assertEqual(self.cache.clean()["entries"], 1)
        self.assertTrue(self.source.exists())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is unavailable")
class FFmpegIntegrationTests(unittest.TestCase):
    def test_real_software_edit_and_cache_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Cinematic preview ☀.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-filter_threads",
                    "1",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=256x144:r=30000/1001",
                    "-t",
                    "0.5",
                    "-c:v",
                    "libx264",
                    "-threads:v",
                    "1",
                    str(source),
                ],
                check=True,
                timeout=10,
                capture_output=True,
            )
            original = source.read_bytes()
            hardware = HardwareProfile()
            options = OptimizationSettings(
                width=128,
                height=72,
                fps=24,
                mode="compatibility",
                fade_out=0.1,
            )
            cache = VideoCache(root / "cache")
            progress = []
            first = optimize_video(source, cache, options, hardware, progress=progress.append)
            self.assertEqual(first.status, "optimized")
            self.assertEqual(first.encoder, "libx264")
            self.assertEqual(first.decoder, "software")
            self.assertEqual(progress[-1].percent, 100)
            info = probe_media(first.path)
            self.assertEqual(
                (info.width, info.height, info.codec, info.pixel_format),
                (128, 72, "h264", "yuv420p"),
            )
            self.assertLessEqual(info.fps, 24.01)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(optimize_video(source, cache, options, hardware).status, "cached")
            with cache.resolve(source, options) as resolved:
                self.assertEqual(resolved, first.path)

    def test_corrupted_input_has_no_cache_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "corrupt.mp4"
            source.write_bytes(b"invalid")
            cache = VideoCache(root / "cache")
            with self.assertRaises(MediaError):
                optimize_video(source, cache, OptimizationSettings(), PASCAL)
            self.assertEqual(cache.info()["entries"], [])


if __name__ == "__main__":
    unittest.main()
