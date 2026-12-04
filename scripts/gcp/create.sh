#!/usr/bin/env bash
# Create the Google Cloud resources for the app. Run once, from your own machine:
#   gcloud auth login
#   scripts/gcp/create.sh
# Safe to run again: whatever already exists is kept. Settings below can be
# overridden from the environment, e.g. MACHINE=e2-standard-2 scripts/gcp/create.sh
#
# Creates: a service account that can only use the backup bucket, the bucket, a
# static IP, firewall rules (80 and 443 from anywhere, SSH only through Google's
# IAP tunnel), a daily disk snapshot schedule and the VM, which installs Docker on
# its first boot (startup.sh). Then it prints the DNS record to add and how to log in.
set -euo pipefail

PROJECT=${PROJECT:-student-visa-guide-516715}
REGION=${REGION:-us-east1}
ZONE=${ZONE:-us-east1-b}
NAME=${NAME:-visa-guide}
MACHINE=${MACHINE:-e2-medium}  # 2 shared vCPUs, 4 GB
DISK_GB=${DISK_GB:-30}
BUCKET=${BUCKET:-$PROJECT-backups}
DOMAIN=${DOMAIN:-visa.brycegrover.com}
SA_EMAIL=$NAME-vm@$PROJECT.iam.gserviceaccount.com
HERE=$(cd "$(dirname "$0")" && pwd)

g() { gcloud --project "$PROJECT" --quiet "$@"; }
exists() { "$@" >/dev/null 2>&1; }
step() { printf '\n== %s\n' "$1"; }

step "APIs"
g services enable compute.googleapis.com storage.googleapis.com iap.googleapis.com

step "Service account $SA_EMAIL"
exists g iam service-accounts describe "$SA_EMAIL" ||
  g iam service-accounts create "$NAME-vm" --display-name "Visa guide VM: backup bucket only"

step "Bucket gs://$BUCKET"
exists g storage buckets describe "gs://$BUCKET" ||
  g storage buckets create "gs://$BUCKET" --location "$REGION" \
    --uniform-bucket-level-access --public-access-prevention
for attempt in 1 2 3 4 5 6; do  # a new service account takes a few seconds to be known
  if [[ $attempt -lt 6 ]]; then
    g storage buckets add-iam-policy-binding "gs://$BUCKET" \
      --member "serviceAccount:$SA_EMAIL" --role roles/storage.objectAdmin >/dev/null 2>&1 && break
    sleep 10
  else  # the last try shows its error
    g storage buckets add-iam-policy-binding "gs://$BUCKET" \
      --member "serviceAccount:$SA_EMAIL" --role roles/storage.objectAdmin >/dev/null
  fi
done
echo "$SA_EMAIL can read and write gs://$BUCKET"

step "Static IP"
exists g compute addresses describe "$NAME-ip" --region "$REGION" ||
  g compute addresses create "$NAME-ip" --region "$REGION"
IP=$(g compute addresses describe "$NAME-ip" --region "$REGION" --format 'value(address)')
echo "$IP"

step "Firewall"
exists g compute firewall-rules describe "$NAME-web" ||
  g compute firewall-rules create "$NAME-web" --network default --target-tags "$NAME" \
    --allow tcp:80,tcp:443,udp:443 --description "HTTP and HTTPS to Caddy"
exists g compute firewall-rules describe "$NAME-ssh-iap" ||
  g compute firewall-rules create "$NAME-ssh-iap" --network default --target-tags "$NAME" \
    --allow tcp:22 --source-ranges 35.235.240.0/20 --description "SSH through IAP only"
for open in default-allow-ssh default-allow-rdp; do  # these let the whole internet try
  if exists g compute firewall-rules describe "$open"; then
    g compute firewall-rules delete "$open"
  fi
done

step "Daily disk snapshots, kept 7 days"
exists g compute resource-policies describe "$NAME-daily" --region "$REGION" ||
  g compute resource-policies create snapshot-schedule "$NAME-daily" --region "$REGION" \
    --daily-schedule --start-time 08:00 --max-retention-days 7 \
    --on-source-disk-delete keep-auto-snapshots

step "VM $NAME ($MACHINE, $ZONE)"
exists g compute instances describe "$NAME" --zone "$ZONE" ||
  g compute instances create "$NAME" --zone "$ZONE" --machine-type "$MACHINE" \
    --image-family debian-12 --image-project debian-cloud \
    --boot-disk-size "${DISK_GB}GB" --boot-disk-type pd-balanced \
    --address "$IP" --tags "$NAME" \
    --service-account "$SA_EMAIL" --scopes cloud-platform \
    --metadata-from-file "startup-script=$HERE/startup.sh" \
    --deletion-protection
attached=$(g compute disks describe "$NAME" --zone "$ZONE" --format 'value(resourcePolicies)')
[[ "$attached" == *"$NAME-daily"* ]] ||
  g compute disks add-resource-policies "$NAME" --zone "$ZONE" --resource-policies "$NAME-daily"

cat <<DONE

Done. Next:
1. DNS: where brycegrover.com is managed, add an A record
     name: ${DOMAIN%%.*}    value: $IP
2. Wait about 3 minutes for the VM's first boot to install Docker, then log in:
     gcloud compute ssh $NAME --project $PROJECT --zone $ZONE --tunnel-through-iap
3. On the VM:
     git clone https://github.com/brycegrover/Student-Visa-Guide.git
     cd Student-Visa-Guide
     scripts/gcp/install.sh
DONE
