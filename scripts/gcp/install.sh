#!/usr/bin/env bash
# First install on the VM. From the repo root: scripts/gcp/install.sh
# Safe to run again: each step is skipped once it is done.
#
# 1. Write .env: asks for the Gemini API key, makes the admin key, sets the domain.
#    Everything after this runs in the background, logged to ~/install.log, so a
#    dropped SSH connection does not stop it (INSTALL_FOREGROUND=1 keeps it here).
# 2. Pull the image CI published for this commit (or build it if there is none).
# 3. Get the data: restore the newest backup from the bucket, or, with no backup
#    yet, build the index from eCFR (about 30 minutes on an e2-medium).
# 4. Start the app and Caddy, and wait for /ready.
# 5. Make a backup and install the weekly backup timer.
set -euo pipefail
cd "$(dirname "$0")/../.."

DOMAIN=${DOMAIN:-visa.brycegrover.com}
EMBED_FROM=${EMBED_FROM:-https://brycegrover.com https://www.brycegrover.com}  # may show the app in an iframe
REGISTRY=ghcr.io/brycegrover/student-visa-guide
METADATA=http://metadata.google.internal/computeMetadata/v1

metadata() { curl -fsS -m 5 -H "Metadata-Flavor: Google" "$METADATA/$1"; }
step() { printf '\n== %s\n' "$1"; }

command -v docker >/dev/null || { echo "Docker is not installed yet; wait a few minutes and run this again" >&2; exit 1; }
if ! docker info >/dev/null 2>&1; then  # first run: let this user use Docker
  sudo usermod -aG docker "$USER"
  exec sg docker -c "$PWD/scripts/gcp/install.sh"
fi

step "Settings (.env)"
if [[ ! -f .env ]]; then
  read -rsp "Gemini API key (hidden, then Enter): " key
  echo
  [[ ${#key} -ge 30 && "$key" != *[[:space:]]* ]] || { echo "that does not look like one key" >&2; exit 1; }
  bucket=${BUCKET:-$(metadata project/project-id)-backups}
  (
    umask 077  # the file holds two secrets
    cat > .env <<ENV
LLM_API_KEY=$key
APP_ADMIN_API_KEY=$(openssl rand -hex 32)
COMPOSE_PROFILES=proxy
APP_DOMAIN=$DOMAIN
APP_FRAME_ANCESTORS=$EMBED_FROM
FORWARDED_ALLOW_IPS=*
BACKUP_GCS_BUCKET=$bucket
ENV
  )
  unset key
fi
grep -vE '^(LLM_API_KEY|APP_ADMIN_API_KEY)=' .env

if [[ -z "${INSTALL_FOREGROUND:-}" ]]; then
  INSTALL_FOREGROUND=1 setsid nohup "$PWD/scripts/gcp/install.sh" > ~/install.log 2>&1 < /dev/null &
  echo
  echo "The rest runs in the background, so you can disconnect. Follow it with:"
  echo "  tail -f ~/install.log      (Ctrl+C stops watching, not the install)"
  exit 0
fi

step "Image"
image=$REGISTRY:sha-$(git rev-parse HEAD)
if docker pull --quiet "$image" >/dev/null 2>&1; then
  digest=$(docker inspect --format '{{index .RepoDigests 0}}' "$image")
  sed -i '/^APP_IMAGE=/d' .env
  echo "APP_IMAGE=$digest" >> .env
  echo "$digest"
else
  echo "no published image for this commit; building it here"
  sed -i '/^APP_IMAGE=/d' .env
  docker compose build app
fi

step "Data"
if [[ -n "$(docker ps -q --filter name=jobs-run)" ]]; then
  echo "a jobs container is still running (docker ps); wait for it, then run this again" >&2
  exit 1
fi
docker compose up -d --wait qdrant
has_index() {
  docker compose run --rm -T jobs python -c "
from myapp.vectordb.collection import QdrantSettings, current_target, get_client
s = QdrantSettings()
raise SystemExit(0 if current_target(get_client(s), s.alias) else 1)"
}
if has_index; then
  echo "the index is already there"
elif [[ "$(docker compose run --rm -T jobs python -m myapp.backup list 2>&1 || true)" == *gs://* ]]; then
  scripts/restore.sh latest
else
  echo "no backup in the bucket: building from eCFR, about 30 minutes"
  docker compose run --rm -T jobs python -m myapp.ingest.catalog migrate
  docker compose run --rm -T jobs python -m myapp.ingest fetch
  docker compose run --rm -T jobs python -m myapp.ingest parse
  JOBS_CPUS=2 docker compose run --rm -T jobs python -m myapp.vectordb.loader --activate  # nothing is serving yet
fi

step "Start"
docker compose up -d --no-build --wait --wait-timeout 300
for _ in $(seq 60); do
  curl -fsS -m 5 http://127.0.0.1:8000/ready >/dev/null 2>&1 && { ready=yes; break; }
  sleep 2
done
[[ -n "${ready:-}" ]] || { echo "/ready did not answer 200 within 2 minutes: docker compose logs app" >&2; exit 1; }
echo "ready"

step "Backup"
scripts/backup.sh
if [[ ! -f /etc/systemd/system/visa-guide-backup.timer ]]; then
  sudo tee /etc/systemd/system/visa-guide-backup.service >/dev/null <<UNIT
[Unit]
Description=Back up the catalog and Qdrant to Cloud Storage
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
User=$USER
ExecStart=$PWD/scripts/backup.sh
UNIT
  sudo tee /etc/systemd/system/visa-guide-backup.timer >/dev/null <<UNIT
[Timer]
OnCalendar=Sun *-*-* 06:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
UNIT
  sudo systemctl daemon-reload
  sudo systemctl enable --now visa-guide-backup.timer
fi

step "Address"
ip=$(metadata instance/network-interfaces/0/access-configs/0/external-ip)
if [[ "$(getent hosts "$DOMAIN" | awk '{print $1}')" == "$ip" ]]; then
  echo "https://$DOMAIN (Caddy gets the certificate on the first request; allow a minute)"
else
  echo "$DOMAIN does not point at $ip yet. Add the A record; Caddy gets the certificate by itself once it does."
fi
