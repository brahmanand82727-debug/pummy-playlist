"""Textual TUI for the Pummy Playlist Builder.

CSV + destination -> live build dashboard (per-file table, progress bar,
ETA) -> independent verification -> summary. Progress JSON is written to the
Live Monitor paths when /home/pummy/live-monitor exists, so the desktop
dashboard shows the same run.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, Footer, Input, Label, RichLog, Static

import pummy_core as core
from pummy_core import fmt_dur, human_size

BANNER = """
[bold #b18cff]  P U M M Y   P L A Y L I S T   B U I L D E R[/]
[dim]  CSV → MP3 + real online cover art → verified → Mixxx-ready[/]
[dim] v2.1 · Kali Linux friendly · [bold #7ee787]Protected by pummy rajput[/][/]
"""


def status_mark(res: dict) -> str:
    if res.get("status") == "ok":
        return "✅ ok" + (" ·skip" if res.get("skipped") else "")
    if res.get("status") == "failed":
        return "❌ fail"
    return "⏳ wait"


class PummyApp(App):
    CSS = """
    Screen { background: #12101a; }
    #banner { background: #1b1035; color: #e9dfff; padding: 1 2; border: round #7c5cff; }
    #setup { height: auto; padding: 1 2; background: #171226; border: round #3a2b5e; }
    #setup Horizontal { height: auto; }
    #setup Label { width: 12; color: #b9a7e0; }
    #csv, #dest { width: 1fr; }
    #workers { width: 8; }
    #deps { height: auto; color: #9d8fc9; padding: 1 0 0 0; }
    #bar { height: 1; color: #b18cff; padding: 0 2; }
    #stats { height: auto; color: #d8cbfa; padding: 0 2; }
    #files { height: 1fr; background: #141021; border: round #3a2b5e; }
    #log { height: 11; background: #0c0a12; border: round #3a2b5e; }
    #summary { height: auto; padding: 1 2; background: #0e2a1c; color: #cdf3d8; display: none; }
    Button { margin: 0 1; min-width: 12; height: 3; }
    #start, #cancel, #open, #quit { width: 1fr; }
    #start { min-width: 16; }
    Footer { background: #171226; color: #b9a7e0; }
    """

    BINDINGS = [
        Binding("f5", "start", "Start build"),
        Binding("f8", "cancel", "Cancel"),
        Binding("f2", "open", "Open folder"),
        Binding("f10", "quit", "Quit"),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    def __init__(self, start_csv: str = "", start_dest: str = "", no_dedupe: bool = False,
                 progress_file: str = "", verification_file: str = ""):
        super().__init__()
        self.start_csv = start_csv
        self.start_dest = start_dest
        self.no_dedupe = no_dedupe
        self.progress_file = progress_file
        self.verification_file = verification_file
        self.busy = False
        self.runner = None
        self.build_start = 0.0
        self.manifest: list[dict] = []
        self.results_map: dict[int, dict] = {}
        self.progress_path = None
        self.verification_path = None
        self.dest_current = ""
        self.summary_shown = False
        self.skipped_rows: list[int] = []

    # ---------- layout ----------
    def compose(self) -> ComposeResult:
        yield Static(Text.from_markup(BANNER), id="banner")
        with Vertical(id="setup"):
            with Horizontal():
                yield Label("CSV file")
                yield Input(value=self.start_csv, placeholder="/path/playlist.csv", id="csv")
                yield Label("Destination")
                yield Input(value=self.start_dest, placeholder="/media/pummy/hdd/Music", id="dest")
            with Horizontal():
                yield Label("Workers")
                yield Input("3", id="workers", classes="small")
                yield Button("▶ Start build", id="start", variant="primary")
                yield Button("⏹ Cancel", id="cancel", disabled=True)
                yield Button("📂 Open folder", id="open", disabled=True)
                yield Button("Quit", id="quit")
            yield Static("", id="deps")
        yield Static("", id="bar")
        yield Static("", id="stats")
        yield DataTable(id="files", zebra_stripes=True)
        yield RichLog(id="log", max_lines=400)
        yield Static("", id="summary")
        yield Footer()

    def on_mount(self):
        table = self.query_one("#files", DataTable)
        table.add_column("#", key="n", width=5)
        table.add_column("Title", key="title")
        table.add_column("Status", key="status", width=11)
        table.add_column("Art source", key="art", width=14)
        table.add_column("Size", key="size", width=9)
        table.add_column("Duration", key="dur", width=9)
        self.set_deps()
        # Keep elapsed/ETA moving between items (paint() was item-only).
        self.set_interval(1.0, self.paint)
        if self.start_csv and self.start_dest:
            self.action_start()
        else:
            self.query_one("#csv", Input).focus()

    # ---------- helpers ----------
    def write_log(self, msg: str) -> None:
        try:
            self.query_one("#log", RichLog).write(msg)
        except Exception:
            pass

    def set_deps(self) -> None:
        info = core.check_dependencies()
        missing = [k for k in ("ffmpeg", "ffprobe", "yt-dlp", "mutagen", "pillow")
                   if not info.get(k)]
        dest = self.query_one("#dest", Input).value.strip() or "/media/pummy/hdd/Music"
        p, v = core.default_paths(dest)
        if missing:
            txt = "⚠ Missing: " + ", ".join(missing) + " — run ./pummy-playlist.sh for auto-install"
        else:
            txt = "✓ Dependencies ready (ffmpeg, ffprobe, yt-dlp, mutagen, Pillow)"
        txt += f"\nDesktop progress: {p}\nVerification: {v}"
        self.query_one("#deps", Static).update(txt)

    def counts(self) -> tuple[int, int]:
        done = sum(1 for r in self.results_map.values() if r.get("status") == "ok")
        failed = sum(1 for r in self.results_map.values() if r.get("status") == "failed")
        return done, failed

    def paint(self) -> None:
        total = len(self.manifest)
        done, failed = self.counts()
        filled = int((done / total) * 30) if total else 0
        bar = "█" * filled + "░" * (30 - filled)
        color = "bold green" if (total and failed == 0 and done == total) else (
            "bold #b18cff" if done < total else "bold #ff6b6b")
        pct = (done * 100 // total) if total else 0
        self.query_one("#bar", Static).update(
            Text.assemble((bar + f"  {done}/{total} ({pct}%)", color)))
        current = ""
        if self.runner is not None:
            current = self.runner.current or ""
        if len(current) > 64:
            current = current[:63] + "…"
        el = time.time() - self.build_start if self.build_start else 0.0
        eta = (el / done * (total - done)) if done and total else 0.0

        def hms(s: float) -> str:
            s = int(s)
            if s >= 3600:
                return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"
            return f"{s // 60}:{s % 60:02d}"

        self.query_one("#stats", Static).update(
            f"Done {done}/{total} · Failed {failed} · Current: {current or '—'} · "
            f"Elapsed {hms(el)} · ETA {hms(eta)}")

    def set_running(self, running: bool) -> None:
        self.busy = running
        self.query_one("#start", Button).disabled = running
        self.query_one("#cancel", Button).disabled = not running
        self.query_one("#csv", Input).disabled = running
        self.query_one("#dest", Input).disabled = running
        self.query_one("#workers", Input).disabled = running
        if not running:
            self.query_one("#open", Button).disabled = not self.summary_shown

    def on_item(self, res: dict) -> None:
        self.results_map[res["n"]] = res
        table = self.query_one("#files", DataTable)
        key = str(res["n"])
        if key not in self.seen:
            table.add_row(str(res["n"]), res["title"], status_mark(res),
                          res.get("thumb") or "—", human_size(res.get("size")),
                          fmt_dur(res.get("duration")), key=key)
            self.seen.add(key)
        else:
            table.update_cell(key, "status", status_mark(res))
            table.update_cell(key, "art", res.get("thumb") or "—")
            table.update_cell(key, "size", human_size(res.get("size")))
            table.update_cell(key, "dur", fmt_dur(res.get("duration")))
        self.paint()

    # ---------- actions ----------
    def action_start(self) -> None:
        if self.busy:
            return
        csv_path = self.query_one("#csv", Input).value.strip()
        dest = self.query_one("#dest", Input).value.strip()
        try:
            workers = int(self.query_one("#workers", Input).value.strip() or "3")
        except ValueError:
            workers = 3
        if not csv_path or not dest:
            self.write_log("⚠ Provide a CSV file and a destination folder first.")
            return
        if self.progress_file:
            self.progress_path = Path(self.progress_file)
            self.verification_path = (Path(self.verification_file) if self.verification_file
                                      else self.progress_path.with_name(
                                          self.progress_path.stem + "_verification.json"))
        else:
            self.progress_path, self.verification_path = core.default_paths(dest)
        self.dest_current = dest
        self.summary_shown = False
        self.query_one("#summary", Static).styles.display = "none"
        self.set_running(True)
        self._run_build(csv_path, dest, workers)

    @work(thread=True, exclusive=True, group="build")
    def _run_build(self, csv_path: str, dest: str, workers: int, items=None, seed: bool = False) -> None:
        try:
            skipped: list[int] = []
            manifest = core.load_manifest(csv_path, skip_duplicates=True,
                                         skipped_out=skipped)
        except Exception as e:
            self.call_from_thread(self.write_log, f"CSV error: {e}")
            self.call_from_thread(self.set_running, False)
            return
        if skipped:
            self.call_from_thread(self.write_log,
                f"Skipped {len(skipped)} duplicate rows (same video ID): {skipped}")
            self.call_from_thread(self.set_skipped, skipped)
        self.call_from_thread(self._prepare, manifest, dest)
        try:
            recon = core.reconcile_destination(
                dest, manifest, dedupe=not self.no_dedupe,
                log=lambda m: self.call_from_thread(self.write_log, m))
            self.call_from_thread(self.write_log,
                f"Destination: {dest} · {len(manifest)} tracks · "
                f"mp3s present: {recon['mp3_files']} · duplicates removed: {len(recon['removed'])}")
            runner = core.BuildRunner(manifest, dest, workers=workers,
                                      progress_path=self.progress_path,
                                      seed_from_progress=seed)
            self.runner = runner
            self.build_start = time.time()

            def on_item(res):
                self.call_from_thread(self.on_item, res)

            def on_log(res):
                self.call_from_thread(self.write_log, self.format_result(res))

            def on_retry(attempt, pending):
                self.call_from_thread(self.write_log,
                    f"↻ Retry {attempt}/{runner.max_attempts} — "
                    f"{len(pending)} failed track(s); automatic retry started.")

            data = runner.run(items=items or manifest, on_item=on_item,
                             on_log=on_log, on_retry=on_retry)
            if data.get("cancelled"):
                self.call_from_thread(self.write_log, "⏹ Cancelled — finished files are kept.")
                self.call_from_thread(self.show_cancelled, data)
                return
            self.call_from_thread(self.write_log, "Verifying files …")
            v = core.verify_library(manifest, dest, runner.covers_dir)
            core.write_json(self.verification_path, v)
            self.call_from_thread(self.show_summary, data, v)
        except Exception as e:
            self.call_from_thread(self.write_log, f"Build error: {e}")
            self.call_from_thread(self.set_running, False)

    def set_skipped(self, rows: list[int]) -> None:
        self.skipped_rows = rows

    def _prepare(self, manifest: list[dict], dest: str) -> None:
        self.manifest = manifest
        self.results_map = {i["n"]: {"n": i["n"], "title": i["title"],
                                    "status": "pending"} for i in manifest}
        self.seen = set()
        self.query_one("#files", DataTable).clear()
        self.paint()

    def format_result(self, res: dict) -> str:
        if res.get("status") == "ok":
            skip = " (skipped)" if res.get("skipped") else ""
            return (f"[{res['n']:03d}] ✅ ok{skip} · {res.get('thumb') or 'art'} · "
                    f"{human_size(res.get('size'))} · {fmt_dur(res.get('duration'))} · "
                    f"{res['title'][:70]}")
        attempts = res.get("attempts")
        attempt_txt = f" · attempt {attempts}" if attempts else ""
        return (f"[{res['n']:03d}] ❌ {res.get('friendly') or res.get('error') or 'failed'}"
                f"{attempt_txt} · {res['title'][:70]}")

    def show_cancelled(self, data: dict) -> None:
        self.set_running(False)
        self.summary_shown = True
        self.query_one("#summary", Static).styles.display = "block"
        self.query_one("#summary", Static).update(
            "⏹ Cancelled — finished files are kept. Run again to resume.\n"
            f"Progress: {self.progress_path}")

    def show_summary(self, data: dict, v: dict) -> None:
        self.set_running(False)
        self.summary_shown = True
        skipped = sum(1 for r in self.results_map.values() if r.get("skipped"))
        retried = sum(1 for r in self.results_map.values() if r.get("retried"))
        failed_rows = [r for r in self.results_map.values() if r.get("status") != "ok"]
        ok = v["ok"]
        extra = []
        if retried:
            extra.append(f"Auto-retries used: {retried} track(s) after failure (up to 3 attempts).")
        if failed_rows:
            extra.append("Needs attention:")
            for r in failed_rows[:10]:
                extra.append(f"  [{r.get('n', 0):03d}] "
                             f"{r.get('friendly') or r.get('error') or 'failed'} "
                             f"(attempt {r.get('attempts', '?')})")
            if len(failed_rows) > 10:
                extra.append(f"  … and {len(failed_rows) - 10} more")
        txt = (f"{head}\n" + "\n".join(extra) + "\n"
               f"Skips (already valid): {skipped}\n"
               f"Duplicate rows skipped: {len(self.skipped_rows)}\n"
               f"Progress: {self.progress_path}\n"
               f"Verification: {self.verification_path}\n"
               f"Destination: {self.dest_current}\n"
               f"Re-run the same command to resume: valid files are skipped, failures rebuild.")
        self.query_one("#summary", Static).update(txt)
        self.query_one("#summary", Static).styles.display = "block"
        self.query_one("#open", Button).disabled = False
        self.paint()

    def action_cancel(self) -> None:
        if self.runner is not None:
            self.runner.stop.set()
            self.write_log("⏹ Cancelling after the current file …")

    def action_open(self) -> None:
        if not self.dest_current:
            return
        try:
            subprocess.Popen(["xdg-open", self.dest_current],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            self.write_log(f"⚠ Could not open folder: {e}")

    def action_quit(self) -> None:
        self.exit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "start":
            self.action_start()
        elif bid == "cancel":
            self.action_cancel()
        elif bid == "open":
            self.action_open()
        elif bid == "quit":
            self.action_quit()
