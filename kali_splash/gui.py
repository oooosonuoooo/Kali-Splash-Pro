"""Lightweight Tk desktop manager. All Tk operations stay on the main thread."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk
from typing import Any

from . import __version__, config, library, theme
from .branding import APP_ICON_DATA
from .install import autostart_status, repair_shortcuts, set_autostart
from .paths import Paths, private_directory
from .theme import PALETTES

SECTIONS = (
    "Dashboard",
    "Video Library",
    "Display Manager",
    "Video Editor",
    "GPU Optimization",
    "Cache Manager",
    "Theme Manager",
    "Diagnostics",
    "Personalization",
    "Settings",
)
VIDEO_TYPES = [
    ("Video", " ".join("*" + ending for ending in sorted(config.MEDIA_EXTENSIONS))),
    ("All files", "*"),
]


def _human_size(size: int) -> str:
    return f"{size / (1024 * 1024):,.1f} MiB"


class Manager:
    def __init__(self, root: tk.Tk, paths: Paths):
        self.root, self.paths = root, paths
        self.settings = config.load(paths.config)
        self.current = "Dashboard"
        self.monitor = tk.StringVar(value="default")
        self.status = tk.StringVar()
        self.spinner = tk.StringVar(value="Ready")
        self.optimization_text = tk.StringVar(value="Queue is idle")
        self.name_search = tk.StringVar()
        self.favorites_only = tk.BooleanVar()
        self.order_by = tk.StringVar(value="Playlist order")
        self.recursive = tk.BooleanVar()
        self.mode = tk.StringVar(value="sequential")
        self.selected_files: list[str] = []
        self.edit_source: str | None = None
        self.photo_cache: OrderedDict[str, tuple[tuple[int, int], tk.PhotoImage, Any]] = (
            OrderedDict()
        )
        self.undo_stack: list[dict[str, Any]] = []
        self.redo_stack: list[dict[str, Any]] = []
        self.pending: dict[Future, tuple[Callable[[Any], None], str | None]] = {}
        self.workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ksp-gui")
        self.cancel = threading.Event()
        self.pause = threading.Event()
        self.closing = False
        self.poll_id: str | None = None
        self.preview: subprocess.Popen | None = None
        self.hardware: Any = None
        self.display: Any = None
        self.drag_start: str | None = None
        self.search_id: str | None = None
        self.library_checks: dict[str, str] = {}
        self.library_scan_id = 0
        self.selection_preview_id: str | None = None
        self.palette: dict[str, str] = {}
        root.title("Kali Splash Pro")
        self.app_icon = tk.PhotoImage(master=root, data=APP_ICON_DATA)
        self.app_logo = self.app_icon.subsample(4, 4)
        self.window_icons = (
            self.app_logo,
            self.app_icon.subsample(8, 8),
            self.app_icon.subsample(16, 16),
        )
        root.iconphoto(True, *self.window_icons)
        root.geometry("1060x720")
        root.minsize(820, 580)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Control-s>", lambda event: self.save("Settings saved"))
        root.bind("<Control-z>", lambda event: self.undo())
        root.bind("<Control-y>", lambda event: self.redo())
        root.bind("<Control-o>", lambda event: self.add_files())
        root.bind("<F5>", lambda event: self.refresh(refresh=True))
        root.bind("<Escape>", lambda event: self.stop_preview())
        self.style = ttk.Style(root)
        self.apply_style()
        self.shell = ttk.Frame(root, padding=18)
        self.shell.pack(fill="both", expand=True)
        self.heading = ttk.Frame(self.shell)
        self.heading.pack(fill="x", pady=(0, 18))
        self.logo_label = ttk.Label(self.heading, image=self.app_logo)
        self.logo_label.pack(side="left", padx=(0, 10))
        ttk.Label(self.heading, text="Kali Splash Pro", style="Title.TLabel").pack(side="left")
        ttk.Label(self.heading, text=__version__, style="Muted.TLabel").pack(side="left", padx=14)
        ttk.Button(self.heading, text="Preview", command=self.start_preview).pack(side="right")
        ttk.Button(self.heading, text="Stop splash", command=self.stop_all_playback).pack(
            side="right", padx=6
        )
        area = ttk.Frame(self.shell)
        area.pack(fill="both", expand=True)
        self.navigation = tk.Listbox(
            area,
            width=20,
            exportselection=False,
            activestyle="dotbox",
            borderwidth=0,
            highlightthickness=1,
            font=("TkDefaultFont", 11),
        )
        self._style_list(self.navigation)
        self.navigation.pack(side="left", fill="y", padx=(0, 20))
        for tab in SECTIONS:
            self.navigation.insert("end", tab)
        self.navigation.bind("<<ListboxSelect>>", self._navigate)
        self.workspace = ttk.Frame(area)
        self.workspace.pack(side="left", fill="both", expand=True)
        separator = ttk.Separator(self.shell)
        separator.pack(fill="x", pady=(10, 7))
        footer = ttk.Frame(self.shell)
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=self.status, style="Muted.TLabel").pack(side="left")
        ttk.Label(footer, textvariable=self.spinner, style="Muted.TLabel").pack(side="right")
        self.show("Dashboard")
        self.refresh()

    def apply_style(self) -> None:
        appearance = self.settings["appearance"]
        self.style.theme_use("clam")
        if appearance == "system":
            appearance = self.system_appearance()
        palette = dict(PALETTES[appearance])
        active = self.settings["theme"]
        if active != "default":
            try:
                palette.update(theme.load_theme(self.paths.data / "themes", active)["colors"])
            except (ValueError, OSError):
                pass
        self.palette = palette
        self.root.configure(background=palette["background"])
        self.style.configure(
            ".", background=palette["background"], foreground=palette["foreground"]
        )
        self.style.configure("Title.TLabel", font=("TkDefaultFont", 22, "bold"))
        self.style.configure("Section.TLabel", font=("TkDefaultFont", 17, "bold"))
        self.style.configure("Panel.TFrame", background=palette["surface"])
        self.style.configure("Panel.TLabel", background=palette["surface"])
        self.style.configure("Muted.TLabel", foreground=palette["muted"])
        self.style.configure(
            "TButton", padding=(9, 6), relief="flat", background=palette["surface"]
        )
        self.style.map(
            "TButton",
            background=[("active", palette["accent"])],
            foreground=[("active", palette["background"])],
        )
        self.style.configure(
            "TEntry", fieldbackground=palette["surface"], insertcolor=palette["foreground"]
        )
        self.style.configure(
            "TCombobox", fieldbackground=palette["surface"], arrowcolor=palette["foreground"]
        )
        self.style.map(
            "TCombobox",
            fieldbackground=[("readonly", palette["surface"])],
            foreground=[("readonly", palette["foreground"])],
        )
        self.style.configure(
            "Treeview",
            rowheight=29,
            fieldbackground=palette["surface"],
            background=palette["surface"],
        )
        self.style.configure("Treeview.Heading", padding=5, background=palette["background"])
        self.style.map(
            "Treeview",
            background=[("selected", palette["accent"])],
            foreground=[("selected", palette["background"])],
        )
        if hasattr(self, "navigation"):
            self._style_list(self.navigation)

    def system_appearance(self) -> str:
        configured = os.environ.get("GTK_THEME", "")
        desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        if not configured:
            command = (
                ["xfconf-query", "-c", "xsettings", "-p", "/Net/ThemeName"]
                if "xfce" in desktop
                else ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"]
            )
            try:
                configured = subprocess.run(
                    command, capture_output=True, text=True, timeout=0.35, check=False
                ).stdout
            except (OSError, subprocess.TimeoutExpired):
                pass
        return "dark" if "dark" in configured.lower() else "light"

    def _style_list(self, widget: tk.Listbox) -> None:
        widget.configure(
            background=self.palette["surface"],
            foreground=self.palette["foreground"],
            selectbackground=self.palette["accent"],
            selectforeground=self.palette["background"],
            highlightbackground=self.palette["surface"],
            highlightcolor=self.palette["accent"],
        )

    def _navigate(self, event: tk.Event) -> None:
        selection = event.widget.curselection()
        if selection:
            self.show(SECTIONS[selection[0]])

    def show(self, target: str | None = None) -> None:
        self.current = target or self.current
        self.navigation.selection_clear(0, "end")
        self.navigation.selection_set(SECTIONS.index(self.current))
        for widget in self.workspace.winfo_children():
            widget.destroy()
        ttk.Label(self.workspace, text=self.current, style="Section.TLabel").pack(
            anchor="w", pady=(0, 12)
        )
        render = (
            self.dashboard,
            self.video_library,
            self.display_manager,
            self.editor,
            self.optimizer,
            self.cache_manager,
            self.theme_manager,
            self.diagnostics,
            self.personalization,
            self.general_settings,
        )
        render[SECTIONS.index(self.current)]()

    def task(
        self,
        action: Callable[[], Any],
        done: Callable[[Any], None],
        *,
        section: str | None = None,
        notice: str = "Working…",
    ) -> None:
        if self.closing:
            return
        self.spinner.set(notice)
        self.pending[self.workers.submit(action)] = (done, section)
        if self.poll_id is None:
            self.poll_id = self.root.after(80, self._poll)

    def _poll(self) -> None:
        self.poll_id = None
        for task, (callback, section) in list(self.pending.items()):
            if task.done():
                del self.pending[task]
                if self.closing:
                    continue
                try:
                    result = task.result()
                    if section is None or section == self.current:
                        callback(result)
                except Exception as exc:
                    self.status.set(str(exc))
                    messagebox.showerror("Kali Splash Pro", str(exc), parent=self.root)
        if self.pending:
            self.poll_id = self.root.after(80, self._poll)
        elif self.closing:
            self.destroy_window()
        else:
            self.spinner.set("Ready")

    def refresh(self, refresh: bool = False) -> None:
        from .display import detect_displays
        from .hardware import detect_hardware

        def update(result: tuple[Any, Any]) -> None:
            self.display, self.hardware = result
            if self.current in ("Dashboard", "Display Manager", "Diagnostics", "GPU Optimization"):
                self.show()

        self.task(
            lambda: (
                detect_displays(timeout=2),
                detect_hardware(self.paths.state, refresh=refresh),
            ),
            update,
            notice="Checking displays and GPU…",
        )

    def save(self, notice: str) -> None:
        try:
            config.save(self.paths.config, self.settings)
            self.status.set(notice)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Settings could not be saved", str(exc), parent=self.root)

    def snapshot(self) -> None:
        self.undo_stack.append(copy.deepcopy(self.settings))
        del self.undo_stack[:-25]
        self.redo_stack.clear()

    def undo(self) -> None:
        if self.undo_stack:
            self.redo_stack.append(copy.deepcopy(self.settings))
            self.settings = self.undo_stack.pop()
            self.save("Change undone")
            self.show()

    def redo(self) -> None:
        if self.redo_stack:
            self.undo_stack.append(copy.deepcopy(self.settings))
            self.settings = self.redo_stack.pop()
            self.save("Change restored")
            self.show()

    def names(self) -> list[str]:
        detected = [item.name for item in self.display.monitors] if self.display else []
        return list(dict.fromkeys(["default", *detected, *self.settings["monitors"]]))

    def current_playlist(self) -> dict[str, Any]:
        return self.settings["monitors"].get(self.monitor.get(), config.playlist({}))

    def _write_playlist(self, values: dict[str, Any]) -> None:
        self.settings["monitors"][self.monitor.get()] = values

    def toolbar(self, parent: tk.Misc | None = None) -> ttk.Frame:
        row = ttk.Frame(parent or self.workspace)
        row.pack(fill="x", pady=(0, 9))
        return row

    def controls(self, parent: tk.Misc, *controls: tuple[str, Callable[[], None]]) -> None:
        for name, callback in controls:
            ttk.Button(parent, text=name, command=callback).pack(side="left", padx=(0, 7))

    def fields(self, rows: list[tuple[str, str]], parent: tk.Misc | None = None) -> None:
        body = ttk.Frame(parent or self.workspace)
        body.pack(fill="x", pady=(0, 8))
        body.columnconfigure(1, weight=1)
        for index, (label, value) in enumerate(rows):
            ttk.Label(body, text=label, style="Muted.TLabel").grid(
                row=index, column=0, sticky="nw", padx=(0, 15), pady=5
            )
            ttk.Label(body, text=value, wraplength=510, justify="left").grid(
                row=index, column=1, sticky="nw", pady=5
            )

    def table(
        self,
        headings: list[tuple[str, int]],
        *,
        selectmode: str = "extended",
        parent: tk.Misc | None = None,
    ) -> ttk.Treeview:
        stage = ttk.Frame(parent or self.workspace)
        stage.pack(fill="both", expand=True, pady=(0, 9))
        ids = [name for name, _ in headings]
        table = ttk.Treeview(stage, columns=ids, show="headings", selectmode=selectmode)
        for name, width in headings:
            table.heading(name, text=name)
            table.column(name, width=width, minwidth=55, stretch=name == ids[0])
        scrollbar = ttk.Scrollbar(stage, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scrollbar.set)
        table.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        return table

    def dashboard(self) -> None:
        from .cache import VideoCache
        from .operations import effective_mode

        info = autostart_status(self.paths)
        profile = config.profile_for(
            self.settings, getattr(self.hardware, "recommended_profile", "balanced")
        )
        videos = sum(len(item["videos"]) for item in self.settings["monitors"].values())
        dashboard = ttk.Frame(self.workspace)
        dashboard.pack(fill="x")
        metrics = ttk.Frame(dashboard)
        metrics.pack(side="left", fill="both", expand=True)
        card = ttk.Frame(dashboard, style="Panel.TFrame", padding=(10, 11))
        card.pack(side="right", fill="both", padx=(12, 0))
        ttk.Label(
            card, text="Current splash", style="Panel.TLabel", font=("TkDefaultFont", 11, "bold")
        ).pack(anchor="w", pady=(0, 7))
        splash_image = ttk.Label(
            card, text="No local video available", style="Panel.TLabel", width=23, anchor="center"
        )
        splash_image.pack(fill="x", pady=(0, 5))
        splash_title = ttk.Label(card, style="Panel.TLabel", width=23, wraplength=160)
        splash_title.pack(fill="x")
        if self.hardware and self.display:
            preferred = self.display.find(
                self.settings.get("preferred_monitor")
            ) or self.display.find(None)
            assigned = self.settings["monitors"]
            playlist = assigned.get(
                preferred.name if preferred else "", assigned.get("default", {})
            )
            names = [
                *playlist.get("videos", ()),
                *(name for item in assigned.values() for name in item["videos"]),
            ]
            source = next((name for name in names[:16] if config.available_media(name)), None)
            if source:
                splash_image.configure(text="Loading preview…")
                splash_title.configure(text=Path(source).name)
                self.load_thumbnail(source, splash_image, section="Dashboard")
        self.fields(
            [
                ("Startup", "Enabled" if info["enabled"] else "Disabled"),
                (
                    "Playback policy",
                    f"{effective_mode(self.settings, self.hardware).capitalize()} GPU",
                ),
                ("Profile", profile["name"].replace("-", " ").title()),
                ("Video assignments", str(videos)),
                ("Displays", str(len(self.display.monitors)) if self.display else "Checking"),
                (
                    "GPU",
                    (
                        self.hardware.nvidia_model
                        or self.hardware.opengl
                        or "No verified graphics device"
                    )
                    if self.hardware
                    else "Checking",
                ),
                (
                    "Decoder / encoder",
                    f"{self.hardware.decoder or 'Unavailable'} / "
                    f"{self.hardware.encoder or 'Unavailable'}"
                    if self.hardware
                    else "Checking",
                ),
            ],
            parent=metrics,
        )
        row = self.toolbar()
        self.controls(
            row,
            (
                "Disable startup" if info["enabled"] else "Enable startup",
                lambda: self.toggle_startup(not info["enabled"]),
            ),
            ("Play splash", lambda: self.start_preview(fullscreen=True)),
            ("Refresh", self.refresh),
        )
        summary = ttk.Label(self.workspace, text="", style="Muted.TLabel")
        summary.pack(anchor="w", pady=(12, 4))

        def update_cache(result: dict[str, Any]) -> None:
            if summary.winfo_exists():
                summary.configure(
                    text=f"Cache: {_human_size(result['bytes'])} of "
                    f"{_human_size(result['limit_bytes'])}"
                )

        self.task(
            lambda: VideoCache(
                self.paths.cache, int(self.settings["cache_limit_mib"]) * 1048576
            ).info(),
            update_cache,
            section="Dashboard",
        )

    def choose_monitor(self, row: ttk.Frame) -> None:
        ttk.Label(row, text="Display playlist").pack(side="left", padx=(0, 6))
        choice = ttk.Combobox(
            row, textvariable=self.monitor, values=self.names(), state="readonly", width=17
        )
        choice.pack(side="left", padx=(0, 9))
        choice.bind("<<ComboboxSelected>>", lambda event: self.show())

    def video_library(self) -> None:
        row = self.toolbar()
        self.choose_monitor(row)
        self.mode.set(self.current_playlist()["mode"])
        mode = ttk.Combobox(
            row, textvariable=self.mode, values=config.PLAYLIST_MODES, state="readonly", width=15
        )
        mode.pack(side="left", padx=(0, 8))
        mode.bind("<<ComboboxSelected>>", lambda event: self.set_mode())
        ttk.Checkbutton(
            row, text="Favorites", variable=self.favorites_only, command=self.load_library
        ).pack(side="right")
        row = self.toolbar()
        self.controls(
            row,
            ("Add files…", self.add_files),
            ("Import folder…", self.add_folder),
            ("Rescan", self.sync_folders),
            ("Remove", self.remove_files),
            ("Undo", self.undo),
            ("Redo", self.redo),
        )
        row = self.toolbar()
        ttk.Label(row, text="Search").pack(side="left")
        search = ttk.Entry(row, textvariable=self.name_search)
        search.pack(side="left", fill="x", expand=True, padx=(7, 9))
        search.bind("<KeyRelease>", self.queue_search)
        sort = ttk.Combobox(
            row,
            textvariable=self.order_by,
            values=("Playlist order", "Filename", "Status"),
            state="readonly",
            width=15,
        )
        sort.pack(side="left")
        sort.bind("<<ComboboxSelected>>", lambda event: self.load_library())
        body = ttk.Frame(self.workspace)
        body.pack(fill="both", expand=True)
        synopsis = ttk.Frame(body, style="Panel.TFrame", padding=9)
        synopsis.pack(side="right", fill="y", padx=(8, 0))
        self.selected_thumbnail = ttk.Label(
            synopsis, text="Select a video", width=19, style="Panel.TLabel", anchor="center"
        )
        self.selected_thumbnail.pack(fill="x", pady=(2, 8))
        self.selected_metadata = ttk.Label(synopsis, width=19, wraplength=128, style="Panel.TLabel")
        self.selected_metadata.pack(anchor="w")
        self.tree = self.table([("Video", 220), ("Status", 82), ("Tags", 132)], parent=body)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-Button-1>", lambda event: self.preview_selection())
        self.tree.bind("<Delete>", lambda event: self.remove_files())
        self.tree.bind("<ButtonPress-1>", self.start_drag, add=True)
        self.tree.bind("<ButtonRelease-1>", self.end_drag, add=True)
        self.register_external_drop()
        row = self.toolbar()
        self.controls(
            row,
            ("Preview", self.preview_selection),
            ("Edit", self.open_editor),
            ("Favorite / tags…", self.annotate),
            ("Details", self.inspect_media),
            ("Move up", lambda: self.move_video(-1)),
            ("Move down", lambda: self.move_video(1)),
        )
        row = self.toolbar()
        self.controls(
            row,
            ("Import playlist…", self.playlist_import),
            ("Export playlist…", self.playlist_export),
            ("New playlist…", self.new_playlist),
        )
        self.recursive.set(self.current_playlist()["recursive"])
        ttk.Checkbutton(
            row, text="Scan subfolders", variable=self.recursive, command=self.set_recursive
        ).pack(side="left")
        self.load_library()

    def load_library(self) -> None:
        if self.current != "Video Library" or not self.tree.winfo_exists():
            return
        items = self.current_playlist()["videos"]
        favorites = self.favorites_only.get()
        query = self.name_search.get().casefold()
        matches = []
        for name in items:
            annotation = self.settings["library"].get(name, {})
            tags = ", ".join(annotation.get("tags", []))
            if (query and query not in f"{name} {tags}".casefold()) or (
                favorites and not annotation.get("favorite")
            ):
                continue
            matches.append((name, self.library_checks.get(name, "Checking"), tags))
        order = self.order_by.get()
        if order == "Filename":
            matches.sort(key=lambda item: Path(item[0]).name.casefold())
        elif order == "Status":
            matches.sort(key=lambda item: (item[1] != "Missing", Path(item[0]).name.casefold()))
        self.tree.delete(*self.tree.get_children())
        self.visible_rows = {}
        for index, (name, available, tags) in enumerate(matches[:3000]):
            key = str(index)
            self.visible_rows[key] = name
            self.tree.insert("", "end", iid=key, values=(Path(name).name, available, tags))
        self.status.set(
            f"{len(matches):,} shown in search · {len(items):,} in playlist"
            + (" · showing first 3,000 rows" if len(matches) > 3000 else "")
        )
        unchecked = [name for name, status, _ in matches[:3000] if status == "Checking"]
        if unchecked:
            self.library_scan_id += 1
            ticket = self.library_scan_id

            def present(data: dict[str, str]) -> None:
                self.library_checks.update(data)
                if ticket == self.library_scan_id and self.tree.winfo_exists():
                    for key, path in self.visible_rows.items():
                        if path in data and self.tree.exists(key):
                            self.tree.set(key, "Status", data[path])

            def check() -> dict[str, str]:
                return {
                    name: "Available" if config.available_media(name) is not None else "Missing"
                    for name in unchecked
                }

            self.task(check, present, section="Video Library", notice="Checking media paths…")

    def queue_search(self, _event: tk.Event) -> None:
        if self.search_id is not None:
            self.root.after_cancel(self.search_id)

        def update() -> None:
            self.search_id = None
            self.load_library()

        self.search_id = self.root.after(180, update)

    def register_external_drop(self) -> bool:
        # TkDND is an optional Tcl extension, loaded only by the library view.
        widget = self.tree
        try:
            self.load_tkdnd(widget)
            widget.tk.call("tkdnd::drop_target", "register", str(widget), "DND_Files")
            handler = widget.register(self.accept_drop)
            widget.tk.call("bind", str(widget), "<<Drop:DND_Files>>", f"{handler} %D")
        except tk.TclError:
            return False
        return True

    def load_tkdnd(self, widget: ttk.Treeview) -> None:
        try:
            widget.tk.call("package", "require", "tkdnd")
            return
        except tk.TclError:
            try:
                directory = private_directory(self.paths.data / "tcl", create=False)
            except OSError as exc:
                raise tk.TclError("TkDND is unavailable") from exc
        before = widget.tk.call("set", "auto_path")
        try:
            widget.tk.call("lappend", "auto_path", str(directory))
            widget.tk.call("package", "require", "tkdnd")
        finally:
            widget.tk.call("set", "auto_path", before)

    def accept_drop(self, payload: str) -> str:
        try:
            targets = self.tree.tk.splitlist(payload)
        except tk.TclError:
            return "refuse_drop"
        filenames = []
        for target in targets[:3000]:
            try:
                name = config.media_path(target)
            except (ValueError, RuntimeError):
                continue
            if Path(name).suffix.lower() in config.MEDIA_EXTENSIONS:
                filenames.append(name)
        if not filenames:
            return "refuse_drop"
        self.add(filenames)
        return "copy"

    def new_playlist(self) -> None:
        name = simpledialog.askstring("New playlist", "Playlist name", parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name or name != config.bounded_text(name, 120):
            messagebox.showerror(
                "Playlist names", "Enter a name of up to 120 characters.", parent=self.root
            )
            return
        if name not in self.settings["monitors"]:
            self.snapshot()
            self.settings["monitors"][name] = config.playlist({})
            self.save("Playlist created")
        self.monitor.set(name)
        self.show()

    def on_select(self, event: tk.Event | None = None) -> None:
        self.selected_files = [
            self.visible_rows[item] for item in self.tree.selection() if item in self.visible_rows
        ]
        if self.selection_preview_id is not None:
            self.root.after_cancel(self.selection_preview_id)
        self.selection_preview_id = self.root.after(220, self.preview_library_row)

    def preview_library_row(self) -> None:
        self.selection_preview_id = None
        if self.current != "Video Library" or not self.selected_thumbnail.winfo_exists():
            return
        source = self.selected_files[0] if len(self.selected_files) == 1 else None
        if source is None or self.library_checks.get(source) == "Missing":
            self.selected_thumbnail.configure(image="", text="Select an available video")
            self.selected_metadata.configure(text="")
            return
        self.selected_thumbnail.configure(image="", text="Loading…")
        self.selected_metadata.configure(text=Path(source).name)

        def details(info: Any) -> None:
            if self.selected_files == [source]:
                self.selected_metadata.configure(
                    text=f"{Path(source).name}\n{info.codec} · "
                    f"{info.width} × {info.height}\n{info.fps:g} fps"
                )

        self.load_thumbnail(
            source,
            self.selected_thumbnail,
            section="Video Library",
            metadata=details,
            current=lambda: self.selected_files == [source],
        )

    def set_mode(self) -> None:
        self.snapshot()
        self._write_playlist({**self.current_playlist(), "mode": self.mode.get()})
        self.save("Playback order saved")

    def set_recursive(self) -> None:
        self.snapshot()
        self._write_playlist({**self.current_playlist(), "recursive": self.recursive.get()})
        self.save("Folder scan setting saved")

    def add(
        self, filenames: list[str], folder: str | None = None, monitor: str | None = None
    ) -> None:
        monitor = monitor or self.monitor.get()
        previous = self.settings["monitors"].get(monitor, config.playlist({}))
        updated = dict.fromkeys(previous["videos"])
        try:
            updated.update(dict.fromkeys(config.media_path(filename) for filename in filenames))
        except (RuntimeError, ValueError) as exc:
            messagebox.showerror("Import failed", str(exc), parent=self.root)
            return
        added = len(updated) - len(previous["videos"])
        self.snapshot()
        folders = list(dict.fromkeys([*previous["folders"], *([folder] if folder else [])]))
        self.settings["monitors"][monitor] = {
            **previous,
            "videos": list(updated),
            "folders": folders,
        }
        for filename in filenames:
            self.library_checks.pop(filename, None)
        self.load_library()
        self.save(f"Added {added} video{'s' if added != 1 else ''} to {monitor}")

    def add_files(self) -> None:
        filenames = filedialog.askopenfilenames(parent=self.root, filetypes=VIDEO_TYPES)
        if filenames:
            self.add(list(filenames))

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, mustexist=True)
        if folder:
            monitor = self.monitor.get()
            recursive = self.current_playlist()["recursive"]
            self.task(
                lambda: library.scan(Path(folder), recursive, self.cancel),
                lambda files: self.add(files, folder, monitor),
                notice="Scanning folder…",
            )

    def sync_folders(self) -> None:
        selected = self.current_playlist()
        monitor = self.monitor.get()

        def rescan() -> list[str]:
            found = []
            for folder in selected["folders"]:
                found.extend(library.scan(Path(folder), selected["recursive"], self.cancel))
            return found

        self.task(
            rescan, lambda files: self.add(files, monitor=monitor), notice="Rescanning folders…"
        )

    def remove_files(self) -> None:
        selected = set(self.selected_files)
        if selected:
            self.snapshot()
            entry = self.current_playlist()
            self._write_playlist(
                {**entry, "videos": [item for item in entry["videos"] if item not in selected]}
            )
            self.selected_files = []
            self.load_library()
            self.save("Removed selected entries from this playlist")

    def start_drag(self, event: tk.Event) -> None:
        self.drag_start = self.visible_rows.get(self.tree.identify_row(event.y))

    def end_drag(self, event: tk.Event) -> None:
        dest = self.visible_rows.get(self.tree.identify_row(event.y))
        if (
            dest
            and self.drag_start
            and dest != self.drag_start
            and self.order_by.get() == "Playlist order"
        ):
            values = list(self.current_playlist()["videos"])
            index = values.index(dest)
            values.remove(self.drag_start)
            values.insert(index, self.drag_start)
            self.reorder(values)
        self.drag_start = None

    def move_video(self, step: int) -> None:
        if len(self.selected_files) != 1:
            return
        values = list(self.current_playlist()["videos"])
        selected = self.selected_files[0]
        if selected in values:
            source = values.index(selected)
            dest = source + step
            if 0 <= dest < len(values):
                values[source], values[dest] = values[dest], values[source]
                self.reorder(values)
                for key, path in self.visible_rows.items():
                    if path == selected:
                        self.tree.selection_set(key)
                        self.tree.see(key)

    def reorder(self, values: list[str]) -> None:
        self.snapshot()
        self._write_playlist({**self.current_playlist(), "videos": values})
        self.load_library()
        self.save("Playlist order saved")

    def _cli(self, action: str) -> list[str]:
        try:
            from .install import launch_path

            return [str(launch_path(self.paths)), action]
        except ValueError:
            return [sys.executable, "-m", "kali_splash", action]

    def start_preview(self, *, file: str | None = None, fullscreen: bool = False) -> None:
        self.stop_preview()
        command = self._cli("play" if fullscreen and not file else "preview")
        if fullscreen and file:
            command.append("--fullscreen")
        if not fullscreen or file:
            if self.monitor.get() != "default":
                command += ["--monitor", self.monitor.get()]
        if file:
            command += ["--", file]
        try:
            process = subprocess.Popen(
                [*command], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
        except OSError as exc:
            self.status.set(str(exc))
            return
        self.preview = process

        def finished(result: tuple[str, str]) -> None:
            if self.preview is process:
                self.preview = None
                self.status.set(
                    "Playback finished"
                    if process.returncode == 0
                    else (result[1] or result[0] or "Playback stopped").strip().splitlines()[0]
                )

        self.task(process.communicate, finished, notice="Playing…")

    def stop_preview(self) -> None:
        old, self.preview = self.preview, None
        if old is not None and old.poll() is None:
            old.terminate()

    def stop_all_playback(self) -> None:
        from .playback import stop

        self.stop_preview()
        self.task(
            lambda: stop(self.paths.runtime()),
            lambda stopped: self.status.set("Stop requested" if stopped else "No active splash"),
        )

    def preview_selection(self) -> None:
        if self.selected_files:
            self.start_preview(file=self.selected_files[0])

    def annotate(self) -> None:
        selected = self.selected_files[:]
        if not selected:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Video annotations")
        dialog.transient(self.root)
        body = ttk.Frame(dialog, padding=15)
        body.pack(fill="both", expand=True)
        current = self.settings["library"].get(selected[0], {})
        favorite = tk.BooleanVar(value=current.get("favorite", False))
        tags = tk.StringVar(value=", ".join(current.get("tags", [])))
        weight = tk.StringVar(value=current.get("weight", 1))
        ttk.Checkbutton(body, text=f"Favorite · {len(selected)} selected", variable=favorite).pack(
            anchor="w"
        )
        self._entry(body, "Tags (comma-separated)", tags)
        self._entry(body, "Shuffle weight", weight)

        def apply() -> None:
            try:
                value = float(weight.get())
                if not 0.01 <= value <= 100:
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Invalid weight", "Enter a weight between 0.01 and 100.", parent=dialog
                )
                return
            self.snapshot()
            for name in selected:
                self.settings["library"][name] = {
                    **self.settings["library"].get(name, {}),
                    "favorite": favorite.get(),
                    "tags": [tag.strip() for tag in tags.get().split(",") if tag.strip()],
                    "weight": value,
                }
            self.save("Annotations saved")
            dialog.destroy()
            self.load_library()

        ttk.Button(body, text="Save annotations", command=apply).pack(pady=(8, 0), anchor="e")

    def inspect_media(self) -> None:
        from .media import compatibility, probe_media

        if not self.selected_files:
            return
        source = self.selected_files[0]

        def inspected(info: Any) -> None:
            compat = compatibility(info, self.hardware) if self.hardware else "GPU probe is pending"
            messagebox.showinfo(
                Path(source).name,
                f"{info.codec} / {info.profile} / {info.pixel_format}\n"
                f"{info.width} × {info.height} · {info.fps:g} fps · {info.duration:.2f}s\n"
                f"{info.bitrate / 1000:.0f} kb/s · "
                f"{'Audio' if info.has_audio else 'Silent'}\n\n"
                f"{compat or 'Hardware decode candidate. Preview verifies the decoder.'}",
                parent=self.root,
            )

        self.task(lambda: probe_media(source), inspected, notice="Reading video metadata…")

    def playlist_import(self) -> None:
        file = filedialog.askopenfilename(parent=self.root, filetypes=[("Playlist JSON", "*.json")])
        if file:
            try:
                raw = config.read_json(Path(file))
                if not isinstance(raw, (dict, list)) or (
                    isinstance(raw, dict) and "videos" not in raw
                ):
                    raise ValueError("A playlist must contain a video list")
                value = config.playlist(raw, Path(file).parent)
                self.snapshot()
                self._write_playlist(value)
                self.save("Playlist imported")
                self.show()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Import failed", str(exc), parent=self.root)

    def playlist_export(self) -> None:
        from .paths import exclusive_write

        file = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".json", filetypes=[("Playlist JSON", "*.json")]
        )
        if file:
            try:
                exclusive_write(
                    Path(file),
                    (
                        json.dumps(self.current_playlist(), ensure_ascii=False, indent=2) + "\n"
                    ).encode(),
                )
                self.status.set("Playlist exported")
            except OSError as exc:
                messagebox.showerror("Export failed", str(exc), parent=self.root)

    def display_manager(self) -> None:
        row = self.toolbar()
        self.choose_monitor(row)
        self.controls(
            row,
            ("Refresh displays", self.refresh),
            ("Open playlist", lambda: self.show("Video Library")),
            ("Playback settings…", self.monitor_settings),
        )
        hint = self.display.detail if self.display else "Detecting connected displays…"
        ttk.Label(self.workspace, text=hint, style="Muted.TLabel", wraplength=580).pack(
            anchor="w", pady=(0, 10)
        )
        if not self.display or not self.display.monitors:
            return
        canvas = tk.Canvas(
            self.workspace, highlightthickness=0, height=215, background=self.palette["surface"]
        )
        canvas.pack(fill="x", pady=(0, 14))
        monitors = self.display.monitors

        def draw(event: tk.Event) -> None:
            canvas.delete("all")
            left = min(item.x for item in monitors)
            top = min(item.y for item in monitors)
            width = max(item.x + item.width for item in monitors) - left
            height = max(item.y + item.height for item in monitors) - top
            scale = min((event.width - 42) / max(width, 1), 175 / max(height, 1))
            for item in monitors:
                x, y = 21 + (item.x - left) * scale, 20 + (item.y - top) * scale
                w, h = item.width * scale, item.height * scale
                selected = item.name == self.monitor.get()
                tag = f"monitor-{item.name}"
                canvas.create_rectangle(
                    x,
                    y,
                    x + w - 3,
                    y + h - 3,
                    tags=tag,
                    outline=self.palette["accent"] if selected else self.palette["muted"],
                    width=2,
                )
                canvas.create_text(
                    x + w / 2, y + h / 2, text=item.name, tags=tag, fill=self.palette["foreground"]
                )
                canvas.tag_bind(
                    tag, "<Button-1>", lambda _, name=item.name: self.select_monitor(name)
                )

        canvas.bind("<Configure>", draw)
        output_actions = self.toolbar()
        self.controls(
            output_actions,
            ("Prefer selected output", self.set_primary_preference),
            ("System display settings…", self.desktop_display_settings),
        )
        if self.settings.get("preferred_monitor"):
            ttk.Label(
                self.workspace,
                text="Preferred splash output · " + self.settings["preferred_monitor"],
                style="Muted.TLabel",
            ).pack(anchor="w")
        self.fields(
            [
                (
                    item.name + (" (primary)" if item.primary else ""),
                    f"{item.width} × {item.height} · "
                    f"{f'{item.refresh:g} Hz' if item.refresh else 'refresh unavailable'} · "
                    f"{item.rotation or 'normal'} · "
                    f"{len(self.settings['monitors'].get(item.name, {}).get('videos', []))} videos",
                )
                for item in monitors
            ]
        )

    def set_primary_preference(self) -> None:
        monitor = self.monitor.get()
        self.snapshot()
        self.settings["preferred_monitor"] = monitor if monitor != "default" else ""
        self.save("Preferred splash output saved")
        self.show()

    def desktop_display_settings(self) -> None:
        desktop = self.display.backend if self.display else ""
        desktops = self.hardware.desktop.lower() if self.hardware else ""
        names = {
            "xfce": ("xfce4-display-settings",),
            "kde": ("kcmshell6", "kcm_kscreen"),
            "gnome": ("gnome-control-center", "display"),
            "cinnamon": ("cinnamon-settings", "display"),
            "mate": ("mate-display-properties",),
            "lxqt": ("lxqt-config-monitor",),
        }
        command = next((names[name] for name in names if name in desktops), ())
        if desktop and command and shutil.which(command[0]):
            try:
                subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return
            except OSError as exc:
                self.status.set(str(exc))
                return
        self.status.set("Open your desktop’s display settings to change primary output or rotation")

    def select_monitor(self, name: str) -> None:
        self.monitor.set(name)
        self.show()

    def monitor_settings(self) -> None:
        selected = self.current_playlist()
        dlg, body = self._dialog(f"Playback settings · {self.monitor.get()}")
        text_fields = {
            "width": "Optimization width",
            "height": "Optimization height",
            "fps": "Frame rate",
            "bitrate_kbps": "Bitrate (kb/s)",
            "timeout": "Playback limit (s)",
            "speed": "Playback speed",
            "fade_in": "Fade in (s)",
            "fade_out": "Fade out (s)",
        }
        values = {name: tk.StringVar(value=selected.get(name, "")) for name in text_fields}
        for name, label in text_fields.items():
            self._entry(body, label, values[name])
        aspect = self._choice(
            body, "Aspect", ("Use profile", *config.ASPECTS), selected.get("aspect", "Use profile")
        )
        audio = self._choice(
            body,
            "Audio",
            ("Use profile", "Enabled", "Muted"),
            ("Enabled" if selected["audio"] else "Muted") if "audio" in selected else "Use profile",
        )
        decoder = self._choice(
            body,
            "Decoder",
            ("Use profile", *config.DECODERS),
            selected.get("decoder", "Use profile"),
        )

        def apply() -> None:
            try:
                fresh = {
                    key: value
                    for key, value in selected.items()
                    if key not in (*text_fields, "aspect", "audio", "decoder")
                }
                for name, variable in values.items():
                    if variable.get().strip():
                        fresh[name] = float(variable.get())
                for name, variable in (("aspect", aspect), ("decoder", decoder), ("audio", audio)):
                    if variable.get() != "Use profile":
                        fresh[name] = (
                            variable.get() == "Enabled" if name == "audio" else variable.get()
                        )
                self.snapshot()
                self._write_playlist(config.playlist(fresh))
                self.save("Display playback settings saved")
                dlg.destroy()
                self.show()
            except ValueError as exc:
                messagebox.showerror("Invalid setting", str(exc), parent=dlg)

        ttk.Button(body, text="Save display settings", command=apply).pack(anchor="e", pady=(8, 0))

    def _dialog(self, title: str) -> tuple[tk.Toplevel, ttk.Frame]:
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.transient(self.root)
        body = ttk.Frame(dlg, padding=16)
        body.pack(fill="both", expand=True)
        return dlg, body

    def _entry(
        self, parent: tk.Misc, label: str, variable: tk.Variable, *, width: int = 20
    ) -> ttk.Entry:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label, width=25).pack(side="left", padx=(0, 6))
        widget = ttk.Entry(row, textvariable=variable, width=width)
        widget.pack(side="left", expand=True, fill="x")
        return widget

    def _choice(
        self, parent: tk.Misc, label: str, choices: tuple[str, ...], current: str
    ) -> tk.StringVar:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        value = tk.StringVar(value=current)
        ttk.Label(row, text=label, width=25).pack(side="left", padx=(0, 6))
        name = ttk.Combobox(row, textvariable=value, values=choices, state="readonly")
        name.pack(side="left", expand=True, fill="x")
        return value

    def open_editor(self) -> None:
        if self.selected_files:
            self.edit_source = self.selected_files[0]
        self.show("Video Editor")

    def editor(self) -> None:
        row = self.toolbar()
        self.controls(row, ("Choose video…", self.choose_edit_source))
        if not self.edit_source:
            return
        source = self.edit_source
        ttk.Label(self.workspace, text=Path(source).name, wraplength=500).pack(
            anchor="w", pady=(0, 6)
        )
        previous = self.settings["library"].get(source, {}).get("edits", {})
        skim = ttk.Frame(self.workspace)
        skim.pack(fill="x", pady=(0, 7))
        picture = ttk.Label(skim, text="Loading thumbnail…", style="Muted.TLabel")
        picture.pack(side="left", padx=(0, 12))
        duration_text = ttk.Label(skim, style="Muted.TLabel")
        duration_text.pack(anchor="nw")
        trim_value = tk.DoubleVar(value=previous.get("start", 0))
        slide = ttk.Scale(skim, from_=0, to=max(10, trim_value.get()), variable=trim_value)
        slide.pack(fill="x", padx=9, pady=8)
        groups = ttk.Frame(self.workspace)
        groups.pack(fill="x")
        left, right = ttk.Frame(groups), ttk.Frame(groups)
        left.pack(side="left", fill="x", expand=True, padx=(0, 8))
        right.pack(side="left", fill="x", expand=True)
        fields = {
            "start": ("Trim start (s)", 0),
            "duration": ("Clip length (s)", ""),
            "width": ("Maximum width", ""),
            "height": ("Maximum height", ""),
            "fps": ("Maximum FPS", ""),
            "speed": ("Playback speed", 1),
            "brightness": ("Brightness", 0),
            "contrast": ("Contrast", 1),
            "saturation": ("Saturation", 1),
            "fade_in": ("Fade in (s)", 0),
            "fade_out": ("Fade out (s)", 0),
            "volume": ("Volume multiplier", 1),
            "crop": ("Crop W,H,X,Y", ""),
        }
        values = {
            key: tk.StringVar(value=previous.get(key, initial))
            for key, (label, initial) in fields.items()
        }
        if previous.get("crop"):
            values["crop"].set(",".join(map(str, previous["crop"])))
        for index, (key, (label, initial)) in enumerate(fields.items()):
            self._entry(left if index % 2 == 0 else right, label, values[key], width=9)
        slide.configure(command=lambda value: values["start"].set(f"{float(value):.2f}"))

        def media_details(info: Any) -> None:
            slide.configure(to=max(info.duration, 0.1))
            duration_text.configure(
                text=f"{info.width} × {info.height} · {info.duration:.2f} s · {info.codec}"
            )

        self.load_thumbnail(source, picture, section="Video Editor", metadata=media_details)

        def save_edits() -> bool:
            try:
                edits = {
                    key: float(value.get())
                    for key, value in values.items()
                    if value.get().strip() and key != "crop"
                }
                if values["crop"].get().strip():
                    edits["crop"] = [int(part) for part in values["crop"].get().split(",")]
                existing = self.settings["library"].get(source, {}).get("edits", {})
                for name in ("logo", "background"):
                    if existing.get(name):
                        edits[name] = existing[name]
                cleaned = config.edit_settings(edits)
                if cleaned.keys() != edits.keys():
                    raise ValueError("An edit is outside its valid range")
                self.snapshot()
                self.settings["library"][source] = {
                    **self.settings["library"].get(source, {}),
                    "edits": cleaned,
                }
                self.save("Video edit recipe saved")
                return True
            except ValueError as exc:
                messagebox.showerror("Invalid edit", str(exc), parent=self.root)
                return False

        row = self.toolbar()
        self.controls(
            row,
            ("Save edits", save_edits),
            ("Preview", lambda: save_edits() and self.start_preview(file=source)),
            ("Optimize copy…", lambda: save_edits() and self.start_optimize([source])),
            ("Choose logo…", lambda: self.choose_logo(source)),
            ("Clear logo", lambda: self.set_logo("", source)),
        )
        row = self.toolbar()
        self.controls(
            row,
            ("Letterbox color…", lambda: self.set_background(source)),
            ("Reset color", lambda: self.set_background(source, clear=True)),
        )

    def set_background(self, source: str, *, clear: bool = False) -> None:
        annotation = self.settings["library"].get(source, {})
        edits = annotation.get("edits", {})
        value = ""
        if not clear:
            _, value = colorchooser.askcolor(
                edits.get("background", "#000000"), parent=self.root, title="Video letterbox color"
            )
            if not value:
                return
        self.snapshot()
        fresh = {key: item for key, item in edits.items() if key != "background"}
        if value:
            fresh["background"] = value
        self.settings["library"][source] = {**annotation, "edits": fresh}
        self.save("Letterbox color saved" if value else "Letterbox color reset")

    def choose_logo(self, source: str | None = None) -> None:
        from .artwork import prepare

        chosen = filedialog.askopenfilename(
            parent=self.root, filetypes=[("Image", "*.png *.jpg *.jpeg *.webp *.bmp")]
        )
        if chosen:
            self.task(
                lambda: prepare(self.paths.data / "overlays", Path(chosen)),
                lambda key: self.set_logo(key, source),
                notice="Preparing logo…",
            )

    def set_logo(self, key: str, source: str | None = None) -> None:
        self.snapshot()
        if source:
            library = self.settings["library"].setdefault(source, {})
            edits = library.setdefault("edits", {})
            if key:
                edits["logo"] = key
            else:
                edits.pop("logo", None)
        else:
            self.settings["logo"] = key
        self.save("Splash logo saved" if key else "Splash logo cleared")

    def load_thumbnail(
        self,
        source: str,
        widget: ttk.Label,
        *,
        section: str,
        metadata: Callable[[Any], None] | None = None,
        current: Callable[[], bool] | None = None,
    ) -> None:
        cached = self.photo_cache.get(source)
        cached_stamp, cached_info = (cached[0], cached[2]) if cached else (None, None)

        def work() -> tuple[Any, bytes, tuple[int, int]] | None:
            try:
                return self._thumbnail(source, cached_stamp, cached_info)
            except (OSError, ValueError, RuntimeError):
                return None

        def present(data: tuple[Any, bytes, tuple[int, int]] | None) -> None:
            if not widget.winfo_exists() or (current and not current()):
                return
            if data is None:
                widget.configure(image="", text="Preview unavailable")
                return
            info, pixels, stamp = data
            if metadata:
                metadata(info)
            photo = self.photo_cache.get(source)
            if pixels:
                photo = (stamp, tk.PhotoImage(data=pixels, format="ppm"), info)
                self.photo_cache[source] = photo
                self.photo_cache.move_to_end(source)
                while len(self.photo_cache) > 16:
                    self.photo_cache.popitem(last=False)
            if photo and photo[0] == stamp:
                widget.image = photo[1]
                widget.configure(image=photo[1], text="")
            else:
                widget.configure(image="", text="Thumbnail unavailable")

        self.task(work, present, section=section, notice="Reading preview…")

    def _thumbnail(
        self, source: str, cached_stamp: tuple[int, int] | None, cached_info: Any
    ) -> tuple[Any, bytes, tuple[int, int]]:
        from .media import compatibility, probe_media

        path = Path(source)
        status = path.stat()
        stamp = (status.st_mtime_ns, status.st_size)
        if cached_stamp == stamp and cached_info is not None:
            return cached_info, b"", stamp
        info = probe_media(path)
        from .operations import effective_mode

        mode = effective_mode(self.settings, self.hardware)
        allow = self.settings["allow_software"] or mode == "compatibility"
        args = []
        filters = "scale=144:80:force_original_aspect_ratio=decrease:force_divisible_by=2"
        if (
            self.hardware
            and self.hardware.decoder == "nvdec"
            and not info.hdr
            and not compatibility(info, self.hardware)
        ):
            args = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
            filters = (
                "scale_cuda=144:80:force_original_aspect_ratio=decrease:"
                "force_divisible_by=2:format=nv12,hwdownload,format=nv12"
            )
        elif not allow:
            return info, b"", stamp
        ffmpeg = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            "mov,matroska,webm,avi,mpegts,mpeg,ogg,asf,ivf",
            *args,
            "-i",
            source,
            "-map",
            f"0:{info.video_index}",
            "-frames:v",
            "1",
            "-vf",
            filters,
            "-threads",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "ppm",
            "pipe:1",
        ]
        try:
            result = subprocess.run(ffmpeg, capture_output=True, timeout=5, check=True)
            return info, result.stdout, stamp
        except (OSError, subprocess.SubprocessError):
            return info, b"", stamp

    def choose_edit_source(self) -> None:
        source = filedialog.askopenfilename(parent=self.root, filetypes=VIDEO_TYPES)
        if source:
            self.edit_source = source
            self.show()

    def optimizer(self) -> None:
        value = self.hardware
        self.fields(
            [
                (
                    "Hardware decode",
                    ", ".join(value.decoders) or "Unavailable" if value else "Checking",
                ),
                (
                    "Hardware encode",
                    ", ".join(value.encoders) or "Unavailable" if value else "Checking",
                ),
                ("Active profile", self.settings["profile"].replace("-", " ").title()),
                ("Worker slots", str(int(self.settings["concurrency"]))),
            ]
        )
        ttk.Label(self.workspace, textvariable=self.optimization_text, wraplength=540).pack(
            anchor="w", pady=6
        )
        row = self.toolbar()
        self.controls(
            row,
            ("Optimize all…", lambda: self.start_optimize([], all_videos=True)),
            ("Choose videos…", self.choose_optimize),
            ("Retry unfinished…", self.retry_optimize),
        )
        row = self.toolbar()
        self.controls(
            row,
            ("Pause / resume", self.pause_optimize),
            ("Cancel", self.cancel.set),
            ("Refresh GPU", lambda: self.refresh(refresh=True)),
            ("Benchmark…", self.run_benchmark),
            ("Check playlists", self.run_preflight),
        )

    def choose_optimize(self) -> None:
        filenames = list(filedialog.askopenfilenames(parent=self.root, filetypes=VIDEO_TYPES))
        if filenames:
            self.start_optimize(filenames)

    def retry_optimize(self) -> None:
        self.start_optimize([], retry=True)

    def start_optimize(
        self, files: list[str], *, all_videos: bool = False, retry: bool = False
    ) -> None:
        from .operations import optimize

        if getattr(self, "optimizing", False):
            self.status.set("An optimization queue is already running")
            return
        answer = messagebox.askyesnocancel(
            "Offline optimization",
            "Allow offline CPU processing if a video or edit cannot use the GPU?\n\n"
            "Yes allows CPU assistance. No requests GPU processing only. Cancel closes this dialog.",
            parent=self.root,
        )
        if answer is None:
            return
        self.optimizing = True
        self.cancel.clear()
        self.pause.clear()
        self.show("GPU Optimization")
        self.optimization_text.set("Checking sources and cache…")
        progress_lock = threading.Lock()
        progress_value: list[str] = []

        def report(filename: str, state: Any) -> None:
            percent = f"{state.percent:.0f}%" if state.percent is not None else "Working"
            eta = f" · {state.eta_seconds:.0f}s left" if state.eta_seconds is not None else ""
            with progress_lock:
                progress_value[:] = [f"{Path(filename).name} · {percent}{eta}"]

        def update() -> None:
            if not self.optimizing or self.closing:
                return
            with progress_lock:
                if progress_value and not self.pause.is_set():
                    self.optimization_text.set(progress_value[0])
            self.root.after(300, update)

        def work() -> dict[str, Any]:
            try:
                return optimize(
                    self.paths,
                    filenames=files,
                    all_videos=all_videos,
                    allow_cpu=answer,
                    cancel=self.cancel,
                    pause=self.pause,
                    progress=report,
                    retry=retry,
                )
            except (OSError, ValueError, RuntimeError) as exc:
                return {"ok": False, "results": [{"error": str(exc)}], "pending": 0}

        def finished(results: dict[str, Any]) -> None:
            self.optimizing = False
            entries = results["results"]
            complete = sum(not item.get("error") for item in entries)
            self.optimization_text.set(
                f"{complete} completed · {results.get('pending', 0)} unfinished"
            )
            failures = [item.get("error") for item in entries if item.get("error")]
            if failures and not self.cancel.is_set():
                messagebox.showwarning(
                    "Optimization results",
                    "\n\n".join(dict.fromkeys(failures[:6])),
                    parent=self.root,
                )
            self.cancel.clear()
            self.pause.clear()

        self.task(work, finished, notice="Optimizing offline…")
        self.root.after(300, update)

    def pause_optimize(self) -> None:
        if getattr(self, "optimizing", False):
            if self.pause.is_set():
                self.pause.clear()
                self.optimization_text.set("Resuming…")
            else:
                self.pause.set()
                self.optimization_text.set("Paused")

    def run_preflight(self) -> None:
        from .operations import preflight

        def finish(report: dict[str, Any]) -> None:
            rows = report["results"]
            issues = [
                f"{Path(item['file']).name}: {item['reason']}"
                for item in rows
                if item["status"] != "candidate"
            ]
            self.show_text(
                "Preflight results",
                f"{report['checked']} checked · {len(issues)} need attention\n\n"
                + "\n".join(issues[:100]),
            )

        self.task(
            lambda: preflight(self.paths, [], all_videos=True, cancel=self.cancel),
            finish,
            notice="Checking configured media…",
        )

    def run_benchmark(self) -> None:
        filename = filedialog.askopenfilename(parent=self.root, filetypes=VIDEO_TYPES)
        if not filename:
            return

        def measure() -> Any:
            completed = subprocess.run(
                [*self._cli("benchmark"), "--json", "--duration", "6", "--", filename],
                capture_output=True,
                text=True,
                timeout=19,
            )
            if completed.stdout:
                return json.loads(completed.stdout)
            raise ValueError(completed.stderr or "Benchmark produced no report")

        self.task(
            measure,
            lambda result: self.show_text("Playback benchmark", json.dumps(result, indent=2)),
            notice="Measuring verified playback…",
        )

    def cache_manager(self) -> None:
        from .cache import VideoCache

        cache = VideoCache(self.paths.cache, int(self.settings["cache_limit_mib"]) * 1048576)
        row = self.toolbar()
        self.controls(
            row,
            ("Refresh", self.show),
            ("Clean stale entries", lambda: purge()),
            ("Remove selected…", lambda: purge(selected=True)),
            ("Clear inactive cache…", lambda: purge(all_entries=True)),
        )
        label = ttk.Label(self.workspace, style="Muted.TLabel")
        label.pack(anchor="w", pady=(0, 8))
        table = self.table([("Cache key", 325), ("Size", 108), ("Status", 100)])

        def show_cache(data: dict[str, Any]) -> None:
            if not label.winfo_exists():
                return
            label.configure(
                text=f"{_human_size(data['bytes'])} used · {_human_size(data['limit_bytes'])} limit"
            )
            for item in data["entries"][:5000]:
                table.insert(
                    "",
                    "end",
                    iid=item["key"],
                    values=(
                        item["key"],
                        _human_size(item["size"]),
                        "Ready" if item["valid"] else "Stale",
                    ),
                )

        def purge(*, all_entries: bool = False, selected: bool = False) -> None:
            keys = list(table.selection()) if selected else None
            if selected and not keys:
                return
            if (all_entries or selected) and not messagebox.askyesno(
                "Remove optimized copies",
                "Remove the selected inactive optimized copies?",
                parent=self.root,
            ):
                return

            def cleaned(result: dict[str, Any]) -> None:
                self.status.set(f"Cache cleanup finished · {result.get('removed', 0)} removed")
                self.show()

            self.task(
                lambda: cache.clean(keys, all_entries=all_entries),
                cleaned,
                section="Cache Manager",
                notice="Cleaning cache…",
            )

        self.task(cache.info, show_cache, section="Cache Manager", notice="Reading cache…")

    def theme_manager(self) -> None:
        folder = self.paths.data / "themes"
        current = self.settings["theme"]
        selected = self._choice(
            self.workspace, "Installed theme", ("default", *theme.list_themes(folder)), current
        )
        row = self.toolbar()

        def apply() -> None:
            try:
                self.snapshot()
                self.settings = theme.apply_theme(self.settings, folder, selected.get())
                self.save("Theme applied")
                self.apply_style()
                self.show()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Theme", str(exc), parent=self.root)

        def import_file() -> None:
            chosen = filedialog.askopenfilename(
                parent=self.root, filetypes=[("Theme JSON", "*.json")]
            )
            if chosen:
                try:
                    imported = theme.import_theme(folder, Path(chosen))
                    self.show()
                    self.status.set(f"Imported {imported['name']}")
                except (OSError, ValueError) as exc:
                    messagebox.showerror("Theme import failed", str(exc), parent=self.root)

        def export_file() -> None:
            chosen = filedialog.asksaveasfilename(
                parent=self.root, defaultextension=".json", filetypes=[("Theme JSON", "*.json")]
            )
            if chosen:
                try:
                    theme.export_theme(folder, selected.get(), Path(chosen), self.settings)
                    self.status.set("Theme exported")
                except (OSError, ValueError) as exc:
                    messagebox.showerror("Theme export failed", str(exc), parent=self.root)

        self.controls(
            row,
            ("Apply theme", apply),
            ("Customize…", lambda: self.customize_theme(selected.get())),
            ("Import…", import_file),
            ("Export…", export_file),
        )
        preview = tk.Canvas(
            self.workspace, background=self.palette["surface"], height=160, highlightthickness=0
        )
        preview.pack(fill="x", pady=10)

        def display_preview(*args: Any) -> None:
            appearance = self.settings["appearance"]
            details: dict[str, Any] = {}
            if selected.get() != "default":
                try:
                    details = theme.load_theme(folder, selected.get())
                    appearance = details["appearance"]
                except (OSError, ValueError):
                    pass
            palette = {**PALETTES.get(appearance, PALETTES["light"]), **details.get("colors", {})}
            preview.configure(background=palette["background"])
            preview.delete("all")
            preview.create_text(
                30,
                40,
                anchor="w",
                text=details.get("name", "Default theme"),
                font=("TkDefaultFont", 18, "bold"),
                fill=palette["foreground"],
            )
            preview.create_text(
                30,
                86,
                anchor="w",
                text=details.get("overlay") or "Welcome",
                font=("TkDefaultFont", 13),
                fill=palette["accent"],
                width=540,
            )
            preview.create_text(
                30,
                128,
                anchor="w",
                text="Preview video splash",
                font=("TkDefaultFont", 10),
                fill=palette["muted"],
            )

        selected.trace_add("write", display_preview)
        display_preview()

    def customize_theme(self, selected: str) -> None:
        folder = self.paths.data / "themes"
        template = {
            "id": "personal",
            "name": "Personal",
            "appearance": self.settings["appearance"],
            "colors": dict(self.palette),
            "overlay": self.settings["overlay"],
            "profile": self.settings["profile"],
            "aspect": self.settings["aspect"],
            "schema": theme.THEME_SCHEMA,
        }
        if selected != "default":
            try:
                template.update(theme.load_theme(folder, selected))
            except (ValueError, OSError) as exc:
                messagebox.showerror("Theme", str(exc), parent=self.root)
                return
        dialog, body = self._dialog("Customize theme")
        identifier = tk.StringVar(value=template["id"])
        name = tk.StringVar(value=template["name"])
        overlay = tk.StringVar(value=template["overlay"])
        self._entry(body, "Theme identifier", identifier)
        self._entry(body, "Theme name", name)
        self._entry(body, "Welcome text", overlay)
        appearance = self._choice(
            body, "Appearance", ("system", "dark", "light"), template["appearance"]
        )
        palette = {**self.palette, **template["colors"]}
        for key, value in palette.items():
            row = self.toolbar(body)
            readout = tk.StringVar(value=value)

            def pick(label: str = key, result: tk.StringVar = readout) -> None:
                _, value = colorchooser.askcolor(result.get(), title=label.title(), parent=dialog)
                if value:
                    palette[label] = value
                    result.set(value)

            ttk.Button(row, text=key.title(), command=pick, width=16).pack(side="left")
            ttk.Label(row, textvariable=readout).pack(side="left", padx=8)

        def save() -> None:
            try:
                value = theme.validate(
                    {
                        **template,
                        "id": identifier.get(),
                        "name": name.get(),
                        "appearance": appearance.get(),
                        "overlay": overlay.get(),
                        "colors": palette,
                    }
                )
                if not theme.save_theme(folder, value, replace=False):
                    if not messagebox.askyesno(
                        "Replace theme", "Replace this installed theme?", parent=dialog
                    ):
                        return
                    theme.save_theme(folder, value, replace=True)
                self.snapshot()
                self.settings = theme.apply_theme(self.settings, folder, value["id"])
                self.save("Theme saved")
                self.apply_style()
                dialog.destroy()
                self.show()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Theme", str(exc), parent=dialog)

        ttk.Button(body, text="Save and apply", command=save).pack(anchor="e", pady=(6, 0))

    def diagnostics(self) -> None:
        from .install import distribution_packages

        hardware = self.hardware
        _, missing = distribution_packages()
        rows = [
            ("Dependencies", ", ".join(name for name, _ in missing) if missing else "Available"),
            (
                "Autostart",
                "Entry validated" if autostart_status(self.paths)["valid"] else "Repair available",
            ),
            ("Display server", self.display.backend if self.display else "Checking"),
        ]
        if hardware:
            rows += [
                ("CPU", hardware.cpu),
                ("GPU", hardware.nvidia_model or hardware.opengl),
                ("NVIDIA driver", hardware.nvidia_driver or "Unavailable"),
                ("Graphics", hardware.opengl or "Unavailable"),
                ("Video stack", f"{hardware.mpv}\n{hardware.ffmpeg}"),
                (
                    "VRAM total / free",
                    f"{hardware.vram_total_mib} / {hardware.vram_free_mib} MiB"
                    if hardware.vram_total_mib
                    else "Unavailable",
                ),
                ("Notes", "\n".join(hardware.notes)),
            ]
        self.fields(rows)
        row = self.toolbar()
        self.controls(
            row,
            ("Run checks", lambda: self.refresh(refresh=True)),
            ("Open logs", self.show_logs),
            ("Repair shortcuts", self.repair),
        )
        if hardware:
            ttk.Button(
                self.workspace,
                text="Detailed GPU report",
                command=lambda: self.show_text(
                    "Hardware capability profile", json.dumps(hardware.as_dict(), indent=2)
                ),
            ).pack(anchor="w")

    def show_text(self, title: str, text: str) -> None:
        dlg, body = self._dialog(title)
        view = tk.Text(
            body,
            width=80,
            height=24,
            wrap="word",
            background=self.palette["surface"],
            foreground=self.palette["foreground"],
        )
        bar = ttk.Scrollbar(body, command=view.yview)
        view.configure(yscrollcommand=bar.set)
        view.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        view.insert("1.0", text)
        view.configure(state="disabled")

    def show_logs(self) -> None:
        path = self.paths.state / "playback.log"
        try:
            with path.open("rb") as handle:
                start = max(0, path.stat().st_size - 192 * 1024)
                handle.seek(start)
                report = handle.read(192 * 1024).decode(errors="replace")
        except FileNotFoundError:
            report = "Run a preview or splash to generate a playback log."
        except OSError as exc:
            report = str(exc)
        self.show_text("Playback log", report)

    def repair(self) -> None:
        def finish(result: Any) -> None:
            self.status.set("Desktop shortcuts repaired")
            self.refresh()

        self.task(lambda: repair_shortcuts(self.paths), finish, notice="Repairing startup entries…")

    def toggle_startup(self, enabled: bool) -> None:
        try:
            set_autostart(self.paths, enabled)
            self.status.set("Startup enabled" if enabled else "Startup disabled")
            self.show()
        except (OSError, ValueError) as exc:
            messagebox.showerror("Startup", str(exc), parent=self.root)

    def personalization(self) -> None:
        from .screensaver import status
        from .system_themes import SYSTEM_MODULES, stage_system_theme
        from .wallpaper import status as wallpaper_status
        from .wallpaper import stop as wallpaper_stop

        selected = self._choice(self.workspace, "External theme format", SYSTEM_MODULES, "grub")
        ttk.Label(
            self.workspace,
            text="Boot, greeter and lock appearance are prepared in an offline "
            "folder. Review the files in a separate test system before applying them.",
            style="Muted.TLabel",
            wraplength=560,
        ).pack(anchor="w", pady=(4, 8))

        def stage() -> None:
            parent = filedialog.askdirectory(parent=self.root, mustexist=True)
            if not parent:
                return
            module = selected.get()
            root = Path(parent) / f"kali-splash-{module}-stage"
            self.task(
                lambda: stage_system_theme(
                    root,
                    module,
                    top=self.palette["background"],
                    bottom=self.palette["surface"],
                    foreground=self.palette["foreground"],
                ),
                lambda info: self.show_text("Offline theme staged", json.dumps(info, indent=2)),
                notice="Building theme files…",
            )

        row = self.toolbar()
        self.controls(row, ("Stage theme…", stage))

        wallpaper_label = ttk.Label(self.workspace, style="Muted.TLabel")
        wallpaper_label.pack(anchor="w", pady=(7, 4))

        def wall_update(state: dict[str, Any]) -> None:
            if wallpaper_label.winfo_exists():
                wallpaper_label.configure(
                    text="Wallpaper · "
                    + ("Active" if state.get("active") else state.get("reason", "Ready"))
                )

        def wall_status() -> None:
            self.task(
                lambda: wallpaper_status(self.paths.runtime()),
                wall_update,
                section="Personalization",
                notice="Checking wallpaper backend…",
            )

        def start_wallpaper() -> None:
            video = filedialog.askopenfilename(parent=self.root, filetypes=VIDEO_TYPES)
            if not video:
                return
            command = [*self._cli("wallpaper"), "start"]
            active_monitor = self.display.find(self.monitor.get()) if self.display else None
            if active_monitor and self.monitor.get() != "default":
                command += ["--monitor", active_monitor.name]
            command += ["--", video]
            try:
                subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                self.status.set(str(exc))
                return
            self.status.set("Requested animated wallpaper on this desktop")
            self.root.after(2300, wall_status)

        def stop_wallpaper() -> None:
            self.task(
                lambda: wallpaper_stop(self.paths.runtime()),
                lambda stopped: self.status.set(
                    "Wallpaper stopped" if stopped else "No active wallpaper"
                ),
            )
            self.root.after(400, wall_status)

        row = self.toolbar()
        self.controls(
            row, ("Start wallpaper…", start_wallpaper), ("Stop wallpaper", stop_wallpaper)
        )
        wall_status()
        state = status(self.paths)
        video = self.settings["screensaver_video"]
        ttk.Label(
            self.workspace,
            style="Muted.TLabel",
            text="Xfce video screensaver · "
            + (Path(video).name if video else "No video assigned")
            + (
                " · Theme installed"
                if state["theme_installed"]
                else " · Requires the system package"
            ),
            wraplength=600,
        ).pack(anchor="w", pady=(9, 5))

        def configure_saver() -> None:
            selected_video = filedialog.askopenfilename(parent=self.root, filetypes=VIDEO_TYPES)
            if selected_video:
                self.snapshot()
                self.settings["screensaver_video"] = selected_video
                self.save("Screensaver video saved")
                self.show()

        def clear_saver() -> None:
            self.snapshot()
            self.settings["screensaver_video"] = ""
            self.save("Screensaver video cleared")
            self.show()

        def locker_preferences() -> None:
            executable = shutil.which("xfce4-screensaver-preferences")
            if executable:
                subprocess.Popen(
                    [executable],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            else:
                self.status.set("Xfce Screensaver Preferences is unavailable")

        row = self.toolbar()
        self.controls(
            row,
            ("Choose screensaver video…", configure_saver),
            ("Clear video", clear_saver),
            ("Xfce Screensaver Preferences…", locker_preferences),
        )

    def general_settings(self) -> None:
        values = self.settings
        profile = self._choice(
            self.workspace, "Performance profile", config.PROFILE_NAMES, values["profile"]
        )
        gpu = self._choice(self.workspace, "GPU policy", config.GPU_MODES, values["gpu_mode"])
        color = self._choice(
            self.workspace,
            "Arrangement appearance",
            ("system", "light", "dark"),
            values["appearance"],
        )
        aspect = self._choice(self.workspace, "Aspect ratio", config.ASPECTS, values["aspect"])
        limit = tk.StringVar(value=values["cache_limit_mib"])
        workers = tk.StringVar(value=values["concurrency"])
        speed = tk.StringVar(value=values["speed"])
        audio = tk.StringVar(value=values["audio_device"])
        overlay = tk.StringVar(value=values["overlay"])
        for label, variable in [
            ("Cache limit (MiB)", limit),
            ("Optimization workers", workers),
            ("Playback speed", speed),
            ("MPV audio device", audio),
            ("Welcome text", overlay),
        ]:
            self._entry(self.workspace, label, variable)
        flags = self.toolbar()
        software = tk.BooleanVar(value=values["allow_software"])
        sync = tk.BooleanVar(value=values["synchronized"])
        history = tk.BooleanVar(value=values["playback_history"])
        for label, variable in [
            ("Allow automatic CPU fallback", software),
            ("Synchronize displays", sync),
            ("Playback history", history),
        ]:
            ttk.Checkbutton(flags, text=label, variable=variable).pack(side="left", padx=(0, 11))
        ttk.Label(
            self.workspace,
            style="Muted.TLabel",
            wraplength=620,
            text="Welcome fields: {username}, {hostname}, {date}, {time}, {cpu}, "
            "{gpu}, {ram}, {uptime}, {status}",
        ).pack(anchor="w", pady=(0, 10))
        row = self.toolbar()

        def apply() -> None:
            try:
                cache_mib, concurrency, rate = (
                    int(limit.get()),
                    int(workers.get()),
                    float(speed.get()),
                )
                if (
                    not 64 <= cache_mib <= 65536
                    or not 1 <= concurrency <= 4
                    or not 0.25 <= rate <= 4
                ):
                    raise ValueError("Use 64–65,536 MiB, 1–4 workers, and a speed from 0.25 to 4.")
                self.snapshot()
                self.settings.update(
                    profile=profile.get(),
                    gpu_mode=gpu.get(),
                    appearance=color.get(),
                    aspect=aspect.get(),
                    cache_limit_mib=cache_mib,
                    concurrency=concurrency,
                    speed=rate,
                    audio_device=audio.get(),
                    overlay=overlay.get(),
                    allow_software=software.get(),
                    synchronized=sync.get(),
                    playback_history=history.get(),
                )
                self.save("Settings saved")
                self.apply_style()
                self.show()
            except ValueError as exc:
                messagebox.showerror("Settings", str(exc), parent=self.root)

        self.controls(
            row,
            ("Save settings", apply),
            ("Custom profile…", self.custom_profile),
            ("Schedules…", self.schedules),
            ("Clear history…", self.clear_history),
        )
        logo = self.toolbar()
        self.controls(
            logo,
            ("Choose welcome logo…", self.choose_logo),
            ("Clear welcome logo", lambda: self.set_logo("")),
        )
        ttk.Label(
            self.workspace,
            style="Muted.TLabel",
            text="Ctrl+O Import   Ctrl+S Save   Ctrl+Z Undo   Ctrl+Y Redo   F5 Refresh   Esc Stop preview",
            wraplength=615,
        ).pack(anchor="w", pady=(3, 0))

    def custom_profile(self) -> None:
        dlg, body = self._dialog("Custom performance profile")
        selected = {**config.PROFILES["balanced"], **self.settings["custom"]}
        values = {key: tk.StringVar(value=selected[key]) for key in config.CUSTOM_FIELDS}
        labels = dict(
            width="Width",
            height="Height",
            fps="Frame rate",
            bitrate_kbps="Bitrate (kb/s)",
            timeout="Maximum seconds",
            nice="Resource priority (nice)",
        )
        for name, variable in values.items():
            self._entry(body, labels[name], variable)
        decoder = self._choice(body, "Decoder", config.DECODERS, selected.get("decoder", "auto"))
        encoder = self._choice(body, "Encoder", config.ENCODERS, selected.get("encoder", "auto"))
        api = self._choice(
            body, "Graphics API", ("opengl", "vulkan"), selected.get("gpu_api", "opengl")
        )
        scaling = self._choice(
            body, "Scaling", ("bilinear", "bicubic", "lanczos"), selected["scaling"]
        )
        audio = tk.BooleanVar(value=selected["audio"])
        ttk.Checkbutton(body, text="Enable audio", variable=audio).pack(anchor="w")

        def apply() -> None:
            try:
                entered = {key: int(value.get()) for key, value in values.items()}
                for name, value in entered.items():
                    low, high = config.CUSTOM_FIELDS[name]
                    if not low <= value <= high:
                        raise ValueError(f"{labels[name]} must be between {low:g} and {high:g}.")
                self.snapshot()
                self.settings["custom"] = {
                    **entered,
                    "decoder": decoder.get(),
                    "encoder": encoder.get(),
                    "gpu_api": api.get(),
                    "scaling": scaling.get(),
                    "audio": audio.get(),
                }
                self.settings["profile"] = "custom"
                self.save("Custom performance profile saved")
                dlg.destroy()
                self.show()
            except ValueError as exc:
                messagebox.showerror("Custom profile", str(exc), parent=dlg)

        ttk.Button(body, text="Apply custom profile", command=apply).pack(anchor="e", pady=(8, 0))

    def schedules(self) -> None:
        dlg, body = self._dialog("Scheduled profiles and playlists")
        ttk.Label(
            body,
            wraplength=500,
            text='Rules are checked top to bottom. Example: {"from":"18:00", "until":"23:00", '
            '"weekdays":[0,1,2,3,4], "profile":"cinematic", '
            '"monitors":{"DVI-D-0":"Evening"}}',
        ).pack(pady=(0, 8))
        edit = tk.Text(body, width=64, height=16, wrap="word")
        edit.insert("1.0", json.dumps(self.settings["schedules"], indent=2))
        edit.pack(fill="both", expand=True)

        def apply() -> None:
            try:
                value = json.loads(edit.get("1.0", "end"))
                if not isinstance(value, list) or not all(isinstance(rule, dict) for rule in value):
                    raise ValueError("Use a JSON array of schedule rules.")
                self.snapshot()
                self.settings = config.normalize({**self.settings, "schedules": value})
                self.save("Schedules saved")
                dlg.destroy()
            except (ValueError, RecursionError) as exc:
                messagebox.showerror("Schedules", str(exc), parent=dlg)

        ttk.Button(body, text="Save schedules", command=apply).pack(anchor="e", pady=(8, 0))

    def clear_history(self) -> None:
        if messagebox.askyesno(
            "Playback history", "Clear this account’s splash playback history?", parent=self.root
        ):
            try:
                (self.paths.state / "history.json").unlink(missing_ok=True)
                self.status.set("History cleared")
            except OSError as exc:
                messagebox.showerror("History", str(exc), parent=self.root)

    def close(self) -> None:
        self.closing = True
        self.cancel.set()
        self.pause.clear()
        self.stop_preview()
        self.workers.shutdown(wait=False, cancel_futures=True)
        if self.pending:
            self.root.withdraw()
        else:
            self.destroy_window()

    def destroy_window(self) -> None:
        # The application's callbacks belong to the root Tcl interpreter.
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(callback)
        self.root.destroy()


def run(paths: Paths) -> None:
    try:
        root = tk.Tk(className="KaliSplashPro", baseName="kali-splash-pro")
    except tk.TclError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        Manager(root, paths)
    except (OSError, ValueError, tk.TclError) as exc:
        root.withdraw()
        messagebox.showerror("Kali Splash Pro could not start", str(exc), parent=root)
        root.destroy()
        raise RuntimeError(str(exc)) from exc
    root.mainloop()
