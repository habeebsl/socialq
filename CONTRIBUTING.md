# Working on socialq

```bash
pip install -e ".[dev]"

docker run -d --name socialq-pg \
  -e POSTGRES_USER=socialq -e POSTGRES_PASSWORD=socialq -e POSTGRES_DB=socialq \
  -p 55432:5432 postgres:16-alpine

python -m pytest
```

Tests run against that container (override with `TEST_DATABASE_URL`) and create
a throwaway `socialq_test` database. They use a real Postgres deliberately: the
claim query is `FOR UPDATE SKIP LOCKED` and no in-memory substitute reproduces
it.

The suite drops and recreates its database, so runs at the same time each need
their own: set `TEST_DATABASE_NAME`.

Migrations are numbered `.sql` files in `socialq/migrations/`, applied in order
by `socialq migrate`. Add, never edit.

## Commands

The runtime only supplies a clock. Every job is a CLI command, so the host is
interchangeable:

```
socialq worker      # claim due work, publish, record        (§6)
socialq reconcile   # resolve in_flight, refresh tokens      (§7, §8.3)
socialq comments    # only the comment-to-DM part of reconcile
socialq prune       # delete published media from R2         (§9)
socialq doctor      # check everything a publish needs, without publishing
socialq status      # what is in the queue right now
socialq experiment  # compare an A/B test
socialq public-reply  # the public reply after a comment DM
socialq migrate     # apply pending migrations
```

`doctor` is the one to run after any deploy. It catches the failures that
otherwise surface as a post silently not going out: an unreadable secret, an
expiring token, R2 credentials that were never set.

## Deploying

### Appwrite (current)

The current plan runs a job at most once an hour and refuses cron schedules.

```bash
npm install -g appwrite-cli
appwrite client --endpoint "$APPWRITE_ENDPOINT" \
  --project-id "$APPWRITE_PROJECT_ID" --key "$APPWRITE_API_KEY"

./scripts/deploy_appwrite.sh --dry-run   # what settings would change
./scripts/deploy_appwrite.sh             # all four functions
./scripts/deploy_appwrite.sh worker      # just one
```

Then prove it end to end from inside the runtime, where the environment differs
from a laptop:

```bash
appwrite functions create-execution --function-id doctor --async false
```

`worker` and `reconcile` run hourly, `prune` daily, `doctor` by hand. The
intervals are in the `JOBS` list in `scripts/deploy_appwrite.sh`; on a plan that
allows shorter ones, change them there.

Two things that will bite:

- Appwrite caps **synchronous** executions at 30 seconds regardless of the
  function's configured timeout. Scheduled runs are asynchronous and get the
  full timeout, so testing a real publish by hand needs `--async true`.
- Function **variable IDs are unique per project, not per function**, which is
  why the deploy script prefixes them with the function name.

`modal_app.py` is kept for the day a card is available — Modal is the same
commands on a different scheduler, at 1-minute granularity and $0 within its
free credits.

### Railway: comment DMs only

Appwrite's plan runs jobs hourly at most, so Railway runs `socialq comments`
every ten minutes as a cron job. Publishing stays on Appwrite.

```bash
./scripts/deploy_railway.sh
```

It needs `RAILWAY_TOKEN` (a project token) in `.env` and the Railway CLI. The
service only gets `DATABASE_URL` and `SOCIALQ_SECRET_KEY`. **Anything that
changes comments, the schema or the Instagram client has to be deployed to both
Appwrite and Railway.** Railway needs the
Hobby plan for this: its Free plan has no cron jobs.

### Releasing to producers

Producers (video-maker) install socialq as a package, so a deploy to Appwrite
does not reach them. **Bump `version` in `pyproject.toml` on every change a
producer should pick up**, in the same commit.

pip compares version strings, not commits. If the version stays the same,
`pip install --upgrade` decides the installed copy is already up to date and
silently keeps the old code. Nothing fails; the producer just runs stale code.
That happened with 0.1.0 and was only caught by checking the installed code by
hand.

Bump the minor version for anything that changes the SDK's behaviour or
signature, and the patch version for fixes. If an environment is already stuck
on stale code with the same version, this forces a real reinstall:

```bash
pip install --force-reinstall --no-cache-dir <socialq source>
```

### Secrets

Credentials are not environment variables in production. They live encrypted in
the `secrets` table — §8.2.1 says `api_key_ref` points at a store rather than
holding the secret, and §8.3's token refresh must be able to write the new
token back, which the environment cannot.

```bash
socialq keygen              # once: generate SOCIALQ_SECRET_KEY
socialq secrets --push      # copy credential secrets from .env into the store
socialq secrets             # list what is stored, and prove it decrypts
```

