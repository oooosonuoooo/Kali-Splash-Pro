# Development

The application needs Python 3.11 or later. Core playback uses MPV, media inspection and conversion use FFmpeg/FFprobe, and the manager uses the Python Tk bindings. X11 monitor discovery uses XRandR. Optional GPU capabilities come from the GPU vendors’ userspace drivers and FFmpeg build.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-ci.txt
ruff check kali_splash tools tests
ruff format --check kali_splash tools tests
mypy
xvfb-run -a python -m coverage run -m unittest discover -s tests -v
python -m coverage report
shellcheck install.sh check.sh uninstall.sh
```

Venv Python needs access to system Tk if your distribution packages it separately. The automated suite covers isolated install/rollback, path and theme policies, configuration, naming and profiles, real compatibility-mode encoding on the CI host, simulated playback scenarios, and a Tk smoke test. GPU-equipped physical verification is recorded separately in [benchmarks](BENCHMARKS.md).

Build and validate release artifacts from a clean tree:

```sh
python tools/build_release.py --rpm
python tools/validate_release.py --rpm
```

On Debian-family systems the optional tooling for package validation is `desktop-file-utils rpm cpio rpm2cpio`. The tag workflow checks that the tagged commit is on the default branch and reruns CI. It then signs provenance for the release artifacts on a GitHub-hosted runner. Build output belongs in `dist/`.
