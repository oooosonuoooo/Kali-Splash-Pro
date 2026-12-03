import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kali_splash.display import DisplaySession, Monitor, detect_displays, parse_xrandr, session_key
from kali_splash.mpv import build_command
from kali_splash.operations import _edit_options
from kali_splash.playback import PlaybackOptions, PlaybackTarget, is_playing, play, stop
from kali_splash.playback_control import PlaybackBusy, owned_endpoint


def modern_options():
    commands = (
        build_command("/usr/bin/mpv", "x11", Monitor("DP-1"), options, 4, 5)
        for options in (
            PlaybackOptions(crop="64x32+0+0"),
            PlaybackOptions(mute=False, volume=120),
        )
    )
    return frozenset(
        arg.split("=", 1)[0].removeprefix("--").removeprefix("no-")
        for cmd in commands
        for arg in cmd[1:-2]
    ) | {"audio-device", "audio-fallback-to-null"}


MPV_FIXTURE = r"""
import json
import os
import socket
import sys
import time
from pathlib import Path

if "--list-options" in sys.argv:
    print("".join(f" --{name} Flag\n" for name in os.environ["KSP_FIXTURE_FLAGS"].split()))
    sys.exit()

ipc_fd = int(next(arg for arg in sys.argv if arg.startswith("--input-ipc-client")).rsplit("/", 1)[1])
media_fd = int(sys.argv[-1].rsplit("/", 1)[1])
name = Path(os.readlink(f"/proc/self/fd/{media_fd}")).name
monitor = next((arg.split("=")[1] for arg in sys.argv if arg.startswith("--screen-name=")), "default")
sock = socket.socket(fileno=ipc_fd)
if pidfile := os.getenv("KSP_FIXTURE_PIDFILE"):
    Path(pidfile).write_text(str(os.getpid()))

def emit(event, **props):
    sock.sendall(json.dumps({"event": event, **props}).encode() + b"\n")

def property_change(name, data):
    emit("property-change", name=name, data=data)

if "slow" in name:
    time.sleep(0.3)
if "bad-file" in name:
    emit("end-file", reason="error", file_error="invalid video data")
    sys.exit(2)
if "edited" in name:
    expected = {"--speed=1.5", "--video-crop=64x32+0+0", "--hwdec=nvdec", "--hwdec-software-fallback=no",
                "--fullscreen=yes"}
    if not expected.issubset(sys.argv[1:]):
        emit("end-file", reason="error", file_error="missing edit or inherited launch option")
        sys.exit(2)
if "audio-limited" in name:
    if "--volume=100" not in sys.argv or any(arg.startswith("--volume-max=") for arg in sys.argv):
        emit("end-file", reason="error", file_error="unsupported audio amplification was requested")
        sys.exit(2)
if "idle" not in name:
    renderer = "llvmpipe (LLVM)" if "cpu-renderer" in name else "Test GPU"
    print(f"GL_RENDERER='{renderer}'", flush=True)
    property_change("hwdec-current", "no" if "software" in name else "nvdec")
    property_change("current-vo", "gpu")
    property_change("vo-configured", True)
    property_change("display-names", ["unassigned"] if "offscreen" in name else [monitor])
    property_change("frame-drop-count", 2)
    property_change("decoder-frame-drop-count", 0)
    property_change("duration", 5)
    property_change("osd-dimensions", {"w": 800, "h": 600})
    emit("playback-restart")

for line in sock.makefile("rb"):
    message = json.loads(line)
    command = message["command"]
    if command[0] == "overlay-add":
        fd = int(command[4][1:])
        matched = (
            command[2:4] == [774, 24] and command[-3:] == [2, 2, 8] and
            os.pread(fd, 16, 0) == bytes([0, 0, 255, 255]) * 4
        )
        sock.sendall(json.dumps({"request_id": message["request_id"], "error": "success" if matched else "error"})
                     .encode() + b"\n")
    if command == ["set_property", "pause", False]:
        if "unplug" in name:
            property_change("display-names", ["elsewhere"])
        elif "escape" in name:
            emit("end-file", reason="quit")
            sys.exit(42)
        elif "hang" not in name:
            emit("end-file", reason="eof")
            break
"""