`SOCIALQ_SECRET_KEY` belongs in the runtime's own secret manager and **never**
in the database it protects — that separation is the entire point. Losing it
means re-authorising every account.

## Accounts

```bash
python scripts/register_account.py --platform instagram \
  --handle @deployedunsafe --token-ref DEPLOYEDUNSAFE_IG_TOKEN
```

Verifies the credential against the platform before writing anything. Accounts
are registered **disabled** unless `--enable` is passed: §14 warms new accounts
by hand for about a week, because an account that suddenly starts posting on a
schedule is the shape platforms throttle. An established account can go live
immediately.

## Comment-to-DM

```python
sq.enqueue(..., comment_dm={"keyword": "RULES",
                            "message": "Here's your free scan 👋",
                            "button": "Get my free scan",
                            "link": "https://..."})
```

`button` is optional: up to 20 characters, and it opens `link`. Without it,
`message` must contain `{link}`. With it, `{link}` is optional; add it to show
the address too, since Meta says buttons may be missing on the web version. If
Instagram refuses a button, the DM goes out as text with the link.

`reconcile` reads comments on Instagram posts for 30 days after publishing,
then sends each matching person one DM; `worker` retries the ones that failed.
`socialq comments` does only this, every ten minutes on Railway, so a DM takes up
to about ten minutes; if that stops, the hourly run still sends them. A re-enqueue updates `comment_dm`; leaving it out turns the DMs off.

Instagram only allows the DM within 7 days of the *comment*; the 30 days is how
long new comments are looked for.

After 90 days `prune` erases who wrote each comment and what it said, and keeps
the rest for statistics.

After a DM is sent, a project can also answer the comment publicly. One try per
comment, never retried, and it takes effect without a deploy:

```bash
socialq public-reply                              # what is set
socialq public-reply --text "Sent!" "Check your DMs"  # on, rotating wordings
socialq public-reply --off
```

Comments use their own token, separate from publishing. The publishing token
(`graph.instagram.com`) gets every comment as an empty list with no error, so an
account without a comments token is reported, never tried with the other one.
The token needs `instagram_basic`, `instagram_manage_comments` and
`instagram_manage_messages`:

```bash
python scripts/register_comments.py --handle @deployedunsafe \
  --token-ref IG_UNIFIED_TOKEN
```

The current token is set to never expire, so nothing refreshes it. Meta can still
cancel it, for example after a password change; then rerun that command with a
new one. `socialq doctor` reports when comments stop being readable.

The Railway job is stopped (2026-12-26) until a real DM has been tested;
`./scripts/deploy_railway.sh` starts it again.

To stop that job, clear its cron schedule in the Railway dashboard. Removing the
deployment (`railway down`) is not enough: the next scheduled run brings it back.

## A/B tests

```python
for variant, path in {"question": "a.mp4", "shock": "b.mp4"}.items():
    sq.enqueue(..., external_id=f"rules-{variant}", media=[path],
               experiment="rules-hook", variant=variant)
```

Each variant goes out as an Instagram trial reel, which followers do not see.
`reconcile` reads the numbers daily, and after 72 hours
`socialq experiment rules-hook` compares them. Share a winner with followers by
hand in the Instagram app.

Change one thing at a time. Instagram chooses who sees each reel, so this is
evidence, not a randomised test.

## Releasing 0.3.0

1. Add the scopes listed in `.env.example` to the Meta app and re-authorise the
   account. A token refresh never adds scopes. Put the new token in `.env` and
   run `socialq secrets --push`.
2. In the Instagram app, allow access to messages for connected tools.
3. `socialq migrate`, **then** deploy, **then** upgrade producers. The order
   matters: a worker from before 0.3.0 does not know about experiments and
   would post a variant publicly, to followers.
4. `socialq doctor` shows whether comments and insights can be read.

## Releasing 0.4.0

Register the comments token, deploy, **then** upgrade producers. Older code
ignores `button`, so a message without `{link}` would go out with no link.

## Environment

| variable | needed by |
|---|---|
| `DATABASE_URL` | everything |
| `SOCIALQ_SECRET_KEY` | the encrypted secret store |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | media upload |
| `R2_PUBLIC_BASE_URL` | media URLs — a custom domain, never `r2.dev` (§9) |
| `RAILWAY_TOKEN` | deploying `comments` |
| `APPWRITE_ENDPOINT`, `APPWRITE_PROJECT_ID`, `APPWRITE_API_KEY` | deploying |
| `<CREDENTIAL>_TOKEN` | seeding the secret store, once |

Platform tokens are only needed in the environment for the initial
`socialq secrets --push`. After that the store is the source of truth, and a
refreshed token is written there rather than back to `.env`.
