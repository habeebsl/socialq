#!/usr/bin/env bash
# Deploy socialq to Appwrite Functions. §11.
#
# Same code in every function, with a different COMMAND and interval. Appwrite
# uploads a directory, so this assembles one containing the entrypoint, the
# socialq package and its requirements -- there is no "install my repo" step
# to lean on.
#
#   ./scripts/deploy_appwrite.sh                 deploy all of them
#   ./scripts/deploy_appwrite.sh worker prune    deploy some
#   ./scripts/deploy_appwrite.sh --dry-run       show setting changes only
#
# Reads APPWRITE_* and the runtime secrets from .env.
#
# Comment DMs also run on Railway: see deploy_railway.sh.

set -euo pipefail
cd "$(dirname "$0")/.."

set -a; . ./.env; set +a

: "${APPWRITE_ENDPOINT:?}" "${APPWRITE_PROJECT_ID:?}" "${APPWRITE_API_KEY:?}"

# id (also the command) | minutes between runs | timeout seconds
#
# 60 is the shortest interval the current plan accepts, and it refuses cron
# schedules. doctor is 0, manual: run it after a deploy to prove the whole
# chain works from inside the runtime, where the environment differs.
JOBS=(
  "worker|60|600"
  "reconcile|60|900"
  "prune|1440|900"
  "doctor|0|300"
)

DRY_RUN=
WANTED=()
for arg in "$@"; do
  if [ "$arg" = --dry-run ]; then DRY_RUN=--dry-run; continue; fi
  printf '%s\n' "${JOBS[@]}" | grep -q "^$arg|" ||
    { echo "no such function: $arg" >&2; exit 1; }
  WANTED+=("$arg")
done

BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT

assemble() {
  cp appwrite/main.py "$BUILD/main.py"
  cp -r socialq "$BUILD/socialq"
  find "$BUILD" -name '__pycache__' -type d -prune -exec rm -rf {} +
  # Same floors as pyproject.toml.
  cat > "$BUILD/requirements.txt" <<'REQ'
psycopg[binary]>=3.2
httpx>=0.27
boto3>=1.34
cryptography>=42.0
REQ
}

field() { python -c 'import sys,json; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1"; }

deploy() {
  local id="$1" dep status=
  dep=$(appwrite functions create-deployment --function-id "$id" \
    --code "$BUILD" --activate true --json </dev/null | field '$id')
  for _ in $(seq 1 60); do
    status=$(appwrite functions get-deployment --function-id "$id" \
      --deployment-id "$dep" --json </dev/null | field status)
    case "$status" in
      ready) echo "$id: deployed $dep"; return 0 ;;
      failed) echo "$id: BUILD FAILED, the previous version is still live" >&2
              appwrite functions get-deployment --function-id "$id" \
                --deployment-id "$dep" --json </dev/null |
                field buildLogs | tail -c 2000 >&2
              return 1 ;;
    esac
    sleep 5
  done
  echo "$id: TIMED OUT building $dep" >&2; return 1
}

assemble
SELECTED=()
for job in "${JOBS[@]}"; do
  IFS='|' read -r id every timeout <<< "$job"
  [ ${#WANTED[@]} -gt 0 ] && [[ " ${WANTED[*]} " != *" $id "* ]] && continue
  echo "$id (every $every min):"
  python scripts/appwrite_configure.py "$id" "$every" "$timeout" $DRY_RUN
  SELECTED+=("$id")
done
if [ -n "$DRY_RUN" ]; then echo "dry run: nothing was changed"; exit 0; fi

# Settings first, then code: a deployment picks up variables when it is built.
pids=()
for id in "${SELECTED[@]}"; do deploy "$id" & pids+=($!); done
failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=1; done
exit "$failed"
