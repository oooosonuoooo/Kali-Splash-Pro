"""Bounded, event-driven supervision of the splash's own mpv instances."""

from __future__ import annotations

import logging
import os
import selectors
import shutil
import socket
import stat
import time
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from subprocess import Popen, TimeoutExpired

from .display import DisplaySession, Monitor, detect_displays
from .mpv import (
    GPUS,
    SOFTWARE_OUTPUTS,
    STOP_EXIT,
    MpvProcess,
    PlaybackOptions,
    end_processes,
    fade_parameters,
)
from .mpv_capabilities import cached_flags
from .playback_control import (
    PlaybackBusy,
    active,
    owned_endpoint,
    receive_stop,
    send_stop,
    signal_receiver,
)


@dataclass(frozen=True)
class PlaybackTarget:
    monitor: str | None
    paths: tuple[Path, ...]
    options: PlaybackOptions | None = None
    candidate_options: tuple[PlaybackOptions, ...] = ()


@dataclass(frozen=True)
class PlaybackResult:
    monitor: str | None
    status: str
    reason: str
    source: Path | None = None
    candidate_index: int | None = None
    decoder: str | None = None
    renderer: str | None = None
    renderer_device: str | None = None
    display_names: tuple[str, ...] = ()
    first_frame_seconds: float | None = None
    frame_drops: int | None = None
    decoder_frame_drops: int | None = None
    logo_applied: bool = False
    elapsed: float | None = None
    audio_warning: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"completed", "limited", "stopped"}


@dataclass(frozen=True)
class PlaybackReport:
    reason: str
    results: tuple[PlaybackResult, ...] = ()

    @property
    def ok(self) -> bool:
        return self.reason == "stopped" or any(result.ok for result in self.results)

    def as_dict(self, *, show_paths: bool = False) -> dict[str, object]:
        results = []
        for result in self.results:
            values = asdict(result)
            values["source"] = str(result.source) if show_paths and result.source else None
            values["ok"] = result.ok
            results.append(values)
        return {"ok": self.ok, "reason": self.reason, "results": results}


@dataclass
class _Slot:
    monitor: Monitor
    options: PlaybackOptions
    candidates: Iterator[tuple[int, Path]]
    check_placement: bool
    candidate_options: tuple[PlaybackOptions, ...]
    defaults: PlaybackOptions
    source: Path | None = None
    opened_path: Path | None = None
    index: int | None = None
    player: MpvProcess | None = None
    result: PlaybackResult | None = None
    last_failure: PlaybackResult | None = None
    ready: bool = False

    def select_options(self, index: int) -> None:
        options = self.defaults
        if index < len(self.candidate_options):
            candidate = self.candidate_options[index]
            options = replace(
                candidate,
                mode=options.mode,
                decoder=options.decoder,
                allow_software=options.allow_software,
                fullscreen=options.fullscreen,
                gpu_api=options.gpu_api,
                renderer=options.renderer,
                synchronized=options.synchronized,
                startup_seconds=min(options.startup_seconds, candidate.startup_seconds),
                max_seconds=min(options.max_seconds, candidate.max_seconds),
            )
        self.options = options

    def report(self, status: str, reason: str, start: float) -> PlaybackResult:
        player = self.player
        if not player:
            return PlaybackResult(self.monitor.name, status, reason, self.source, self.index)
        obs = player.observations
        renderer = obs.get("current-vo")
        return PlaybackResult(
            self.monitor.name,
            status,
            reason,
            self.source,
            self.index,
            decoder=obs.get("hwdec-current"),
            renderer=renderer,
            renderer_device=player.renderer_device if renderer in GPUS else None,
            display_names=tuple(obs.get("display-names") or ()),
            first_frame_seconds=player.first_frame_at - start
            if player.first_frame_at is not None
            else None,
            frame_drops=obs.get("frame-drop-count"),
            decoder_frame_drops=obs.get("decoder-frame-drop-count"),
            logo_applied=player.logo_applied,
            elapsed=time.monotonic() - player.playing_at if player.playing_at is not None else None,
            audio_warning=player.audio_warning,
        )


