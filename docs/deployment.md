# Deployment on Google Cloud

The app runs on one Compose stack ([`compose.yml`](../compose.yml)) on a single
Compute Engine VM, behind Caddy for HTTPS at https://visa.brycegrover.com. Gemini
writes the answers; backups go to a Cloud Storage bucket. Day-to-day commands are in
the [runbook](runbook.md). The team's original setup on Jetstream2 is kept in
[history/jetstream2-deployment.md](history/jetstream2-deployment.md).

## What runs where

| Piece | Where |
| --- | --- |
| VM `visa-guide` | e2-medium (2 shared vCPUs, 4 GB, 2 GB swap), Debian 12, 30 GB disk, `us-east1-b`, project `student-visa-guide-516715` |
| Address | static IP `visa-guide-ip`; DNS A record `visa.brycegrover.com` at Squarespace |
| Containers | `app` (FastAPI, embedding and reranking models), `qdrant`, `caddy`; `jobs` for one-off tasks |
| Answers | Gemini (`gemini-3.5-flash-lite`) over its OpenAI-compatible API; the key is `LLM_API_KEY` in the VM's `.env` |
| Data | Docker volumes on the VM's disk: the catalog, raw downloads, Qdrant storage, model caches |
| Backups | `gs://student-visa-guide-516715-backups/backups/`, weekly and after each install; daily disk snapshots kept 7 days |
| Images | built by CI and published to `ghcr.io/brycegrover/student-visa-guide` |

The VM's service account, `visa-guide-vm`, can read and write the backup bucket and
nothing else. The `jobs` container gets its token from the VM's metadata server, so no
key file sits on the disk.

## Cost

About $30 a month, roughly: the e2-medium $25 to $28, the static IP about $3.65, the
disk about $2, snapshots and the bucket a few cents. Gemini Flash-Lite costs cents at
portfolio traffic. A budget alert on the billing account emails at 50%, 90%, 100% and
150%.

## First setup

About an hour and a half the first time, almost all of it the index build.

### 1. Before you start

- A Google Cloud project with billing linked (`student-visa-guide-516715`).
- A Gemini API key from Google AI Studio, created in that project. Keep it in a password
  manager; it goes only in the VM's `.env`.
- `gcloud` on your laptop, logged in: `gcloud auth login`.

### 2. Create the resources (on your laptop)

```bash
scripts/gcp/create.sh
```

It enables the Compute Engine, Cloud Storage and IAP APIs, then creates the service
account, the bucket (uniform access, public access blocked), the static IP, firewall
rules, the daily snapshot schedule and the VM. The firewall opens 80 and 443 to
everyone and 22 only to Google's IAP range; the project's default rules that open SSH
and RDP to the internet are deleted. The VM has deletion protection. Running the
script again skips whatever exists. Settings such as `MACHINE`, `ZONE` or `DOMAIN` can
be overridden from the environment (`MACHINE=e2-standard-2 scripts/gcp/create.sh`).

On its first boot the VM runs [`scripts/gcp/startup.sh`](../scripts/gcp/startup.sh),
which adds swap, caps Docker's log files and installs Docker and git. That takes about
3 minutes.

### 3. DNS

Where brycegrover.com is managed (Squarespace: **Domains → brycegrover.com → DNS →
Custom records**), add an A record: name `visa`, data the IP that `create.sh` printed.
Leave the records that serve the portfolio alone.

### 4. Install (on the VM)

```bash
gcloud compute ssh visa-guide --project student-visa-guide-516715 --zone us-east1-b --tunnel-through-iap
git clone https://github.com/brycegrover/Student-Visa-Guide.git
cd Student-Visa-Guide
scripts/gcp/install.sh
```

It asks for the Gemini key at a hidden prompt and writes `.env` (readable by you only)
with the key, a new admin key, the domain, the iframe origins and the bucket. Then it
continues in the background, logged to `~/install.log`, so a dropped connection doesn't
stop it:

1. Pulls the image CI published for the checked-out commit and pins its digest in
   `.env` as `APP_IMAGE` (or builds it, if there is none).
2. Restores the newest backup from the bucket. With no backup yet, builds the index
   from eCFR instead: fetch, parse, then the loader on both CPUs.
3. Starts the stack and waits for `/ready`.
4. Makes a backup and installs the weekly backup timer (Sundays 06:00 UTC).
5. Says whether the domain points at the VM yet.

```bash
tail -f ~/install.log      # Ctrl+C stops watching, not the install
```

Running it again skips the steps that are done. It refuses to start a second index
build while a `jobs` container is still running.

