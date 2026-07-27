"""
Track scanning, parsing and library management.

Battery/IO optimisation notes for Termux/Android:
 - get_tracks() is the ONLY function that touches disk in a scan loop.
   Everything else (including the /stream/ route) uses the in-memory
   cache or a pre-built filename→path index so a single Range request
   does NOT re-scan the library (O(1) lookup, not O(N)).
 - Cache TTL raised to 5 minutes. Tag parsing (Mutagen) is expensive
   on Android; there is no reason to repeat it every 20 s.
 - _PATH_INDEX maps filename → full Path so the stream route can
   resolve a track in O(1) without a second glob.
 - File renames (reindex) always go through _rename_safe() which
   waits for a flag to be clear, so a file is never moved while
   it is being streamed.
"""
import re
import io
import time
import threading
from pathlib import Path
from typing import Optional

try:
    from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB
    from mutagen.mp3 import MP3
    from mutagen import File as MutagenFile
    MUTAGEN = True
except ImportError:
    MUTAGEN = False

from .storage import load_json, save_json, safe_path
from .config import cfg

# ── Primary track cache ────────────────────────────────────
_cache: Optional[list]  = None
_cache_time: float      = 0
_cache_lock             = threading.Lock()
_PATH_INDEX: dict[str, Path] = {}   # filename → absolute Path (O(1) lookup)
CACHE_TTL               = 300       # 5 minutes (was 20 s — huge battery win)

# ── Rename guard: prevents moving a file while it is streaming ─
_streaming: set[str]  = set()        # filenames currently being read
_stream_lock          = threading.Lock()

def mark_streaming(fn: str):
    with _stream_lock:
        _streaming.add(fn)

def unmark_streaming(fn: str):
    with _stream_lock:
        _streaming.discard(fn)

def _rename_safe(src: Path, dst: Path, retries: int = 8) -> bool:
    """Rename src→dst, waiting up to ~4 s if src is currently streaming."""
    fn = src.name
    for _ in range(retries):
        with _stream_lock:
            if fn not in _streaming:
                try:
                    src.rename(dst)
                    return True
                except Exception:
                    return False
        time.sleep(0.5)
    return False  # gave up — file still streaming after retries

# ── Artist / title helpers ────────────────────────────────
def split_artists(artist_str: str) -> list:
    """'A & B feat. C' → ['A', 'B', 'C']"""
    if not artist_str:
        return []
    s = artist_str.replace("，", ",").replace("；", ";")
    parts = re.split(
        r',|;|&|\bfeat\.?\s*|\bft\.?\s*|\bwith\b|\bvs\.?\b|\bx\b'
        r'|\bпри уч\.\s*|\bпри участии\s*',
        s, flags=re.IGNORECASE
    )
    return [p.strip().strip("()[]").strip() for p in parts if p.strip().strip("()[]").strip()]


# Matches a trailing "(feat. X)" / "[ft. X]" / "featuring X" in a TITLE
# (as opposed to split_artists() above, which only looks at the artist
# tag). YouTube metadata often puts the same feat. info in both fields —
# anchored to end-of-string since that's the overwhelming real-world
# convention, to avoid false positives on "feat" appearing mid-title.
_FEAT_TITLE_RE = re.compile(
    r'\s*[\(\[]?\s*(?:feat(?:uring)?\.?|ft\.?)\s+([^()\[\]]+?)\s*[\)\]]?\s*$',
    re.IGNORECASE
)


def normalize_artist(name: str) -> str:
    name = re.sub(r" - Topic$",       "", name, flags=re.IGNORECASE)
    name = re.sub(r" \(Official\)$",  "", name, flags=re.IGNORECASE)
    return name.strip()


def normalize_title(title: str) -> str:
    t = title.lower()
    for pat in [
        r'\(official.*?\)', r'\[official.*?\]',
        r'\(feat\..*?\)', r'\(ft\..*?\)',
        r'\(lyrics?\)', r'\(audio\)', r'\(video\)',
        r'- topic$', r'\s+', r'[^a-zа-я0-9 ]',
    ]:
        t = re.sub(pat, ' ', t, flags=re.IGNORECASE)
    return t.strip()


