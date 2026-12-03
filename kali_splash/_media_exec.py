"""Give supervised FFmpeg jobs a parent-death signal before replacing this process."""

import ctypes
import os
import signal
import sys


def main() -> None:
    parent, executable, *args = sys.argv[1:]
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_pdeathsig = 1
    if libc.prctl(pr_set_pdeathsig, int(signal.SIGKILL), 0, 0, 0):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if os.getppid() == int(parent):
        os.execv(executable, [executable, *args])


if __name__ == "__main__":
    main()
