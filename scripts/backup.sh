#!/usr/bin/env bash
# Usage, from the repo root: scripts/backup.sh (needs BACKUP_GCS_BUCKET in .env)
set -euo pipefail
cd "$(dirname "$0")/.."  # systemd runs it from anywhere
exec docker compose run --rm -T jobs python -m myapp.backup create --upload "$@"
