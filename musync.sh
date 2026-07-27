#!/usr/bin/env bash
# ╔══════════════════════════════════════════════════════════╗
# ║   ♫  MUSYNC  v8.1  —  fast & unblocked downloader      ║
# ╚══════════════════════════════════════════════════════════╝
set -euo pipefail
IFS=$'\n\t'

# ── COLORS ─────────────────────────────────────────────────
if [[ -t 1 ]]; then
  R=$'\033[0;31m' G=$'\033[0;32m' Y=$'\033[0;33m'
  C=$'\033[0;36m' W=$'\033[1;37m' D=$'\033[2;37m'
  P=$'\033[0;35m' NC=$'\033[0m'
else
  R='' G='' Y='' C='' W='' D='' P='' NC=''
fi

ok()   { printf "  ${G}✓${NC}  %s\n" "$*"; }
warn() { printf "  ${Y}!${NC}  %s\n" "$*"; }
err()  { printf "  ${R}✗${NC}  %s\n" "$*"; }
info() { printf "  ${C}▸${NC}  %s\n" "$*"; }
dim()  { printf "  ${D}%s${NC}\n"    "$*"; }
dl()   { printf "  ${G}↓${NC}  %s\n" "$*"; }
rn()   { printf "  ${P}✎${NC}  %s\n" "$*"; }

# ── GLOBAL ARRAYS ──────────────────────────────────────────
declare -A ID_TO_FILE=() ID_TO_NUM=() NUM_TO_ID=() ID_EXISTS=()
declare -A RENAME_OLD=()  RENAME_NEW=()
DL=0; RN=0; SK=0; ER=0; RE=0  # stat counters

# ── DEFAULTS ───────────────────────────────────────────────
PLAYLIST_URL=""
OUTPUT_DIR="${MUSYNC_DIR:-$HOME/storage/music/tracks}"
COOKIES="$HOME/cookies.txt"
START_FROM=1
END_AT=99999
JOBS=3          # parallel downloads
AUTO=0
CLEAN=0
MOBILE=0
RETRY_MAX=5
AUDIO_QUALITY=0

# Anti-block settings
SLEEP_MIN=1     # min seconds between downloads per worker
SLEEP_MAX=4     # max seconds (randomised)
RATE_LIMIT=""   # e.g. "500K" to cap bandwidth; empty = unlimited

# ── ARG PARSE ──────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    http*|https*) PLAYLIST_URL="$1"; shift ;;
    --from)   [[ "${2:-}" =~ ^[0-9]+$ ]] && START_FROM="$2"; shift 2 ;;
    --to)     [[ "${2:-}" =~ ^[0-9]+$ ]] && END_AT="$2";     shift 2 ;;
    --dir)    OUTPUT_DIR="${2:-$OUTPUT_DIR}"; shift 2 ;;
    --jobs)   [[ "${2:-3}" =~ ^[0-9]+$ ]] && JOBS="$2"; shift 2 ;;
    --auto)   AUTO=1;  shift ;;
    --clean)  CLEAN=1; shift ;;
    --mobile) MOBILE=1; AUDIO_QUALITY=5; shift ;;
    --retry)  [[ "${2:-5}" =~ ^[0-9]+$ ]] && RETRY_MAX="$2"; shift 2 ;;
    --fast)   SLEEP_MIN=0; SLEEP_MAX=1; JOBS=5; shift ;;  # faster, more risk
    --safe)   SLEEP_MIN=3; SLEEP_MAX=8; JOBS=2; shift ;;  # slower, safer
    --rate)   RATE_LIMIT="${2:-}"; shift 2 ;;
    *) shift ;;
  esac
done

mkdir -p "$OUTPUT_DIR"

TEMP_DIR="$(mktemp -d)"
INDEX_FILE="$OUTPUT_DIR/.musync_index"
STAT_LOG="$TEMP_DIR/events"
touch "$STAT_LOG"