# ── Single-track parser ───────────────────────────────────
def parse_track(f: Path, meta_store: dict = None, aliases: dict = None,
                 auto_aliases: dict = None, known_artists: dict = None,
                 siblings: dict = None) -> dict:
    """
    aliases       — manual artist renames (existing behaviour, always wins).
    auto_aliases  — "consented" automatic renames (e.g. 'rachie🎀💌' -> 'Rachie'),
                     applied the same way but lower priority than manual.
    known_artists — {normalized_artist_name: occurrence_count} across the
                     WHOLE library (built once per get_tracks() pass, cheap
                     filename-only parse — see _build_known_artists()).
                     Used to gate the "strip embedded artist name from title"
                     behaviour so it only fires for an artist we already have
                     more than one track from, never on the very first guess.
    siblings      — {(parent_dir, stem): [Path, ...]} — every file sharing
                     this track's stem (any extension), built once per
                     get_tracks() pass (see _build_sibling_index()) so
                     has_video detection is an O(1) lookup instead of a
                     glob/iterdir PER TRACK, which would make library scans
                     O(N^2) on a large library.
    """
    stem = f.stem
    playlist_folder = f.parent.name if f.parent != cfg.music_dir else ""

    parts = stem.split(" - ", 2)
    t: dict = {
        "filename":        f.name,
        "filepath":        str(f),
        "number":          0,
        "title":           stem,
        "artist":          "",
        "album":           "",
        "duration":        0,
        "has_video":       False,
        "artists":         [],
        "playlist_folder": playlist_folder,
        "genre":           "",
        "year":            0,
        "bpm":             0,
        "key":             "",
    }

    if len(parts) >= 3 and parts[0].strip().isdigit():
        t["number"] = int(parts[0].strip())
        t["artist"] = normalize_artist(parts[1].strip())
        t["title"]  = parts[2].strip()

    if MUTAGEN:
        if f.suffix.lower() == ".mp3":
            # ID3 gives exact frame names (TIT2/TPE1/TALB) which is what
            # the ID3-specific lyrics embedding (SYLT/USLT) also needs —
            # keep the precise path for mp3 specifically.
            try:
                tags = ID3(str(f))
                if "TIT2" in tags: t["title"]  = str(tags["TIT2"])
                if "TPE1" in tags: t["artist"] = normalize_artist(str(tags["TPE1"]))
                if "TALB" in tags: t["album"]  = str(tags["TALB"])
                if "TCON" in tags: t["genre"]  = str(tags["TCON"])
                if "TBPM" in tags:
                    try: t["bpm"] = int(float(str(tags["TBPM"])))
                    except Exception: pass
                if "TKEY" in tags: t["key"] = str(tags["TKEY"])
                for frame in ("TDRC", "TYER", "TORY", "TDOR"):
                    if frame in tags:
                        m = re.search(r'\d{4}', str(tags[frame]))
                        if m: t["year"] = int(m.group()); break
            except Exception:
                pass
            try:
                t["duration"] = int(MP3(str(f)).info.length)
            except Exception:
                pass
        else:
            # m4a/opus/flac — mutagen.File's "easy" mode normalizes each
            # format's own tag scheme (MP4 atoms, Vorbis comments, etc.)
            # to the same common keys, so this one path covers all of them.
            # bpm/key aren't part of every format's "easy" key set (notably
            # missing for m4a) — best-effort only; manual tagging via the
            # meta.json override (see below) is the reliable path for these.
            try:
                mf = MutagenFile(str(f), easy=True)
                if mf:
                    if mf.get("title"):  t["title"]  = str(mf["title"][0])
                    if mf.get("artist"): t["artist"] = normalize_artist(str(mf["artist"][0]))
                    if mf.get("album"):  t["album"]  = str(mf["album"][0])
                    if mf.get("genre"):  t["genre"]  = str(mf["genre"][0])
                    if mf.get("bpm"):
                        try: t["bpm"] = int(float(str(mf["bpm"][0])))
                        except Exception: pass
                    for k in ("key", "initialkey"):
                        if mf.get(k): t["key"] = str(mf[k][0]); break
                    if mf.get("date"):
                        m = re.search(r'\d{4}', str(mf["date"][0]))
                        if m: t["year"] = int(m.group())
                    if getattr(mf, "info", None) and getattr(mf.info, "length", None):
                        t["duration"] = int(mf.info.length)
            except Exception:
                pass

    NON_VIDEO_SIDECAR_EXTS = AUDIO_EXTS + (".lrc", ".txt", ".jpg", ".jpeg", ".png", ".reindex_tmp")
    if siblings is not None:
        candidates = siblings.get((f.parent, f.stem), [])
    else:
        candidates = [p for p in f.parent.iterdir() if p.stem == f.stem] if f.parent.exists() else []
    for sib in candidates:
        if sib.suffix.lower() not in NON_VIDEO_SIDECAR_EXTS:
            t["has_video"] = True
            t["video_ext"] = sib.suffix.lower().lstrip(".")
            break

    # Manual meta overrides (highest priority)
    if meta_store and f.name in meta_store:
        for k in ("title", "artist", "album", "genre", "year", "bpm", "key"):
            if k in meta_store[f.name]:
                t[k] = meta_store[f.name][k]

    # Apply aliases per-individual artist (never on the raw combined string).
    # Auto-aliases apply first (lower priority), manual aliases always win —
    # both only ever touch a name that's explicitly listed by the user, so
    # nothing is ever silently renamed without that "consent".
    raw_parts = split_artists(t["artist"])
    if raw_parts:
        named = raw_parts
        if auto_aliases:
            named = [auto_aliases.get(a, a) for a in named]
        if aliases:
            named = [aliases.get(a, a) for a in named]
        t["artists"] = named
        if t["artists"]:
            t["artist"] = t["artists"][0]
    else:
        t["artists"] = raw_parts

    # Featured-artist cleanup: YouTube metadata often embeds "(feat. X)" /
    # "ft. X" / "featuring X" in BOTH the artist tag and the title. When
    # it's in the artist tag, split_artists() above already pulled X into
    # t["artists"] — but that left the redundant text sitting in the
    # title untouched. This handles both directions: makes sure a
    # title-only feat. credit still ends up in t["artists"], and always
    # strips the feat. text back out of the displayed title.
    m = _FEAT_TITLE_RE.search(t["title"])
    if m:
        for name in split_artists(m.group(1)):
            name = normalize_artist(name)
            if auto_aliases: name = auto_aliases.get(name, name)
            if aliases: name = aliases.get(name, name)
            if name and name not in t["artists"]:
                t["artists"].append(name)
        t["title"] = _FEAT_TITLE_RE.sub('', t["title"]).strip()

    # Title cleanup: "Artist - Track" as the whole title (common with
    # YouTube uploads that embed the artist name in the video title) gets
    # the artist prefix stripped once that artist is already a known,
    # repeated entry in the library — never on a lone/unconfirmed guess.
    #
    # This checks the lead phrase against the WHOLE known-artist list, not
    # just against this track's own (possibly wrong) artist tag — a track
    # can end up tagged with the uploader's channel name instead of the
    # actual artist (e.g. a reupload), so "Valentin Strykalo - Gori" needs
    # to clean up to title "Gori" even when the artist tag says something
    # else entirely. It does NOT change the artist tag itself here — that
    # kind of correction only happens with explicit consent, via an artist
    # alias suggestion (see aliases.generate_suggestions()).
    if known_artists:
        m = re.match(r"^\s*(.+?)\s*-\s*(.+)$", t["title"])
        if m:
            lead, rest = m.group(1).strip(), m.group(2).strip()
            lead_norm = normalize_artist(lead).lower()
            if rest and known_artists.get(lead_norm, 0) >= 2:
                t["title"] = rest

    # Album fallback: if there's no album tag, show the track's own
    # (already-cleaned) title instead of a blank field or the raw
    # "Artist - Track" string — e.g. single "Gori" -> album "Gori".
    if not t["album"] and t["title"]:
        t["album"] = t["title"]

    return t


