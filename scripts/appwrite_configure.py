"""Create or update one Appwrite function's settings and variables.

Used by deploy_appwrite.sh. Talks to Appwrite's API directly because the CLI
cannot set `interval`, and the plan refuses cron schedules.

    python scripts/appwrite_configure.py worker 60 600 [--dry-run]

Arguments: function id (also the command it runs), minutes between runs (0 for
manual only), timeout in seconds. Values come from the environment.
"""

from __future__ import annotations

import argparse
import os
import sys

import httpx

RUNTIME = "python-3.12"
COMMANDS = "pip install -r requirements.txt"

# What a job needs at runtime. The platform tokens are NOT here: they live
# encrypted in the database (§8.2.1), and SOCIALQ_SECRET_KEY unlocks them.
REQUIRED = ("DATABASE_URL", "SOCIALQ_SECRET_KEY")
OPTIONAL = (
    "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET",
    "R2_PUBLIC_BASE_URL",
    # Caption emails for drafts. Absent turns them off; doctor says so.
    "RESEND_API_KEY", "NOTIFY_EMAIL_FROM", "NOTIFY_EMAIL_TO",
)

# An update replaces the whole function, so anything left out would be reset.
# These are carried over from what is live.
KEEP = ("execute", "events", "scopes", "logging", "deploymentRetention",
        "buildSpecification", "runtimeSpecification")


def call(client: httpx.Client, method: str, path: str, **kw) -> dict:
    response = client.request(method, path, **kw)
    if response.status_code >= 300:
        try:
            reason = response.json().get("message")
        except ValueError:
            reason = response.text[:200]
        raise SystemExit(f"  appwrite refused {method} {path}: "
                         f"{response.status_code} {reason}")
    return response.json()


def configure(client, name: str, every: int, timeout: int, env, dry_run: bool):
    missing = [key for key in REQUIRED if not env.get(key)]
    if missing:
        raise SystemExit(f"  not set: {', '.join(missing)}")

    wanted = {
        "name": f"socialq {name}", "runtime": RUNTIME, "entrypoint": "main.py",
        "commands": COMMANDS, "timeout": timeout, "enabled": True,
        "interval": every,
    }
    response = client.get(f"/functions/{name}")
    if response.status_code == 404:
        print("  create")
        if not dry_run:
            call(client, "POST", "/functions", json={"functionId": name, **wanted})
        existing = {}
    else:
        live = call(client, "GET", f"/functions/{name}")
        changes = {k: (live.get(k), v) for k, v in wanted.items()
                   if live.get(k) != v}
        for key, (old, new) in changes.items():
            print(f"  {key}: {old!r} -> {new!r}")
        if changes and not dry_run:
            kept = {key: live[key] for key in KEEP if key in live}
            call(client, "PUT", f"/functions/{name}", json={**kept, **wanted})
        existing = {v["key"]: v["$id"] for v in call(
            client, "GET", f"/functions/{name}/variables")["variables"]}

    values = {key: env[key] for key in REQUIRED + OPTIONAL if env.get(key)}
    values["COMMAND"] = name
    for key, value in values.items():
        if dry_run:
            continue
        # Updated in place, never deleted first: a failure in between would
        # leave a scheduled job without, say, its database.
        if key in existing:
            call(client, "PUT", f"/functions/{name}/variables/{existing[key]}",
                 json={"key": key, "value": value})
        else:
            # Ids are unique per PROJECT, so they carry the function's name.
            variable = f"{name}-{key}".lower().replace("_", "-")[:36]
            call(client, "POST", f"/functions/{name}/variables",
                 json={"variableId": variable, "key": key, "value": value,
                       "secret": True})
    new = [key for key in values if key not in existing]
    print(f"  {len(values)} variables" + (f", new: {', '.join(new)}" if new else ""))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("name")
    parser.add_argument("every", type=int)
    parser.add_argument("timeout", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    env = os.environ
    with httpx.Client(
        base_url=env["APPWRITE_ENDPOINT"].rstrip("/"), timeout=30,
        headers={"X-Appwrite-Project": env["APPWRITE_PROJECT_ID"],
                 "X-Appwrite-Key": env["APPWRITE_API_KEY"]},
    ) as client:
        configure(client, args.name, args.every, args.timeout, env, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
