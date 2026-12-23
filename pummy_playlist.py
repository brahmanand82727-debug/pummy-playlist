#!/usr/bin/env python3
"""Pummy Playlist Builder — CSV → verified MP3 library with online cover art.

Default:       GTK GUI (windowed, Kali-friendly)
TUI:           ./pummy-playlist.sh --tui
Headless:      ./pummy-playlist.sh --headless --csv playlist.csv --dest /path/Music
"""
from __future__ import annotations

import argparse
import sys
import time

import pummy_core as core

VERSION = "2.1.0"


def hms(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def print_deps() -> int:
    info = core.check_dependencies()
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401
        gtk_ok = True
    except Exception:  # noqa: BLE001
        gtk_ok = False
    labels = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "yt-dlp": "yt-dlp",
             "mutagen": "mutagen", "pillow": "Pillow", "textual": "textual (TUI)",
             "gtk": "gtk (GUI)"}
    ok = True
    print(f"Pummy Playlist Builder v{VERSION} — dependency check")
    for key, label in labels.items():
        good = gtk_ok if key == "gtk" else bool(info.get(key))
        ok = ok and good
        print(f"  {'✓' if good else '✗'} {label}")
    if not ok:
        print("\nMissing pieces: run ./pummy-playlist.sh (auto-install) or install them.")
        return 1
    print("\nAll dependencies present.")
    return 0


def run_headless(args) -> int:
    skipped: list[int] = []
    manifest = core.load_manifest(args.csv, skip_duplicates=True, skipped_out=skipped)
    if skipped:
        print(f"Skipped {len(skipped)} duplicate rows (same video ID): {skipped}")
    progress_path, verification_path = core.default_paths(
        args.dest, args.progress_file, args.verification_file)

    print(f"Pummy Playlist Builder v{VERSION}")
    print(f"CSV: {args.csv}  ({len(manifest)} tracks)")
    print(f"Destination: {args.dest}")
    print(f"Progress: {progress_path}\n")

    recon = core.reconcile_destination(args.dest, manifest,
                                       dedupe=not args.no_dedupe, log=print)
    if recon["removed"]:
        print(f"Removed {len(recon['removed'])} duplicate file(s).")
    if recon["missing_prefixes"]:
        shown = ", ".join(recon["missing_prefixes"][:10])
        more = " …" if len(recon["missing_prefixes"]) > 10 else ""
        print(f"Missing numbers: {shown}{more}")

    runner = core.BuildRunner(manifest, args.dest, workers=args.workers,
                              progress_path=progress_path)
    start = time.time()

    def on_log(res):
        if res.get("status") == "ok":
            skip = " (skip)" if res.get("skipped") else ""
            print(f"[{res['n']:03d}/{len(manifest)}] ✅ ok{skip} · "
                  f"{res.get('thumb') or 'art'} · {core.human_size(res.get('size'))} · "
                  f"{core.fmt_dur(res.get('duration'))} · {res['title'][:70]}", flush=True)
        else:
            attempts = res.get("attempts")
            attempt_txt = f" · attempt {attempts}" if attempts else ""
            print(f"[{res['n']:03d}/{len(manifest)}] ❌ "
                  f"{res.get('friendly') or res.get('error') or 'failed'}{attempt_txt} · "
                  f"{res['title'][:70]}", flush=True)

    def on_retry(attempt, pending):
        print(f"↻ Retry {attempt}/{runner.max_attempts} — {len(pending)} failed track(s); "
              "automatic retry started.", flush=True)

    data = runner.run(on_log=on_log, on_retry=on_retry)
    print(f"\nBuild done in {hms(time.time() - start)} — "
          f"done {data['done']}/{data['total']}, failed {len(data['failed'])}, "
          f"attempt {data.get('attempt', 1)}/{data.get('max_attempts', 3)}")
    if data.get("retrying"):
        print("Retry loop still active? (unexpected — check log)")
    failed_rows = [r for r in data.get("files", []) if r.get("status") != "ok"]
    for r in failed_rows[:20]:
        print(f"  [{r['n']:03d}] {r.get('friendly') or r.get('error') or 'failed'} "
              f"(attempt {r.get('attempts', '?')}) · {r['title'][:70]}")
    if len(failed_rows) > 20:
        print(f"  … and {len(failed_rows) - 20} more")
    if data["cancelled"]:
        print("Cancelled — finished files kept. Re-run to resume.")
        return 130

    print("Verifying …", flush=True)
    v = core.verify_library(manifest, args.dest, runner.covers_dir)
    core.write_json(verification_path, v)
    print(f"Verified {v['ok']}/{v['total']} · failed {v['failed']}")
    print(f"Progress:     {progress_path}")
    print(f"Verification: {verification_path}")
    if v["ok"] == v["total"]:
        print("✅ Library complete and verified.")
        return 0
    print("⚠ Some files failed — re-run: valid files are skipped, failures rebuild.")
    return 1


