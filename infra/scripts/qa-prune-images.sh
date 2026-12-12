#!/usr/bin/env bash
# Runs ON the QA server after every deploy (qa-deploy.sh sends it over SSM). Keeps the images the
# containers use plus the newest unused one per repository (the rollback), removes the rest.
set -uo pipefail
docker image prune -f >/dev/null                     # dangling layers first
USED=$(docker ps -aq | xargs -r docker inspect -f '{{.Image}}' | sort -u)
[ -n "$USED" ] || { echo "prune: no containers, skipped"; exit 0; }
# `docker images` lists newest first; the first unused image per repository is the rollback.
OLD=$(docker images --no-trunc --format '{{.Repository}} {{.ID}}' | awk -v used="$USED" '
  BEGIN { n = split(used, u, "\n"); for (i = 1; i <= n; i++) keep[u[i]] = 1 }
  ($2 in keep) { next }
  { if (seen[$1]++) print $2 }' | sort -u)
for id in $OLD; do docker rmi "$id" >/dev/null 2>&1 || true; done
echo "prune: removed $(echo "$OLD" | grep -c .) image(s); disk $(df --output=pcent / | tail -1 | tr -d ' ') used"
