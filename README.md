# Kali Splash Pro

Kali Splash Pro plays a short video after you sign in to a graphical Linux session. It can use a different playlist on each monitor, and its Tk desktop manager can prepare GPU-compatible copies while you work. The signed-in desktop session is responsible for starting it. No system service is needed.

![Kali Splash Pro dashboard](docs/screenshots/dashboard.png)

[Display Manager screenshot](docs/screenshots/displays.png) · [Video Library screenshot](docs/screenshots/library.png)

## Install

Use the portable archive if you want a per-user install with versioned rollback. Extract a verified release and run:

```sh
./install.sh --dry-run
./install.sh --dependencies
~/.local/bin/kali-splash-pro doctor
~/.local/bin/kali-splash-pro gui
```

The dependency step requests administrator privileges only for missing distribution packages. Running the manager or playback as root is disabled.

Release assets also include a Debian package and an RPM. They install the program and launcher system-wide. Each account manages its own playlists, caches, permissions and autostart.

```sh
sudo apt install ./kali-splash-pro_2.0.4_all.deb
kali-splash-pro enable
```

Run `sha256sum --check SHA256SUMS` from the release download directory. For provenance verification, install the GitHub CLI and use:

```sh
gh attestation verify kali-splash-pro-2.0.4-linux.tar.gz \
  --repo oooosonuoooo/Kali-Splash-Pro \
  --signer-workflow oooosonuoooo/Kali-Splash-Pro/.github/workflows/release.yml \
  --source-ref refs/tags/v2.0.4 --deny-self-hosted-runners
```

### Upgrade from version 1

Run the new portable installer as the same desktop account. On the first install it copies the legacy per-display assignments, playlist order and shuffle settings into the XDG configuration. Missing videos are retained in the playlist so reconnecting storage works. It keeps the existing autostart preference and records a rollback snapshot. If the old checkout is in a different location, provide its configuration with `./install.sh --legacy-config /path/to/config.json`. Media and the legacy configuration are left in place. Old optimized files used a different naming scheme. New copies use their own cache version and limit.

The installed executable and shortcuts refer to a versioned copy under the XDG data directory. The source checkout can live wherever you prefer. Use `kali-splash-pro update --check` to see the current upstream release and `kali-splash-pro update` for an attested portable upgrade. System-package users update through their distribution package manager.

## Use the manager

1. Open **Video Library** and select a display playlist. Import individual videos or scan a folder. Drag from a file manager when TkDND is installed. The default playlist targets your preferred available splash output or the system primary output.
2. Choose a playback order. Preview a selected file, or open its editor to save a trim, crop, resize, speed, color, fade or audio recipe. Custom logos and letterbox colors apply during playback.
3. Use **GPU Optimization** to check configured source compatibility and build optimized copies offline. CPU assistance is controlled per optimization batch unless Compatibility mode is selected.
4. Enable startup from **Dashboard**. Press **Escape** in a splash window or run `kali-splash-pro stop` to close the session’s splash.

The display selector follows the connector names the compositor reports. A disconnected assignment is skipped. **Display Manager** draws the arrangement and edits splash settings per output. It queries the desktop’s configuration read-only.

## GPU modes

| Mode | Playback | Offline optimization |
| --- | --- | --- |
| Strict | Requires verified hardware decoding and hardware rendering. If a candidate fails verification, the player tries another candidate within the playback deadline. | Requires a verified hardware encoder. CPU decoding or CPU-only edits require explicit offline permission. |
| Automatic | Tries GPU playback first. Optional software fallback must be enabled in Settings. Automatic hardware-aware profiles default to strict behavior when a proven decoder is available and fallback is disabled. | Uses a verified encoder when available. CPU assistance is opt-in. |
| Compatibility | Permits bounded software playback and decoding. Prefer hardware where the stack can provide it. | Permits software decoding or encoding where needed. |

The application uses the same local files for preview and normal playback, with an appropriately keyed cache copy selected when available. Media analysis, conversion and thumbnail generation run outside login. MPV verifies the selected decoder, renderer and output using its process-specific IPC connection. Playback terminates at its profile deadline or with Escape even if one display reports a faulty file.

| Platform | Implementation and verification |
| --- | --- |
| Kali XFCE X11 with GTX 1050 Ti | Tested on a physical dual-display desktop with NVIDIA NVDEC, OpenGL and H.264 NVENC. H.264 4:2:0, HEVC Main/Main 10, and VP9 Profile 0 verified with the driver. AV1 is unavailable on this GPU. |
| Intel and AMD | VAAPI paths use a verified DRM render device and encoder. QSV encoding is used when an Intel device passes initialization. These paths were not verified on dedicated Intel or AMD hardware for this release. |
| Debian, Ubuntu and Linux Mint | Shared Debian package and dependency mapping. Kali and Ubuntu CI cover parts of the Debian-family path. |
| Fedora and Arch | Portable dependency mapping and an RPM artifact are available. An end-to-end Fedora or Arch desktop session was outside the hardware test matrix. |
| Sway and Hyprland Wayland | Read-only output discovery and requested fullscreen placement. MPV/compositor capabilities determine placement. |
| GNOME and other Wayland compositors | Compositor-selected output for generic windowed playback where named outputs are unavailable. The application reports when it cannot place a window on an explicit output. |

The physical test used a GTX 1050 Ti on NVIDIA 550.163.01. Check your own installation with `kali-splash-pro gpu-info --refresh --json` and `kali-splash-pro benchmark some-clip.mp4 --json`. For measurements and comparison conditions, see [Benchmarks](docs/BENCHMARKS.md).

## Commands and documentation

```sh
kali-splash-pro status --json
kali-splash-pro preview --monitor HDMI-0 "/path/to/a video.webm"
kali-splash-pro optimize --all
kali-splash-pro optimize --retry --allow-cpu
kali-splash-pro cache info
kali-splash-pro cache clean
kali-splash-pro doctor --refresh
kali-splash-pro repair
```

- [Command-line reference](docs/CLI.md)
- [Configuration, profiles and scheduling](docs/CONFIGURATION.md)
- [Architecture and security](docs/ARCHITECTURE.md)
- [Troubleshooting and rollback](docs/manual-verification.md)
- [Developer setup](docs/DEVELOPMENT.md)
- [Release notes](CHANGELOG.md)

## Current limits

The optional **Personalization** section provides offline theme preparation, animated wallpaper where supported, and an X11 video engine for Xfce Screensaver. Each feature is opt-in. Host bootloader, greeter and authentication changes are separate from staging. The physical test matrix covers Kali XFCE X11, and Xfce’s screensaver embedding was exercised with an isolated X server. See [Personalization](docs/PERSONALIZATION.md) for requirements and verification details.

The application uses CPU and RAM to orchestrate processes, probe media, interact with the desktop, and transfer frames when two graphics APIs cannot share them. First-frame timing varies with the session and workload. See [Benchmarks](docs/BENCHMARKS.md) for results and conditions.

[MIT license](LICENSE)