# ── STATS ──────────────────────────────────────────────────
stat_inc() { printf '%d\n' "$1" >> "$STAT_LOG" 2>/dev/null || true; }
stat_read() {
  # IFS at top is $'\n\t' (no space), so we must set IFS=' ' for this read
  local _tmp
  _tmp=$(awk '
    /^1$/{dl++}/^2$/{rn++}/^3$/{sk++}/^4$/{er++}/^5$/{re++}
    END{printf "%d %d %d %d %d\n", dl+0, rn+0, sk+0, er+0, re+0}
  ' "$STAT_LOG" 2>/dev/null || echo "0 0 0 0 0")
  DL=0; RN=0; SK=0; ER=0; RE=0
  # Explicit IFS=' ' to split space-separated values
  IFS=' ' read -r DL RN SK ER RE <<< "$_tmp"
}

# ── CLEANUP ────────────────────────────────────────────────
_done=0
cleanup() {
  [[ $_done -eq 1 ]] && return; _done=1
  rm -rf "$TEMP_DIR" "${OUTPUT_DIR}/.musync_lock" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# ── DEPS ───────────────────────────────────────────────────
check_deps() {
  local miss=()
  for d in yt-dlp ffmpeg; do command -v "$d" &>/dev/null || miss+=("$d"); done
  if [[ ${#miss[@]} -gt 0 ]]; then
    err "Missing: ${miss[*]}"
    warn "Install: pkg install ${miss[*]} -y"
    exit 1
  fi
  local ver; ver=$(yt-dlp --version 2>/dev/null | head -1)
  ok "yt-dlp $ver"
  # Quick ffmpeg sanity check
  if ! ffmpeg -version &>/dev/null; then
    warn "ffmpeg found but not working — try: pkg upgrade -y --fix-missing"
    warn "MP3 conversion may fail; .webm files will be left instead"
  else
    ok "ffmpeg $(ffmpeg -version 2>&1 | head -1 | awk '{print $3}')"
  fi
}

# ── HELPERS ────────────────────────────────────────────────
safe_str() {
  printf '%s' "$1" \
    | sed 's|[/\\:*?"<>|]|-|g; s/  */ /g; s/^[[:space:]]*//; s/[[:space:]]*$//' \
    | cut -c1-180
}
clean_artist() { printf '%s' "$1" | sed 's/ - Topic$//i'; }

rand_sleep() {
  # Sleep random seconds between SLEEP_MIN and SLEEP_MAX
  if [[ $SLEEP_MIN -gt 0 || $SLEEP_MAX -gt 0 ]]; then
    local range=$(( SLEEP_MAX - SLEEP_MIN + 1 ))
    local s=$(( SLEEP_MIN + RANDOM % range ))
    sleep "$s"
  fi
}

# ── LOCK ───────────────────────────────────────────────────
acquire_lock() {
  local LOCK="${OUTPUT_DIR}/.musync_lock"
  if ! mkdir "$LOCK" 2>/dev/null; then
    local opid; opid=$(cat "$LOCK/pid" 2>/dev/null || echo "")
    if [[ -n "$opid" ]] && kill -0 "$opid" 2>/dev/null; then
      err "MUSYNC already running (PID $opid)"
      err "Remove ${LOCK} if stale"
      exit 1
    fi
    rm -rf "$LOCK"; mkdir "$LOCK"
  fi
  echo $$ > "$LOCK/pid"
}

# ══ STEP 0: HEADER ════════════════════════════════════════
header() {
  printf "\n"
  printf "${C}  ╔══════════════════════════════════════════════╗${NC}\n"
  printf "${C}  ║${NC}  ${W}♫  MUSYNC  v8.1${NC}  ${D}fast & safe${NC}               ${C}║${NC}\n"
  printf "${C}  ╠══════════════════════════════════════════════╣${NC}\n"
  printf "${C}  ║${NC}  dir    : %-35s${C}║${NC}\n" "$(basename "$OUTPUT_DIR")"
  printf "${C}  ║${NC}  range  : #%03d → #%-30s${C}║${NC}\n" "$START_FROM" "$END_AT"
  printf "${C}  ║${NC}  jobs   : %-35s${C}║${NC}\n" "$JOBS  (sleep ${SLEEP_MIN}-${SLEEP_MAX}s)"
  printf "${C}  ║${NC}  quality: %-35s${C}║${NC}\n" "$([ "$MOBILE" = 1 ] && echo '128k mobile' || echo 'max')"
  printf "${C}  ╚══════════════════════════════════════════════╝${NC}\n\n"
}

# ══ STEP 1: FETCH PLAYLIST (single call) ══════════════════
TOTAL=0
fetch_playlist() {
  [[ -z "$PLAYLIST_URL" ]] && { err "No URL"; exit 1; }
  info "Fetching playlist..."

  local -a CA=()
  if [[ -f "$COOKIES" ]]; then CA=(--cookies "$COOKIES"); ok "cookies.txt found"
  else warn "No cookies.txt — age-restricted tracks may fail"; fi

  # Single call: id TAB title TAB uploader
  # --lazy-playlist=no forces full fetch (not lazily paginated)
  if ! yt-dlp "${CA[@]}" \
       --flat-playlist --no-warnings \
       --no-lazy-playlist \
       --print "%(id)s	%(title)s	%(uploader)s" \
       "$PLAYLIST_URL" \
       > "$TEMP_DIR/raw.tsv" 2>/dev/null; then
    err "Failed to fetch playlist"; exit 1
  fi

  # Filter empty/malformed lines
  grep -E $'^[A-Za-z0-9_-]+\t' "$TEMP_DIR/raw.tsv" \
    > "$TEMP_DIR/raw_clean.tsv" 2>/dev/null || true

  local raw_count; raw_count=$(wc -l < "$TEMP_DIR/raw.tsv" | tr -d ' ')
  TOTAL=$(wc -l < "$TEMP_DIR/raw_clean.tsv" | tr -d ' ')
  [[ "$TOTAL" -eq 0 ]] && { err "Playlist empty"; exit 1; }
  [[ "$raw_count" -gt "$TOTAL" ]] && \
    warn "Filtered ${raw_count} → ${TOTAL} entries ($(( raw_count - TOTAL )) removed by sanitizer)"


  # Add line numbers
  awk 'BEGIN{OFS="\t"}{print NR,$0}' "$TEMP_DIR/raw_clean.tsv" \
    > "$TEMP_DIR/playlist.tsv"

  ok "Playlist tracks: ${W}$TOTAL${NC}"
}

# ══ STEP 2: LOAD INDEX ════════════════════════════════════
load_index() {
  if [[ -f "$INDEX_FILE" ]]; then
    while IFS=$'\t' read -r _n _id _f; do
      [[ -z "$_n$_id$_f" ]] && continue
      [[ "$_n" =~ ^[0-9]+$ ]] || continue
      ID_TO_FILE["$_id"]="$_f"
      ID_TO_NUM["$_id"]="$_n"
      NUM_TO_ID["$_n"]="$_id"
    done < "$INDEX_FILE"
    ok "Index: $(wc -l < "$INDEX_FILE" | tr -d ' ') entries"
  else
    warn "First run — index will be created"
  fi
  while IFS=$'\t' read -r _i _id _t _u; do
    [[ -n "$_id" ]] && ID_EXISTS["$_id"]=1
  done < "$TEMP_DIR/playlist.tsv"
}

# ══ STEP 3: ANALYSE ═══════════════════════════════════════
_skip=0; _rename=0; _download=0

analyse() {
  info "Analysing..."
  > "$TEMP_DIR/to_download.tsv"
  > "$TEMP_DIR/new_index.tsv"

  while IFS=$'\t' read -r idx vid title uploader; do
    [[ "$idx" =~ ^[0-9]+$ ]] || continue
    (( idx < START_FROM )) && continue
    (( idx > END_AT ))    && break
    [[ -z "$vid" ]] && continue

    local num sa st expected
    num=$(printf "%03d" "$idx")
    sa=$(safe_str "$(clean_artist "$uploader")")
    st=$(safe_str "$title")
    expected="${num} - ${sa} - ${st}.mp3"

    if [[ -n "${ID_TO_FILE[$vid]+set}" ]]; then
      local old="${ID_TO_FILE[$vid]}"
      if [[ "$old" == "$expected" && -f "$OUTPUT_DIR/$expected" ]]; then
        dim "= $num  $st"
        printf '%s\t%s\t%s\n' "$num" "$vid" "$expected" >> "$TEMP_DIR/new_index.tsv"
        _skip=$(( _skip + 1 )); continue
      fi
      if [[ -f "$OUTPUT_DIR/$old" ]]; then
        RENAME_OLD["$vid"]="$old"; RENAME_NEW["$vid"]="$expected"
        printf '%s\t%s\t%s\n' "$num" "$vid" "$expected" >> "$TEMP_DIR/new_index.tsv"
        _rename=$(( _rename + 1 )); continue
      fi
    elif [[ -f "$OUTPUT_DIR/$expected" ]]; then
      dim "= $num  $st"
      printf '%s\t%s\t%s\n' "$num" "$vid" "$expected" >> "$TEMP_DIR/new_index.tsv"
      _skip=$(( _skip + 1 )); continue
    fi

    printf '%s\t%s\t%s\t%s\n' "$idx" "$vid" "$title" "$uploader" \
      >> "$TEMP_DIR/to_download.tsv"
    _download=$(( _download + 1 ))
  done < "$TEMP_DIR/playlist.tsv"

  printf "\n  ${C}Analysis:${NC}\n"
  printf "  ${D}=   skip:     %d${NC}\n" "$_skip"
  printf "  ${P}✎   rename:   %d${NC}\n" "$_rename"
  printf "  ${G}↓   download: %d${NC}\n\n" "$_download"
}

# ══ STEP 4: RENAME ════════════════════════════════════════
do_renames() {
  local -a vids=()
  [[ -n "${!RENAME_OLD[*]+set}" ]] && vids=("${!RENAME_OLD[@]}")
  [[ ${#vids[@]} -eq 0 ]] && return
  info "Renaming..."
  for vid in "${vids[@]}"; do
    local old="${RENAME_OLD[$vid]}" new="${RENAME_NEW[$vid]}"
    if [[ -f "$OUTPUT_DIR/$old" ]]; then
      if mv -- "$OUTPUT_DIR/$old" "$OUTPUT_DIR/$new" 2>/dev/null; then
        rn "$(basename "$old") → $(basename "$new")"
        stat_inc 2
      else
        err "Rename failed: $old"; stat_inc 4
        printf '%s\t%s\t%s\n' "${ID_TO_NUM[$vid]}" "$vid" "$old" \
          >> "$TEMP_DIR/new_index.tsv"
      fi
    fi
  done; printf '\n'
}

# ══ STEP 5: CLEAN ═════════════════════════════════════════
do_clean() {
  [[ "$CLEAN" != "1" || ! -f "$INDEX_FILE" ]] && return
  info "Cleaning removed tracks..."
  local cnt=0
  while IFS=$'\t' read -r _n _id _f; do
    [[ -z "${ID_EXISTS[$_id]+set}" && -f "$OUTPUT_DIR/$_f" ]] || continue
    warn "Removing: $_f"; rm -f -- "$OUTPUT_DIR/$_f"; (( cnt++ )) || true
  done < "$INDEX_FILE"
  ok "Removed $cnt tracks\n"
}

# ══ STEP 6: DOWNLOAD — fast but polite ════════════════════
do_downloads() {
  [[ ! -s "$TEMP_DIR/to_download.tsv" ]] && { ok "Nothing to download."; return; }

  local dl_total; dl_total=$(wc -l < "$TEMP_DIR/to_download.tsv" | tr -d ' ')
  info "Downloading $dl_total tracks  (jobs=$JOBS  sleep=${SLEEP_MIN}-${SLEEP_MAX}s  retry=$RETRY_MAX)"
  printf '\n'

  local -a CA=()
  [[ -f "$COOKIES" ]] && CA=(--cookies "$COOKIES")

  # Rate limit option
  local -a RATE_OPTS=()
  [[ -n "$RATE_LIMIT" ]] && RATE_OPTS=(--limit-rate "$RATE_LIMIT")

  # Semaphore
  local SEM="$TEMP_DIR/sem"
  mkfifo "$SEM"; exec 4<>"$SEM"
  local _i; for ((_i=0;_i<JOBS;_i++)); do printf '\n' >&4; done

  while IFS=$'\t' read -r idx vid title uploader; do
    [[ "$idx" =~ ^[0-9]+$ ]] || continue
    read -ru4 _tok

    local num sa st expected
    num=$(printf "%03d" "$idx")
    sa=$(safe_str "$(clean_artist "$uploader")")
    st=$(safe_str "$title")
    expected="${num} - ${sa} - ${st}.mp3"

    (
      local attempt=0 success=0

      while (( attempt < RETRY_MAX )); do
        attempt=$(( attempt + 1 ))
        [[ $attempt -gt 1 ]] && warn "  Retry $attempt/$RETRY_MAX: $st"

        local etmp="$TEMP_DIR/err_${num}_$$"

        # ── yt-dlp options ─────────────────────────────
        # --concurrent-fragments 3  → splits audio into 3 chunks dl in parallel
        # --extractor-args youtube:player_client=android → avoids some blocks
        # --sleep-requests 0.5      → small pause between API requests
        # --no-abort-on-unavailable → skip unavailable, don't crash
        local -a OPTS=(
          "${CA[@]}"
          "${RATE_OPTS[@]}"

          # Format: prefer opus/webm (no conversion needed for webm→opus)
          # Fall back to best audio if not available
          --format "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/worst[acodec!=none]"
          --extract-audio
          --audio-format mp3
          --audio-quality "$AUDIO_QUALITY"

          # Parallel fragment download — faster per-track
          --concurrent-fragments 3

          # Android client = fewer bot checks
          --extractor-args "youtube:player_client=android"

          # Light delay between internal API calls
          --sleep-requests 0.3

          # Metadata + thumbnail (only embed if ffmpeg works)
          --add-metadata
          --embed-thumbnail
          --convert-thumbnails jpg
          --ignore-errors

          # Output + misc
          --output "${OUTPUT_DIR}/${num} - %(uploader)s - %(title)s.%(ext)s"
          --no-playlist
          --no-part
          --no-warnings
          --socket-timeout 30
          --retries 2
          --fragment-retries 3
        )

        if yt-dlp "${OPTS[@]}" \
             "https://www.youtube.com/watch?v=${vid}" \
             2>"$etmp"; then

          # Check expected path first, then scan
          local actual=""
          if [[ -f "$OUTPUT_DIR/$expected" ]]; then
            actual="$OUTPUT_DIR/$expected"
          else
            actual=$(find "$OUTPUT_DIR" -maxdepth 1 \
              -name "${num} - *.mp3" -print -quit 2>/dev/null || true)
          fi

          if [[ -n "$actual" ]]; then
            local base; base="$(basename "$actual")"
            if [[ "$base" != "$expected" ]]; then
              mv -- "$actual" "$OUTPUT_DIR/$expected" 2>/dev/null \
                || expected="$base"
            fi
            printf '%s\t%s\t%s\n' "$num" "$vid" "$expected" \
              >> "$TEMP_DIR/new_index.tsv"
            dl "${num}  ${st} ${D}(${sa})${NC}"
            # Remove leftover thumbnail files
            rm -f "$OUTPUT_DIR/${num} - "*.webp                   "$OUTPUT_DIR/${num} - "*.jpg                    "$OUTPUT_DIR/${num} - "*.png  2>/dev/null || true
            stat_inc 1; success=1
          else
            err "  File missing after download: $st"
            # Remove any partial/leftover files
            rm -f "$OUTPUT_DIR/${num} - "*.webp                   "$OUTPUT_DIR/${num} - "*.jpg                     "$OUTPUT_DIR/${num} - "*.webm                    "$OUTPUT_DIR/${num} - "*.part  2>/dev/null || true
            stat_inc 4
          fi
          rm -f "$etmp"

          # Polite sleep between downloads
          rand_sleep
          break
        fi

        # ── Error handling ──────────────────────────────
        local emsg; emsg=$(cat "$etmp" 2>/dev/null || true); rm -f "$etmp"

        # 429 — rate limited: exponential backoff
        if printf '%s' "$emsg" | grep -qiE '429|Too Many Requests|rate.?limit'; then
          local w=$(( 15 * attempt * attempt ))
          (( w > 300 )) && w=300
          warn "  429 rate limit — backing off ${w}s (attempt $attempt)"
          stat_inc 5; sleep "$w"; continue
        fi

        # Network/timeout — linear backoff
        if printf '%s' "$emsg" | grep -qiE 'network|connect|timeout|reset|HTTP Error 5[0-9]{2}'; then
          local w=$(( 10 * attempt ))
          warn "  Network error — waiting ${w}s..."
          stat_inc 5; sleep "$w"; continue
        fi

        # Sign-in required — needs cookies
        if printf '%s' "$emsg" | grep -qiE 'Sign in|bot|confirm|cookies'; then
          warn "  Bot check — needs cookies.txt"
          # Try once with a longer sleep
          if [[ $attempt -eq 1 ]]; then
            sleep 30; stat_inc 5; continue
          fi
          err "  Skipped (bot check, no cookies): $st"
          stat_inc 3; success=1; break
        fi

        # Permanently unavailable
        if printf '%s' "$emsg" | grep -qiE 'private|removed|unavailable|region|age.?restrict|copyright'; then
          warn "  Unavailable: $st"
          stat_inc 3; success=1; break
        fi

        # Unknown error — short sleep and retry
        warn "  Error (attempt $attempt): $(head -1 <<< "$emsg" | cut -c1-80)"
        stat_inc 5; sleep $(( 5 * attempt ))
      done

      [[ $success -eq 0 ]] && { err "  Failed after $RETRY_MAX: $st"; stat_inc 4; } || true
      printf '\n' >&4
    ) &

  done < "$TEMP_DIR/to_download.tsv"

  wait; { exec 4>&-; } 2>/dev/null || true
  printf '\n'
}

# ══ STEP 7: WRITE INDEX ═══════════════════════════════════
write_index() {
  [[ ! -s "$TEMP_DIR/new_index.tsv" ]] && return
  sort -t$'\t' -k1,1n -u "$TEMP_DIR/new_index.tsv" \
    > "$TEMP_DIR/sorted.tsv"
  if ! cmp -s "$TEMP_DIR/sorted.tsv" "$INDEX_FILE" 2>/dev/null; then
    mv -- "$TEMP_DIR/sorted.tsv" "$INDEX_FILE"
    ok "Index saved"
  else
    ok "Index unchanged"
  fi
}

# ══ STEP 8: SUMMARY ═══════════════════════════════════════
summary() {
  stat_read
  local tf; tf=$(find "$OUTPUT_DIR" -maxdepth 1 -name "*.mp3" | wc -l | tr -d ' ')
  printf "${C}  ╔══════════════════════════════════════════════╗${NC}\n"
  printf "${C}  ║${NC}  ${W}DONE${NC}                                       ${C}║${NC}\n"
  printf "${C}  ╠══════════════════════════════════════════════╣${NC}\n"
  printf "${C}  ║${NC}  ${G}↓${NC}  downloaded  %-4d                       ${C}║${NC}\n" "${DL:-0}"
  printf "${C}  ║${NC}  ${P}✎${NC}  renamed     %-4d                       ${C}║${NC}\n" "$((RN+0))"
  printf "${C}  ║${NC}  ${D}=  skipped     %-4d${NC}                       ${C}║${NC}\n" "$((SK+0))"
  printf "${C}  ║${NC}  ${R}✗${NC}  errors      %-4d                       ${C}║${NC}\n" "$((ER+0))"
  printf "${C}  ║${NC}  ${Y}↺${NC}  retries     %-4d                       ${C}║${NC}\n" "$((RE+0))"
  printf "${C}  ╠══════════════════════════════════════════════╣${NC}\n"
  printf "${C}  ║${NC}  📁 total       %-4d                       ${C}║${NC}\n" "$tf"
  printf "${C}  ╚══════════════════════════════════════════════╝${NC}\n\n"
}

# ══ MAIN ══════════════════════════════════════════════════
main() {
  acquire_lock
  header; check_deps
  fetch_playlist; load_index
  analyse; do_renames; do_clean
  do_downloads; write_index; summary
}

main
