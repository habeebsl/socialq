#!/usr/bin/env bash
# Deploy `socialq comments` to Railway as a cron job, every five minutes.
#
# Only this part runs there. Publishing stays on Appwrite, and so does an
# hourly pass over comments, so Railway stopping makes DMs slower, not absent.
#
# Reads RAILWAY_TOKEN (a project token), DATABASE_URL and SOCIALQ_SECRET_KEY
# from .env. No other secret is sent.

set -euo pipefail
cd "$(dirname "$0")/.."

set -a; . ./.env; set +a
: "${RAILWAY_TOKEN:?}" "${DATABASE_URL:?}" "${SOCIALQ_SECRET_KEY:?}"

SERVICE=comments
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT

# Only what the service runs, so nothing else in the checkout is uploaded.
cp -r socialq pyproject.toml "$BUILD/"
find "$BUILD" -name '__pycache__' -type d -prune -exec rm -rf {} +
cat > "$BUILD/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1
CMD ["socialq", "comments"]
DOCKER
PROJECT=$(railway status --json |
  python -c 'import sys,json; print(json.load(sys.stdin)["id"])')
WHERE=(--project "$PROJECT" --environment production --service "$SERVICE")

exists() { railway status --json | grep -q "\"name\": \"$SERVICE\""; }
if ! exists; then
  # With a project token this creates the service and then exits non-zero
  # because it cannot link the directory, so look rather than trust the code.
  railway add --service "$SERVICE" --json >/dev/null 2>&1 || true
  exists || { echo "could not create service $SERVICE" >&2; exit 1; }
  echo "created service $SERVICE"
fi

# Through stdin, so no secret appears in the process list.
for key in DATABASE_URL SOCIALQ_SECRET_KEY; do
  printf %s "${!key}" |
    railway variable set "$key" --stdin --skip-deploys "${WHERE[@]}" >/dev/null
  echo "set $key"
done

scheduled() {
  railway status --json | grep -q '"cronSchedule": "\*/5 \* \* \* \*"'
}

# "id status reason" of the newest deployment. The reason is "deploy" for an
# upload and "redeploy" for a restart of an image that already existed.
newest() {
  railway deployment list "${WHERE[@]}" --json </dev/null | python -c '
import sys, json
rows = json.load(sys.stdin)
rows = rows if isinstance(rows, list) else rows["deployments"]
row = max(rows, key=lambda r: r["createdAt"], default=None)
print(*(row["id"], row["status"], (row.get("meta") or {}).get("reason"))
      if row else ("none", "none", "none"))'
}

# Wait for a deployment newer than $1 to go live. Sets ID and REASON.
settled() {
  local status
  for _ in $(seq 1 "$2"); do
    read -r ID status REASON <<< "$(newest)"
    if [ "$ID" != "$1" ]; then
      case "$status" in
        SUCCESS|SLEEPING) return 0 ;;
        FAILED|CRASHED) return 1 ;;
      esac
    fi
    sleep 4
  done
  return 1
}

# Set on the service: a railway.json with these was uploaded and its values
# ignored, leaving a job that ran once and never again.
#
# Changing it makes Railway restart the OLD image, and on 2026-12-26 that
# restart replaced the upload that followed it. So it is only changed when
# needed, and the restart is over before anything is uploaded.
if ! scheduled; then
  SERVICE_ID=$(railway status --json | python -c '
import sys, json
for edge in json.load(sys.stdin)["services"]["edges"]:
    if edge["node"]["name"] == sys.argv[1]:
        print(edge["node"]["id"])' "$SERVICE")
  read -r BEFORE _ <<< "$(newest)"
  # JSON on stdin; without a terminal the command waits for stdin even when
  # given flags.
  printf '{"services":{"%s":{"deploy":{"cronSchedule":"*/5 * * * *","restartPolicyType":"NEVER"}}}}' \
    "$SERVICE_ID" |
    railway environment edit --project "$PROJECT" --environment production \
      --message "comments every five minutes" --json >/dev/null
  echo "schedule set"
  settled "$BEFORE" 10 || true   # a new service has nothing to restart
fi

read -r BEFORE _ <<< "$(newest)"
# --detach: following the build hangs for good if the deployment is replaced.
(cd "$BUILD" && railway up --detach "${WHERE[@]}" </dev/null)
echo "uploaded, building"

# A stale image looks healthy: it runs on time and reports no errors.
settled "$BEFORE" 50 || { echo "deployment $ID did not go live" >&2; exit 1; }
[ "$REASON" = deploy ] ||
  { echo "Railway is running an OLD image ($ID, $REASON); run this again" >&2; exit 1; }
scheduled || { echo "deployed, but the schedule is NOT set" >&2; exit 1; }
echo "deployment $ID is live, running every five minutes"
