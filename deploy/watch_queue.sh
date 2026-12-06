#!/bin/bash
# Mirror every finished/intermediate artifact of the whole in-flight queue.
# The gateway sweeps h3raw*/shot*/frame*/voice* the moment an episode completes,
# so a copy has to exist before that moment; polling every 60 s is enough because
# each artifact is written atomically (tmp + rename).
set -u
DB=/var/lib/private/novel-video-gateway/queue.sqlite
ROOT=/var/lib/private/novel-video-gateway/3c630b1eed1f1c0a18937839
DST=/root/novel-films
LOG=$DST/queue-watch.log
mkdir -p "$DST"
for i in $(seq 1 3000); do
  ts=$(date '+%F %T')
  alive=0
  # num|id|workspace of everything not finished yet
  mapfile -t rows < <(python3 $(dirname "$0")/queue_rows.py)
  for row in "${rows[@]}"; do
    IFS='|' read -r num jid ws state <<< "$row"
    [ "$state" = complete ] && continue
    alive=1
    src="$ROOT/$num/local"
    [ -d "$src" ] || continue
    dst="$DST/ep$num-$(echo "$jid" | cut -c1-8)"
    mkdir -p "$dst"
    for f in "$src"/shot*.mp4 "$src"/h3raw*.mp4 "$src"/episode-*.mp4 "$src"/frame*.png; do
      [ -f "$f" ] || continue
      b=$(basename "$f")
      [ -f "$dst/$b" ] && continue
      cp "$f" "$dst/$b.tmp" && mv "$dst/$b.tmp" "$dst/$b" \
        && echo "$ts ep$num/$b $(stat -c %s "$dst/$b")" >> "$LOG"
    done
  done
  [ "$alive" -eq 0 ] && { echo "$ts queue drained" >> "$LOG"; break; }
  sleep 60
done
