"""Core pipeline for the Pummy Playlist Builder.

CSV -> MP3 with the real online YouTube thumbnail embedded -> per-file
verification -> atomic progress JSON for the Live Monitor dashboard.

No credentials are read, stored or sent anywhere: downloads use no cookies
unless the caller explicitly passes a cookie file.
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

MIN_FILE_BYTES = 50_000
THUMB_QUALITIES = ("maxresdefault", "hq720", "sddefault", "hqdefault", "mqdefault")
VIDEO_ID_RE = re.compile(r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/|/live/)([A-Za-z0-9_-]{11})")
PREFIX_RE = re.compile(r"^(\d{3})\s*- ")
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


class ManifestError(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sanitize_title(title: str, maxlen: int = 120) -> str:
    """One sanitizer for build, verify and dedupe (never two)."""
    t = (title or "").strip()
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", t)
    t = "".join(ch for ch in t
                if unicodedata.category(ch)[0] in "LMN" or ch in " .,-'&()[]")
    t = re.sub(r"\s+", " ", t).strip(" .")
    if not t:
        t = "track"
    if len(t) > maxlen:
        t = t[:maxlen].rstrip(" .,-")
    return t


def dedupe_by_video_id(manifest: list[dict]) -> tuple[list[dict], list[int]]:
    """Keep the first row per YouTube video ID; drop exact re-uploads of the same video."""
    seen: set[str] = set()
    kept: list[dict] = []
    skipped: list[int] = []
    for item in manifest:
        vid = item.get("vid") or ""
        if vid and vid in seen:
            skipped.append(item["n"])
            continue
        if vid:
            seen.add(vid)
        kept.append(item)
    return kept, skipped


def human_size(num) -> str:
    if not num:
        return "—"
    b = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024 or unit == "GB":
            return f"{int(b)}B" if unit == "B" else f"{b:.1f}{unit}"
        b /= 1024
    return f"{b:.1f}GB"


def fmt_dur(d) -> str:
    if not d:
        return "—"
    d = int(d)
    return f"{d // 60}:{d % 60:02d}"


def extract_video_id(url: str) -> str:
    m = VIDEO_ID_RE.search(url or "")
    return m.group(1) if m else ""


def load_manifest(csv_path, skip_duplicates: bool = False,
                  skipped_out: list | None = None) -> list[dict]:
    """Parse CSV into [{n,title,channel,url,vid}] in source order.

    Aborts on any row without an extractable video ID (never guesses).
    With skip_duplicates, keeps the first row per video ID and appends the
    dropped row numbers to skipped_out.
    """
    csv_path = Path(csv_path)
    if not csv_path.is_file():
        raise ManifestError(f"CSV not found: {csv_path}")
    items: list[dict] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ManifestError("CSV has no header row")
        fields = {(f or "").replace("\ufeff", "").strip().lower(): f for f in reader.fieldnames}

        def col(*names):
            for n in names:
                if n in fields:
                    return fields[n]
            return None

        tcol = col("title", "song", "name")
        ucol = col("url", "link", "video url", "youtube url")
        icol = col("id", "video id")
        if tcol is None or ucol is None:
            raise ManifestError(
                "CSV needs Title and URL columns; found: " + ", ".join(reader.fieldnames))
        for line, row in enumerate(reader, start=2):
            title = (row.get(tcol) or "").strip()
            url = (row.get(ucol) or "").strip()
            vid = ((row.get(icol) or "").strip() if icol else "")
            if not vid:
                vid = extract_video_id(url)
            if not title and not vid:
                continue
            if not vid:
                raise ManifestError(f"Row {line}: no video ID in URL: {url!r}")
            if not title:
                title = vid
            items.append({"n": len(items) + 1, "title": title,
                          "channel": (row.get(col("channel", "artist")) or "").strip(),
                          "url": url, "vid": vid})
    if not items:
        raise ManifestError("No usable rows found in CSV")
    if skip_duplicates:
        kept, skipped = dedupe_by_video_id(items)
        if skipped_out is not None:
            skipped_out.extend(skipped)
        return kept
    vids = [i["vid"] for i in items]
    dupes = sorted({v for v in vids if vids.count(v) > 1})
    if dupes:
        raise ManifestError("Duplicate video IDs: " + ", ".join(dupes[:5]))
    return items


def reconcile_destination(dest, manifest, dedupe=True, log=print) -> dict:
    """Inspect the destination before building: counts, duplicate prefixes, missing."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    files = [f for f in os.listdir(dest) if f.lower().endswith(".mp3")]
    groups: dict[str | None, list[str]] = {}
    for f in files:
        m = PREFIX_RE.match(f)
        groups.setdefault(m.group(1) if m else None, []).append(f)
    duplicates = {k: sorted(v) for k, v in groups.items() if len(v) > 1}
    removed: list[str] = []
    if dedupe:
        for k, v in duplicates.items():
            if k is None:
                continue
            for old in sorted(v, key=lambda x: os.path.getmtime(dest / x))[:-1]:
                try:
                    os.remove(dest / old)
                    removed.append(old)
                except OSError as e:
                    log(f"  ! could not remove duplicate {old}: {e}")
    expected = {f"{i['n']:03d}" for i in manifest}
    have = {k for k in groups if k in expected}
    return {
        "mp3_files": len(files),
        "prefixes": len(have),
        "duplicates": duplicates,
        "removed": removed,
        "missing_prefixes": sorted(expected - have),
    }


