# Architecture and security

```mermaid
flowchart LR
  A[XDG autostart] --> B[Login CLI]
  B --> C[Playlist and XDG configuration]
  C --> D[Cache lease]
  D --> E[Session playback supervisor]
  E --> F[MPV per output]
  G[Tk manager or optimize CLI] --> H[Bounded offline workers]
  H --> I[FFprobe and verified FFmpeg hardware pipeline]
  I --> J[Validated, atomic cache file]
```

The CLI lazily loads Tk for the manager. Login playback reads its saved configuration and capability profile, tracks it with an application-owned session lock, resolves available cache copies using read leases, and dispatches isolated MPV children. The selector watches each child’s JSON channel and bounded diagnostic pipe, signal delivery and the local stop socket. The hardware policy verifies `hwdec-current` and the graphics renderer before allowing strict playback. Monitoring owns only its children and never sends global window-manager or playback-process commands.

The cache’s keys include source device/inode, size, modification time and normalized settings. The cache keeps an LRU order using file metadata. Entries are written via unique temporary files and a validated commit. Separate reader/writer filesystem locks preserve actively used entries. Payload storage is capped by the configured cache budget, with an additional free-space check and temporary output limits.

Offline conversion verifies FFmpeg encoder initialization and insists on GPU-resident frames for strict hardware filter chains. The NVIDIA path uses NVDEC, CUDA scaling or CUVID and NVENC where compatible. Hardware tone mapping can use Vulkan/libplacebo. Cross-API transfers can require bounded host memory. When authorized, unsupported input may be decoded on the CPU and still encoded by NVENC. Compatibility uses bounded FFmpeg threads and lower process priority.

Local media is passed as distinct subprocess arguments to MPV and FFmpeg. The launcher rejects root playback, remote media paths, auto-loading of media-associated scripts/configuration, and nested network protocols. Theme packages are size-limited JSON with an allowlisted schema. Updates accept only the project’s attested portable artifact for the expected release tag and a bounded, validated file layout.

Portable installation keeps versions under XDG data and writes desktop entries atomically. The installer snapshots configuration and launchers before activation. Pending transactions are recovered at the next install, repair or rollback operation. The executable runs as the desktop account. The app does not change authentication, locking or boot configuration.

## Key code

| Module | Responsibility |
| --- | --- |
| `config`, `paths`, `library` | Validation, migration, playlists, scheduling, history and atomic storage. |
| `display`, `mpv`, `playback`, `playback_control` | Monitor discovery, verification, placement, per-session supervision and stop control. |
| `media`, `hardware`, `cache`, `catalog` | Hardware probes, FFmpeg plans, resumable batch handling, cache identity and offline compatibility. |
| `install`, `legacy`, `theme` | Installation, rollback, authenticated release upgrade, and theme package handling. |
| `cli`, `operations`, `gui` | User-facing commands, shared use cases and Tk controls. |

Optional system theme preparation writes native artifacts into a marked staging directory.
Wallpaper playback has its own session endpoint. The screensaver adaptor accepts an X11
window ID only when launched by the native Xfce screensaver or its preferences, embeds its
renderer under that window, and lets Xfce own locking and input.