@dataclass
class _Supervisor:
    executable: str
    available: frozenset[str]
    display: DisplaySession
    slots: list[_Slot]
    synchronized: bool
    start: float
    deadline: float
    selector: selectors.BaseSelector
    logger: logging.Logger | None
    children_to_reap: list[Popen[bytes]] = field(default_factory=list)

    def launch(self, slot: _Slot) -> None:
        slot.ready = False
        for index, raw_path in slot.candidates:
            if time.monotonic() >= self.deadline:
                break
            slot.index, slot.source = index, raw_path
            slot.select_options(index)
            try:
                path = raw_path.resolve(strict=True)
                if not stat.S_ISREG(path.stat().st_mode):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            try:
                player = MpvProcess.start(
                    self.executable,
                    path,
                    self.display.backend,
                    slot.monitor,
                    slot.options,
                    available=self.available,
                )
            except (OSError, ValueError) as error:
                detail = error.strerror if isinstance(error, OSError) else str(error)
                slot.last_failure = slot.report(
                    "error", f"Could not launch MPV ({detail or 'unknown error'}).", self.start
                )
                continue
            slot.opened_path = path
            slot.player = player
            if self.logger and player.logo_error:
                self.logger.warning("Playback on %s: %s", slot.monitor.name, player.logo_error)
            if self.logger and player.audio_warning:
                self.logger.warning("Playback on %s: %s", slot.monitor.name, player.audio_warning)
            self.selector.register(player.ipc, selectors.EVENT_READ, (slot, "ipc"))
            self.selector.register(player.output_fd, selectors.EVENT_READ, (slot, "log"))
            return
        slot.result = slot.last_failure or slot.report(
            "skipped", "No available local video.", self.start
        )

    def detach(self, slot: _Slot) -> None:
        player = slot.player
        if not player:
            return
        for descriptor in (player.ipc, player.output_fd):
            with suppress(KeyError):
                self.selector.unregister(descriptor)
        player.ipc.close()
        if player.process.stdout is not None:
            player.process.stdout.close()
        self.children_to_reap.append(player.process)
        slot.player = None

    def reap(self) -> None:
        if self.children_to_reap:
            end_processes(self.children_to_reap)
            self.children_to_reap.clear()

    def failed(self, slot: _Slot, reason: str, *, retry: bool = True) -> None:
        if self.logger:
            self.logger.warning("Playback on %s: %s", slot.monitor.name, reason)
        slot.last_failure = slot.report("error", reason, self.start)
        self.detach(slot)
        if retry:
            self.launch(slot)
        else:
            slot.result = slot.last_failure

    def deadline_for(self, slot: _Slot, player: MpvProcess) -> float:
        if player.playing_at is not None:
            return min(self.deadline, player.playing_at + slot.options.max_seconds)
        if slot.ready:
            return self.deadline
        startup = slot.options.startup_seconds
        if len(self.slots) > 1 and startup == 4.0:
            # Native GPU contexts can arrive more slowly when two outputs are
            # initializing under desktop load. No loop or fallback is enabled.
            startup = 6.0
        return min(self.deadline, player.started_at + startup)

    def _ended(self, slot: _Slot, player: MpvProcess) -> bool:
        if player.end_reason is None and not player.disconnected:
            return False
        if player.end_reason == "quit":
            return True
        if player.disconnected and not player.end_reason:
            # EOF may precede process exit. Allow the known Escape exit code
            # to arrive before attributing a dropped connection to an error.
            with suppress(TimeoutExpired):
                if player.process.wait(timeout=0.025) == STOP_EXIT:
                    return True
        if player.end_reason == "eof" and player.playing_at is not None:
            slot.result = slot.report("completed", "Playback ended.", self.start)
            self.detach(slot)
        elif slot.opened_path is not None:
            player.read_output()
            detail = player.failure_detail(slot.opened_path)
            reason = f"MPV could not play the video. {detail}".rstrip()
            self.failed(slot, reason)
        return False

    def examine(self, slot: _Slot, now: float) -> bool:
        player = slot.player
        if player is None:
            return False
        if player.end_reason is not None or player.disconnected:
            return self._ended(slot, player)
        if player.ipc_failed:
            self.failed(slot, "MPV's private control channel failed.")
            return False

        obs = player.observations
        decoder = obs.get("hwdec-current")
        names = obs.get("display-names", ())
        renderer = obs.get("current-vo")
        output_ready = (
            renderer in GPUS or slot.options.permits_software and renderer in SOFTWARE_OUTPUTS
        )
        if slot.check_placement and slot.monitor.name in names:
            player.placement_verified = True
        elif (
            player.placement_verified and slot.options.fullscreen and slot.monitor.name not in names
        ):
            self.failed(slot, "The selected output changed or disconnected.", retry=False)
            return False

        if not slot.options.permits_software and player.is_software_renderer():
            self.failed(
                slot, "The selected rendering backend is a software rasterizer.", retry=False
            )
        elif not slot.options.permits_software and decoder == "no":
            self.failed(
                slot, "MPV reported software video decoding. Offline optimization may be required."
            )
        elif now >= self.deadline_for(slot, player):
            if player.playing_at is not None:
                slot.result = slot.report("limited", "Maximum playback time reached.", self.start)
                self.detach(slot)
            elif (
                slot.check_placement
                and player.first_frame_at is not None
                and not player.placement_verified
            ):
                self.failed(
                    slot, "MPV could not confirm the selected output before the startup deadline."
                )
            else:
                detail = player.failure_detail(slot.opened_path) if slot.opened_path else ""
                self.failed(
                    slot,
                    (
                        "MPV could not verify a decoded frame and renderer before the startup deadline. "
                        + detail
                    ).rstrip(),
                )
        elif (
            player.first_frame_at is not None
            and obs.get("vo-configured") is True
            and output_ready
            and decoder is not None
            and (slot.options.permits_software or player.renderer_device)
            and (not slot.check_placement or player.placement_verified)
        ):
            slot.ready = True
        return False

    def activate(self, slot: _Slot) -> None:
        player = slot.player
        if not slot.ready or player is None or player.playing_at is not None:
            return
        commands: list[tuple[object, ...]] = []
        if slot.options.fade_in or slot.options.fade_out:
            params = fade_parameters(slot.options, player.observations.get("duration"))
            commands.append(("change-list", "glsl-shader-opts", "set", params))
        if slot.options.overlay_text:
            commands.append(
                ("show-text", slot.options.overlay_text, int(slot.options.max_seconds * 1000), 1)
            )
        commands.append(("set_property", "pause", False))
        if player.send(commands):
            player.playing_at = time.monotonic()

    def dispatch(self, event: selectors.SelectorKey) -> bool:
        slot, source = event.data
        if slot is None:
            assert isinstance(event.fileobj, socket.socket)
            return receive_stop(event.fileobj)
        player = slot.player
        if player is None:
            return False
        if source == "ipc":
            for message in player.read_ipc():
                player.process_event(message)
            player.update_logo(slot.options)
        elif not player.read_output():
            self.selector.unregister(event.fileobj)
        return False

    def run(self) -> bool:
        try:
            for slot in self.slots:
                self.launch(slot)
            while running := [slot for slot in self.slots if slot.player is not None]:
                next_deadline = self.deadline
                for slot in running:
                    assert slot.player is not None
                    next_deadline = min(next_deadline, self.deadline_for(slot, slot.player))
                timeout = max(0, next_deadline - time.monotonic())
                for event, _mask in self.selector.select(timeout):
                    if self.dispatch(event):
                        return True
                now = time.monotonic()
                for slot in running:
                    if self.examine(slot, now):
                        return True
                if not self.synchronized or all(slot.ready or slot.result for slot in self.slots):
                    for slot in running:
                        self.activate(slot)
                self.reap()
            return False
        finally:
            for slot in self.slots:
                if slot.player is not None:
                    slot.result = slot.report("stopped", "Playback was stopped.", self.start)
                    self.detach(slot)
            self.reap()


