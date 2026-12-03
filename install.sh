#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
cd "$root"
if [ "${1:-}" = "--uninstall" ]; then
    shift
    exec /usr/bin/python3 -m kali_splash uninstall "$@"
fi
exec /usr/bin/python3 -m kali_splash install "$@"
