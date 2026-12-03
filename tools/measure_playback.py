#!/usr/bin/env python3
"""Compare an app's real child processes in a local, non-focus-stealing window."""

import argparse
import csv
import json
import os
import resource
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REAL_MPV = shutil.which("mpv")
GPU_FIELDS = ("gpu_percent", "decoder_percent", "encoder_percent", "used_mib")
PROC_FIELDS = ("rchar", "wchar", "read_bytes", "write_bytes")
MPV_COUNTERS = (
    "frame-drop-count",
    "decoder-frame-drop-count",
    "mistimed-frame-count",
    "vo-delayed-frame-count",
)


def read_processes(root):
    process_table = {}
    queue = [root]
    while queue:
        pid = queue.pop()
        proc = Path("/proc") / str(pid)
        try:
            data = (proc / "stat").read_text().rsplit(")", 1)[1].strip().split()
            queue.extend(
                int(child) for child in (proc / "task" / str(pid) / "children").read_text().split()
            )
            io = dict(row.split(": ", 1) for row in (proc / "io").read_text().splitlines())
        except (OSError, IndexError, ValueError):
            continue
        if data[0] != "Z":
            process_table[pid] = {
                "rss_kib": int(data[21]) * os.sysconf("SC_PAGE_SIZE") // 1024,
                "cpu_ticks": int(data[11]) + int(data[12]),
                **{key: int(io.get(key, 0)) for key in PROC_FIELDS},
            }
    return process_table


def gpu_samples(process, output):
    for row in csv.reader(process.stdout, skipinitialspace=True):
        try:
            values = [float(col.strip()) for col in row]
        except ValueError:
            continue
        output.append((time.monotonic(), dict(zip(GPU_FIELDS, values))))


def summarize(rows, fields):
    if not rows:
        return {}
    return {
        field: {
            "min": min(row[field] for row in rows),
            "median": statistics.median(row[field] for row in rows),
            "max": max(row[field] for row in rows),
        }
        for field in fields
    }


