#!/bin/bash
set -euo pipefail
# Release code is public; the marina service user must traverse and execute its venv.
# Private database backups and manifests set their own restrictive file modes.
umask 0022
# Install a reviewed commit as an immutable local preview. Does not touch main.
exec 9>/run/lock/marina-deploy.lock
flock -n 9 || { echo 'Another Marina deployment is running.' >&2; exit 1; }
cd "$(dirname "$0")/.."
release_sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
release_dir="/opt/marina/releases/$release_sha"
previous_release=$(realpath /opt/marina/current 2>/dev/null || true)
if [ -n "${MARINA_EXPECTED_CURRENT:-}" ] && [ "$previous_release" != "$MARINA_EXPECTED_CURRENT" ]; then
  echo 'Current release changed after the CI check; retry on the next timer.' >&2
  exit 1
fi
if [ -e "$release_dir" ]; then
  echo 'Release already exists; refusing to overwrite it.' >&2
  exit 1
fi
if [ ! -f /etc/marina.env ]; then
  echo 'Configure /etc/marina.env with mode 0600 before deploying.' >&2
  exit 1
fi
services_stopped=0
activated=0
release_created=0
units_installed=0
old_services=(marina-web marina-poll marina-worker)
new_services=(marina-web marina-poll marina-worker marina-max-worker)
if [ -f "$previous_release/deploy/marina-max-worker.service" ]; then
  old_services+=(marina-max-worker)
fi
recover() {
  status=$?
  if [ "$status" -ne 0 ]; then
    if [ "$activated" -eq 1 ]; then
      systemctl stop "${new_services[@]}" || true
    fi
    if [ "$activated" -eq 1 ] && [ -d "$previous_release" ]; then
      ln -s "$previous_release" /opt/marina/current.rollback
      mv -Tf /opt/marina/current.rollback /opt/marina/current
    fi
    if [ "$units_installed" -eq 1 ]; then
      if [ -d "$previous_release/deploy" ]; then
        for unit in "$previous_release"/deploy/marina-*; do
          install -m 0644 "$unit" /etc/systemd/system/
        done
      fi
      if [ ! -f "$previous_release/deploy/marina-max-worker.service" ]; then
        systemctl disable marina-max-worker || true
        rm -f /etc/systemd/system/marina-max-worker.service
      fi
      systemctl daemon-reload || true
    fi
    if [ "$services_stopped" -eq 1 ]; then
      systemctl start "${old_services[@]}" || true
    fi
    # Only discard the fresh code directory made by this attempt, never live data.
    if [ "$release_created" -eq 1 ] && [[ "$release_sha" =~ ^[0-9a-f]{40}$ ]] \
       && [ "$release_dir" = "/opt/marina/releases/$release_sha" ] \
       && [ "$(realpath /opt/marina/current 2>/dev/null || true)" != "$release_dir" ]; then
      if [ -L /opt/marina/current.next ] && [ "$(realpath /opt/marina/current.next)" = "$release_dir" ]; then
        unlink /opt/marina/current.next
      fi
      rm -rf -- "$release_dir"
    fi
  fi
  exit "$status"
}
trap recover EXIT
install -d -m 0755 "$release_dir"
release_created=1
git archive "$release_sha" | tar -x -C "$release_dir"
python3 -m virtualenv "$release_dir/.venv"
"$release_dir/.venv/bin/pip" install -r "$release_dir/requirements.lock"
cd "$release_dir"
runuser -u marina -- test -x "$release_dir/.venv/bin/gunicorn"
runuser -u marina -- "$release_dir/.venv/bin/python" -c 'import flask, marina, redis'
if [ -d "$previous_release" ]; then
  services_stopped=1
  systemctl stop "${old_services[@]}"
fi
if [ -f /var/lib/marina/marina.sqlite ]; then
  DATABASE=/var/lib/marina/marina.sqlite "$release_dir/.venv/bin/python" - <<'PY'
from datetime import datetime, timezone
from marina.operations import backup
from pathlib import Path
import os
stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
target='/var/lib/marina/backups/pre-deploy-'+stamp+'.sqlite'
backup('/var/lib/marina/marina.sqlite',target)
print('Pre-deployment backup verified')
PY
  "$release_dir/.venv/bin/python" scripts/publish_tripwire_delivery.py \
    --database /var/lib/marina/marina.sqlite --env-file /etc/marina.env \
    --manifest /var/lib/marina/content/tripwire-delivery-publication-20261106.json --apply --once
fi
if [ -x /usr/bin/redis-server ]; then
  install -d -o marina -g marina -m 0700 /var/lib/marina/redis
  install -o root -g marina -m 0640 "$release_dir/deploy/redis.conf" /etc/marina-redis.conf
fi
units_installed=1
for unit in "$release_dir"/deploy/marina-*; do
  install -m 0644 "$unit" /etc/systemd/system/
done
if [ -n "${MARINA_EXPECTED_CURRENT:-}" ] && [ "$(realpath /opt/marina/current)" != "$MARINA_EXPECTED_CURRENT" ]; then
  echo 'Another operator activated a release during preparation; refusing to overwrite it.' >&2
  exit 1
fi
ln -s "$release_dir" /opt/marina/current.next
mv -Tf /opt/marina/current.next /opt/marina/current
activated=1
systemctl daemon-reload
if [ -x /usr/bin/redis-server ]; then
  systemctl enable --now marina-redis
  for attempt in {1..50}; do
    if redis-cli -s /var/lib/marina/redis/redis.sock PING >/dev/null 2>&1; then break; fi
    sleep 0.1
  done
  redis-cli -s /var/lib/marina/redis/redis.sock PING >/dev/null
fi
systemctl restart "${new_services[@]}"
for attempt in $(seq 1 20); do
  if curl --fail --silent --max-time 3 http://127.0.0.1:8075/health >/dev/null; then
    break
  fi
  sleep 1
done
curl --fail --silent --max-time 3 http://127.0.0.1:8075/health >/dev/null
for unit in "${new_services[@]}"; do
  systemctl is-active --quiet "$unit"
done
systemctl enable marina-max-worker
systemctl enable marina-backup.timer
printf '%s\n' "$release_sha" > /var/lib/marina/deployed-commit
chmod 0644 /var/lib/marina/deployed-commit
install -m 0700 "$release_dir/scripts/autodeploy.py" /opt/marina/autodeploy.py
systemctl enable --now marina-autodeploy.timer
echo "Installed preview commit $release_sha. Verify /health and service status."
