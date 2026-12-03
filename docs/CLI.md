# Command-line reference

Run `kali-splash-pro COMMAND --help` to see the options for a command. File arguments accept local paths with spaces or Unicode. Use `--` before a positional file beginning with a hyphen.

| Command | Purpose |
| --- | --- |
| `status [--json]` | Report the release, startup entry, assigned videos and cached GPU capability profile. |
| `enable`, `disable` | Set this account’s desktop startup entry. |
| `gui` | Open the Tk desktop manager. |
| `play [FILE] [--monitor NAME] [--duration SECONDS]` | Play one video on each assigned display, or an explicit file. |
| `stop` | Request a stop from this graphical session’s splash supervisor. |
| `preview [FILE] [--monitor NAME] [--fullscreen]` | Preview locally. Windowed previews default to the compositor’s placement when it owns placement. |
| `benchmark FILE --json` | Measure first frame, MPV’s decoder, renderer, frame drops and basic playback timing for a local file. |
| `gpu-info [--refresh] [--json]` | Report detected capabilities and initialized hardware features. |
| `optimize [FILES...] [--all] [--retry] [--allow-cpu] [--monitor NAME]` | Produce cached, validated copies offline. Ctrl+C requests cancellation and retains the unfinished queue. Use the manager to pause and resume. |
| `preflight [FILES...] [--all]` | Analyze local files offline and record hardware compatibility for future login playback. |
| `cache info` | Show current usage, limit and entry keys. |
| `cache clean [--key KEY] [--all --yes]` | Sweep stale/over-budget data, remove selected entries, or clear inactive entries. |
| `doctor [--refresh] [--json]` | Check dependencies, hardware, display discovery, configuration and autostart. |
| `repair` | Recover an interrupted portable install or rewrite its launchers. |
| `playlist import FILE --monitor NAME` | Replace a monitor’s playlist from local JSON. Relative paths are resolved beside the imported file. |
| `playlist export FILE --monitor NAME` | Create a new local JSON snapshot. |
| `playlist sync --monitor NAME` | Rescan the playlist’s registered folders and add newly found videos. |
| `theme list`, `theme apply --name NAME` | List or select an installed theme. |
| `theme import FILE`, `theme export FILE [--name NAME]` | Validate and copy a small theme JSON document, or create a new export. |
| `system-theme plan ROOT MODULE`, `system-theme stage ROOT MODULE` | Preview or build native appearance files in a private offline directory. |
| `system-theme restore ROOT BACKUP_ID` | Restore a previous offline theme snapshot. |
| `wallpaper status`, `wallpaper start FILE [--monitor NAME]`, `wallpaper stop` | Assess, start a foreground animated wallpaper, or stop the wallpaper for this session. |
| `screensaver status`, `screensaver set FILE`, `screensaver clear` | Set the Xfce screensaver engine’s local video. Select the theme separately in Xfce Screensaver Preferences. |
| `update [--check]` | Check or apply a portable GitHub release only after attestation verification. |
| `install [--dry-run] [--dependencies]` | Plan or perform a user installation. |
| `rollback [--backup ID] [--restore-config]` | Restore the recorded launcher state. Optionally restore the backed-up configuration. |
| `uninstall [--remove-config] [--remove-cache] [--yes]` | Remove user launchers. Optional config/cache removal requires confirmation. Retained version files enable rollback. |

Machine-readable output is available on status, hardware, cache, playlist and playback commands. Exit 0 indicates success, exit 1 indicates an operational failure or empty stop request, and exit 2 indicates an invalid command or root invocation. Playback reports may contain skipped individual outputs alongside successful ones. Inspect the `results` rows. The internal login entry exits quietly when there is no configured work.
