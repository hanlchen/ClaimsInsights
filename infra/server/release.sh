#!/bin/bash
# Puts one version into use: release.sh <version> reads the files from standard input. release.sh --back returns to the version before.
# If the new version does not answer, the old one comes back.
set -euo pipefail
cd /opt/claims
use() { ln -sfn "releases/$1" current.new && mv -T current.new current && systemctl restart claims.service; }
answers() { for _ in $(seq 30); do sleep 2; curl -fs -m 3 http://localhost:8501/_stcore/health >/dev/null && return 0; done; return 1; }
OLD=$(basename "$(readlink current 2>/dev/null || true)")
if [ "$1" = "--back" ]; then
  NEW=$(cat shared/previous 2>/dev/null || true)
  [ -n "$NEW" ] && [ -d "releases/$NEW" ] || { echo "There is no earlier version."; exit 1; }
else
  NEW="$1"
  if [ "$NEW" != "$OLD" ]; then rm -rf "releases/$NEW"; fi
  install -d -o claims -g claims "releases/$NEW"
  tar -x -C "releases/$NEW" --no-same-owner
  ln -sfn /opt/claims/shared/logs "releases/$NEW/logs"
  chown -R claims:claims "releases/$NEW"
  (cd "releases/$NEW" && sudo -u claims env HOME=/opt/claims UV_CACHE_DIR=/opt/claims/shared/uv UV_PYTHON=/usr/bin/python3.12 /usr/local/bin/uv sync --locked --no-dev --quiet)
fi
use "$NEW"
if answers; then
  [ -z "$OLD" ] || [ "$OLD" = "$NEW" ] || echo "$OLD" > shared/previous
  systemctl start claims-health.timer
  ls -1t releases | tail -n +4 | grep -vx -e "$NEW" -e "$OLD" | while read -r x; do rm -rf "releases/$x"; done || true
  echo "in use: $NEW"
else
  journalctl -u claims -n 25 --no-pager
  if [ -n "$OLD" ] && [ "$OLD" != "$NEW" ]; then use "$OLD"; echo "$NEW does not answer, so $OLD is back in use."; else echo "$NEW does not answer."; fi
  exit 1
fi
