#!/usr/bin/env bash
# Release HEAD: build and push the image, run migrations, then deploy the service and the ingest and discover jobs.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commit or stash your changes first: the image is tagged with HEAD." >&2
  exit 1
fi

# Deploying a job that doesn't exist creates it without its service account, secret and Cloud SQL connection.
if ! gcloud run jobs describe discover --format='value(name)' >/dev/null 2>&1; then
  echo "Create the discover job first, with its service account, DATABASE_URL secret and Cloud SQL instance." >&2
  exit 1
fi

project=$(gcloud config get-value project)
commit=$(git rev-parse --short HEAD)
image="asia-northeast1-docker.pkg.dev/$project/kansei/kansei:$commit"

docker build --platform linux/amd64 -t "$image" .
docker push "$image"
gcloud run jobs deploy migrate --image="$image" --wait
gcloud run deploy kansei --image="$image"
# Timeout under the scheduler interval and no retries, so a run is gone before the next one starts.
gcloud run jobs deploy ingest --image="$image" --task-timeout=50m --max-retries=0
# No retries: next week's run reads again any crawl this one didn't finish.
gcloud run jobs deploy discover --image="$image" --command=kansei-discover --task-timeout=24h --max-retries=0

for job in ingest discover; do
  deployed=$(gcloud run jobs describe "$job" --format='value(spec.template.spec.template.spec.containers[0].image)')
  if [[ "$deployed" != "$image" ]]; then
    echo "$job runs $deployed, expected $image" >&2
    exit 1
  fi
done
echo "Released $commit"