def generate_alias_suggestions(limit: int = 200) -> list:
    """
    Scans the library for candidate artist-alias corrections that need a
    human's OK before being applied (the Auto tab's suggestion queue) —
    nothing here ever renames anything by itself:

      1. Title/uploader mismatch — a track's title is "Known Artist - X"
         but its own artist tag says something else (typically the
         uploader's channel name on a reupload, e.g. artist tag "Iurii
         Kaplan" but title "Valentin Strykalo - Gori" once "Valentin
         Strykalo" is already a known artist elsewhere in the library).
      2. Decorated nicknames — a name that, with emoji/symbols stripped,
         matches an existing clean artist name case-insensitively
         (e.g. 'rachie🎀💌' vs 'Rachie').

    Already-decided names (present in either alias map, or already
    pending) are skipped so a scan doesn't re-suggest the same thing
    forever.
    """
    aliases      = load_json(cfg.aliases_file, {})
    auto_aliases = load_json(cfg.auto_aliases_file, {})
    pending      = load_json(cfg.alias_suggestions_file, [])
    already = ({p.get("raw", "").lower() for p in pending} |
               {k.lower() for k in aliases} | {k.lower() for k in auto_aliases})

    mp3s = get_all_mp3s()
    known = _build_known_artists(mp3s, aliases, auto_aliases)

    known_display = {}
    for f in mp3s:
        parts = f.stem.split(" - ", 2)
        if len(parts) >= 3 and parts[0].strip().isdigit():
            a = normalize_artist(parts[1].strip())
            known_display.setdefault(a.lower(), a)

    suggestions, seen_raw = [], set()

    for f in mp3s:
        parts = f.stem.split(" - ", 2)
        if len(parts) < 3 or not parts[0].strip().isdigit():
            continue
        raw_artist = normalize_artist(parts[1].strip())
        title = parts[2].strip()
        if MUTAGEN:
            try:
                tags = ID3(str(f))
                if "TIT2" in tags: title = str(tags["TIT2"])
            except Exception:
                pass
        m = re.match(r"^\s*(.+?)\s*-\s*(.+)$", title)
        if not m:
            continue
        lead = normalize_artist(m.group(1).strip())
        lead_lower, raw_lower = lead.lower(), raw_artist.lower()
        if lead_lower == raw_lower or raw_lower in seen_raw or raw_lower in already:
            continue
        if known.get(lead_lower, 0) >= 2:
            suggestions.append({"raw": raw_artist, "clean": known_display.get(lead_lower, lead),
                                 "reason": f'track title starts with "{lead}"'})
            seen_raw.add(raw_lower)

    def _strip_deco(s: str) -> str:
        return re.sub(r"[^\w\s]", "", s, flags=re.UNICODE).strip().lower()

    clean_by_stripped = {}
    for lower, disp in known_display.items():
        clean_by_stripped.setdefault(_strip_deco(disp), disp)

    for lower, disp in known_display.items():
        if lower in seen_raw or lower in already:
            continue
        stripped = _strip_deco(disp)
        if not stripped or stripped == lower:
            continue
        match = clean_by_stripped.get(stripped)
        if match and match.lower() != lower:
            suggestions.append({"raw": disp, "clean": match, "reason": "similar name, decorations stripped"})
            seen_raw.add(lower)

    return suggestions[:limit]