def _targets(
    targets: Iterable[PlaybackTarget], options: PlaybackOptions, session: DisplaySession
) -> tuple[list[_Slot], list[PlaybackResult]]:
    ready: list[_Slot] = []
    skipped: list[PlaybackResult] = []
    assigned: set[str] = set()
    for target in targets:
        selected = target.options or options
        explicit = target.monitor not in {None, "", "default"}
        monitor = session.find(target.monitor)
        if monitor is None:
            skipped.append(
                PlaybackResult(target.monitor, "skipped", "The assigned output is unavailable.")
            )
            continue
        if session.backend == "wayland" and not selected.fullscreen:
            if explicit:
                skipped.append(
                    PlaybackResult(
                        target.monitor, "skipped", "Wayland compositors place windowed previews."
                    )
                )
                continue
            monitor = Monitor("default")
        if monitor.name in assigned:
            skipped.append(
                PlaybackResult(
                    monitor.name, "skipped", "This output already has a playback assignment."
                )
            )
            continue
        assigned.add(monitor.name)
        ready.append(
            _Slot(
                monitor,
                selected,
                enumerate(target.paths),
                session.backend == "x11" or explicit and monitor.name != "default",
                target.candidate_options,
                selected,
            )
        )
    return ready, skipped


def play(
    targets: Iterable[PlaybackTarget],
    options: PlaybackOptions,
    *,
    runtime_dir: Path,
    session: DisplaySession | None = None,
    logger: logging.Logger | None = None,
) -> PlaybackReport:
    """Play at most one validated video per target, then release all channels."""
    start = time.monotonic()
    if os.geteuid() == 0:
        return PlaybackReport("Playback requires an unprivileged desktop user.")
    executable = shutil.which("mpv")
    if executable is None:
        return PlaybackReport("MPV is unavailable.")
    try:
        with (
            owned_endpoint(runtime_dir) as control,
            signal_receiver() as emergency,
            selectors.DefaultSelector() as mux,
        ):
            session = session or detect_displays(timeout=min(options.startup_seconds, 1.5))
            if session.backend not in {"x11", "wayland"} or not session.monitors:
                return PlaybackReport(session.detail or "No graphical target is available.")
            slots, skipped = _targets(targets, options, session)
            if not slots:
                return PlaybackReport("No playable targets.", tuple(skipped))
            flags = cached_flags(executable, runtime_dir)
            for endpoint in (control, emergency):
                mux.register(endpoint, selectors.EVENT_READ, (None, "stop"))
            deadline = start + max(slot.options.max_seconds for slot in slots)
            supervisor = _Supervisor(
                executable,
                flags,
                session,
                slots,
                options.synchronized,
                start,
                deadline,
                mux,
                logger,
            )
            stopped = supervisor.run()
    except PlaybackBusy:
        return PlaybackReport("Playback is already active in this session.")
    except (OSError, ValueError) as error:
        return PlaybackReport(f"Playback could not start: {error}")
    results = tuple(slot.result for slot in slots if slot.result is not None) + tuple(skipped)
    if stopped:
        return PlaybackReport("stopped", results)
    if results and all(result.ok for result in results):
        return PlaybackReport("completed", results)
    return PlaybackReport("partial" if any(result.ok for result in results) else "failed", results)


def stop(runtime_dir: Path) -> bool:
    """Stop only the splash supervisor in the caller's graphical session."""
    return send_stop(runtime_dir)


def is_playing(runtime_dir: Path) -> bool:
    return active(runtime_dir)