def _ffprobe_json(path) -> dict:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[:300] or "ffprobe failed")
    return json.loads(p.stdout or "{}")


def quick_check(path) -> tuple[bool, dict]:
    """1 audio stream + 1 attached picture + clean full decode + sane size/duration."""
    path = Path(path)
    if not path.is_file():
        return False, {"error": "missing"}
    size = path.stat().st_size
    if size < MIN_FILE_BYTES:
        return False, {"error": f"too small ({size} bytes)"}
    try:
        info = _ffprobe_json(path)
    except Exception as e:
        return False, {"error": str(e)}
    streams = info.get("streams", [])
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    pics = [s for s in streams if s.get("codec_type") == "video"
            and s.get("disposition", {}).get("attached_pic") == 1]
    if len(audio) != 1:
        return False, {"error": f"{len(audio)} audio streams"}
    if len(pics) != 1:
        return False, {"error": f"{len(pics)} cover streams"}
    try:
        duration = float(info.get("format", {}).get("duration", 0))
    except ValueError:
        duration = 0.0
    if duration <= 1:
        return False, {"error": f"bad duration {duration}"}
    dec = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
                         capture_output=True, text=True)
    if dec.returncode != 0 or dec.stderr.strip():
        return False, {"error": "decode error: " + dec.stderr.strip()[:200]}
    return True, {"size": size, "duration": round(duration, 1)}


def _get_jpeg(url: str, dest: Path) -> bool:
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                  "Accept": "image/jpeg,image/*"})
        with urllib.request.urlopen(req, timeout=25) as r:
            data = r.read(2_000_000)
    except Exception:
        return False
    if len(data) <= 5000 or not data.startswith(b"\xff\xd8"):
        return False
    tmp = Path(str(dest) + ".part")
    tmp.write_bytes(data)
    try:
        from PIL import Image
        with Image.open(tmp) as im:
            im.verify()
        os.replace(tmp, dest)
        return True
    except Exception:
        tmp.unlink(missing_ok=True)
        return False