def refresh_alias_suggestions() -> list:
    """Regenerates and persists the pending queue (adds new ones, keeps
    ones the user hasn't acted on yet, drops any that are now stale
    because that raw/clean pair got decided some other way)."""
    existing = load_json(cfg.alias_suggestions_file, [])
    aliases      = load_json(cfg.aliases_file, {})
    auto_aliases = load_json(cfg.auto_aliases_file, {})
    existing = [s for s in existing
                if s.get("raw", "").lower() not in aliases
                and s.get("raw", "").lower() not in auto_aliases]
    fresh = generate_alias_suggestions()
    have = {s["raw"].lower() for s in existing}
    for s in fresh:
        if s["raw"].lower() not in have:
            existing.append(s)
            have.add(s["raw"].lower())
    save_json(cfg.alias_suggestions_file, existing)
    return existing


def _build_sibling_index(mp3s: list) -> dict:
    """{(parent_dir, stem): [Path, ...]} for every file (any extension)
    sharing a stem with one of mp3s, built with exactly one iterdir() per
    unique folder — not one glob/iterdir PER TRACK. Used so has_video
    detection is an O(1) dict lookup during parsing instead of an O(N)
    directory scan repeated N times (O(N^2) total) on a large library."""
    parents = {m.parent for m in mp3s}
    index: dict = {}
    for parent in parents:
        try:
            for f in parent.iterdir():
                if f.is_file():
                    index.setdefault((parent, f.stem), []).append(f)
        except Exception:
            pass
    return index


