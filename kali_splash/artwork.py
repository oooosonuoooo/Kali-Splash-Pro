"""Prepare small premultiplied Tk/MPV raster overlays off the login path."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from .config import state_lock
from .paths import atomic_write, private_directory

WIDTH, HEIGHT = 256, 144
BYTES = WIDTH * HEIGHT * 4
ASSET_ID = re.compile(r"[0-9a-f]{64}\Z")
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def managed_asset(directory: Path, key: str) -> Path | None:
    if not ASSET_ID.fullmatch(key):
        return None
    try:
        if private_directory(directory, create=False):
            path = directory / f"{key}.bgra"
            info = path.lstat()
            if (
                not path.is_symlink()
                and path.is_file()
                and info.st_size == BYTES
                and info.st_uid == os.getuid()
                and not info.st_mode & 0o077
            ):
                return path
    except OSError:
        pass
    return None


def prepare(directory: Path, source: Path) -> str:
    source = source.resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in IMAGE_TYPES:
        raise ValueError("Choose a local PNG, JPEG, BMP or WebP image")
    if source.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("A logo can be up to 8 MiB")
    filters = (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
        f"format=rgba,pad={WIDTH}:{HEIGHT}:ow-iw:0:color=0x00000000,format=bgra"
    )
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-max_pixels",
            "16777216",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            "png_pipe,jpeg_pipe,bmp_pipe,webp_pipe",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-vf",
            filters,
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-c:v",
            "rawvideo",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        capture_output=True,
        check=False,
        timeout=6,
    )
    if result.returncode or len(result.stdout) != BYTES:
        raise ValueError("The image could not be decoded into a small logo")
    pixels = bytearray(result.stdout)
    for offset in range(0, len(pixels), 4):
        alpha = pixels[offset + 3]
        for channel in range(offset, offset + 3):
            pixels[channel] = (pixels[channel] * alpha + 127) // 255
    key = hashlib.sha256(pixels).hexdigest()
    private_directory(directory)
    with state_lock(directory / ".assets.lock"):
        if managed_asset(directory, key) is not None:
            return key
        if sum(1 for path in directory.glob("*.bgra") if path.is_file()) >= 128:
            raise ValueError("The logo library has reached its 128-image limit")
        atomic_write(directory / f"{key}.bgra", bytes(pixels))
    return key
