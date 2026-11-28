#!/usr/bin/env bash
set -euo pipefail

: "${PROJECT:?Set the Google Cloud project ID}"
: "${REGION:?Set the Cloud Run and Scheduler region}"
: "${IMAGE:?Set the Artifact Registry image URI and version tag}"
: "${COLLECTOR_SA:?Set the collector service account email}"
: "${DRAFTER_SA:?Set the drafter service account email}"
: "${SCHEDULER_SA:?Set the Scheduler service account email}"
: "${LISTENBRAINZ_USER_AGENT:?Set the ListenBrainz user agent}"

cd "$(dirname "$0")/../.."
gcloud services enable run.googleapis.com cloudscheduler.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com --project "$PROJECT"
gcloud services enable cloudbuild.googleapis.com --project "$PROJECT"
build_context=$(mktemp -d)
trap 'rm -rf -- "$build_context"' EXIT
cp pyproject.toml alembic.ini "$build_context/"
cp apps/api/Dockerfile "$build_context/Dockerfile"
cp -R src database "$build_context/"
gcloud builds submit "$build_context" --project "$PROJECT" --region "$REGION" --tag "$IMAGE"

gcloud run jobs deploy signal-collector --project "$PROJECT" --region "$REGION" \
  --image "$IMAGE" --service-account "$COLLECTOR_SA" --tasks 1 --parallelism 1 \
  --task-timeout 15m --max-retries 2 --command python \
  --args=-m,signal_app.collect_metrics \
  --set-secrets DATABASE_URL=signal-collector-database-url:latest \
  --set-env-vars "LISTENBRAINZ_USER_AGENT=$LISTENBRAINZ_USER_AGENT"

gcloud run jobs deploy signal-drafter --project "$PROJECT" --region "$REGION" \
  --image "$IMAGE" --service-account "$DRAFTER_SA" --tasks 1 --parallelism 1 \
  --task-timeout 5m --max-retries 2 --command python \
  --args=-m,signal_app.workflows \
  --set-secrets DATABASE_URL=signal-drafter-database-url:latest

schedule_job() {
  local job="$1"
  local schedule_name="$2"
  local cron="$3"
  local action=create
  gcloud run jobs add-iam-policy-binding "$job" --project "$PROJECT" \
    --region "$REGION" --member "serviceAccount:$SCHEDULER_SA" --role roles/run.invoker
  if gcloud scheduler jobs describe "$schedule_name" --project "$PROJECT" \
      --location "$REGION" >/dev/null 2>&1; then
    action=update
  fi
  gcloud scheduler jobs "$action" http "$schedule_name" --project "$PROJECT" \
    --location "$REGION" --schedule "$cron" --time-zone Etc/UTC --http-method POST \
    --oauth-service-account-email "$SCHEDULER_SA" \
    --uri "https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/$job:run"
}

schedule_job signal-collector signal-daily-collection '0 2 * * *'
schedule_job signal-drafter signal-draft-workflows '*/15 * * * *'
