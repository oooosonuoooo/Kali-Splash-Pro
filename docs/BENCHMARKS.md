# Performance and hardware verification

## Test system

Measurements were taken on 1–2 December 2026 on Kali Linux Rolling 2026.3, kernel
7.2.15+kali-amd64, with XFCE on X11. The host has a four-core Intel Core
i5-4590T, 15,949 MiB addressable RAM, and an NVIDIA GeForce GTX 1050 Ti with
4,096 MiB VRAM and driver 550.163.01. The root filesystem sits on a 512 GB
SATA SSD and had about 216 GiB free at the start of testing. The primary
display ran at 1920 × 1080, 100 Hz. The second display ran at 1050 × 1680,
75 Hz in portrait orientation. MPV was 0.41.0, and FFmpeg was 9.0.2.

OpenGL 4.6 reported direct rendering from the NVIDIA renderer. Vulkan reported
1.3.277 for the NVIDIA device and also exposed an llvmpipe software device.
Native VA-API and Quick Sync initialization failed on the only available
DRM render node. The CPU contains integrated graphics, but the session
exposed only the discrete GPU. Application hardware discovery selected
`nvdec`, `h264_nvenc`, and the Balanced profile.

| Media exercise | Result on this host |
|---|---|
| H.264 8-bit 4:2:0, HEVC Main/Main 10, and VP9 Profile 0 | CUDA decode and `scale_cuda` produced verified frames |
| AV1 and H.264 4:4:4 | A hardware-only CUDA filter chain rejected both forms |
| H.264 NVENC initialization | Successfully encoded an H.264 test sequence |
| NVDEC → CUDA scaling → H.264 NVENC | Successfully processed an H.264 sequence with GPU-resident frames |

