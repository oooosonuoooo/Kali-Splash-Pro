# Verify, diagnose and roll back

1. Run `kali-splash-pro doctor --refresh`. Check configuration, startup and GPU status. Use `kali-splash-pro repair` if a portable shortcut still refers to a checkout.
2. Run `kali-splash-pro preview --json "/path/to/video.mp4"`. Inspect the reported decoder and renderer. If strict playback stops, check whether the file’s codec, profile, pixel format and dimensions fit the GPU. On Pascal, AV1 requires an explicitly authorized offline CPU decode before re-encoding.
3. Run `kali-splash-pro play --json` to test live monitor assignments without ending your session. Press Escape with a splash window focused. `kali-splash-pro stop` can stop playback from another terminal in the same graphical session.
4. Use `kali-splash-pro cache info` to inspect offline copies. If an entry is left incomplete after interruption, `kali-splash-pro optimize --retry` restarts it from the original.
5. View **Diagnostics → Open logs** or inspect `$XDG_STATE_HOME/kali-splash-pro/playback.log` (default XDG state is `~/.local/state`). Logs rotate by size; command status uses brief failure descriptions.

If X11 is available but the desktop failed to place a window, determine whether the requested connector still exists using `xrandr --current`. Wayland compositors own window placement. Prefer unassigned previews when the compositor cannot pin a window.

For a failed **portable** upgrade, run `kali-splash-pro rollback`, then verify the restored shortcut and startup with `kali-splash-pro status`. If your launcher is missing, launch `./install.sh --dry-run` from the verified portable source or use that copy’s rollback entry point:

```sh
/usr/bin/python3 -m kali_splash rollback --backup BACKUP_ID
```

Run the module from the extracted archive or worktree. To restore that snapshot’s configuration too, add `--restore-config`. Backups live under `$XDG_STATE_HOME/kali-splash-pro/install-backups`; look for folders with timestamped names. A distro-package rollback uses the distribution package manager instead.

The legacy cache under `$XDG_CACHE_HOME/kali-splash-pro/h264` is separate from the new cache. You can keep it if you intend to roll back to version 1.
