#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
cd "$root"
exec /usr/bin/python3 -m kali_splash doctor "$@"