def fetch_thumbnail(vid: str, dest: Path, ytdlp: list[str]) -> str | None:
    """Real online artwork: direct i.ytimg cascade, then yt-dlp extraction.

    Never a generated placeholder. Returns the source name or None.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for q in THUMB_QUALITIES:
        if _get_jpeg(f"https://i.ytimg.com/vi/{vid}/{q}.jpg", dest):
            return q
    tmpdir = Path(tempfile.mkdtemp(prefix="thumb_"))
    try:
        cmd = ytdlp + ["--no-playlist", "--skip-download", "--write-thumbnail",
                       "--convert-thumbnails", "jpg",
                       "-o", str(tmpdir / "%(id)s.%(ext)s"),
                       f"https://music.youtube.com/watch?v={vid}"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        jpgs = [x for x in tmpdir.glob("*.jpg") if x.stat().st_size > 5000]
        if p.returncode == 0 and jpgs:
            jpgs.sort(key=lambda x: x.stat().st_size, reverse=True)
            shutil.move(str(jpgs[0]), str(dest))
            return "ytdlp"
    except Exception:
        pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return None


def build_item(item, dest, tmp_root, ytdlp, covers_dir=None) -> dict:
    """One item: download -> thumbnail -> mux -> atomic move -> quick check."""
    n = item["n"]
    out = Path(dest) / f"{n:03d} - {sanitize_title(item['title'])}.mp3"
    res = {"n": n, "title": item["title"], "vid": item["vid"],
           "file": out.name, "status": "failed", "error": ""}

    if out.is_file():
        ok, info = quick_check(out)
        if ok:
            res.update(status="ok", skipped=True, size=info["size"], duration=info["duration"])
            if covers_dir:
                cache = Path(covers_dir) / f"{n:03d}.jpg"
                if cache.exists():
                    res["thumb"] = "cached"
                else:
                    src = fetch_thumbnail(item["vid"], cache, ytdlp)
                    if src:
                        res["thumb"] = src
            return res
        res["error"] = "existing file failed check - rebuilding"

    tmpdir = Path(tempfile.mkdtemp(prefix=f"pummy_{n:03d}_", dir=str(tmp_root)))
    try:
        cmd = ytdlp + ["--no-playlist", "--no-warnings", "-f", "bestaudio/best",
                       "--extract-audio", "--audio-format", "mp3", "--audio-quality", "0",
                       "-o", str(tmpdir / "audio.%(ext)s"), item["url"]]
        p = subprocess.run(cmd, capture_output=True, text=True)
        mp3s = sorted(tmpdir.glob("*.mp3"), key=lambda x: x.stat().st_size, reverse=True)
        if p.returncode != 0 or not mp3s:
            lines = (p.stderr or "").strip().splitlines()
            raise RuntimeError((lines[-1] if lines else "download failed")[:300])
        cover = tmpdir / "cover.jpg"
        src = fetch_thumbnail(item["vid"], cover, ytdlp)
        if not src:
            raise RuntimeError("no online thumbnail available for this video")
        part = Path(str(out) + ".part.mp3")  # ffmpeg needs a known extension
        mux = ["ffmpeg", "-y", "-v", "error", "-i", str(mp3s[0]), "-i", str(cover),
               "-map", "0:a", "-map", "1:v", "-c:a", "copy", "-c:v", "mjpeg",
               "-id3v2_version", "3", str(part)]
        p = subprocess.run(mux, capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError("ffmpeg mux failed: " + p.stderr.strip()[:300])
        ok, info = quick_check(part)
        if not ok:
            raise RuntimeError("built file failed check: " + info.get("error", "?"))
        os.replace(part, out)
        if covers_dir:
            shutil.copyfile(cover, Path(covers_dir) / f"{n:03d}.jpg")
        res.update(status="ok", skipped=False, thumb=src,
                   size=info["size"], duration=info["duration"])
        return res
    except Exception as e:
        res["error"] = str(e)[:400]
        return res
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def images_match(image_bytes: bytes, cover_path) -> bool | None:
    """ffmpeg re-encodes JPEGs, so compare perceptually (32x32 gray, diff < 12)."""
    try:
        import io
        from PIL import Image, ImageChops
        a = Image.open(io.BytesIO(image_bytes)).convert("L").resize((32, 32))
        b = Image.open(cover_path).convert("L").resize((32, 32))
        hist = ImageChops.difference(a, b).convert("L").histogram()
        diff = sum(i * c for i, c in enumerate(hist)) / (32 * 32)
        return diff < 12
    except Exception:
        return None


def verify_library(manifest, dest, covers_dir=None) -> dict:
    """Independent per-file verification against the destination."""
    dest = Path(dest)
    out: list[dict] = []
    ok_count = 0
    for item in manifest:
        n = item["n"]
        entry = {"n": n, "title": item["title"], "file": "", "ok": False, "error": ""}
        cands = sorted(dest.glob(f"{n:03d} - *.mp3")) if dest.is_dir() else []
        if len(cands) != 1:
            entry["error"] = f"expected 1 file for {n:03d}, found {len(cands)}"
            out.append(entry)
            continue
        f = cands[0]
        entry["file"] = f.name
        try:
            entry["size"] = f.stat().st_size
            ok, info = quick_check(f)
            if not ok:
                entry["error"] = info.get("error", "check failed")
                out.append(entry)
                continue
            entry["duration"] = info["duration"]
            try:
                from mutagen.id3 import ID3
                apic = ID3(f).getall("APIC")
                entry["apic_frames"] = len(apic)
                if apic:
                    if covers_dir:
                        cov = Path(covers_dir) / f"{n:03d}.jpg"
                        entry["cover_match"] = images_match(apic[0].data, cov) if cov.exists() else None
                    else:
                        entry["cover_match"] = None
            except Exception as e:
                entry["apic_frames"] = 0
                entry["error"] = "ID3 read failed: " + str(e)[:200]
                out.append(entry)
                continue
            entry["ok"] = entry.get("cover_match") is not False
        except Exception as e:
            entry["error"] = str(e)[:300]
        if entry["ok"]:
            ok_count += 1
        out.append(entry)
    return {
        "total": len(manifest),
        "ok": ok_count,
        "failed": len(manifest) - ok_count,
        "generated_at": now_iso(),
        "files": sorted(out, key=lambda x: x["n"]),
    }


def write_json(path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def default_paths(dest, progress_override=None, verification_override=None):
    """Live Monitor paths when present, else per-destination cache."""
    if progress_override:
        p = Path(progress_override)
        v = Path(verification_override) if verification_override else p.with_name(p.stem + "_verification.json")
        return p, v
    lm = Path("/home/pummy/live-monitor")
    if lm.is_dir():
        return lm / "progress.json", lm / "verification.json"
    cache = Path(dest) / ".pummy_build"
    return cache / "progress.json", cache / "verification.json"


def default_ytdlp() -> list[str]:
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        return ["yt-dlp"]


def settings_path() -> Path:
    """Key-based user settings (last CSV/folder/workers)."""
    base = os.environ.get("PUMMY_SETTINGS_DIR")
    if base:
        return Path(base).expanduser() / "settings.json"
    return Path.home() / ".config" / "pummy-playlist" / "settings.json"


def load_settings() -> dict:
    data = {"csv": "", "dest": "", "workers": 3}
    try:
        raw = json.loads(settings_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data["csv"] = str(raw.get("csv") or "")
            data["dest"] = str(raw.get("dest") or "")
            try:
                data["workers"] = max(1, min(8, int(raw.get("workers", 3))))
            except Exception:
                data["workers"] = 3
    except Exception:
        pass
    return data


def save_settings(data: dict) -> bool:
    """Persist paths/workers atomically. Returns False instead of raising."""
    try:
        payload = {
            "csv": str(data.get("csv") or ""),
            "dest": str(data.get("dest") or ""),
            "workers": max(1, min(8, int(data.get("workers", 3)))),
        }
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def friendly_reason(error: str) -> str:
    """Human-language reason for a failed download (no passwords/tokens)."""
    e = (error or "").lower()
    if "403" in e or "forbidden" in e:
        return ("YouTube/Proxy ne download block kiya (403). Kuch minutes baad dobara "
                "try karein; age/private/region issue ho sakti hai.")
    if "404" in e or "video unavailable" in e or "video is unavailable" in e or "unavailable" in e:
        return "Video available nahi (404/private/delete). Link ya video ID check karein."
    if "sign in to confirm your age" in e or "age-restricted" in e:
        return ("Age-restricted video. Browser me khol ke age/cookies check karein; "
                "app koi credentials use nahi karta.")
    if "private" in e:
        return "Private video. Owner ko public karane ke liye ya link dobara lein."
    if "premium" in e or "members-only" in e:
        return "Premium/members-only content; yahan download nahi hota."
    if ("http error 5" in e or "timed out" in e or "connection" in e
            or "temporary failure" in e or "could not resolve" in e):
        return "Network/server issue. Dobara try karein; baar-baar fail ho to internet/YouTube check karein."
    if "ffmpeg" in e or "mux failed" in e:
        return "ffmpeg/mux issue. ffmpeg update karke dobara try karein."
    if ("no video types" in e or "unsupported" in e or "requested format" in e
            or "no video formats" in e):
        return "Video/format unavailable. Link/format check karein."
    if "no online thumbnail" in e:
        return "Cover art nahi mila; YouTube thumbnail block ho sakta hai. Dobara try karein."
    if "existing file failed check" in e:
        return "Purana file corrupt/patch nahi hua; dobara rebuild kar raha hoon."
    return "Download fail: " + (error.strip()[:300] or "unknown error")


def check_dependencies() -> dict[str, bool]:
    info = {
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "ffprobe": shutil.which("ffprobe") is not None,
        "yt-dlp": bool(default_ytdlp()),
        "mutagen": _importable("mutagen"),
        "pillow": _importable("PIL"),
        "textual": _importable("textual"),
    }
    return info


def _importable(module: str) -> bool:
    try:
        __import__(module)
        return True
    except Exception:
        return False


class BuildRunner:
    """Resumable, threaded build with atomic progress recomputation."""

    def __init__(self, manifest, dest, workers=3, progress_path=None, covers_dir=None,
                 seed_from_progress=False, max_attempts=3):
        self.manifest = manifest
        self.dest = Path(dest)
        self.workers = max(1, workers)
        self.max_attempts = max(1, int(max_attempts))
        self.progress_path = Path(progress_path) if progress_path else None
        self.covers_dir = Path(covers_dir) if covers_dir else self.dest / ".pummy_build" / "covers"
        self.ytdlp = default_ytdlp()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.current = ""
        self.cancelled = False
        self.attempt = 0
        self.retrying = False
        self.started = now_iso()
        self.tmp_root = self.dest / ".pummy_build" / "tmp"
        self.tmp_root.mkdir(parents=True, exist_ok=True)
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        self.results = {i["n"]: {"n": i["n"], "title": i["title"], "vid": i["vid"],
                                "status": "pending"} for i in manifest}
        if seed_from_progress and self.progress_path.exists():
            try:
                old = json.loads(self.progress_path.read_text(encoding="utf-8"))
                if old.get("total") == len(manifest):
                    for f in old.get("files", []):
                        if isinstance(f.get("n"), int):
                            self.results[f["n"]] = f
            except Exception:
                pass

    def _snapshot(self) -> dict:
        with self.lock:
            files = [self.results[i["n"]] for i in self.manifest]
            done = sum(1 for f in files if f.get("status") == "ok")
            failed = [f["n"] for f in files if f.get("status") == "failed"]
            complete = (not failed) and all(f.get("status") == "ok" for f in files) and not self.cancelled
            return {
                "total": len(self.manifest),
                "done": done,
                "failed": failed,
                "current": self.current,
                "started": self.started,
                "updated": now_iso(),
                "complete": complete,
                "cancelled": self.cancelled,
                "workers": self.workers,
                "attempt": self.attempt,
                "max_attempts": self.max_attempts,
                "retrying": self.retrying,
                "files": sorted(files, key=lambda f: f["n"]),
            }

    def _write(self) -> dict:
        data = self._snapshot()
        if self.progress_path is not None:
            write_json(self.progress_path, data)
        return data

    def _build_one(self, item: dict) -> dict:
        with self.lock:
            self.current = f"{item['n']:03d} - {item['title']}"
        if self.stop.is_set():
            return {"n": item["n"], "title": item["title"], "vid": item["vid"],
                    "status": "pending", "error": "cancelled"}
        res = build_item(item, self.dest, self.tmp_root, self.ytdlp, self.covers_dir)
        if res.get("status") != "ok":
            res["friendly"] = friendly_reason(res.get("error", ""))
        return res

    def run(self, items=None, on_item=None, on_log=None, on_retry=None,
            max_attempts=None) -> dict:
        """Run the playlist, retrying failures up to max_attempts (default 3).

        Each attempt is a fresh thread pool. Failed items are retried automatically
        with a short backoff; the loop stops at the configured cap so the user never
        waits in an infinite retry loop. Permanent/private/age errors are still
        retried (bounded) but their friendly reason is shown in the summary.
        """
        items = list(items or self.manifest)
        max_attempts = self.max_attempts if max_attempts is None else max(1, int(max_attempts))
        pending = items
        attempt = 0
        while pending and not self.stop.is_set():
            attempt += 1
            if attempt > max_attempts:
                self.attempt = max_attempts
                break
            self.attempt = attempt
            if attempt > 1:
                self.retrying = True
                self.current = f"Retry {attempt-1}/{max_attempts-1} — {len(pending)} failed"
                self._write()
                if on_retry:
                    try:
                        on_retry(attempt, pending)
                    except Exception:
                        pass
                # short backoff; cap so a long outage does not stall the UI
                time.sleep(min(3 * (attempt - 1), 12))

            batch = pending
            with ThreadPoolExecutor(max_workers=min(self.workers, len(batch))) as ex:
                futs = {ex.submit(self._build_one, it): it for it in batch}
                for fut in as_completed(futs):
                    if self.stop.is_set():
                        for f in futs:
                            f.cancel()
                        self.cancelled = True
                        break
                    it = futs[fut]
                    try:
                        res = fut.result()
                    except Exception as e:  # noqa: BLE001 - keep one bad row from killing the batch
                        res = {"n": it["n"], "title": it["title"], "vid": it["vid"],
                               "status": "failed", "error": str(e)[:300]}
                    with self.lock:
                        res["attempts"] = attempt
                        res["retried"] = attempt > 1
                        if res.get("status") != "ok":
                            res["friendly"] = friendly_reason(res.get("error", ""))
                        self.results[res["n"]] = res
                    self._write()
                    if on_item:
                        try:
                            on_item(res)
                        except Exception:
                            pass
                    if on_log:
                        try:
                            on_log(res)
                        except Exception:
                            pass

            pending = [it for it in items if self.results[it["n"]].get("status") != "ok"]
            self.retrying = bool(pending) and attempt < max_attempts and not self.stop.is_set()
            self._write()

        self.retrying = False
        if self.cancelled:
            with self.lock:
                for n, f in self.results.items():
                    if f.get("status") == "pending":
                        f["status"] = "pending"
                        f["error"] = ""
        self._write()
        return self._snapshot()
