# Runbook

Exact commands for running the app on its Google Cloud VM. How it is set up, and what
to do when something breaks: [deployment.md](deployment.md) and its
[troubleshooting table](deployment.md#troubleshooting). Every command on the VM runs
from `~/Student-Visa-Guide`.

- [Get in](#get-in)
- [Check it's healthy](#check-its-healthy)
- [Deploy a release](#deploy-a-release)
- [Roll back](#roll-back)
- [Reboot](#reboot)
- [Back up and restore](#back-up-and-restore)
- [Change the Gemini key](#change-the-gemini-key)
- [Fresh install](#fresh-install)

## Get in

From your laptop, with `gcloud` logged in:

```bash
gcloud compute ssh visa-guide --project student-visa-guide-516715 --zone us-east1-b --tunnel-through-iap
cd ~/Student-Visa-Guide
```

SSH goes through Google's IAP tunnel; port 22 is closed to the internet. The first time,
`gcloud` makes an SSH key and adds it to the project.

## Check it's healthy

From anywhere:

```bash
curl https://visa.brycegrover.com/health
curl https://visa.brycegrover.com/ready
```

```text
{"status":"ok","version":"1.0.0"}
{"status":"ready"}
```

`version` is the release that's running. `/ready` answers 503 until the search index is
loaded and Gemini lists the configured model.

On the VM:

```bash
docker compose ps --format '{{.Service}} {{.Status}}'
docker stats --no-stream
tail -3 deploy.log
```

To check the answers too, not just the status codes, run the evaluation set
([evaluation.md](evaluation.md)):

```bash
docker compose run --rm jobs python -m myapp.evaluation --base-url http://app:8000
```

To follow one failed request, take the `X-Request-ID` from its response (the browser's
network tab shows it) and search the logs:

```bash
docker compose logs app | grep '"request_id": "<id>"'
```

## Deploy a release

After tagging it on your laptop ([deployment.md](deployment.md#release-and-deploy)):

```bash
scripts/deploy.sh v1.1.0
```

The last line says `deployed v1.1.0: eval <score>, median <seconds>s`. If it says
`FAILED`, it has printed the reason and the version to roll back to.

## Roll back

The same command with the previous version:

```bash
tail -5 deploy.log          # the last "ok" line is the version to go back to
scripts/deploy.sh v1.0.0
```

The data stays as it is; only the image, `compose.yml` and the Caddyfile change. If a
release also changed the index, point the alias back at the previous collection:

```bash
docker compose run --rm jobs python -m myapp.vectordb.collection status
docker compose run --rm jobs python -m myapp.vectordb.collection activate provisions_v<N>
```

## Reboot

```bash
sudo reboot
```

Docker starts on boot and every container uses `restart: unless-stopped`, so the app
comes back by itself in about a minute. Check with `/ready` as above. A container you
stopped with `docker compose stop` stays stopped; `docker compose up -d` starts it.

## Back up and restore

### Take one

```bash
scripts/backup.sh
```

```text
INFO backed up provisions_v1 (5489 points)
INFO published gs://student-visa-guide-516715-backups/backups/data-20261204T190000Z
```

It keeps the newest 5 and deletes older ones. The weekly timer runs the same script:

```bash
systemctl list-timers visa-guide-backup.timer     # next run
journalctl -u visa-guide-backup.service -n 20     # last run's output
```

### List

```bash
docker compose run --rm jobs python -m myapp.backup list
```

### Restore

```bash
scripts/restore.sh                          # the newest backup
scripts/restore.sh data-20261204T190000Z    # a specific one
scripts/restore.sh latest --no-activate     # load it, leave the alias alone
```

Nothing is replaced until every check passes: each file matches its sha256 in the
manifest, the catalog passes `PRAGMA integrity_check` and has the manifest's schema and
row count, and the snapshot loads into a new `provisions_v<N>` with the manifest's point
count. Only then is the current catalog saved to `/data/backups/`, the backup's files
put in place, and the alias moved. If any step fails, the new collection is dropped and
the old catalog put back. Existing collections are never overwritten.

### Restore drill

Practice on empty volumes without touching the live stack. `-p drill` is a separate
Compose project with its own volumes:

```bash
docker compose -p drill up -d --wait qdrant
docker compose -p drill run --rm jobs python -m myapp.backup restore latest
docker compose -p drill run --rm jobs python -m myapp.vectordb.collection status
docker compose -p drill down -v
```

The status should show the manifest's point count as live. The last command removes the
drill's volumes and leaves the live stack alone.

## Change the Gemini key

Make the new key in AI Studio first, then on the VM:

```bash
nano .env                 # replace the LLM_API_KEY= value; save with Ctrl+O, Enter, Ctrl+X
docker compose up -d app  # recreates the app with the new key
curl -s localhost:8000/ready
```

Then delete the old key in AI Studio.

## Fresh install

On a new VM, or this one from nothing: [deployment.md](deployment.md#first-setup). With
a backup in the bucket, `scripts/gcp/install.sh` restores it in seconds instead of
building the index from eCFR.
