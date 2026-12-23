# Pummy Playlist Builder — v2.1

CSV → MP3 with real online cover art, verified, Mixxx-ready. GTK GUI + Textual TUI, Kali-friendly.

**Quick start:** `./pummy-playlist.sh` (GUI) or `./pummy-playlist.sh --tui` or `./pummy-playlist.sh --headless --csv X.csv --dest /path/Music`.
**Requirements:** Python 3, GTK3 (`python3-gi`, `gir1.2-gtk-3.0`), `mutagen`, `Pillow`, `yt-dlp`, `ffmpeg`. The launcher creates `.venv` and installs requirements on first run.
**Privacy/offline:** no credentials or cookies are used; works from local files + online art lookup. See full details below.
**License:** see LICENSE if present, otherwise all rights reserved by the author. "Protected by pummy rajput".

---
# Pummy Playlist Builder

```
╔══════════════════════════════════════════════════════════════════════╗
║  P U M M Y   P L A Y L I S T   B U I L D E R                          ║
║  CSV → MP3 + real online cover art → verified → Mixxx-ready           ║
║  v2.1 · GTK GUI + Textual TUI · Kali Linux friendly                  ║
║  Protected by pummy rajput                                            ║
╚══════════════════════════════════════════════════════════════════════╝
```

Default UI ek proper GTK GUI hai: banner, sidebar (CSV/destination/workers),
live progress, file table, log, aur finish par summary + Open folder. CSV leke,
destination folder banao, Start build — baaki sab apne aap: download, online
thumbnail embed, verify. Progress desktop Live Monitor (port 8090) par bhi dikhega.
User ko bas CSV aur path dena hai, baaki app khanda.

## Install / run

```bash
cd ~/pummy-playlist
./pummy-playlist.sh
```

`python3`, GTK3 (`python3-gi`, `gir1.2-gtk-3.0`), `mutagen`, `Pillow`,
`yt-dlp`, `ffmpeg` chahiye. Launcher pehli baar `.venv` bana ke requirements
install karta hai aur missing apt packages install karta hai (password poochhe
to dobara). Default GUI system Python ke saath chalta hai; TUI ke liye
`textual` chahiye. Koi credentials use nahi hota — cookie nahi padha jaata,
koi password nahi padha jaata.

```bash
./pummy-playlist.sh                 # GTK GUI (default)
./pummy-playlist.sh --tui           # Textual TUI
./pummy-playlist.sh --headless --csv X.csv --dest /path/Music
```

Keyboard (GUI): `F5` start, `F8` cancel, `F2` open folder, `Ctrl+Q` quit.

## Kali .deb (packaged app)

Build se `pummy-playlist-builder_2.1.0_amd64.deb` banta hai. Ye system Python
par chalta hai (alag `.venv` nahi), dependencies apt se aati hain — GUI ke liye
GTK3/PyGObject bhi:

```bash
sudo apt install ./pummy-playlist-builder_2.1.0_amd64.deb
```

`apt` dependencies (`python3`, `python3-gi`, `gir1.2-gtk-3.0`, `python3-textual`,
`python3-mutagen`, `python3-pil`, `ffmpeg`, `yt-dlp`) khud install karta hai.
Uske baad app menu mein "Pummy Playlist Builder" mil jaayega (GUI window
mein), ya:

```bash
pummy-playlist              # GUI
pummy-playlist --tui        # TUI
pummy-playlist --headless --csv X --dest Y
```

Automation ke liye GUI `--quit-on-done` ke saath chal sakta hai:
`pummy-playlist --csv X --dest Y --quit-on-done` (summary ke baad exit).

## CSV format

Columns: `Title,Channel,URL,Upload Date,Views` (header case-insensitive; BOM theek).
URL se video ID nikalta hai (`watch?v=`, `youtu.be/`, `/shorts/` etc.). Har row
mein valid ID chahiye — warna abhishek/row number ke saath ruk jaata hai.
Duplicate video ID wale rows skip hote hain (pehli row chalti hai, baaki
log mein number ke saath dikh jaate hain). Same-title alag uploads alag songs
hote hain, unhe alag hi rakha jaata hai.

File names: `001 - <title>.mp3`, `002 - ...` (CSV order, source order).
Numbering se hi Mixxx/dj app mein order banta hai.

## GUI

- Sidebar: CSV folder picker (folder mein ek CSV ho to auto; multiple ho to
  file chooser khulta hai), destination folder (Choose folder…), workers 1–8.
  Last-used CSV/folder/workers settings mein save hote hain — next launch mein
  khud bhar jaate hain (auto-start tabhi jab `--csv`/`--dest` explicitly do).
