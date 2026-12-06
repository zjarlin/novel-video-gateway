#!/bin/bash
# Watch novel-video jobs for episodes N..M: copy shots/h3raw/voices + final episode as they appear.
set -u
BOOK=${BOOK:-3c630b1eed1f1c0a18937839}  # override with BOOK=<workspace id>
DB=${NOVEL_DB:-/var/lib/private/novel-video-gateway/queue.sqlite}
BASE=/var/lib/private/novel-video-gateway/$BOOK
OUT=${OUT:-/root/novel-films}
LOG=$OUT/watch-jobs.log
mkdir -p "$OUT"
echo "=== $(date '+%F %T') watch start: $*" >> "$LOG"
PENDING=0
declare -A SEEN
for pair in "$@"; do
  ep=${pair%%:*}; jid=${pair##*:}
  SEEN[$ep]="$jid"
done
for i in $(seq 1 600); do
  ts=$(date '+%F %T')
  all_done=1
  for ep in "${!SEEN[@]}"; do
    jid=${SEEN[$ep]}
    SRC=$BASE/$ep/local
    DST=$OUT/ep${ep}-new
    mkdir -p "$DST"
    # state line from sqlite; avoid zsh quoting by using a python one-liner file
    js=$(python3 /root/jobstate.py "$jid")
    echo "$ts ep$ep $js" >> "$LOG"
    for n in 1 2 3 4; do
      for pat in "shot$n-*.mp4" "h3raw$n-*.mp4" "voice$n-*.wav" "frame$n-*.png"; do
        f=$(ls -t "$SRC"/$pat 2>/dev/null | head -1) || true
        [ -n "${f:-}" ] || continue
        b=$(basename "$f")
        if [ ! -f "$DST/$b" ] || [ "$(stat -c %s "$f")" != "$(stat -c %s "$DST/$b")" ]; then
          cp "$f" "$DST/$b.tmp" && mv "$DST/$b.tmp" "$DST/$b"
          echo "$ts ep$ep copied $b $(stat -c %s "$DST/$b")" >> "$LOG"
        fi
      done
    done
    case "$js" in
      *'"state": "complete"'*)
        fin=$(python3 /root/jobfile.py "$jid")
        if [ -n "$fin" ] && [ -f "$fin" ]; then
          b=$(basename "$fin")
          if [ ! -f "$DST/$b" ]; then
            cp "$fin" "$DST/$b.tmp" && mv "$DST/$b.tmp" "$DST/$b"
            echo "$ts ep$ep copied FINAL $b $(stat -c %s "$DST/$b")" >> "$LOG"
          fi
        fi
        ;;
      *'"state": "failed"'*) : ;;
      *) all_done=0 ;;
    esac
    case "$js" in *'"state": "failed"'*) : ;; *) : ;; esac
  done
  # done when every watched job is complete/failed
  nfin=0
  for ep in "${!SEEN[@]}"; do
    s=$(python3 /root/jobstate.py "${SEEN[$ep]}")
    case "$s" in *'"state": "complete"'*|*'"state": "failed"'*) nfin=$((nfin+1));; esac
  done
  [ "$nfin" -eq "${#SEEN[@]}" ] && { echo "$ts ALL WATCHED JOBS FINISHED" >> "$LOG"; break; }
  sleep 40
done
echo "=== $(date '+%F %T') watch exit" >> "$LOG"
