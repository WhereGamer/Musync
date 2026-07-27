# Musync

A self-hosted YouTube / YouTube Music → local library sync tool and player. Point it at a playlist or a single video, it downloads and tags the audio, and you get a full music-app UI (library, playlists, queue, lyrics, stats) to listen with — locally or, with your own tunnel, from anywhere.

Built to run on a phone via [Termux](https://termux.dev/) as much as on a regular computer — most of the design decisions in here (flat file layout, battery-aware polling, background-friendly downloads) exist because of that.

This is a heavily extended fork of the original [WhereGamer/Musync](https://github.com/WhereGamer/Musync) (MIT licensed). If something here misbehaves, it's much more likely to be one of the changes below than the original project.

---

## Quick start

**Requirements:**
- Python 3.10+
- [ffmpeg](https://ffmpeg.org/) — `pkg install ffmpeg` (Termux) or `apt install ffmpeg` (Debian/Ubuntu)
- On Termux specifically, run `termux-setup-storage` once first so the app can see your phone's actual storage

**Install:**
```bash
pip install -r requirements.txt --break-system-packages   # the flag is only needed on Termux
```

**Run:**
```bash
python musync_app.py
```
Then open `http://localhost:5000` (or `http://<your-phone's-LAN-IP>:5000` from another device on the same network).

**First sync:** open the Sync tab, paste a YouTube/YT Music playlist or video URL, hit Start. Downloaded tracks land flat in `~/storage/music/tracks/` (Termux) or `~/Music/tracks/` (Windows) — no per-playlist subfolders; playlist membership is tracked separately, not by file location.

**CLI alternative:** `musync_sync.py` does the same sync from the command line if you'd rather not use the web UI for that part (useful for a cron job / scheduled sync). Full flag reference below.

---

## Syncing from the command line

```bash
python musync_sync.py "https://music.youtube.com/playlist?list=..." [flags]
```

| Flag | Default | What it does |
|---|---|---|
| `--from N` | `1` | Start at track number N in the source (1-indexed) |
| `--to N` | unlimited | Stop after track number N |
| `--dir PATH` | `~/storage/music/tracks` | Library root for this run |
| `--jobs N` | `3` | Parallel downloads |
| `--fast` | — | Shortcut for `--jobs 5` + shorter politeness delay |
| `--safe` | — | Shortcut for `--jobs 2` + longer politeness delay |
| `--auto` | off | Don't prompt on errors — needed for unattended/cron runs |
| `--clean` | off | Remove tracks from the playlist that are no longer in the source |
| `--mobile` | off | 128k audio instead of best available — faster, smaller |
| `--retry N` | `5` | Max retry attempts per track |
| `--format {mp3,m4a,opus,flac}` | `settings.json`'s default, else `mp3` | Audio format for this run only — doesn't change the library-wide default |
| `--video` | off | Also download the music video (merged to mp4, kept alongside the audio file). One-way switch from the CLI — there's no `--no-video`; to force video off for one run when it's on by default, temporarily flip the Settings toggle instead |

**Examples:**
```bash
# Fast, mobile-quality sync of a whole playlist
python musync_sync.py "https://music.youtube.com/playlist?list=PL..." --fast --mobile

# Just tracks 10-20 of a playlist, opus format
python musync_sync.py "https://music.youtube.com/playlist?list=PL..." --from 10 --to 20 --format opus

# Single track, with its music video, unattended (safe for cron)
python musync_sync.py "https://youtube.com/watch?v=..." --video --auto

# Sync into a non-default library location
python musync_sync.py "https://music.youtube.com/playlist?list=PL..." --dir /mnt/external/music
```

`--format` and `--video` are per-run overrides — leave them off and it uses whatever's set as the default in Settings (or the web UI's Sync → Advanced panel, which is the same `settings.json`).

---

## Features

### Library & playback
- Full-featured web player: queue, shuffle, repeat (off → all → one, one button), drag-to-reorder queue, "Play Next" from any track's menu
- **Radio**: tapping a track from Home (Listen Again / New additions / Suggested) auto-builds a queue of similar tracks (same artist → same album → random fill), not just that one track
- Real drag-to-scrub seeking with a live time preview — not tap-only
- Lock-screen / notification media controls (MediaSession)
- Adjustable playback speed, crossfade, fade-out on track end
- 5-band EQ
- Fullscreen player is icon-only on mobile (Queue/Lyrics/Video/EQ/Edit); labels return on wider screens

### Syncing / downloading
- Configurable audio format — **mp3 / m4a / opus / flac** — as a library-wide default (Settings) or a per-sync override (Sync → Advanced)
- Optional **video download**: grabs the actual music video (merged to mp4, kept via `--keep-video`) alongside the audio file used for playback. Toggle in Settings or per-sync
- Real download task queue (not "spawn every download as a thread"): pending items can be **paused, resumed, cancelled, and reprioritized** individually, visible live in the Sync panel
- Duplicate detection before downloading (matches on video ID or normalized title+artist+duration) — won't re-download something you already have, even from a different playlist
- "Clean removed tracks" — optionally drops tracks from a playlist that are no longer in the source
- Lyrics are fetched automatically the moment a track finishes downloading

### Artist aliases
Two independent mechanisms, both under Library → Artist aliases:
- **Manual** — search an artist, type (or pick from existing artists via autocomplete) what to rename it to. Applies immediately.
- **Auto** — a *suggestion queue*, not an auto-apply list. "Scan library" finds candidates:
  - title/artist-tag mismatches (e.g. a reuploaded track tagged with the uploader's channel name instead of the real artist embedded in the title)
  - decorated nicknames that match an existing artist once emoji/symbols are stripped (`rachie🎀💌` → `Rachie`)

  Nothing is ever renamed without you tapping Approve on a specific suggestion.

### Lyrics
- Two providers (LRCLib, Better Lyrics) behind a common interface — if one fails, the other is tried automatically, no special-casing needed to add a third later
- Auto-fetched in the background while a track plays (local **or** an online YouTube-search listen, before it's even downloaded) and cached for offline use — toggle in Settings
- Write your own: paste/type `[mm:ss.xx]line text` per line in the lyrics editor and it's saved as synced automatically
- Synced lyrics are embedded directly into the mp3's own ID3 tags (SYLT/USLT), so they survive even outside this app's data folder

### Stats
- Yearly Wrapped and a proper Monthly Recap (own endpoint, not a reuse of "this month" stats) — minutes listened, days active, top tracks/artists/albums, % change vs. the previous month, prev/next month navigation
- Share exports a PNG of either one

### Library management
- Drag-and-drop reorder in "All tracks" (renumbers files to match — only meaningful under Default sort)
- File watcher (needs `watchdog`, optional): add/remove/rename a file outside the app and the library picks it up without a manual rescan
- One-click `.zip` backup of all app data (`.musync_data/` — settings, playlists, aliases, lyrics, history) from Settings

### Battery / background use
- Polling backs off adaptively: fast while actually playing or syncing, way down when idle and backgrounded
- Download-manager worker threads wake far less often when idle (event-driven, not a hot loop)

---

## Configuration

Settings persist in `~/storage/music/tracks/.musync_data/settings.json` (created on first run). Editable from the Settings tab; the meaningful keys:

| Key | Default | What it does |
|---|---|---|
| `music_dir` | *(platform default)* | Where your library lives |
| `audio_format` | `"mp3"` | `mp3` / `m4a` / `opus` / `flac` |
| `download_video` | `false` | Also grab the music video on download |
| `auto_fetch_lyrics` | `true` | Background lyrics lookup on playback + download |
| `watch_library` | `true` | Enable the file-watcher (if `watchdog` is installed) |

### Data layout
```
tracks/                          ← your music, flat, no playlist subfolders
  001 - Artist - Title.mp3
  002 - Artist - Title.opus
  ...
.musync_data/
  settings.json
  meta.json                      ← manual per-track metadata overrides
  playlists.json                 ← playlist definitions (name + track list, not folders)
  artist_aliases.json            ← manual aliases
  artist_aliases_auto.json       ← approved auto-aliases
  artist_alias_suggestions.json  ← pending suggestions, not yet approved
  history.json                   ← play history (→ stats/wrapped)
  queue.json
  lyrics/                        ← .lrc / .txt per track, plus online_<video_id>.* for not-yet-downloaded tracks
  covers/
```

---

## Project structure

```
musync_app.py         Flask app — all HTTP/API routes
musync_sync.py         CLI sync entry point
musync_ui.html          The entire frontend (single-file SPA — HTML/CSS/JS together)
musync_core/
  config.py              Paths + settings.json
  storage.py              Generic JSON load/save helpers
  tracks.py               Library scanning, tagging, aliases, reordering — the biggest module
  sync.py                 Download orchestration (yt-dlp), playlist linking, dedup
  download_manager.py     Priority queue + worker pool for downloads (pause/cancel/reprioritize)
  lyrics.py               Lyrics providers (strategy pattern), ID3 embedding, online-track caching
  playlists.py            Playlist CRUD
  stats.py                Play history → stats, yearly Wrapped, monthly recap
  duplicates.py           Duplicate-track detection
  cover_color.py          Accent-color extraction from cover art
  watcher.py              Optional filesystem watcher (watchdog)
```

---

## Known limitations / still open

- **No authentication.** Anyone with the URL (including anyone with your ngrok/cloudflared tunnel link) has full read/write access — play, download, delete, rename, everything. A guest-mode / device-identity system (separate profiles, locked-down remote access) was scoped out early on as a dedicated project on its own; it hasn't been built. **Don't expose this to the open internet without your own reverse-proxy auth in front of it.**
- **Remote access** is currently bring-your-own-tunnel: run ngrok or cloudflared yourself, the app just detects an active ngrok tunnel and shows you the public URL. No improvements have been made here yet — it's on the list.
- **Storage is still flat JSON files**, not a database. Fine at normal library sizes; a 1000+ track library will feel it in search/filter latency. A SQLite migration was scoped but intentionally not attempted blind — it touches every module and deserves its own dedicated pass against a real backup.
- **AcoustID/MusicBrainz audio fingerprinting** (for fixing tags on badly-named files) was explicitly marked "nice to have, not required" and hasn't been built.
- **"Improve playback" / "improve settings" / "cool mobile design"** were flagged as too broad to act on without more direction — still waiting on specifics.

---

## Credits

Original project: [WhereGamer/Musync](https://github.com/WhereGamer/Musync), MIT licensed.