def _build_known_artists(mp3s: list, aliases: dict, auto_aliases: dict) -> dict:
    """Cheap filename-only pre-pass: counts how many files resolve to each
    (alias-applied) artist name, WITHOUT touching ID3 tags. Used only to
    gate the title artist-strip above — a full mutagen-based count isn't
    needed for a >=2 occurrence check."""
    counts: dict = {}
    for f in mp3s:
        parts = f.stem.split(" - ", 2)
        if len(parts) >= 3 and parts[0].strip().isdigit():
            artist = normalize_artist(parts[1].strip())
        else:
            continue
        for raw in split_artists(artist):
            name = auto_aliases.get(raw, raw) if auto_aliases else raw
            name = aliases.get(name, name) if aliases else name
            key = name.strip().lower()
            if key:
                counts[key] = counts.get(key, 0) + 1
    return counts


# ── Library discovery ──────────────────────────────────────
AUDIO_EXTS = (".mp3", ".m4a", ".opus", ".flac")

# yt-dlp's --merge-output-format supports mp4/mkv/webm/mov/avi/flv out of
# the box; a custom extension typed in by the user is still checked for
# (has_video detection just looks for a matching stem, not a specific
# extension), it just won't be in this "known" list used for mimetype
# lookups elsewhere.
VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv")

def get_all_mp3s() -> list[Path]:
    """Root tracks/ + one level of playlist subfolders. Named get_all_mp3s
    for historical reasons (that was the only format originally) — it
    actually returns every supported audio extension now that downloads
    can be mp3/m4a/opus/flac (see AUDIO_EXTS)."""
    base = cfg.music_dir
    result = []
    for ext in AUDIO_EXTS:
        result.extend(base.glob(f"*{ext}"))
    for sub in base.iterdir():
        if sub.is_dir() and not sub.name.startswith('.'):
            for ext in AUDIO_EXTS:
                result.extend(sub.glob(f"*{ext}"))
    return sorted(result)


def _rebuild_path_index(mp3s: list[Path]):
    """Rebuild the O(1) filename→path lookup used by the stream route.

    Collision handling: if two playlists contain '001 - Intro.mp3',
    the root-level file wins over the subfolder version.  Callers
    that need the playlist-specific file should pass the full relative
    path (e.g. 'PlaylistName/001 - Intro.mp3').
    """
    idx: dict[str, Path] = {}
    # Two passes: subfolders first, root second (root wins on collision)
    for mp3 in mp3s:
        if mp3.parent != cfg.music_dir:
            idx[mp3.name] = mp3
    for mp3 in mp3s:
        if mp3.parent == cfg.music_dir:
            idx[mp3.name] = mp3
        # Also index by "PlaylistFolder/filename" for exact lookup
        rel = mp3.parent.name + "/" + mp3.name if mp3.parent != cfg.music_dir else mp3.name
        idx[rel] = mp3
    return idx


def get_tracks(force: bool = False) -> list:
    global _cache, _cache_time, _PATH_INDEX
    now = time.time()
    with _cache_lock:
        if not force and _cache is not None and (now - _cache_time) < CACHE_TTL:
            return _cache
        if not cfg.music_dir.exists():
            _cache = []; _cache_time = now; return []
        meta         = load_json(cfg.meta_file,    {})
        aliases      = load_json(cfg.aliases_file, {})
        auto_aliases = load_json(cfg.auto_aliases_file, {})
        mp3s         = get_all_mp3s()
        known_artists = _build_known_artists(mp3s, aliases, auto_aliases)
        siblings = _build_sibling_index(mp3s)
        tracks  = []
        for f in mp3s:
            try:
                tracks.append(parse_track(f, meta, aliases, auto_aliases, known_artists, siblings))
            except Exception:
                pass
        _PATH_INDEX = _rebuild_path_index(mp3s)
        _cache      = tracks
        _cache_time = now
        return _cache


def resolve_track_path(fn: str) -> Optional[Path]:
    """O(1) filename → absolute Path lookup (no disk scan)."""
    with _cache_lock:
        if _PATH_INDEX:
            return _PATH_INDEX.get(fn)
    # Fallback if cache not yet built
    get_tracks()
    with _cache_lock:
        return _PATH_INDEX.get(fn)


def invalidate_cache():
    global _cache, _cache_time, _PATH_INDEX
    with _cache_lock:
        _cache      = None
        _cache_time = 0
        _PATH_INDEX = {}


def cache_stamp() -> str:
    """A value that changes exactly when the parsed-track cache was last
    rebuilt — alias edits, meta edits, a fresh disk scan, TTL expiry,
    anything. Call this AFTER get_tracks() so it reflects the data that
    was actually just returned. Used to build API ETags without having
    to separately enumerate every file that could affect track data
    (which is how the alias-not-updating bug happened: the old ETag only
    tracked filenames + meta.json's mtime, so an alias change — which
    touches neither — never changed the ETag, and clients kept getting
    304 Not Modified with their stale, pre-rename data forever)."""
    with _cache_lock:
        return str(_cache_time)