def launch_tui(args) -> int:
    if not core.check_dependencies().get("textual"):
        print("textual is not installed. Run ./pummy-playlist.sh (auto-installs), or:")
        print("  python3 -m pip install --user textual")
        return 1
    from pummy_tui import PummyApp

    app = PummyApp(start_csv=args.csv or "", start_dest=args.dest or "",
                   no_dedupe=args.no_dedupe,
                   progress_file=args.progress_file or "",
                   verification_file=args.verification_file or "")
    app.run()
    return 0


def launch_gui(args) -> int:
    try:
        from pummy_gui import PummyGui
    except Exception as e:  # noqa: BLE001 - explain the missing GUI stack
        if args.gui:
            print(f"GTK GUI unavailable: {e}", file=sys.stderr)
            print("Install: sudo apt install python3-gi gir1.2-gtk-3.0 python3-mutagen python3-pil",
                  file=sys.stderr)
            return 1
        if core.check_dependencies().get("textual"):
            print(f"GUI unavailable ({e}) — opening the TUI instead.")
            return launch_tui(args)
        print(f"GUI unavailable ({e}). Install GTK/GTK3 or use --tui after installing textual.",
              file=sys.stderr)
        return 1
    app = PummyGui(start_csv=args.csv or "", start_dest=args.dest or "",
                   workers=args.workers, quit_on_done=args.quit_on_done,
                   progress_file=args.progress_file or "",
                   verification_file=args.verification_file or "",
                   no_dedupe=args.no_dedupe, dev_mode=args.dev)
    app.run()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="pummy-playlist",
        description="CSV → MP3 with real online cover art, verified for Mixxx.")
    parser.add_argument("--csv", help="playlist CSV (Title,Channel,URL,Upload Date,Views)")
    parser.add_argument("--dest", help="destination folder for the MP3s")
    parser.add_argument("--workers", type=int, default=3, help="parallel downloads (default 3)")
    parser.add_argument("--progress-file", help="override progress JSON path")
    parser.add_argument("--verification-file", help="override verification JSON path")
    parser.add_argument("--no-dedupe", action="store_true",
                        help="keep duplicate numbered files instead of keeping the newest")
    parser.add_argument("--headless", action="store_true",
                        help="run build + verify in the console (no TUI)")
    parser.add_argument("--gui", action="store_true", help="force the GTK GUI (default)")
    parser.add_argument("--tui", action="store_true", help="launch the Textual TUI")
    parser.add_argument("--quit-on-done", action="store_true",
                        help="GUI: exit automatically after the summary")
    parser.add_argument("--dev", action="store_true",
                        help="GUI dev mode: show the Logs (dev) button")
    parser.add_argument("--check-deps", action="store_true", help="print dependency status")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args()

    if args.check_deps:
        return print_deps()
    if args.headless:
        if not args.csv or not args.dest:
            print("--headless needs --csv and --dest", file=sys.stderr)
            return 2
        return run_headless(args)
    if args.tui:
        return launch_tui(args)
    return launch_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())