- `▶ Start build` (F5): build start; `⏹ Cancel` (F8) current file ke baad rokta hai.
- Live: progress bar, done/failed, current file, elapsed/ETA, table row-wise
  status + art source + size + duration, log window.
- Finish: green/red summary box with verified count, skips, duplicate rows
  skipped, progress/verification paths; `📂 Open folder` (F2) destination kholta hai.
  Failed rows par friendly reason + attempt count dikhta hai.
- **Auto-retry**: har failed track 3 attempts tak dobara try hota hai (backoff ke
  saath). Success hone par 100% verified; 3 attempts ke baad bhi fail ho to
  reason friendly language mein summary mein aata hai. Infinite loop nahi.
- Re-run: valid files skip, failures rebuild — resume. Duplicate video IDs
  skip hote hain (pehli row chalti hai), is liye numbering mein gaps normal hain.
- `--quit-on-done` GUI ke saath: summary ke baad auto-exit (automation/testing).
- **Dev mode**: `--dev` GUI ke saath sirf tab "Logs (dev)" button aata hai; usme
  poori detail log + "Save as…" milta hai. Normal dashboard mein logs button nahi.

## TUI

(Textual fallback/alternative — same pipeline, terminal UI.)

- Setup: CSV path, destination folder, workers (default 3).
- `▶ Start build`: live dashboard — progress bar, done/failed, current file,
  ETA, aur 72-row table (status, art source, size, duration).
- `⏹ Cancel`: current file ke baad rok deta hai; completed files reh jaate hain.
- `📂 Open folder`: destination khol deta hai.
- Finish par: verified count (ok/total), skips count, progress/verification paths.
- Re-run: valid files skip hote hain, failed ones dobara banate hain — ise
  "resume" kehte hain. Duplicate video IDs skip hote hain (pehli row chalti
  hai), is liye numbering mein gaps reh sakte hain — normal hai.
- Playlist ke order/songs badalne par purane numbers ke saath match nahi hoga;
  tab naya destination folder recommended hai (ya `--no-dedupe` se dedupe band).

Progress JSON:
- `/home/pummy/live-monitor/progress.json` + `verification.json` (agar folder
  ho) — dashboard ka 🎵 card yahan se data padhta hai, har 4 second.
- Warna `<dest>/.pummy_build/progress.json` + `verification.json`.

Flags: `--gui` (default) / `--tui` / `--headless`, `--csv`, `--dest`,
`--workers N`, `--no-dedupe`, `--progress-file`, `--verification-file`,
`--quit-on-done`, `--dev` (GUI Logs button), `--check-deps`, `--version`.

## Kya karta hai (per file)

1. yt-dlp se best audio download → MP3 (320k/VBR).
2. Online thumbnail: `maxresdefault` → `hq720` → `sddefault` → `hqdefault` →
   `mqdefault`; agar sab fail then yt-dlp thumbnail extraction. Koi generated
   placeholder nahi.
3. ffmpeg se audio + cover embed (1 audio stream + 1 attached picture, ID3v2.3).
4. Quick check (streams, decode, size, duration). Purana valid file skip.
5. Alag process mein poora verify: 1 file per number, 1 audio, 1 cover, APIC
   frame, clean decode, duration sane, embedded image = downloaded thumbnail
   (perceptual compare — ffmpeg JPEG re-encode karta hai, is liye hash nahi).

## Notes / troubleshooting

- `embedded null byte` / wrong file wali problem: staging per-item temp folder
  hai, is liye collision nahi hota.
- `403`/download fail: parallel load (workers 3+) se aata hai; app automatic
  retry karta hai — max 3 attempts, backoff ke saath. Agar phir bhi fail:
  video private/age-restricted/region-lock ho sakta hai ya `--workers 1` se
  re-run karo (valid files skip honge, sirf failed dobara banenge). Summary mein
  friendly reason + attempt count aata hai. Cookie use karne ki zaroorat ho to
  tool mein nahi — manually check karo.
- Destination pe disk space: ~10 MB per 3–4 minute track.
- Mixxx: folder scan karo; saare files mein embedded art hai (72/72 test mein
  Mixxx library bhi 72 tracks + 72 with-art dikhaya gaya).

## Files

- `pummy_playlist.py` — CLI / entry point (GUI default, `--tui`, `--headless`)
- `pummy_gui.py` — GTK3 GUI (sidebar, live table, log, summary, keyboard)
- `pummy_tui.py` — Textual TUI
- `pummy_core.py` — pipeline (download, thumbnail, mux, verify, progress)
- `pummy-playlist.sh` — launcher (venv auto-install + ffmpeg check)
- `requirements.txt`

Protected by pummy rajput.