# ── Artist picker for alias UI ────────────────────────────
def get_unique_artists() -> list:
    counts: dict = {}
    for t in get_tracks():
        names = t.get("artists") or ([t["artist"]] if t.get("artist") else [])
        for n in names:
            n = n.strip()
            if n:
                counts[n] = counts.get(n, 0) + 1
    return sorted(
        [{"name": n, "count": c} for n, c in counts.items()],
        key=lambda x: x["name"].lower()
    )


# ── Cover data ─────────────────────────────────────────────
def get_cover_data(fn: str) -> Optional[bytes]:
    custom = cfg.covers_dir / (Path(fn).stem + ".jpg")
    if custom.exists():
        return custom.read_bytes()
    # Use the O(1) path index instead of a full glob
    path = resolve_track_path(fn)
    if not path or not MUTAGEN:
        return None
    suffix = path.suffix.lower()
    try:
        if suffix == ".mp3":
            for tag in ID3(str(path)).values():
                if isinstance(tag, APIC):
                    return tag.data
        elif suffix in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            mf = MP4(str(path))
            covers = mf.tags.get("covr") if mf.tags else None
            if covers:
                return bytes(covers[0])
        elif suffix == ".flac":
            from mutagen.flac import FLAC
            mf = FLAC(str(path))
            if mf.pictures:
                return mf.pictures[0].data
        elif suffix == ".opus":
            # Ogg Opus stores cover art as a base64-encoded FLAC Picture
            # block in the METADATA_BLOCK_PICTURE Vorbis comment — not a
            # simple binary tag like the other formats.
            import base64
            from mutagen.oggopus import OggOpus
            from mutagen.flac import Picture
            mf = OggOpus(str(path))
            blocks = mf.get("metadata_block_picture")
            if blocks:
                return Picture(base64.b64decode(blocks[0])).data
    except Exception:
        pass
    return None


# ── Meta / tag write-back ─────────────────────────────────
def save_meta(fn: str, data: dict):
    m = load_json(cfg.meta_file, {})
    m.setdefault(fn, {}).update(data)
    save_json(cfg.meta_file, m)
    path = resolve_track_path(fn)
    if path and MUTAGEN and path.suffix.lower() == ".mp3":
        try:
            from mutagen.id3 import TCON, TBPM, TKEY, TDRC
            try:   tags = ID3(str(path))
            except Exception: tags = ID3()
            if "title"  in data: tags["TIT2"] = TIT2(encoding=3, text=data["title"])
            if "artist" in data: tags["TPE1"] = TPE1(encoding=3, text=data["artist"])
            if "album"  in data: tags["TALB"] = TALB(encoding=3, text=data["album"])
            if "genre"  in data: tags["TCON"] = TCON(encoding=3, text=str(data["genre"]))
            if "bpm"    in data and data["bpm"]: tags["TBPM"] = TBPM(encoding=3, text=str(data["bpm"]))
            if "key"    in data: tags["TKEY"] = TKEY(encoding=3, text=str(data["key"]))
            if "year"   in data and data["year"]: tags["TDRC"] = TDRC(encoding=3, text=str(data["year"]))
            tags.save(str(path))
        except Exception:
            pass
    invalidate_cache()


# ── Duplicate detection ───────────────────────────────────
def find_duplicate(title: str, artist: str, duration: int = 0) -> Optional[dict]:
    norm_t = normalize_title(title)
    norm_a = (artist or "").lower().strip()
    for t in get_tracks():
        if normalize_title(t["title"]) == norm_t:
            if not norm_a or (t["artist"] or "").lower().strip() == norm_a:
                if not duration or abs(t["duration"] - duration) < 5:
                    return t
    return None


