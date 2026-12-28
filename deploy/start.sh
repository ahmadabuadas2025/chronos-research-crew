#!/bin/sh
# Keep mutable state on the volume: link the app's data folders to /data.
set -e
for d in runs changesets briefs snapshots cache; do
  mkdir -p "/data/$d"
  [ -e "/app/$d" ] || ln -s "/data/$d" "/app/$d"
done
mkdir -p /data/changesets/pending /data/changesets/approved /data/changesets/rejected
[ -f /data/lessons.yaml ] || cp /app/knowledge/lessons.yaml /data/lessons.yaml
exec python -m chronos_research web --host 0.0.0.0 --port 8765 --no-open