def run(command, work, home):
    home = home.resolve()
    bindir = work / "bin"
    bindir.mkdir()
    shim = bindir / "mpv"
    telemetry = f"--script={HERE / 'benchmark_telemetry.lua'}"
    shim.write_text(f"""#!/usr/bin/env python3
import os
import sys

environment = os.environ.copy()
args = sys.argv[1:]
if any(arg in ("--version", "--list-options", "--hwdec=help") for arg in args):
    os.execve({REAL_MPV!r}, [{REAL_MPV!r}, *args], environment)
environment["KS_BENCH_EVENTS"] += str(os.getpid()) + ".jsonl"
options = ["--no-fullscreen", "--no-ontop", "--geometry=640x360+30+55",
           "--autofit=640x360", "--title=Kali Splash Pro benchmark",
           "--x11-bypass-compositor=no", "--force-window-position=no",
           "--mute=yes", "--focus-on=never", {telemetry!r}]
if "--" in args:
    boundary = args.index("--")
else:
    boundary = len(args) - 1
if not any(arg.startswith(("--screen=", "--screen-name=")) for arg in args[:boundary]):
    for arg in args[:boundary]:
        if arg.startswith("--fs-screen="):
            options.append(arg.replace("--fs-screen=", "--screen=", 1))
        if arg.startswith("--fs-screen-name="):
            options.append(arg.replace("--fs-screen-name=", "--screen-name=", 1))
os.execve({REAL_MPV!r}, [{REAL_MPV!r}, *args[:boundary], *options, *args[boundary:]], environment)
""")
    shim.chmod(0o700)
    xdotool = bindir / "xdotool"
    xdotool.write_text("#!/bin/sh\nprintf '1\\n'\n")
    xdotool.chmod(0o700)
    environment = dict(
        os.environ,
        PATH=f"{bindir}:{os.environ['PATH']}",
        KS_BENCH_EVENTS=str(work / "mpv."),
        PYTHONUNBUFFERED="1",
    )
    # Redirect application-owned XDG writes while retaining host display access.
    for key, leaf in (
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_RUNTIME_DIR", "run"),
        ("TMPDIR", "tmp"),
    ):
        path = home / leaf
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        environment[key] = str(path)

    gpu_data = []
    gpu = subprocess.Popen(
        [
            "nvidia-smi",
            "--query-gpu=utilization.gpu,utilization.decoder,utilization.encoder,memory.used",
            "--format=csv,noheader,nounits",
            "-lms",
            "200",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    collector = threading.Thread(target=gpu_samples, args=(gpu, gpu_data), daemon=True)
    collector.start()
    started = None
    samples = []
    totals = {}
    first_frame = {}
    x11_timing = []
    x11_last = 0.0
    x11_errors = 0
    x11_cpu_seconds = 0.0
    initial_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    try:
        # Capture background activity separately for one second.
        time.sleep(1.2)
        with (work / "app.log").open("w") as log:
            launch_time = time.monotonic()
            process = subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            started = time.monotonic()
            while process.poll() is None and time.monotonic() - started < 40:
                tree = read_processes(process.pid)
                totals.update(tree)
                samples.append(
                    (
                        time.monotonic(),
                        len(tree),
                        sum(values["rss_kib"] for values in tree.values()),
                    )
                )
                now = time.monotonic()
                for mpv_log in work.glob("mpv.*.jsonl"):
                    if (
                        mpv_log.stem not in first_frame
                        and '"playback-restart"' in mpv_log.read_text()
                    ):
                        first_frame[mpv_log.stem] = now
                if now - x11_last >= 1:
                    x11_start_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
                    try:
                        check = subprocess.run(
                            ["xprop", "-root", "_NET_ACTIVE_WINDOW"],
                            capture_output=True,
                            timeout=0.5,
                        )
                        if check.returncode == 0:
                            x11_timing.append((time.monotonic() - now) * 1000)
                        else:
                            x11_errors += 1
                    except (OSError, subprocess.TimeoutExpired):
                        x11_errors += 1
                    x11_end_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
                    x11_cpu_seconds += (
                        x11_end_usage.ru_utime
                        + x11_end_usage.ru_stime
                        - x11_start_usage.ru_utime
                        - x11_start_usage.ru_stime
                    )
                    x11_last = now
                time.sleep(0.05)
            if process.poll() is None:
                os.killpg(process.pid, 15)
                try:
                    process.wait(2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, 9)
                    process.wait()
            ended = time.monotonic()
            final_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        time.sleep(0.8)
        still_alive = [pid for pid in totals if Path(f"/proc/{pid}").exists()]
    finally:
        gpu.terminate()
        gpu.wait()
        collector.join(2)
    event_streams = {}
    for log in work.glob("mpv.*.jsonl"):
        events = [json.loads(line) for line in log.read_text().splitlines()]
        event_streams[log.stem] = {
            "first_frame_proxy_from_launch_ms": (
                round((first_frame[log.stem] - launch_time) * 1000, 1)
                if log.stem in first_frame
                else None
            ),
            "decoder": sorted(
                {item["hwdec-current"] for item in events if item.get("hwdec-current")}
            ),
            "samples": events,
            "max_frame_counters": {
                key: max((item.get(key) or 0 for item in events), default=0) for key in MPV_COUNTERS
            },
        }

    foreground_cpu = (
        final_usage.ru_utime
        + final_usage.ru_stime
        - initial_usage.ru_utime
        - initial_usage.ru_stime
        - x11_cpu_seconds
    )
    cache = home / "cache" / "kali-splash-pro"
    return {
        "returncode": process.returncode,
        "wall_s": round(ended - launch_time, 3),
        "cpu_s": round(foreground_cpu, 3),
        "cpu_percent_one_core": round(foreground_cpu / (ended - launch_time) * 100, 2),
        "max_sampled_tree_RSS_kib": max((sample[2] for sample in samples), default=0),
        "max_sampled_process_count": max((sample[1] for sample in samples), default=0),
        "after_exit_known_processes": len(still_alive),
        "sampled_process_io_lower_bounds": {
            key: sum(value[key] for value in totals.values()) for key in PROC_FIELDS
        },
        "GPU_background": summarize(
            [row for stamp, row in gpu_data if stamp < launch_time], GPU_FIELDS
        ),
        "GPU_during": summarize(
            [row for stamp, row in gpu_data if launch_time <= stamp <= ended], GPU_FIELDS
        ),
        "GPU_after": summarize([row for stamp, row in gpu_data if ended < stamp], GPU_FIELDS),
        "x11_round_trip_ms": {
            "sample_count": len(x11_timing),
            "failures": x11_errors,
            "median": round(statistics.median(x11_timing), 2) if x11_timing else None,
            "max": round(max(x11_timing), 2) if x11_timing else None,
        },
        "cache_payload_bytes": sum(
            path.stat().st_size for path in cache.rglob("*") if path.is_file()
        ),
        "mpv": event_streams,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if REAL_MPV is None or not shutil.which("nvidia-smi") or not shutil.which("xprop"):
        parser.error("this measurement requires mpv, nvidia-smi and xprop")
    if not os.environ.get("DISPLAY"):
        parser.error("launch this measurement from an X11 desktop session")
    command = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if not command:
        parser.error("supply command after --")
    with tempfile.TemporaryDirectory(prefix="ksb-") as temp:
        result = run(command, Path(temp), args.home)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        shutil.copyfile(Path(temp) / "app.log", str(args.output) + ".app.log")


if __name__ == "__main__":
    main()
