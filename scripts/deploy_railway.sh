#!/usr/bin/env bash
# Deploy `socialq comments` to Railway as a cron job, every ten minutes.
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
cat > "$BUILD/railway.json" <<'JSON'
{
  "build": {"builder": "DOCKERFILE"},
  "deploy": {"cronSchedule": "*/10 * * * *", "restartPolicyType": "NEVER"}
}
JSON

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

cd "$BUILD"
railway up --ci "${WHERE[@]}"