class DisplayTests(unittest.TestCase):
    def test_xrandr_returns_connected_active_outputs_and_metadata(self):
        outputs = parse_xrandr(
            "Screen 0: minimum 8 x 8, current 2970 x 1680\n"
            "DVI-D-0 connected primary 1920x1080+0+0 (normal left inverted right x axis y axis)\n"
            "   1920x1080   60.00 + 100.00*\n"
            "HDMI-0 connected 1050x1680-1050+0 left (normal left inverted right x axis y axis)\n"
            "   1680x1050   59.95 + 75.00*\n"
            "DP-0 disconnected (normal left inverted right x axis y axis)\n"
            "DP-1 connected (normal left inverted right x axis y axis)\n"
        )
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[1], Monitor("HDMI-0", 1050, 1680, -1050, 0, False, "left", 75.0))
        self.assertEqual(DisplaySession("x11", outputs).find(None), outputs[0])
        self.assertIsNone(DisplaySession("x11", outputs).find("DP-0"))

    def test_wayland_does_not_treat_xwayland_as_a_controllable_xfce_session(self):
        with patch.dict(
            os.environ,
            {"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
            clear=True,
        ):
            actual = detect_displays()
        self.assertEqual(actual.backend, "wayland")
        self.assertEqual(actual.monitors, (Monitor("default", primary=True),))

    def test_sway_reports_logical_geometry_and_refresh(self):
        from kali_splash.display import _sway_monitors

        monitors = _sway_monitors(
            '[{"active":true,"name":"DP-1","rect":{"width":1920,"height":1080,"x":0,"y":0},'
            '"transform":"90","current_mode":{"refresh":60000}},{"active":false,"name":"DP-9"}]'
        )
        self.assertEqual(monitors, (Monitor("DP-1", 1920, 1080, rotation="left", refresh=60),))

    def test_x11_session_lock_normalizes_display_screen_suffix(self):
        self.assertEqual(session_key({"DISPLAY": ":0.0"}), session_key({"DISPLAY": ":0"}))
        self.assertNotEqual(session_key({"DISPLAY": ":1"}), session_key({"DISPLAY": ":0"}))


class CommandTests(unittest.TestCase):
    def test_uses_private_descriptors_and_disables_mpv_external_access(self):
        options = PlaybackOptions(decoder="nvdec", crop="640x360+1+2", fade_in=0.5, mute=True)
        cmd = build_command("/usr/bin/mpv", "x11", Monitor("DP-1"), options, 4, 5)
        self.assertIn("--input-ipc-client=fd://4", cmd)
        self.assertIn("--hwdec=nvdec", cmd)
        self.assertIn("--hwdec-software-fallback=no", cmd)
        self.assertIn("--no-config", cmd)
        self.assertIn("--load-scripts=no", cmd)
        self.assertIn("--access-references=no", cmd)
        self.assertIn("--demuxer-lavf-o=protocol_whitelist=file", cmd)
        self.assertIn("--fs-screen-name=DP-1", cmd)
        self.assertIn("--aid=no", cmd)
        self.assertIn("--video-crop=640x360+1+2", cmd)
        self.assertIn("--vo=gpu-next", cmd)
        self.assertEqual(cmd[-2:], ["--", "fdclose://5"])

    def test_editor_volume_is_a_linear_multiplier_and_only_boost_sets_the_cap(self):
        base = PlaybackOptions(mute=False)
        for gain in (0.0, 0.5, 1.0, 1.5, 2.0):
            with self.subTest(gain=gain):
                settings = _edit_options(base, {"volume": gain}, optimized=False)
                cmd = build_command("/usr/bin/mpv", "x11", Monitor("DP-1"), settings, 4, 5)
                volume = next(
                    value.removeprefix("--volume=")
                    for value in cmd
                    if value.startswith("--volume=")
                )
                self.assertAlmostEqual((float(volume) / 100) ** 3, gain, places=6)
                caps = [
                    value.removeprefix("--volume-max=")
                    for value in cmd
                    if value.startswith("--volume-max=")
                ]
                self.assertEqual(bool(caps), gain > 1)
                if caps:
                    self.assertAlmostEqual(float(caps[0]) / 100, 2 ** (1 / 3), places=6)
        with self.assertRaises(ValueError):
            PlaybackOptions(mute=False, volume=200)
        optimized = _edit_options(base, {"volume": 2.0}, optimized=True)
        cmd = build_command("/usr/bin/mpv", "x11", Monitor("DP-1"), optimized, 4, 5)
        self.assertIn("--volume=100", cmd)
        self.assertFalse(any(arg.startswith("--volume-max=") for arg in cmd))

    def test_default_mute_never_sets_boost_or_opens_the_configured_output(self):
        settings = _edit_options(
            PlaybackOptions(audio_device="null"), {"volume": 2.0}, optimized=False
        )
        cmd = build_command("/usr/bin/mpv", "x11", Monitor("DP-1"), settings, 4, 5)
        self.assertIn("--aid=no", cmd)
        self.assertIn("--mute=yes", cmd)
        self.assertFalse(any(arg.startswith("--volume-max=") for arg in cmd))
        self.assertNotIn("--audio-device=null", cmd)

    def test_unavailable_explicit_audio_output_keeps_playback_muted(self):
        settings = PlaybackOptions(mute=False, audio_device="null")
        cmd = build_command(
            "/usr/bin/mpv",
            "x11",
            Monitor("DP-1"),
            settings,
            4,
            5,
            available=modern_options() - {"audio-device"},
        )
        self.assertIn("--aid=no", cmd)
        self.assertNotIn("--audio-device=null", cmd)

    def test_explicit_audio_output_falls_back_to_silence_if_device_is_unavailable(self):
        settings = PlaybackOptions(mute=False, audio_device="pulse/missing-device")
        cmd = build_command(
            "/usr/bin/mpv",
            "x11",
            Monitor("DP-1"),
            settings,
            4,
            5,
            available=modern_options(),
        )
        self.assertIn("--audio-device=pulse/missing-device", cmd)
        self.assertIn("--audio-fallback-to-null=yes", cmd)

    def test_explicit_audio_output_requires_known_null_fallback_support(self):
        settings = PlaybackOptions(mute=False, audio_device="null")
        for available in (None, modern_options() - {"audio-fallback-to-null"}):
            with self.subTest(available=available is None):
                cmd = build_command(
                    "/usr/bin/mpv",
                    "x11",
                    Monitor("DP-1"),
                    settings,
                    4,
                    5,
                    available=available,
                )
                self.assertIn("--mute=yes", cmd)
                self.assertIn("--aid=no", cmd)
                self.assertNotIn("--audio-device=null", cmd)

    def test_unavailable_audio_volume_option_keeps_playback_muted(self):
        settings = PlaybackOptions(mute=False)
        cmd = build_command(
            "/usr/bin/mpv",
            "x11",
            Monitor("DP-1"),
            settings,
            4,
            5,
            available=modern_options() - {"volume"},
        )
        self.assertIn("--mute=yes", cmd)
        self.assertIn("--aid=no", cmd)
        self.assertNotIn("--volume=100", cmd)

    def test_requires_hardware_unless_software_is_authorized(self):
        with self.assertRaises(ValueError):
            PlaybackOptions(decoder="no")
        self.assertFalse(PlaybackOptions(mode="auto").permits_software)
        self.assertTrue(PlaybackOptions(mode="auto", allow_software=True).permits_software)
        self.assertTrue(PlaybackOptions(mode="compatibility", decoder="no").permits_software)

    def test_old_mpv_retains_strict_fallback_and_omits_only_unsupported_options(self):
        flags = modern_options() - {
            "hwdec-software-fallback",
            "input-builtin-dragging",
            "input-builtin-bindings",
            "video-crop",
        }
        flags |= {"vd-lavc-software-fallback"}
        options = PlaybackOptions(decoder="nvdec")
        args = build_command("/usr/bin/mpv", "x11", Monitor("DP-1"), options, 4, 5, available=flags)
        self.assertIn("--vd-lavc-software-fallback=no", args)
        self.assertNotIn("--input-builtin-dragging=no", args)
        self.assertIn("--access-references=no", args)
        with self.assertRaisesRegex(ValueError, "required playback options"):
            build_command(
                "/usr/bin/mpv",
                "x11",
                Monitor("DP-1"),
                options,
                4,
                5,
                available=flags - {"vd-lavc-software-fallback"},
            )
        with self.assertRaisesRegex(ValueError, "source cropping"):
            build_command(
                "/usr/bin/mpv",
                "x11",
                Monitor("DP-1"),
                PlaybackOptions(crop="64x32+0+0"),
                4,
                5,
                available=flags,
            )


@unittest.skipIf(os.geteuid() == 0, "Playback expects an unprivileged session.")
class PlaybackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "a" / ("very-long-" * 15)
        self.display = DisplaySession("x11", (Monitor("DVI-D-0", primary=True), Monitor("HDMI-0")))
        fixture = self.root / "mpv"
        fixture.write_text(f"#!{sys.executable}\n{MPV_FIXTURE}", encoding="utf-8")
        fixture.chmod(0o700)
        original_path = os.environ["PATH"]
        patched = patch.dict(
            os.environ,
            {
                "PATH": f"{self.root}:{original_path}",
                "KSP_FIXTURE_FLAGS": " ".join(modern_options()),
            },
        )
        patched.start()
        self.addCleanup(patched.stop)

    def media(self, *names):
        paths = tuple(self.root / f"{name}.mp4" for name in names)
        for path in paths:
            path.touch()
        return paths

    def run_play(self, *paths, monitor="HDMI-0", **options):
        kwargs = {"startup_seconds": 1.2, "max_seconds": 3.0, **options}
        return play(
            (PlaybackTarget(monitor, tuple(paths)),),
            PlaybackOptions(**kwargs),
            runtime_dir=self.runtime,
            session=self.display,
        )

    def test_unavailable_amplification_keeps_video_at_unity_and_reports_it(self):
        older_mpv = " ".join(modern_options() - {"volume-max"})
        with patch.dict(os.environ, {"KSP_FIXTURE_FLAGS": older_mpv}):
            report = self.run_play(*self.media("audio-limited"), mute=False, volume=120)
        self.assertTrue(report.ok)
        self.assertIn("1× audio gain", report.results[0].audio_warning)
        self.assertEqual(
            report.as_dict()["results"][0]["audio_warning"], report.results[0].audio_warning
        )

    def test_unavailable_audio_volume_keeps_playback_muted_and_reports_it(self):
        older_mpv = " ".join(modern_options() - {"volume"})
        with patch.dict(os.environ, {"KSP_FIXTURE_FLAGS": older_mpv}):
            report = self.run_play(*self.media("audio-no-volume"), mute=False, volume=100)
        self.assertTrue(report.ok)
        self.assertIn("Playback is muted", report.results[0].audio_warning)

    def test_falls_through_missing_corrupt_and_software_only_candidates(self):
        corrupt, software, good = self.media("bad-file", "software", "space and é")
        report = self.run_play(self.root / "gone.mp4", corrupt, software, good)
        self.assertTrue(report.ok)
        result = report.results[0]
        self.assertEqual(result.candidate_index, 3)
        self.assertEqual(result.decoder, "nvdec")
        self.assertEqual(result.frame_drops, 2)
        self.assertEqual(result.display_names, ("HDMI-0",))
        self.assertEqual(result.source, good)
        self.assertIsNone(report.as_dict()["results"][0]["source"])

    def test_allows_software_when_selected_but_rejects_software_renderer_in_strict_mode(self):
        software, renderer = self.media("software", "cpu-renderer")
        accepted = self.run_play(software, mode="auto", allow_software=True)
        self.assertTrue(accepted.ok)
        self.assertEqual(accepted.results[0].decoder, "no")
        rejected = self.run_play(renderer)
        self.assertFalse(rejected.ok)
        self.assertIn("software rasterizer", rejected.results[0].reason)

    def test_skips_unknown_output_and_stops_when_known_output_disappears(self):
        path = self.media("unplug")[0]
        missing = self.run_play(path, monitor="disconnected")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.results[0].status, "skipped")
        unplug = self.run_play(path)
        self.assertFalse(unplug.ok)
        self.assertIn("changed or disconnected", unplug.results[0].reason)

    def test_missing_placement_event_fails_closed(self):
        report = self.run_play(*self.media("offscreen"))
        self.assertFalse(report.ok)
        self.assertIn("confirm the selected output", report.results[0].reason)

    def test_uses_candidate_edit_and_inherits_session_hardware_policy(self):
        edited = self.media("edited")[0]
        original = PlaybackOptions(decoder="nvdec", max_seconds=2.0)
        candidate = PlaybackOptions(
            mode="compatibility", decoder="no", fullscreen=False, speed=1.5, crop="64x32+0+0"
        )
        result = play(
            (
                PlaybackTarget(
                    "HDMI-0",
                    (self.root / "missing", edited),
                    candidate_options=(original, candidate),
                ),
            ),
            original,
            runtime_dir=self.runtime,
            session=self.display,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.results[0].candidate_index, 1)

    def test_only_draws_valid_bounded_owned_logo(self):
        video = self.media("regular")[0]
        logo = self.root / "logo.bgra"
        logo.write_bytes(bytes([0, 0, 255, 255]) * 4)
        logo.chmod(0o600)
        options = {"logo_width": 2, "logo_height": 2}
        accepted = self.run_play(video, logo_path=logo, **options)
        self.assertTrue(accepted.ok)
        self.assertTrue(accepted.results[0].logo_applied)
        symlink = self.root / "unmanaged.bgra"
        symlink.symlink_to(logo)
        ignored = self.run_play(video, logo_path=symlink, **options)
        self.assertTrue(ignored.ok)
        self.assertFalse(ignored.results[0].logo_applied)

    def test_abandoned_startup_and_playback_are_bounded(self):
        idle, hang = self.media("idle", "hang")
        started = time.monotonic()
        report = self.run_play(idle, startup_seconds=0.3)
        self.assertFalse(report.ok)
        self.assertIn("startup deadline", report.results[0].reason)
        self.assertLess(time.monotonic() - started, 1.5)
        started = time.monotonic()
        report = self.run_play(hang, max_seconds=0.8)
        self.assertTrue(report.ok)
        self.assertEqual(report.results[0].status, "limited")
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(is_playing(self.runtime))

    def test_stop_targets_single_session_and_duplicate_run_keeps_same_lock_inode(self):
        path = self.media("hang")[0]
        results = []
        worker = threading.Thread(target=lambda: results.append(self.run_play(path)))
        worker.start()
        try:
            for _ in range(60):
                if is_playing(self.runtime):
                    break
                time.sleep(0.01)
            self.assertTrue(is_playing(self.runtime))
            lock = next(self.runtime.glob("*.lock"))
            inode = lock.stat().st_ino
            duplicate = self.run_play(path)
            self.assertFalse(duplicate.ok)
            self.assertIn("already active", duplicate.reason)
            deadline = time.monotonic() + 0.5
            while not stop(self.runtime) and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            worker.join(3.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0].reason, "stopped")
        self.assertEqual(lock.stat().st_ino, inode)
        self.assertFalse(stop(self.runtime))
        self.assertFalse(is_playing(self.runtime))

    def test_escape_from_one_owned_player_stops_both(self):
        first, second = self.media("hang", "slow-escape")
        result = play(
            (PlaybackTarget("DVI-D-0", (first,)), PlaybackTarget("HDMI-0", (second,))),
            PlaybackOptions(max_seconds=2.0, startup_seconds=1.0),
            runtime_dir=self.runtime,
            session=self.display,
        )
        self.assertEqual(result.reason, "stopped")
        self.assertEqual([item.status for item in result.results], ["stopped", "stopped"])
        self.assertFalse(is_playing(self.runtime))

    def test_player_ipc_closes_after_unexpected_supervisor_termination(self):
        clip = self.media("hang")[0]
        pidfile = self.root / "pid"
        run = (
            "from pathlib import Path; import sys;"
            "from kali_splash.display import DisplaySession, Monitor;"
            "from kali_splash.playback import PlaybackOptions, PlaybackTarget, play;"
            "display=DisplaySession('x11',(Monitor('HDMI-0'),));"
            "play((PlaybackTarget('HDMI-0',(Path(sys.argv[2]),)),),"
            "PlaybackOptions(max_seconds=10.0), runtime_dir=Path(sys.argv[1]), session=display)"
        )
        env = {**os.environ, "KSP_FIXTURE_PIDFILE": str(pidfile)}
        with subprocess.Popen(
            [sys.executable, "-c", run, str(self.runtime), str(clip)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        ) as worker:
            try:
                child = None
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        child = int(pidfile.read_text())
                    except (FileNotFoundError, ValueError):
                        pass
                    if child is not None:
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(
                    child, "The owned player fixture did not start before timeout."
                )
                worker.send_signal(signal.SIGKILL)
                worker.wait(timeout=2)
                for _ in range(100):
                    status = Path(f"/proc/{child}/status")
                    try:
                        stopped = "\nState:\tZ" in status.read_text()
                    except FileNotFoundError:
                        break
                    if stopped:
                        break
                    time.sleep(0.01)
                else:
                    os.kill(child, signal.SIGKILL)
                    self.fail("The owned player was still running after the private IPC peer died.")
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.wait(timeout=2)
        self.assertFalse(is_playing(self.runtime))

    def test_wayland_disables_explicit_windowed_placement(self):
        path = self.media("regular")[0]
        result = play(
            (PlaybackTarget("HDMI-0", (path,)),),
            PlaybackOptions(fullscreen=False),
            runtime_dir=self.runtime,
            session=DisplaySession("wayland", self.display.monitors),
        )
        self.assertFalse(result.ok)
        self.assertIn("Wayland", result.results[0].reason)

    def test_rejects_symlinked_lock_and_does_not_touch_referenced_file(self):
        config = self.root / "settings"
        config.write_text("keep", encoding="utf-8")
        self.runtime.mkdir(mode=0o700, parents=True)
        (self.runtime / f"{session_key()}.lock").symlink_to(config)
        report = self.run_play(*self.media("regular"))
        self.assertFalse(report.ok)
        self.assertEqual(config.read_text(encoding="utf-8"), "keep")

    def test_stale_owned_socket_is_replaced_only_while_lock_is_held(self):
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        path = runtime / f"{session_key()}.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as prior:
            prior.bind(str(path))
        self.assertTrue(stat.S_ISSOCK(path.stat().st_mode))
        with owned_endpoint(runtime):
            self.assertTrue(is_playing(runtime))
            with self.assertRaises(PlaybackBusy), owned_endpoint(runtime):
                self.fail("Two endpoints claimed the same session.")
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