# ── Reindex (two-pass, rename-safe) ──────────────────────
def _apply_order(target_dir: Path, ordered_mp3s: list) -> dict:
    """Renumber ordered_mp3s to 001..N in the given order, renaming the
    audio file (preserving its own extension — mp3/m4a/opus/flac) plus
    any paired video file and cover to match. Shared by reindex_folder
    (natural/sorted order) and reorder_track (a manual drag-and-drop order)."""
    changes = []
    temp_map = []
    for i, mp3 in enumerate(ordered_mp3s, 1):
        new_num  = f"{i:03d}"
        parts    = mp3.stem.split(" - ", 2)
        rest     = " - ".join(parts[1:]) if len(parts) > 1 else mp3.stem
        new_stem = f"{new_num} - {rest}"
        if new_stem == mp3.stem:
            continue
        tmp_path = mp3.with_name(mp3.name + ".reindex_tmp")
        if _rename_safe(mp3, tmp_path):
            temp_map.append((tmp_path, target_dir / (new_stem + mp3.suffix), mp3.stem, new_stem, mp3.suffix))

    for tmp_path, final_path, old_stem, new_stem, suffix in temp_map:
        try:
            tmp_path.rename(final_path)
            changes.append({"old": old_stem + suffix, "new": new_stem + suffix})
            for ov in target_dir.iterdir():
                if ov.stem == old_stem and ov.suffix.lower() not in AUDIO_EXTS and ov.suffix.lower() not in (".jpg", ".lrc", ".txt"):
                    try: ov.rename(target_dir / (new_stem + ov.suffix))
                    except Exception: pass
            oc = cfg.covers_dir / (old_stem + ".jpg")
            if oc.exists(): oc.rename(cfg.covers_dir / (new_stem + ".jpg"))
        except Exception:
            pass

    invalidate_cache()
    return {"renamed": len(changes), "changes": changes}


def _folder_sort_key(p: Path):
    parts = p.stem.split(" - ", 2)
    num   = int(parts[0]) if parts and parts[0].strip().isdigit() else 999999
    return (num, p.stem.lower())


def _glob_audio(target_dir: Path):
    result = []
    for ext in AUDIO_EXTS:
        result.extend(target_dir.glob(f"*{ext}"))
    return result


def reindex_folder(folder: str = "") -> dict:
    target_dir = cfg.music_dir / folder if folder else cfg.music_dir
    if not target_dir.exists():
        return {"renamed": 0, "changes": []}
    mp3s = sorted(_glob_audio(target_dir), key=_folder_sort_key)
    return _apply_order(target_dir, mp3s)


def reorder_track(folder: str, filename: str, new_position: int) -> dict:
    """Move `filename` to a new 1-indexed position within its folder and
    renumber everything else to match — e.g. dragging track "103" up to
    slot 96 makes it "096" and shifts 96..102 down by one. Backs the
    drag-and-drop reorder in the "All tracks" list."""
    target_dir = cfg.music_dir / folder if folder else cfg.music_dir
    if not target_dir.exists():
        return {"renamed": 0, "changes": [], "error": "folder not found"}

    mp3s = sorted(_glob_audio(target_dir), key=_folder_sort_key)
    moved = next((p for p in mp3s if p.name == filename), None)
    if not moved:
        return {"renamed": 0, "changes": [], "error": "file not found"}

    mp3s.remove(moved)
    pos = max(0, min(new_position - 1, len(mp3s)))
    mp3s.insert(pos, moved)

    result = _apply_order(target_dir, mp3s)

    # Keep playlist track-lists and the sync video_id index consistent with
    # whatever got renamed as a side effect of the renumbering.
    if result["renamed"]:
        rename_map = {c["old"]: c["new"] for c in result["changes"]}
        try:
            from .playlists import get_all as _get_all_pl, save_all as _save_all_pl
            pls = _get_all_pl()
            changed = False
            for pl in pls.values():
                new_tracks = [rename_map.get(fn, fn) for fn in pl.get("tracks", [])]
                if new_tracks != pl.get("tracks", []):
                    pl["tracks"] = new_tracks
                    changed = True
            if changed:
                _save_all_pl(pls)
        except Exception:
            pass
        try:
            from .sync import load_index, save_index
            index = load_index()
            for entry in index.values():
                if entry.get("folder", "") == folder and entry.get("file") in rename_map:
                    entry["file"] = rename_map[entry["file"]]
            save_index(index)
        except Exception:
            pass

    return result


def reindex_all() -> dict:
    results = {"root": reindex_folder("")}
    for sub in cfg.music_dir.iterdir():
        if sub.is_dir() and not sub.name.startswith('.'):
            results[sub.name] = reindex_folder(sub.name)
    total = sum(r["renamed"] for r in results.values())
    return {"total_renamed": total, "folders": results}