Measured Dec 4 on the e2-medium: the first install took about 75 minutes, almost all
of it the loader embedding 5,489 points (about 70 minutes). A restore from the bucket
takes seconds instead. Once it was up, answers took 5 to 6 s and a declined question
3 s, against 18.7 s for a first answer from Qwen on Jetstream2.

## HTTPS with Caddy

With `COMPOSE_PROFILES=proxy`, Caddy answers on 80 and 443 for `APP_DOMAIN` and gets a
Let's Encrypt certificate on its own the first time someone visits, once the A record
points at the VM. The certificate lives in the `caddy-data` volume. The app's port 8000
is bound to 127.0.0.1, so the internet only reaches Caddy.

Caddy also sends `Content-Security-Policy: frame-ancestors 'self'` plus the origins in
`APP_FRAME_ANCESTORS`, so only the portfolio (https://brycegrover.com) can show the app
in an iframe.

## Release and deploy

The VM runs released images from the GitHub Container Registry, not code built on the
VM. A release is a version in `pyproject.toml`, a Git tag, and the image CI publishes
under that tag.

### Cut a release (on your laptop)

1. In a pull request, set the new version in `pyproject.toml` (following
   [semantic versioning](https://semver.org)), run `uv lock`, and add a section to
   `CHANGELOG.md` saying what changed for users. Merge it.
2. Tag the merge commit on `main` and push the tag:

   ```bash
   git switch main && git pull
   git tag v1.1.0
   git push origin v1.1.0
   ```

3. Wait for the CI run on the tag (Actions tab). It fails if the tag doesn't match
   `pyproject.toml`, and its summary shows the digest it published.

### Deploy it, or roll back (on the VM)

```bash
cd ~/Student-Visa-Guide
scripts/deploy.sh v1.1.0   # deploy
scripts/deploy.sh v1.0.0   # roll back to the release before
```

It checks out the tag (so `compose.yml` and `caddy/Caddyfile` match the image), pulls
the image, pins its digest in `.env` as `APP_IMAGE`, runs pending catalog migrations
(each backs the catalog up first), starts the stack, waits for `/ready`, checks that
`/health` reports the version, and runs the evaluation set (`SKIP_EVAL=1` skips it).
`deploy.log` gets one line per deploy with the time, version, digest, result and score.
When a check fails it writes a `failed` line, prints the app's last log lines and says
which version to roll back to. The checkout stays on the tag (a detached HEAD), which is
expected: deploy with the script, not `git pull`.

`APP_IMAGE` in `.env` is what makes a release stick: restarts, reboots and a plain
`docker compose up -d` all use that digest. Without it, Compose builds the image from
the checkout. To try an unreleased branch, delete the `APP_IMAGE` line, then
`git switch <branch> && docker compose up -d --build`; run `scripts/deploy.sh` again to
get back to a release.

## Backups

Each backup is a folder `data-<UTC time>/` in the bucket with the catalog, the rest of
`/data` as a tarball, a Qdrant snapshot of the live collection, and a manifest with
every file's sha256, uploaded last. A folder without a manifest is an unfinished upload
and is never listed or restored. `scripts/backup.sh` makes one and keeps the newest 5;
the `visa-guide-backup.timer` runs it every Sunday. Commands are in the
[runbook](runbook.md#back-up-and-restore).

From a machine other than the VM, list or restore with a token from your own login:

```bash
BACKUP_GCS_BUCKET=student-visa-guide-516715-backups \
BACKUP_GCS_TOKEN=$(gcloud auth print-access-token) \
  docker compose run --rm -e BACKUP_GCS_BUCKET -e BACKUP_GCS_TOKEN jobs python -m myapp.backup list
```

The data backups from the team's GitHub releases restore too: download a release's
four files into a folder and run `python -m myapp.backup restore --from-dir <folder>`
in the `jobs` container with that folder mounted.

The daily disk snapshots are a second copy of everything on the VM, including `.env`.
Restoring one means creating a new disk from it in the console and swapping it in.

## Time limits and retries

Every wait on another program has a limit, and each layer gives up after the one
behind it, so the user sees the inner layer's clear answer instead of a hung page:

| Layer | Gives up after | Then the user sees |
| --- | --- | --- |
| A question waiting for an answer slot (8 at once) | 60 s (`GENERATION_QUEUE_TIMEOUT_S`) | the passages, `status: "model_unavailable"` |
| The model call, retries included | 120 s (`LLM_TIMEOUT_S`) | the passages, `status: "model_unavailable"` |
| Caddy waiting for the app | 200 s (`response_header_timeout` in `caddy/Caddyfile`) | "The answer took too long" (504) |
| The page waiting for Caddy | 210 s (`ASK_LIMIT_MS` in `app.js`) | "The answer took too long" |
| A Qdrant search or readiness check | 5 s (`QDRANT_TIMEOUT_S`; 60 s in the jobs container) | 503 with `Retry-After` |

Retries happen in one place, the model client, so they don't multiply. It retries only
when nothing was generated: the connection was refused or never opened, or the server
answered 429, 502 or 503. It waits with exponential backoff and full jitter, honors
`Retry-After`, and gives up at once if the server asks for more than
`LLM_RETRY_MAX_WAIT_S`. A read timeout is never retried. The measurements behind these
limits were taken with the local model on Jetstream2; see
[history/jetstream2-deployment.md](history/jetstream2-deployment.md#time-limits-and-retries).

## Look at or copy the data

The volumes are only reachable through containers. From the clone:

```bash
docker compose run --rm jobs ls -la /data                            # what is there
docker compose run --rm jobs python -m myapp.vectordb.collection status
docker run --rm -v student-visa-guide_catalog-data:/data:ro busybox du -sh /data
```

To use an existing catalog instead of fetching, copy it into the volume and migrate:

```bash
docker compose run --rm -T -v "$PWD/catalog.sqlite:/import.sqlite:ro" jobs \
  python -c "import sqlite3; sqlite3.connect('/import.sqlite').backup(sqlite3.connect('/data/catalog.sqlite'))"
docker compose run --rm jobs python -m myapp.ingest.catalog migrate
```

## When something breaks

Check in this order, on the VM:

1. `docker compose ps`. `Restarting (1)` is a crash loop; `unhealthy` means the health
   check fails; a missing service was stopped.
2. `docker compose logs --tail 50 app` (or `qdrant`, `caddy`). A crash loop usually ends
   in a settings `ValidationError` that names the variable. Fix `.env`, then
   `docker compose up -d`.
3. `curl -s localhost:8000/ready`. It names the missing dependency: the model, the
   Qdrant alias, or an empty index.
4. `df -h /` and `free -m`. A full disk or memory stops Docker or Qdrant before any log
   says why.
5. From your laptop, `curl -I https://visa.brycegrover.com/health`. A 502 means Caddy is
   up and the app isn't; no answer at all means Caddy, the VM or DNS.

After anything users noticed, write a short postmortem from
[postmortems/TEMPLATE.md](postmortems/TEMPLATE.md) as
`docs/postmortems/<date>-<what>.md`.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `gcloud compute ssh` fails or times out | The VM is stopped, or IAP isn't allowed. Check the VM in the console; the `visa-guide-ssh-iap` firewall rule must exist. Rerunning `create.sh` puts it back. |
| `install.sh` says Docker isn't installed | The first boot is still running. `sudo journalctl -u google-startup-scripts` shows it. |
| Every `/ask` says no written answer is available | Gemini rejects the key, or the model name is wrong. `docker compose logs app` shows the HTTP status; `/ready` checks that `LLM_MODEL` is in the key's model list. |
| `https://visa.brycegrover.com` doesn't load, `caddy` logs certificate errors | The A record doesn't point at the static IP yet, or the `visa-guide-web` firewall rule is missing. |
| Everyone gets 429 at once | `FORWARDED_ALLOW_IPS` isn't `*`, so the app sees every request as coming from Caddy. |
| The portfolio's iframe is blank | The portfolio's origin isn't in `APP_FRAME_ANCESTORS`. Add it to `.env`, then `docker compose up -d caddy`, which recreates Caddy with the new value. |
| `scripts/backup.sh` says no Google credentials or 403 | The VM's service account lost `roles/storage.objectAdmin` on the bucket. Rerun `create.sh`. |
| `restore` says a file does not match the manifest | The download is damaged. Nothing was changed; try the previous backup with `scripts/restore.sh <older tag>`. |
| `PermissionError` under `/data` or `/embed-cache` | A root container wrote there. Fix it once: `docker compose run --rm --user 0 jobs chown -R 10001:10001 /data /embed-cache`. |

## Resize or tear down

To give the VM more memory or CPUs, stop it, change the machine type and start it; the
static IP, disk and data stay:

```bash
gcloud compute instances stop visa-guide --zone us-east1-b --project student-visa-guide-516715
gcloud compute instances set-machine-type visa-guide --machine-type e2-standard-2 --zone us-east1-b --project student-visa-guide-516715
gcloud compute instances start visa-guide --zone us-east1-b --project student-visa-guide-516715
```

The containers come back on their own (`restart: unless-stopped`). To take everything
down, make a last backup, turn off deletion protection
(`gcloud compute instances update visa-guide --no-deletion-protection ...`), and delete
the project; that removes the VM, IP, bucket and snapshots together.
