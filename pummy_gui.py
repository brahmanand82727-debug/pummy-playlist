#!/usr/bin/env python3
"""GTK3 GUI for Pummy Playlist Builder (Kali Linux).

CSV + destination -> download audio -> embed real online YouTube cover art
-> verify every MP3 -> summary, with a live progress dashboard.

The build runs in a worker thread; all GTK updates happen on the main thread
through GLib.idle_add. No credentials, cookies or passwords are used.
"""
from __future__ import annotations

import argparse
import subprocess
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

import pummy_core as core  # noqa: E402

APP_NAME = "Pummy Playlist Builder"
VERSION = "2.1.0"


def hms(seconds: float) -> str:
    seconds = int(max(0, seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class BuildThread(threading.Thread):
    """Runs the core build/verify pipeline off the GTK thread."""

    def __init__(self, gui: "PummyGui", csv_path: str, dest: str, workers: int,
                 no_dedupe: bool = False):
        super().__init__(daemon=True)
        self.gui = gui
        self.csv_path = csv_path
        self.dest = dest
        self.workers = workers
        self.no_dedupe = no_dedupe

    def run(self) -> None:
        gui = self.gui
        try:
            skipped: list[int] = []
            manifest = core.load_manifest(self.csv_path, skip_duplicates=True,
                                         skipped_out=skipped)
            GLib.idle_add(gui.on_manifest, manifest, skipped)

            recon = core.reconcile_destination(
                self.dest, manifest, dedupe=not self.no_dedupe,
                log=lambda m: GLib.idle_add(gui.log_line, m),
            )
            GLib.idle_add(gui.on_recon, recon)

            runner = core.BuildRunner(manifest, self.dest, workers=self.workers,
                                      progress_path=gui.progress_path)
            self.runner = runner
            data = runner.run(
                on_item=lambda res: GLib.idle_add(gui.on_item, res),
                on_log=lambda res: GLib.idle_add(gui.on_log, res),
                on_retry=lambda attempt, pending: GLib.idle_add(
                    gui.log_line,
                    f"↻ Retry {attempt}/{runner.max_attempts} — {len(pending)} failed track(s); "
                    "automatic retry started."),
            )
            if data.get("cancelled"):
                GLib.idle_add(gui.on_cancelled, data, runner)
                return

            GLib.idle_add(gui.log_line, "Verifying files …")
            v = core.verify_library(manifest, self.dest, runner.covers_dir)
            core.write_json(gui.verification_path, v)
            GLib.idle_add(gui.on_verified, v, data, runner)
        except Exception as e:  # noqa: BLE001 - surface any failure in the UI
            GLib.idle_add(gui.on_error, f"Build error: {e}")


class PummyGui(Gtk.Window):
    CSS = """
    window { background-color: #12101a; }
    .header { background-color: #1b1035; border: 1px solid #7c5cff; border-radius: 12px; padding: 12px; }
    .side { background-color: #171226; border: 1px solid #3a2b5e; border-radius: 12px; padding: 12px; }
    .title { color: #f4ecff; }
    .sub { color: #b9a7e0; }
    .muted { color: #a99ac9; }
    .label { color: #e9dfff; }
    .start-btn { background-color: #7c5cff; color: #ffffff; font-weight: bold; border-radius: 8px; }
    .start-btn:hover { background-color: #9470ff; }
    .cancel-btn { background-color: #ff6b6b; color: #ffffff; }
    .summary { background-color: #0e2a1c; border: 1px solid #7ee787; border-radius: 10px; padding: 10px; }
    .summary-bad { background-color: #2a1016; border: 1px solid #ff6b6b; }
    .textview { background-color: #0c0a12; color: #d8cbfa; font-family: "DejaVu Sans Mono", monospace; }
    .treeview { background-color: #141021; color: #e9dfff; }
    .treeview:selected { background-color: #7c5cff; color: #ffffff; }
    progressbar trough { background-color: #241a3a; border-radius: 6px; }
    progressbar progress { background-color: #7c5cff; border-radius: 6px; }
    .statusbar { background-color: #171226; color: #a99ac9; padding: 4px 8px; }
    """

    def __init__(self, start_csv: str = "", start_dest: str = "", workers: int = 3,
                 quit_on_done: bool = False, progress_file: str = "",
                 verification_file: str = "", no_dedupe: bool = False,
                 dev_mode: bool = False) -> None:
        super().__init__(title=APP_NAME)
        self.set_default_size(1120, 760)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_border_width(12)
        self.quit_on_done = quit_on_done
        self.start_csv = start_csv
        self.start_dest = start_dest
        self.no_dedupe = no_dedupe
        self.dev_mode = dev_mode
        self.progress_override = progress_file
        self.verification_override = verification_file

        # Last-used paths/workers are loaded for convenience, but only an
        # explicit --csv/--dest pair may auto-start a build.
        saved = core.load_settings()
        self.initial_csv = start_csv or saved.get("csv", "")
        self.initial_dest = start_dest or saved.get("dest", "")
        self.autostart = bool(start_csv and start_dest)
        self.settings = core.load_settings()

        self.busy = False
        self.summary_shown = False
        self.manifest: list[dict] = []
        self.results_map: dict[int, dict] = {}
        self.row_paths: dict[int, str] = {}
        self.skipped_rows: list[int] = []
        self.total = 0
        self.ok = 0
        self.failed = 0
        self.dest_current = ""
        self.build_start = 0.0
        self.workers_current = workers
        self.thread: BuildThread | None = None
        self.runner = None
        self.progress_path = None
        self.verification_path = None
        self._tick_id = 0

        self._build_ui()
        self._apply_css()
        self.connect("destroy", self._on_destroy)
        self.connect("key-press-event", self._on_key)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(root)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.get_style_context().add_class("header")
        icon = Gtk.Image.new_from_icon_name("audio-card-speakers", Gtk.IconSize.DIALOG)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title = Gtk.Label(label=APP_NAME)
        title.get_style_context().add_class("title")
        title.set_xalign(0)
        sub = Gtk.Label(label="CSV → MP3 + real online cover art → verified → Mixxx-ready")
        sub.get_style_context().add_class("sub")
        sub.set_xalign(0)
        credit = Gtk.Label(label="Protected by pummy rajput · v2.1 · Kali Linux")
        credit.get_style_context().add_class("muted")
        credit.set_xalign(0)
        for w in (title, sub, credit):
            texts.pack_start(w, False, False, 0)
        header.pack_start(icon, False, False, 0)
        header.pack_start(texts, True, True, 0)
        root.pack_start(header, False, False, 0)

        main = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        root.pack_start(main, True, True, 0)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        side.get_style_context().add_class("side")
        side.set_size_request(310, -1)
        main.pack_start(side, False, False, 0)

        csv_entry = Gtk.Entry(text=self.initial_csv, placeholder_text="/path/playlist.csv")
        dest_entry = Gtk.Entry(text=self.initial_dest, placeholder_text="/media/pummy/hdd/Music")
        self.csv_entry = csv_entry
        self.dest_entry = dest_entry

        side.pack_start(self._path_row("CSV folder", csv_entry, self._choose_csv_folder,
                                 "Choose folder…"), False, False, 0)
        side.pack_start(self._path_row("Destination", dest_entry, self._choose_dest,
                                      "Choose folder…"), False, False, 0)

        workers_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        lab = Gtk.Label(label="Workers")
        lab.set_xalign(0)
        lab.set_size_request(88, -1)
        adj = Gtk.Adjustment(value=self.workers_current, lower=1, upper=8, step_increment=1,
                            page_increment=1, page_size=0)
        spin = Gtk.SpinButton(adjustment=adj, climb_rate=1, digits=0)
        spin.set_size_request(60, -1)
        self.workers_adj = spin
        workers_row.pack_start(lab, False, False, 0)
        workers_row.pack_start(spin, False, False, 0)
        hint = Gtk.Label(label="parallel downloads")
        hint.get_style_context().add_class("muted")
        hint.set_xalign(0)
        workers_row.pack_start(hint, True, True, 0)
        side.pack_start(workers_row, False, False, 0)

        self.start_btn = Gtk.Button(label="▶   Start build")
        self.start_btn.get_style_context().add_class("start-btn")
        self.start_btn.set_size_request(-1, 42)
        self.start_btn.connect("clicked", lambda _b: self.start_build())
        side.pack_start(self.start_btn, False, False, 0)

        self.cancel_btn = Gtk.Button(label="⏹   Cancel")
        self.cancel_btn.get_style_context().add_class("cancel-btn")
        self.cancel_btn.set_sensitive(False)
        self.cancel_btn.connect("clicked", lambda _b: self.cancel_build())
        side.pack_start(self.cancel_btn, False, False, 0)

        self.open_btn = Gtk.Button(label="📂   Open folder")
        self.open_btn.set_sensitive(False)
        self.open_btn.connect("clicked", lambda _b: self.open_folder())
        side.pack_start(self.open_btn, False, False, 0)

        quit_btn = Gtk.Button(label="Quit")
        quit_btn.connect("clicked", lambda _b: Gtk.main_quit())
        side.pack_start(quit_btn, False, False, 0)

        self.deps_label = Gtk.Label(label="")
        self.deps_label.set_line_wrap(True)
        self.deps_label.set_xalign(0)
        self.deps_label.get_style_context().add_class("muted")
        side.pack_start(self.deps_label, False, False, 0)

        if self.dev_mode:
            self.logs_btn = Gtk.Button(label="🪵   Logs (dev)")
            self.logs_btn.connect("clicked", lambda _b: self.open_logs())
            side.pack_start(self.logs_btn, False, False, 0)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_hexpand(True)
        main.pack_start(right, True, True, 0)

        self.progress = Gtk.ProgressBar()
        self.progress.set_text("0 / 0 · 0%")
        self.progress.set_size_request(-1, 22)
        right.pack_start(self.progress, False, False, 0)

        self.status_label = Gtk.Label(label="Ready — choose a CSV and a destination folder, then press Start build.")
        self.status_label.set_line_wrap(True)
        self.status_label.set_xalign(0)
        self.status_label.get_style_context().add_class("label")
        right.pack_start(self.status_label, False, False, 0)

        self.current_label = Gtk.Label(label="Current: —")
        self.current_label.set_xalign(0)
        self.current_label.get_style_context().add_class("muted")
        right.pack_start(self.current_label, False, False, 0)

        self.meta_label = Gtk.Label(label="Elapsed 0:00 · ETA — · Workers 3")
        self.meta_label.set_xalign(0)
        self.meta_label.get_style_context().add_class("muted")
        right.pack_start(self.meta_label, False, False, 0)

        self.model = Gtk.ListStore(str, str, str, str, str, str)
        self.tree = Gtk.TreeView(model=self.model)
        columns = (("#", 5, False), ("Title", 0, True), ("Status", 12, False),
                   ("Art source", 14, False), ("Size", 10, False), ("Duration", 10, False))
        for i, (title, width, expand) in enumerate(columns):
            cell = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(title, cell, text=i)
            col.set_min_width(width)
            col.set_expand(expand)
            self.tree.append_column(col)
        self.tree.set_headers_visible(True)
        self.tree.set_enable_search(False)
        self.tree.set_rules_hint(True)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.NONE)
        self.tree.get_style_context().add_class("treeview")

        tree_scroll = Gtk.ScrolledWindow()
        tree_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        tree_scroll.add(self.tree)
        tree_scroll.set_hexpand(True)
        tree_scroll.set_vexpand(True)
        right.pack_start(tree_scroll, True, True, 0)

        self.summary_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.summary_box.get_style_context().add_class("summary")
        self.summary_head = Gtk.Label(label="")
        self.summary_head.set_xalign(0)
        self.summary_head.set_line_wrap(True)
        self.summary_detail = Gtk.Label(label="")
        self.summary_detail.set_xalign(0)
        self.summary_detail.set_line_wrap(True)
        self.summary_detail.get_style_context().add_class("muted")
        self.summary_open = Gtk.Button(label="📂   Open folder")
        self.summary_open.connect("clicked", lambda _b: self.open_folder())
        for w in (self.summary_head, self.summary_detail, self.summary_open):
            self.summary_box.pack_start(w, False, False, 0)
        right.pack_start(self.summary_box, False, False, 0)

        log_frame = Gtk.Frame(label="Log")
        log_frame.get_style_context().add_class("side")
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD)
        self.log_view.get_style_context().add_class("textview")
        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        log_scroll.add(self.log_view)
        log_scroll.set_size_request(-1, 150)
        log_frame.add(log_scroll)
        self.log_scroll = log_scroll
        right.pack_start(log_frame, False, False, 0)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.get_style_context().add_class("statusbar")
        self.status_bar = Gtk.Label(
            label="Protected by pummy rajput · no credentials used · progress → Live Monitor (port 8090)")
        self.status_bar.set_xalign(0)
        bar.pack_start(self.status_bar, True, True, 0)
        root.pack_start(bar, False, False, 0)

        self.set_icon_name("audio-card-speakers")

    def _path_row(self, label: str, entry: Gtk.Entry, callback, btn_label: str = "Browse…") -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        lab = Gtk.Label(label=label)
        lab.set_xalign(0)
        lab.set_size_request(88, -1)
        entry.set_hexpand(True)
        btn = Gtk.Button(label=btn_label)
        btn.set_size_request(110, -1)
        btn.connect("clicked", lambda _b: callback(entry))
        box.pack_start(lab, False, False, 0)
        box.pack_start(entry, True, True, 0)
        box.pack_start(btn, False, False, 0)
        return box

    def _apply_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(self.CSS)
        screen = Gdk.Screen.get_default()
        if screen:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _on_destroy(self, *_args) -> None:
        # Save the last-used addresses/workers so the next launch does not ask again.
        core.save_settings({
            "csv": self.csv_entry.get_text().strip(),
            "dest": self.dest_entry.get_text().strip(),
            "workers": int(self.workers_adj.get_value()),
        })
        Gtk.main_quit()

    # ---------- callbacks (main thread) ----------
    def log_line(self, text: str) -> None:
        buf = self.log_view.get_buffer()
        buf.insert_at_cursor(f"[{time.strftime('%H:%M:%S')}] {text}\n")
        adj = self.log_scroll.get_vadjustment()
        if adj is not None:
            adj.set_value(adj.get_upper())

    def set_deps(self) -> None:
        info = core.check_dependencies()
        missing = [label for key, label in (
            ("ffmpeg", "ffmpeg"), ("ffprobe", "ffprobe"), ("yt-dlp", "yt-dlp"),
            ("mutagen", "mutagen"), ("pillow", "Pillow")) if not info.get(key)]
        if missing:
            txt = "⚠ Missing: " + ", ".join(missing) + "\nInstall with: sudo apt install ffmpeg yt-dlp python3-mutagen python3-pil"
        else:
            txt = "✓ Dependencies ready (ffmpeg, ffprobe, yt-dlp, mutagen, Pillow, GTK)"
        if self.progress_override:
            p = Path(self.progress_override)
            v = Path(self.verification_override) if self.verification_override else p.with_name(
                p.stem + "_verification.json")
        else:
            p, v = core.default_paths(self.dest_entry.get_text().strip() or "/media/pummy/hdd/Music")
        self.deps_label.set_text(f"{txt}\nProgress: {p}\nVerification: {v}")

    def on_manifest(self, manifest: list[dict], skipped: list[int]) -> None:
        self.manifest = manifest
        self.total = len(manifest)
        self.skipped_rows = list(skipped)
        self.model.clear()
        self.row_paths.clear()
        self.results_map.clear()
        self.ok = 0
        self.failed = 0
        for it in manifest:
            it_iter = self.model.append([
                f"{it['n']:03d}", it["title"], "⏳ pending", "—", "—", "—",
            ])
            self.row_paths[it["n"]] = self.model.get_path(it_iter)
            self.results_map[it["n"]] = {"n": it["n"], "title": it["title"],
                                        "status": "pending"}
        self.progress.set_text(f"0/{self.total} · 0%")
        self.status_label.set_text(f"Building {self.total} tracks — download, online cover, verify …")
        self.current_label.set_text("Current: —")
        self.log_line(f"Destination: {self.dest_current} · {self.total} tracks")
        if skipped:
            self.log_line(f"Skipped {len(skipped)} duplicate rows (same video ID): {skipped}")

    def on_recon(self, recon: dict) -> None:
        self.log_line(f"mp3s present: {recon.get('mp3_files')} · duplicates removed: "
                      f"{len(recon.get('removed', []))}")
        missing = recon.get("missing_prefixes") or []
        if missing:
            shown = ", ".join(str(x) for x in missing[:10])
            self.log_line(f"Missing numbers: {shown}" + (" …" if len(missing) > 10 else ""))

    def _update_row(self, n: int, status: str, art: str, size: str, dur: str) -> None:
        path = self.row_paths.get(n)
        if not path:
            return
        it = self.model.get_iter(path)
        self.model.set(it, 2, status, 3, art, 4, size, 5, dur)

    def _format_result(self, res: dict) -> str:
        if res.get("status") == "ok":
            skip = " (skipped)" if res.get("skipped") else ""
            return (f"[{res['n']:03d}] ✅ ok{skip} · {res.get('thumb') or 'art'} · "
                    f"{core.human_size(res.get('size'))} · {core.fmt_dur(res.get('duration'))} · "
                    f"{res['title'][:70]}")
        attempts = res.get("attempts")
        attempt_txt = f" · attempt {attempts}" if attempts else ""
        return (f"[{res['n']:03d}] ❌ {res.get('friendly') or res.get('error') or 'failed'}"
                f"{attempt_txt} · {res['title'][:70]}")

    def on_item(self, res: dict) -> None:
        self.results_map[res["n"]] = res
        # Recompute from current results: retries must not double-count ok/failed.
        self.ok = sum(1 for r in self.results_map.values() if r.get("status") == "ok")
        self.failed = sum(1 for r in self.results_map.values() if r.get("status") != "ok")
        status = "✅ ok" + (" ·skip" if res.get("skipped") else "") if res.get("status") == "ok" else "❌ fail"
        self._update_row(res["n"], status, res.get("thumb") or "—",
                        core.human_size(res.get("size")), core.fmt_dur(res.get("duration")))
        pct = (self.ok * 100 // self.total) if self.total else 0
        self.progress.set_text(f"{self.ok}/{self.total} · {pct}%")
        self.status_label.set_text(
            f"Done {self.ok}/{self.total} · Failed {self.failed} · "
            f"{res.get('thumb') or 'art'} · {core.human_size(res.get('size'))} · "
            f"{core.fmt_dur(res.get('duration'))}")

    def on_log(self, res: dict) -> None:
        # on_item already updates the table/progress; on_log keeps the log complete.
        self.log_line(self._format_result(res))

    def _tick(self) -> bool:
        if not self.busy:
            return False
        el = time.time() - self.build_start if self.build_start else 0.0
        eta = (el / self.ok * (self.total - self.ok)) if self.ok and self.total else 0.0
        current = getattr(self.runner, "current", "") or "—"
        self.current_label.set_text(f"Current: {current}")
        runner = getattr(self, "runner", None)
        if runner and runner.attempt > 1 and not runner.cancelled:
            self.status_label.set_text(
                f"Retry {runner.attempt}/{runner.max_attempts} — failed tracks retry automatically")
        self.meta_label.set_text(f"Elapsed {hms(el)} · ETA {hms(eta)} · Workers {self.workers_current}")
        return True

    def _set_controls(self, busy: bool) -> None:
        self.busy = busy
        self.start_btn.set_sensitive(not busy)
        self.cancel_btn.set_sensitive(busy)
        self.csv_entry.set_sensitive(not busy)
        self.dest_entry.set_sensitive(not busy)
        self.workers_adj.set_sensitive(not busy)
        if not busy:
            self.open_btn.set_sensitive(self.summary_shown)
            self.summary_open.set_sensitive(self.summary_shown)

    def start_build(self) -> None:
        if self.busy:
            return
        csv_path = self.csv_entry.get_text().strip()
        dest = self.dest_entry.get_text().strip()
        if not csv_path or not dest:
            self.log_line("⚠ Choose a CSV folder/file and a destination folder first.")
            return
        csv_path, csv_error = self._resolve_csv(csv_path)
        if csv_error:
            self.log_line("⚠ " + csv_error)
            return
        if not csv_path.is_file():
            self.log_line(f"⚠ CSV not found: {csv_path}")
            return
        d = Path(dest)
        if d.exists() and not d.is_dir():
            self.log_line(f"⚠ Destination is a file, not a folder: {dest}")
            return
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            self.log_line(f"⚠ Cannot create destination: {e}")
            return

        self.dest_current = str(d)
        self.workers_current = int(self.workers_adj.get_value())
        if not core.save_settings({"csv": str(csv_path), "dest": str(d),
                                  "workers": self.workers_current}):
            self.log_line("⚠ Could not save last-used paths to settings.")
        if self.progress_override:
            self.progress_path = Path(self.progress_override)
            self.verification_path = (Path(self.verification_override) if self.verification_override
                                      else self.progress_path.with_name(
                                          self.progress_path.stem + "_verification.json"))
        else:
            self.progress_path, self.verification_path = core.default_paths(d)

        self.summary_shown = False
        self.summary_box.hide()
        self.summary_box.get_style_context().remove_class("summary-bad")
        self._set_controls(True)
        self.progress.set_text("0 / 0 · 0%")
        self.status_label.set_text("Preparing …")
        self.current_label.set_text("Current: —")
        self.meta_label.set_text("Elapsed 0:00 · ETA —")
        self.build_start = time.time()
        self.log_line(f"▶ Build started — {Path(csv_path).name} → {d}")
        self.thread = BuildThread(self, csv_path, str(d), self.workers_current,
                                  self.no_dedupe)
        self.thread.start()
        if not self._tick_id:
            self._tick_id = GLib.timeout_add(1000, self._tick)

    def cancel_build(self) -> None:
        if self.runner is not None:
            self.runner.stop.set()
            self.cancel_btn.set_sensitive(False)
            self.log_line("⏹ Cancelling after the current file …")

    def open_folder(self) -> None:
        if not self.dest_current:
            return
        try:
            subprocess.Popen(["xdg-open", self.dest_current],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.log_line(f"📂 Opened {self.dest_current}")
        except Exception as e:  # noqa: BLE001
            self.log_line(f"⚠ Could not open folder: {e}")

    def on_cancelled(self, data: dict, runner) -> None:
        self._set_controls(False)
        self.summary_shown = True
        self.open_btn.set_sensitive(True)
        self.summary_open.set_sensitive(True)
        self.summary_box.get_style_context().remove_class("summary-bad")
        self.summary_head.set_text("⏹ Cancelled — finished files are kept.")
        self.summary_detail.set_text(
            f"Done {data.get('done', 0)}/{data.get('total', 0)} before cancelling.\n"
            f"Progress: {self.progress_path}\n"
            f"Re-run the same CSV/folder to resume: valid files are skipped, failures rebuild.")
        self.summary_box.show_all()
        self.progress.set_text(f"{data.get('done', 0)}/{data.get('total', 0)} · cancelled")
        self.log_line("⏹ Cancelled — finished files are kept.")
        if self.quit_on_done:
            GLib.timeout_add(2500, Gtk.main_quit)

    def on_verified(self, v: dict, data: dict, runner) -> None:
        self._set_controls(False)
        self.summary_shown = True
        self.open_btn.set_sensitive(True)
        self.summary_open.set_sensitive(True)
        ok = v.get("ok", 0)
        total = v.get("total", 0)
        if ok == total:
            self.summary_head.set_text(f"✅ Done — {ok}/{total} verified")
            self.summary_box.get_style_context().remove_class("summary-bad")
        else:
            self.summary_head.set_text(
                f"⚠ Finished with issues — {ok}/{total} verified, {v.get('failed', 0)} failed")
            self.summary_box.get_style_context().add_class("summary-bad")
        skipped = sum(1 for r in self.results_map.values() if r.get("skipped"))
        retried = sum(1 for r in self.results_map.values() if r.get("retried"))
        failed_rows = [r for r in self.results_map.values() if r.get("status") != "ok"]
        detail_lines = []
        if retried:
            detail_lines.append(f"Auto-retries used: {retried} track(s) after failure "
                               f"(up to 3 attempts).")
        if failed_rows:
            detail_lines.append("Needs attention:")
            for r in failed_rows[:10]:
                why = r.get("friendly") or r.get("error") or "failed"
                detail_lines.append(
                    f"  [{r.get('n', 0):03d}] {why} "
                    f"(attempt {r.get('attempts', '?')}/{getattr(runner, 'max_attempts', 3)})")
            if len(failed_rows) > 10:
                detail_lines.append(f"  … and {len(failed_rows) - 10} more")
        self.summary_detail.set_text(
            "\n".join(detail_lines + [
                f"Skips (already valid): {skipped}",
                f"Duplicate rows skipped: {len(self.skipped_rows)}",
                f"Progress: {self.progress_path}",
                f"Verification: {self.verification_path}",
                f"Destination: {self.dest_current}",
                "Re-run the same CSV/folder to resume: valid files are skipped, failures rebuild.",
            ]))
        self.summary_box.show_all()
        self.progress.set_text(f"{ok}/{total} · 100%")
        self.log_line(f"✅ Verified {ok}/{total} · failed {v.get('failed', 0)}")
        if ok == total:
            self.log_line("✅ Library complete and verified.")
        else:
            self.log_line("⚠ Some files failed — re-run to resume.")
        if self.quit_on_done:
            GLib.timeout_add(3000, Gtk.main_quit)

    def on_error(self, message: str) -> None:
        self._set_controls(False)
        self.summary_shown = True
        self.open_btn.set_sensitive(True)
        self.summary_open.set_sensitive(True)
        self.summary_head.set_text("⚠ Build error")
        self.summary_detail.set_text(message)
        self.summary_box.show_all()
        self.log_line(message)
        if self.quit_on_done:
            GLib.timeout_add(2500, Gtk.main_quit)

    def _on_key(self, _widget, event) -> bool:
        if event.keyval == Gdk.KEY_F5 and not self.busy:
            self.start_build()
            return True
        if event.keyval == Gdk.KEY_F8 and self.busy:
            self.cancel_build()
            return True
        if event.keyval == Gdk.KEY_F2:
            self.open_folder()
            return True
        if event.keyval == Gdk.KEY_q and (event.state & Gdk.ModifierType.CONTROL_MASK):
            Gtk.main_quit()
            return True
        return False

    def _resolve_csv(self, value: str) -> tuple[Path, str | None]:
        """Accept a CSV file or a folder. A folder resolves to its only CSV;
        multiple CSVs need an explicit choice (never guess)."""
        p = Path(value)
        if not p.exists():
            return p, f"Path not found: {p}"
        if p.is_dir():
            try:
                csvs = sorted(x for x in p.iterdir()
                              if x.is_file() and x.suffix.lower() == ".csv")
            except OSError as e:
                return p, f"Cannot read folder {p}: {e}"
            if len(csvs) == 1:
                return csvs[0], None
            if len(csvs) > 1:
                names = ", ".join(x.name for x in csvs[:6])
                more = " …" if len(csvs) > 6 else ""
                return None, (f"Multiple CSV files in {p} ({names}{more}). "
                              "Use Choose folder and pick one.")
            return None, f"No .csv file found in {p}"
        return p, None

    def _choose_csv_folder(self, entry: Gtk.Entry) -> None:
        dialog = Gtk.FileChooserDialog(title="Choose folder containing playlist CSV",
                                       parent=self,
                                       action=Gtk.FileChooserAction.SELECT_FOLDER)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Open", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        if dialog.run() == Gtk.ResponseType.OK:
            folder = dialog.get_filename()
            dialog.destroy()
            self._select_csv_in_folder(folder, entry)
        else:
            dialog.destroy()

    def _select_csv_in_folder(self, folder: str, entry: Gtk.Entry) -> None:
        try:
            csvs = sorted(x for x in Path(folder).iterdir()
                          if x.is_file() and x.suffix.lower() == ".csv")
        except OSError as e:
            self.log_line(f"⚠ Cannot read folder {folder}: {e}")
            return
        if len(csvs) == 1:
            entry.set_text(str(csvs[0]))
            self.log_line(f"CSV folder: selected {csvs[0].name}")
            return
        if not csvs:
            self.log_line(f"⚠ No .csv file found in {folder}")
            return
        dialog = Gtk.FileChooserDialog(title="Choose CSV file", parent=self,
                                       action=Gtk.FileChooserAction.OPEN)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Open", Gtk.ResponseType.OK)
        filt = Gtk.FileFilter()
        filt.setName("CSV files")
        filt.add_pattern("*.csv")
        dialog.add_filter(filt)
        dialog.set_current_folder(folder)
        dialog.set_default_response(Gtk.ResponseType.OK)
        if dialog.run() == Gtk.ResponseType.OK:
            entry.set_text(dialog.get_filename())
            self.log_line(f"CSV folder: selected {Path(dialog.get_filename()).name} "
                          f"({len(csvs)} CSV files present)")
        else:
            self.log_line(f"Multiple CSVs in {folder} — choose one; existing path kept.")
        dialog.destroy()

    def open_logs(self) -> None:
        """Developer-only log viewer. Not present on the normal dashboard."""
        buf = self.log_view.get_buffer()
        start, end = buf.get_start_iter(), buf.get_end_iter()
        text = buf.get_text(start, end, True)
        dlg = Gtk.Dialog(title="Build logs (developer mode)", parent=self,
                        flags=Gtk.DialogFlags.MODAL)
        dlg.set_default_size(900, 560)
        box = dlg.get_content_area()
        box.set_spacing(6)
        view = Gtk.TextView()
        view.set_editable(False)
        view.set_wrap_mode(Gtk.WrapMode.WORD)
        view.get_style_context().add_class("textview")
        view.get_buffer().set_text(text or "No logs yet.")
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(view)
        box.pack_start(scroll, True, True, 0)
        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        buttons.set_halign(Gtk.Align.END)
        save_btn = Gtk.Button(label="Save as…")
        close_btn = Gtk.Button(label="Close")
        save_btn.connect("clicked", lambda _b: self._save_logs(text))
        close_btn.connect("clicked", lambda _b: dlg.response(Gtk.ResponseType.CLOSE))
        buttons.pack_start(save_btn, False, False, 0)
        buttons.pack_start(close_btn, False, False, 0)
        box.pack_start(buttons, False, False, 0)
        dlg.show_all()
        dlg.run()
        dlg.destroy()

    def _save_logs(self, text: str) -> None:
        dialog = Gtk.FileChooserDialog(title="Save build log", parent=self,
                                       action=Gtk.FileChooserAction.SAVE)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Save", Gtk.ResponseType.OK)
        dialog.set_current_name("pummy-playlist.log")
        if dialog.run() == Gtk.ResponseType.OK:
            target = Path(dialog.get_filename())
            try:
                target.write_text(text, encoding="utf-8")
                self.log_line(f"Logs saved: {target}")
            except Exception as e:  # noqa: BLE001
                self.log_line(f"⚠ Could not save logs: {e}")
        dialog.destroy()

    def _choose_dest(self, entry: Gtk.Entry) -> None:
        dialog = Gtk.FileChooserDialog(title="Choose destination folder", parent=self,
                                       action=Gtk.FileChooserAction.SELECT_FOLDER)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Open", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        if dialog.run() == Gtk.ResponseType.OK:
            entry.set_text(dialog.get_filename())
        dialog.destroy()

    def run(self) -> None:
        self.show_all()
        self.summary_box.hide()
        self.set_deps()
        if self.start_csv and self.start_dest:
            GLib.timeout_add(400, self.start_build)
        Gtk.main()


def main() -> int:
    parser = argparse.ArgumentParser(prog="pummy-gui",
                                    description="GTK GUI for Pummy Playlist Builder")
    parser.add_argument("--csv", help="playlist CSV (skips chooser and starts immediately)")
    parser.add_argument("--dest", help="destination folder")
    parser.add_argument("--workers", type=int, default=3, help="parallel downloads (default 3)")
    parser.add_argument("--progress-file", help="override progress JSON path")
    parser.add_argument("--verification-file", help="override verification JSON path")
    parser.add_argument("--no-dedupe", action="store_true",
                        help="keep duplicate numbered files instead of keeping the newest")
    parser.add_argument("--quit-on-done", action="store_true",
                        help="exit after the summary (automation/testing)")
    args = parser.parse_args()
    app = PummyGui(args.csv or "", args.dest or "", workers=args.workers,
                   quit_on_done=args.quit_on_done,
                   progress_file=args.progress_file or "",
                   verification_file=args.verification_file or "",
                   no_dedupe=args.no_dedupe)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())