# Configuration and profiles

| Data | Default location |
| --- | --- |
| Settings | `~/.config/kali-splash-pro/config.json` |
| Desktop entries | `~/.config/autostart/kali-splash-startup.desktop` and `~/.local/share/applications/kali-splash-pro.desktop` |
| Themes and portable versions | `~/.local/share/kali-splash-pro/` |
| Optimized media | `~/.cache/kali-splash-pro/media-v2/` |
| Capability profile, queue, history, logs and backups | `~/.local/state/kali-splash-pro/` |
| Session endpoint and lock | `$XDG_RUNTIME_DIR/kali-splash-pro/` or a private state-directory fallback |

Set the corresponding absolute `XDG_*_HOME` value to override a standard location. The portable CLI points to the active version through a symlink in `~/.local/bin`.

## Playback

The manager writes a bounded schema-version 2 JSON document. Playlists can use absolute filenames or contain missing entries. The fields include `profile`, `gpu_mode`, `allow_software`, `cache_limit_mib`, `concurrency` (1–4), `appearance`, `aspect`, `speed`, `synchronized`, `audio_device`, `overlay`, `playback_history`, `preferred_monitor`, `logo`, `screensaver_video`, `custom`, `monitors`, `library`, and `schedules`.

Under `monitors`, connector names such as `DVI-D-0` identify output-specific playlists. `default` is a primary-display fallback. A playlist has an array of `videos`, a `mode` (`sequential`, `random`, `smart-shuffle`, or `weighted`), and optional `folders` and `recursive`. Display overrides include aspect, size, bitrate, FPS, speed, decoder selection, duration, fades and audio. The `library` maps filenames to favorites, tags, weight, and video recipes.

Settings include control over persisted playback history. Clearing history prevents previous selections being used for repeat avoidance until new playback is recorded. Scheduled rules use local time, match in order and accept `date` in ISO format, optional `from` and `until` times, `weekdays` numbered Monday 0 to Sunday 6, a `profile`, and an optional `monitors` alias map. Overnight rules use the day on which the window began. A named alias playlist can live alongside physical connector assignments.

Optional text overlay tokens are `{username}`, `{hostname}`, `{date}`, `{time}`, `{cpu}`, `{gpu}`, `{ram}`, `{uptime}` and `{status}`. The overlay evaluates them once per playback episode and never starts a separate sampler.

## Built-in profiles

The displayed sizes are ceilings for optimized outputs. The optimizer preserves aspect ratio and avoids unnecessary conversion or upscaling. Video files are muted by default. When audio is enabled, the editor's volume multiplier adjusts linear audio gain for both direct playback and optimized copies that retain audio, up to a 2× maximum. If MPV cannot set a bounded amplification limit, direct playback uses 1× gain and reports the limitation. If MPV cannot set volume, playback stays muted and reports that limitation. A selected device uses MPV's silent fallback when unavailable; if MPV cannot verify that option, playback stays muted.

| Profile | Size | FPS | Target kb/s | Splash limit | Scaling |
| --- | --- | ---: | ---: | ---: | --- |
| Ultra Lightweight | 960 × 540 | 24 | 1,800 | 6 s | Bilinear |
| Performance | 1280 × 720 | 30 | 3,500 | 8 s | Bilinear |
| Balanced | 1920 × 1080 | 30 | 6,000 | 12 s | Bilinear |
| High Quality | 2560 × 1440 | 60 | 10,000 | 18 s | Lanczos |
| Cinematic | 3840 × 2160 | 30 | 16,000 | 25 s | Lanczos |
| Automatic | Hardware-aware recommendation | | | | |
| Custom | User-selected size, bitrate, decoders, encoder, priority, audio and timeout | | | | |

## Themes

Themes use `kali-splash-pro-theme-1` in a local JSON document. Selectable fields are `id`, `name`, `appearance`, validated six-digit palette colors, `overlay`, `profile` and `aspect`. Theme identifiers use lowercase letters, digits, hyphens and underscores. Importing a theme stores it without applying it. Applying it changes both appearance and the explicit splash preferences carried by that theme.

## Media previews and validation

The manager caps its thumbnail memory and checks selected local files on worker threads. The
offline `preflight` command checks stream metadata and records compatibility by file and GPU
identity. Modifying a file or changing the driver invalidates its record. Splash playback can skip
a previously identified incompatible original and use a prepared copy or another candidate.
Preparing a custom logo converts local raster artwork to a bounded overlay before login.
