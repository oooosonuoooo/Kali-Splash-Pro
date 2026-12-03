"""Small theme documents intentionally contain no commands, assets or paths."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .config import ASPECTS, PROFILE_NAMES, bounded_text, option, read_json, state_lock
from .paths import atomic_write, exclusive_write

THEME_SCHEMA = "kali-splash-pro-theme-1"
THEME_LIMIT = 16 * 1024
THEME_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,59}\Z")
COLORS = re.compile(r"#[0-9a-fA-F]{6}\Z")
PALETTES = {
    "dark": {
        "background": "#121923",
        "surface": "#1b2634",
        "foreground": "#e6edf6",
        "accent": "#8bd3ff",
        "muted": "#a5b6cb",
    },
    "light": {
        "background": "#edf2f7",
        "surface": "#ffffff",
        "foreground": "#1d2731",
        "accent": "#155b88",
        "muted": "#4c6275",
    },
}


def validate(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("schema") != THEME_SCHEMA:
        raise ValueError("Unrecognized Kali Splash Pro theme schema")
    name = data.get("id")
    if not isinstance(name, str) or not THEME_ID.fullmatch(name):
        raise ValueError(
            "Theme identifier must use lowercase letters, digits, hyphens or underscores"
        )
    if name == "default":
        raise ValueError("The default theme is built in")
    appearance = option(data.get("appearance"), ("system", "dark", "light"), "system")
    colors = data.get("colors")
    palette = {}
    if isinstance(colors, dict):
        palette = {
            key: value
            for key, value in colors.items()
            if key in PALETTES["dark"] and isinstance(value, str) and COLORS.fullmatch(value)
        }
    return {
        "schema": THEME_SCHEMA,
        "id": name,
        "name": bounded_text(data.get("name"), 80) or name,
        "appearance": appearance,
        "colors": palette,
        "overlay": bounded_text(data.get("overlay"), 500),
        "profile": option(data.get("profile"), PROFILE_NAMES, "automatic"),
        "aspect": option(data.get("aspect"), ASPECTS, "fit"),
    }


def encode(data: dict[str, Any]) -> bytes:
    return (json.dumps(validate(data), indent=2, ensure_ascii=False) + "\n").encode()


def load_theme(directory: Path, name: str) -> dict[str, Any]:
    if not THEME_ID.fullmatch(name):
        raise ValueError("Invalid theme identifier")
    return validate(read_json(directory / f"{name}.json", THEME_LIMIT))


def list_themes(directory: Path) -> list[str]:
    return sorted(
        entry.stem
        for entry in directory.glob("*.json")
        if entry.stem != "default"
        and THEME_ID.fullmatch(entry.stem)
        and entry.is_file()
        and not entry.is_symlink()
    )


def save_theme(directory: Path, data: dict[str, Any], *, replace: bool) -> bool:
    validated = validate(data)
    destination = directory / f"{validated['id']}.json"
    with state_lock(directory / ".themes.lock"):
        if (destination.is_symlink() or destination.exists()) and not replace:
            return False
        atomic_write(destination, encode(validated))
    return True


def import_theme(directory: Path, source: Path) -> dict[str, Any]:
    theme = validate(read_json(source, THEME_LIMIT))
    destination = directory / f"{theme['id']}.json"
    payload = encode(theme)
    with state_lock(directory / ".themes.lock"):
        if destination.exists() and read_json(destination, THEME_LIMIT) != theme:
            raise FileExistsError(f"A different theme called {theme['id']} is installed")
        atomic_write(destination, payload)
    return theme


def export_theme(directory: Path, name: str, destination: Path, config: dict[str, Any]) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Export destination already exists: {destination}")
    if name == "default":
        data = {
            "schema": THEME_SCHEMA,
            "id": "personal",
            "name": "Personal",
            **{key: config[key] for key in ("appearance", "overlay", "profile", "aspect")},
        }
    else:
        data = load_theme(directory, name)
    exclusive_write(destination, encode(data))


def apply_theme(config: dict[str, Any], directory: Path, name: str) -> dict[str, Any]:
    # Reset the palette while keeping deliberately customized splash behavior.
    if name == "default":
        return {**config, "theme": "default"}
    theme = load_theme(directory, name)
    return {
        **config,
        "theme": theme["id"],
        **{key: theme[key] for key in ("appearance", "overlay", "profile", "aspect")},
    }
