"""Register the token that reads and answers an account's comments.

    python scripts/register_comments.py --handle @deployedunsafe \
        --token-ref IG_UNIFIED_TOKEN [--check]

Separate from register_account.py because it is a separate token: publishing
keeps its own and is not touched. Everything is verified before anything is
written, including that comments really come back, since the wrong kind of token
fails by returning none. Rerun it to replace an expired token.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from socialq.config import load_dotenv
from socialq.db import connect
from socialq.publishers.instagram import COMMENTS_HOST, InstagramGraph
from socialq.registry import COMMENTS
from socialq.secrets import PostgresSecretStore

NEEDED = {"instagram_basic", "instagram_manage_comments",
          "instagram_manage_messages"}


def verify(ig: InstagramGraph, handle: str) -> None:
    granted = {row["permission"] for row in ig._call("GET", "me/permissions")["data"]
               if row.get("status") == "granted"}
    if NEEDED - granted:
        raise SystemExit(f"token lacks {', '.join(sorted(NEEDED - granted))}")
    found = ig._call("GET", ig.ig_user_id, fields="username")["username"]
    if found.lower() != handle.lstrip("@").lower():
        raise SystemExit(f"token reaches @{found}, not {handle}")
    visible = ig.comments_visible()
    if visible is False:
        raise SystemExit("Instagram has comments but this token gets none of them")
    print(f"  verified @{found}: " + (
        "comments readable" if visible
        else "permissions fine, but no recent post has comments to prove it"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", default="deploysafe")
    parser.add_argument("--handle", required=True)
    parser.add_argument("--token-ref", required=True,
                        help="env var holding the token")
    parser.add_argument("--check", action="store_true",
                        help="verify only, write nothing")
    args = parser.parse_args()

    load_dotenv()
    token = os.environ.get(args.token_ref)
    if not token:
        raise SystemExit(f"{args.token_ref} is not set")

    with connect() as conn:
        account = conn.execute(
            "SELECT id, name, external_id FROM accounts WHERE project_id = %s"
            " AND platform = 'instagram' AND lower(handle) = lower(%s)",
            (args.project, args.handle),
        ).fetchone()
        if account is None or not account["external_id"]:
            raise SystemExit(f"{args.handle} is not a registered instagram account")

        verify(InstagramGraph(token, account["external_id"], host=COMMENTS_HOST),
               args.handle)
        if args.check:
            print("check only: nothing was written")
            return 0

        # The secret first: a credential pointing at a missing one fails later.
        PostgresSecretStore().set(args.token_ref, token)
        credential = conn.execute(
            "INSERT INTO publisher_credentials (project_id, publisher, label,"
            " api_key_ref, account_ids) VALUES (%s,%s,%s,%s,%s)"
            " ON CONFLICT (project_id, publisher, label) DO UPDATE"
            " SET api_key_ref = EXCLUDED.api_key_ref, enabled = true"
            " RETURNING id",
            (args.project, COMMENTS, account["name"], args.token_ref,
             json.dumps({"instagram": account["external_id"]})),
        ).fetchone()
        conn.execute(
            "INSERT INTO publisher_account_ids (credential_id, account_id,"
            " external_id) VALUES (%s,%s,%s)"
            " ON CONFLICT (credential_id, account_id) DO UPDATE"
            " SET external_id = EXCLUDED.external_id",
            (credential["id"], account["id"], account["external_id"]),
        )
    print(f"registered: {args.handle} comments use {args.token_ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