These observations match the codec and chroma distinctions in NVIDIA's
GTX 1050 Ti support matrix. FFmpeg may return success after a hardware
initialization error when the remaining pipeline accepts software frames.
The strict probe included a CUDA-only filter to verify the frame domain.
[NVIDIA codec matrix](https://developer.nvidia.com/video-encode-decode-support-matrix) ·
[NVIDIA FFmpeg guide](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.1/ffmpeg-with-nvidia-gpu/index.html)

## Playback comparison

The baseline is commit `23e4457`. The comparison is the 2.0 implementation
with the Balanced profile and strict hardware verification. Three
interleaved pairs on 2 December replayed the same synthetic six-second H.264
1920 × 1080, 30 fps clip at about 15.5 Mb/s. Each playing window measured
640 × 360, stayed muted, and left keyboard focus with the desktop.
Both versions were measured through their login playback entry points with
separate XDG state, configuration, and cache directories.

| Single-display metric | Baseline | 2.0 |
|---|---:|---:|
| Wall time from launch to exit | 8.416 s | 7.926 s |
| First-frame proxy from launch | 1.673 s | 1.375 s |
| First-frame proxy range | 1.268–1.998 s | 1.146–2.000 s |
| CPU time, app and children | 1.264 s | 1.441 s |
| CPU time as a share of one core over the run | 14.91% | 18.75% |
| Peak sampled tree RSS | 334.6 MiB | 328.8 MiB |
| Peak sampled application processes | 3 | 2 |
| Median sampled logical reads | 28.5 MiB | 30.7 MiB |
| Median sampled physical reads | 0 KiB | 0 KiB |
| Median sampled physical writes | 12 KiB | 32 KiB |
| Whole-GPU activity, before → during | 15% → 21.5% | 15% → 19% |
| Decoder engine activity, before → during | 10% → 16% | 11.5% → 16% |
| Encoder engine activity during playback | 0% | 0% |
| System GPU memory, before → during | 974 → 1,243 MiB | 976 → 1,181 MiB |
| X11 property request round-trip | 6.50 ms | 6.11 ms |
| MPV decoder selected | NVDEC | NVDEC |
| Display and decoder frame drops | 0 | 0 |
| Cache files written by playback | 0 bytes | 0 bytes |
| Known descendants after exit | 0 | 0 |

The observed startup median and peak sampled RSS decreased in this sample.
Version 2.0 used more CPU seconds and logged more physical writes during
the run. The first-frame proxy stayed above one second in every windowed run.
The desktop's GPU-decoded wallpaper and
other active graphics programs remained running throughout. GPU utilization
and VRAM represent the whole card and vary with those programs.

### Two-display stress runs

A separate windowed series on 1 December placed one playback window on each physical display.
The baseline completed all three runs. Version 2.0 completed two and skipped both
windows once when neither MPV instance verified its decoder and renderer within
the four-second startup deadline. The desktop was under variable load, reflected by
X11 round-trip medians between 14.9 and 37.8 ms across the six runs. Each
completed 2.0 run verified NVDEC and its assigned output names on both displays.
The skipped run exited with zero remaining application descendants.

| Both outputs completed | Baseline | 2.0 |
|---|---:|---:|
| Successful trials | 3 of 3 | 2 of 3 |
| Median run time | 11.727 s | 10.804 s |
| Median first-frame proxy across playback windows | 4.326 s | 3.478 s |
| Median process-tree CPU time | 2.473 s | 2.508 s |
| Median peak process-tree RSS | 667.8 MiB | 704.9 MiB |

In a separate 2.0 fullscreen smoke test, the two monitor windows reported
first-frame times of 1.367 s and 1.385 s from their native playback timer.
Both reported zero dropped frames. Escape on one splash window ended both
owned players with no remaining application processes.

The benchmark samples MPV's `playback-restart` event as a first-frame proxy.
CPU seconds come from Linux child process accounting, excluding the X11
test subprocess. RSS sums
the sampled process tree, so the same shared library page can appear in
multiple processes. I/O counters come from sampled process snapshots and
provide lower bounds. X11 round-trip latency tests whether a display request
returns during playback. This measures application execution in an already
running desktop session. [MPV manual](https://mpv.io/manual/stable/)

## Offline optimization

Three runs per policy used a 2-second, 640 × 360, 30 fps VP9 clip. The
original clip occupied 295,979 bytes. The older tool started FFmpeg
with CPU decoding and H.264 NVENC for every non-H.264 file. The 2.0
Balanced profile kept the original VP9 clip because hardware playback
supported it and it matched the requested profile.

| Policy | Actual decision and outputs |
|---|---|
| Baseline default | Transcoded to H.264 NVENC. Median command wall time was 1.233 s and median CPU time was 0.800 s. It wrote a 525,670-byte cached MP4. |
| 2.0 Balanced | Kept the input in all three trials, with zero cache output. The median media inspection itself took 0.150 s. The instrumented cold-profile command took a median 5.056 s including hardware detection. |
| 2.0 Strict with an 850 kb/s bitrate target | Used NVDEC input frames and H.264 NVENC output in all three trials. Each resulting MP4 occupied 262,561 bytes. The media job took a median 10.650 s in this loaded desktop sample, including probing, encoding and output validation. |

The strict transcode used a different bitrate target and a verified playback
check. The harness also substitutes a private MPV binary path, which invalidates
the cached hardware profile. End-to-end timing from these cold-profile
conversion runs includes that extra initialization. The output and chosen
decoder and encoder were verified in the command result.

## Reproducing the measurements

The harness requires Python, MPV, NVIDIA's `nvidia-smi`, and X11's
`xprop`. Use synthetic media and an isolated base directory. Generate the
single-display fixture with FFmpeg.

```sh
ffmpeg -f lavfi -i 'testsrc2=s=1920x1080:r=30' -t 6 -c:v libx264 \
  -preset ultrafast -threads 2 -pix_fmt yuv420p -an -movflags +faststart fixture.mp4
```

Place a configuration in `<sandbox>/config/kali-splash-pro/config.json`
with an absolute fixture path below the display name in `monitors`. Set
`"gpu_mode": "strict"` to require verified hardware for the run. The
instrumentation changes the MPV binary path, so the application will
recompute hardware information when requested during an instrumented job.

```sh
export BENCH_DIR="$(mktemp -d)"
# Populate the isolated config before the play command.
python3 tools/measure_playback.py --home "$BENCH_DIR" --output playback.json \
  -- python3 -m kali_splash play --login --json
```

For the baseline, copy `src/player.py` from the original revision into a
separate checkout or a disposable `src` directory. Place the legacy
`config.json` beside `src`. Use the same harness with
`python3 <baseline>/src/player.py` as the command. The harness adds window
and telemetry options to its own child MPV processes. Its private `xdotool`
shim prevents the legacy guard loop from interacting with unrelated windows.
It records a JSON summary and the application's session output next to it.

## Package checks

Run these commands with `dpkg-deb`, `rpmbuild`, `rpm2cpio`, `cpio`,
and `desktop-file-validate` available.

```sh
python3 tools/build_release.py --rpm
python3 tools/validate_release.py --rpm
```

The validator checks SHA-256 digests, portable archive layout, Debian and
RPM package identity, desktop entries, and each extracted command-line
launcher. It also runs the updater's archive parser and a dry run of the
extracted installer. The release workflow reruns these checks on the tagged
commit before attesting the artifacts and publishing the release.
