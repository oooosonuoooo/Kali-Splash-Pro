# Changelog

## 2.0.6

- Allow more time for MPV option discovery during a cold sign-in so startup playback does not fail on a slow launch.

## 2.0.5

- Publish a native app icon at standard window sizes and match the XFCE launcher to the live window class.
- Keep the bundled Kali Splash Pro logo visible in the manager header.

## 2.0.4

- Keep the bundled manager logo compatible with portable updates from earlier 2.0.x releases.

## 2.0.3

- Show the Kali Splash Pro logo in the manager and provide its window icon for desktop taskbar grouping.
- Refresh the per-user hicolor icon cache when installing or repairing the launcher.
- Include the bundled PNG logo in portable, Debian and RPM releases.

## 2.0.2

- Match editor audio gains in MPV playback and optimized copies, with bounded amplification and safe mute fallbacks.
- Make the owned-player cleanup regression test tolerate slower startup on a loaded workstation.
- Clarify the verified input-transparency limits of the optional X11 wallpaper.

## 2.0.1

- Fixed Compatibility playback when selecting software decode or when no verified GPU decoder is available.
- Matched custom bicubic scaling to MPV's option and recorded the Wayland EGL renderer for strict verification.
- Enabled loading a per-user TkDND extension and simplified the desktop menu category.

## 2.0.0

- Replaced the login player with bounded, GPU-verified MPV playback through process-owned IPC and per-session locking.
- Added hardware probes, explicit GPU fallback policies, per-display settings, named performance profiles, and portable XDG migration.
- Added offline GPU-capable conversion, a recoverable optimization queue, a versioned 1 GiB default cache and active-reader protection.
- Rebuilt the Tk manager with display, library, editor, optimization, cache, appearance, diagnostics and settings views.
- Added a CLI, optional scheduling and welcome text, rotating local logs, and a verified portable updater with rollback.
- Added asynchronous media previews, offline GPU compatibility checks, logo overlays and opt-in personalization modules.
- Added Debian, RPM and portable release artifacts, CI, GUI and integration tests, launch validation, hardware benchmarks and documentation.

## 2026-10-20

- Added folder import for all supported video files, with no item limit and automatic scrolling to newly added entries.
- Expanded case-insensitive video extension filtering and kept playlist saves working when older paths are unavailable.
- Unified Preview and startup mpv GPU rendering and automatic hardware decoding settings.
- Reduced startup guard polling and stopped repeatedly spawning window-focus commands during playback.
- Added one-click NVIDIA H.264 cache optimization for smooth hardware-decoded playback while preserving original videos and playlist paths.

## 2026-07-05

- Added per-monitor playlists with optional shuffle in the Manager.
- Added backward-compatible player config normalization for legacy string paths and new playlist objects.
- Updated startup selection so each monitor launches only one valid video, choosing randomly when shuffle is enabled.
- Updated health/install config checks, docs, and example config for playlist support.

## 2026-07-03

- Fixed autostart validation for repository paths containing spaces.
- Fixed stale-autostart detection so the Manager reports entries that point to another checkout.
- Fixed health-check false failures and broken `config.json` validation.
- Added `xset` to dependency checks because the player requires it for X server readiness detection.
- Fixed duplicate lock acquisition in `player.py` to avoid replacing/leaking the lock file descriptor.
- Hardened Manager background refresh so it does not show Tk dialogs from a worker thread.
- Hardened log-window refresh error handling.
- Added stdlib regression tests for desktop Exec parsing, monitor parsing, and duplicate lock behavior.
- Added `.gitignore` and `config.example.json`; runtime `config.json`, logs, caches, and build artifacts are excluded from release commits.
