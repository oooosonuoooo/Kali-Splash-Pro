"""Private duplicate guard and stop channel for an individual desktop session."""

from __future__ import annotations

import fcntl
import os
import signal
import socket
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .display import session_key

_STOP = b"stop"


class PlaybackBusy(RuntimeError):
    """A supervisor already holds the session lock."""


@contextmanager
def _directory(root: Path) -> Iterator[int]:
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError(
                "The playback runtime directory must be private and owned by this user."
            )
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _lock(directory: int, key: str, *, create: bool = True) -> Iterator[None]:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(
        f"{key}.lock",
        flags | (os.O_CREAT if create else 0),
        mode=0o600,
        dir_fd=directory,
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("The playback lock is not a private regular file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PlaybackBusy("Playback is already active in this session.") from error
        yield
    finally:
        os.close(fd)


def _address(directory: int, key: str) -> str:
    # This keeps the kernel pathname below the AF_UNIX length limit. Resolving
    # through the open FD also pins the validated directory for the operation.
    return f"/proc/self/fd/{directory}/{key}.sock"


@contextmanager
def owned_endpoint(root: Path) -> Iterator[socket.socket]:
    key = session_key()
    with (
        _directory(root) as directory,
        _lock(directory, key),
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver,
    ):
        name = f"{key}.sock"
        try:
            existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
                raise PermissionError("The playback control endpoint is not a user-owned socket.")
            os.unlink(name, dir_fd=directory)
        receiver.bind(_address(directory, key))
        receiver.setblocking(False)
        try:
            yield receiver
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)


def receive_stop(receiver: socket.socket) -> bool:
    with suppress(BlockingIOError):
        return receiver.recv(8) == _STOP
    return False


def send_stop(root: Path) -> bool:
    key = session_key()
    if not root.is_dir():
        return False
    try:
        with (
            _directory(root) as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender,
        ):
            sender.settimeout(0.2)
            return sender.sendto(_STOP, _address(directory, key)) == len(_STOP)
    except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
        return False


def active(root: Path) -> bool:
    if not root.is_dir():
        return False
    key = session_key()
    try:
        with _directory(root) as directory, _lock(directory, key, create=False):
            return False
    except PlaybackBusy:
        return True
    except FileNotFoundError:
        return False


@contextmanager
def signal_receiver() -> Iterator[socket.socket]:
    """Wake the selector on Ctrl-C or service termination without polling."""
    watched = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with receiver, sender:
        receiver.setblocking(False)
        sender.setblocking(False)
        if threading.current_thread() is not threading.main_thread():
            yield receiver
            return
        previous = {signum: signal.getsignal(signum) for signum in watched}

        def interrupt(_signum: int, _frame: object) -> None:
            with suppress(OSError):
                sender.send(_STOP)

        try:
            for signum in watched:
                signal.signal(signum, interrupt)
            yield receiver
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
