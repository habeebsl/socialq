"""Comment-to-DM on Instagram. See SOCIALQ_COMMENT_DM_HANDOVER.md.

    reconcile (10 min)   poll():  read comments, record each one once
    worker    (1 min)    send():  one private reply per matching person

Two promises matter more than the rest: nobody is messaged twice for the same
post, and nobody is messaged who did not comment the keyword.

A send can be delivered and still look like a failure (a timeout, a crash
before the commit). Retrying the SAME comment is safe, because Instagram allows
one private reply per comment. Replying to a DIFFERENT comment by that person
is not, so a second comment never becomes sendable while the first might have
gone out.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import psycopg

from . import repo
from .models import Account
from .publishers.base import AuthError, PublishError, RateLimitedError
from .worker import MAX_ATTEMPTS, backoff, utcnow

log = logging.getLogger("socialq.comments")

# "within 7 days of the creation time of the comment"
REPLY_WINDOW = timedelta(days=7)

# How long after publishing a post's comments are polled. Our choice, unlike
# REPLY_WINDOW: a reel keeps being watched, and promising the DM, for weeks.
POLL_FOR = timedelta(days=30)

# Longer than the worker's 600s timeout, so a live send is never mistaken for
# a dead one.
STALE_AFTER = timedelta(minutes=15)

# For failures that say nothing about this one comment.
WAIT = timedelta(hours=1)

# Comments are other people's words, so they are not kept for ever. Must stay
# longer than POLL_FOR: erasing a comment still being polled would record it,
# and answer it, a second time.
KEEP_FOR = timedelta(days=90)

# "Message text must be UTF-8 and be a 1000 bytes or less."
MAX_MESSAGE_BYTES = 1000

# The button template's own limits. 640 is Meta's; 20 is the button title limit
# of Messenger, which Instagram's pages do not mention.
MAX_BUTTON_MESSAGE_CHARS = 640
MAX_BUTTON_CHARS = 20

# Our own ceiling: a public reply is one short line.
MAX_PUBLIC_REPLY_CHARS = 300

_KEYWORD = re.compile(r"[A-Z]{2,8}")
_FIELDS = {"keyword", "message", "link"}

# Graph's "object does not exist": the post was deleted on Instagram.
_GONE_SUBCODE = 33


# -- the producer's configuration ----------------------------------------


def check_config(config) -> str | None:
    """Why this comment_dm is unusable, or None if it is fine."""
    if not isinstance(config, dict):
        return "must be an object with keyword, message and link"
    if set(config) - {"button"} != _FIELDS:
        return (f"needs {sorted(_FIELDS)} and optionally 'button', "
                f"got {sorted(map(str, config))}")
    if not all(isinstance(value, str) for value in config.values()):
        return "keyword, message, link and button must be strings"
    if not _KEYWORD.fullmatch(config["keyword"]):
        return (f"keyword {config['keyword']!r} must be one uppercase word of "
                "2 to 8 letters")
    if "button" in config:
        button = config["button"]
        if not button.strip() or len(button) > MAX_BUTTON_CHARS:
            return f"button {button!r} must be 1 to {MAX_BUTTON_CHARS} characters"
        if not config["message"].strip():
            return "message is empty"
    elif "{link}" not in config["message"]:
        return "message must contain {link}, or set a button"
    link = config["link"]
    try:
        parts = urlsplit(link)
        valid = parts.scheme == "https" and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid or re.search(r"\s", link):
        return f"link {link!r} must be an https URL"
    size = len(render(config).encode())
    if size > MAX_MESSAGE_BYTES:
        return (f"message is {size} bytes with the link filled in, "
                f"limit is {MAX_MESSAGE_BYTES}")
    if "button" in config and len(_fill(config)) > MAX_BUTTON_MESSAGE_CHARS:
        return (f"message is {len(_fill(config))} characters, limit with a "
                f"button is {MAX_BUTTON_MESSAGE_CHARS}")
    return None


def check_public_replies(texts: list[str]) -> str | None:
    """Why these public replies are unusable, or None if they are fine."""
    if not texts:
        return "at least one wording is needed"
    for text in texts:
        if not text.strip():
            return "a wording is empty"
        if len(text) > MAX_PUBLIC_REPLY_CHARS:
            return f"{text[:30]!r}... is over {MAX_PUBLIC_REPLY_CHARS} characters"
    return None


def _fill(config: dict) -> str:
    return config["message"].replace("{link}", config["link"])


def render(config: dict) -> str:
    """The DM as plain text. Always has the link, even when the message leaves
    it to the button."""
    text = _fill(config)
    return text if "{link}" in config["message"] else f"{text}\n\n{config['link']}"


def matches(text: str, keyword: str) -> bool:
    """The keyword as a whole word anywhere in the comment. Not fuzzy: a miss
    costs one DM, a false positive messages someone who did not ask."""
    # NFKC folds the styled letters phones produce (bold, fullwidth) to plain.
    plain = unicodedata.normalize("NFKC", text).upper()
    return keyword.upper() in re.sub(r"[\W_]", " ", plain).split()


# -- ingestion -----------------------------------------------------------


@dataclass
class PollStats:
    posts: int = 0
    seen: int = 0
    matched: int = 0
    errors: list[str] = field(default_factory=list)


POLL_SQL = """
SELECT t.id, t.account_id, t.provider_post_id, p.comment_dm
FROM targets t
JOIN posts p ON p.id = t.post_id
JOIN accounts a ON a.id = t.account_id
WHERE t.state = 'published'
  AND t.surface = 'post'
  AND t.provider_post_id IS NOT NULL
  AND p.comment_dm IS NOT NULL
  AND a.platform = 'instagram'
  AND a.publisher = 'instagram_graph'
  AND a.enabled
  AND (SELECT max(x.finished_at) FROM attempts x WHERE x.target_id = t.id)
      > %(since)s
ORDER BY t.id
"""


def poll(conn: psycopg.Connection, resolve, *, now=utcnow) -> PollStats:
    """Record every new comment on recent posts that have a keyword."""
    stats = PollStats()
    rows = conn.execute(POLL_SQL, {"since": now() - POLL_FOR}).fetchall()
    conn.commit()
    unusable: set[int] = set()

    for row in rows:
        if row["account_id"] in unusable:
            continue
        try:
            account = repo.load_account(conn, row["account_id"])
            found = resolve(account).comments(row["provider_post_id"])
            for comment in found:
                ingest(conn, row, account, comment, stats, now())
            # Once per post: a post is recorded whole or read again next run.
            conn.commit()
            stats.posts += 1
        except Exception as exc:  # noqa: BLE001 -- one bad post must not stop
            # the others from being read.
            conn.rollback()
            if _is_gone(exc):
                log.info("target %s: post is gone from Instagram", row["id"])
                continue
            if isinstance(exc, (AuthError, RateLimitedError)):
                # The account's problem, so its other posts would fail too.
                # NOT disabled: publishing needs none of these permissions.
                unusable.add(row["account_id"])
            log.error("ALERT cannot read comments on target %s: %s",
                      row["id"], exc)
            stats.errors.append(f"comments on target {row['id']}: {exc}")
    return stats


def ingest(
    conn: psycopg.Connection,
    target: dict,
    account: Account,
    comment: dict,
    stats: PollStats,
    now: datetime,
) -> None:
    """Record one comment, deciding once whether it is owed a DM.

    `target` needs `id` and `comment_dm`. Seeing a comment again is a no-op,
    so any number of sources may report the same one.
    """
    config = target["comment_dm"]
    hit = bool(config) and matches(comment["text"], config["keyword"])

    if not comment["commenter_id"] or comment["created_at"] is None:
        # Without an id there is no "once per person", so nothing is sent. Not
        # recorded either: if the id appears on a later poll it still counts.
        if hit:
            stats.errors.append(
                f"comment {comment['id']} has the keyword but Instagram did not "
                "say who wrote it or when; no DM sent"
            )
        return

    state = "skipped"
    if hit and not _is_own(account, comment):
        expired = comment["created_at"] <= now - REPLY_WINDOW
        state = "expired" if expired else "pending"

    params = {
        "target": target["id"], "comment": comment["id"],
        "commenter": comment["commenter_id"], "text": comment["text"],
        "at": comment["created_at"], "matched": hit, "state": state,
    }
    try:
        with conn.transaction():
            row = conn.execute(INGEST_SQL, params).fetchone()
    except psycopg.errors.UniqueViolation:
        # Another process recorded this person's first comment in between.
        row = conn.execute(INGEST_SQL, {**params, "state": "skipped"}).fetchone()
    if row:
        stats.seen += 1
        stats.matched += row["state"] == "pending"


# A second keyword comment is skipped when an earlier one is owed, sent, or
# MIGHT have been sent. `failed` on the first attempt is a clean rejection (the
# comment was deleted, say), so commenting again earns another try; `failed`
# after a retry may hide a delivery.
INGEST_SQL = """
INSERT INTO comment_replies
  (target_id, comment_id, commenter_id, text, commented_at, matched, state)
SELECT %(target)s, %(comment)s, %(commenter)s, %(text)s, %(at)s, %(matched)s,
  CASE WHEN %(state)s = 'pending' AND EXISTS (
    SELECT 1 FROM comment_replies r
    WHERE r.target_id = %(target)s AND r.commenter_id = %(commenter)s
      AND (r.state IN ('pending','in_flight','sent')
           OR (r.state = 'failed' AND r.attempts > 1))
  ) THEN 'skipped' ELSE %(state)s END::reply_state
ON CONFLICT (comment_id) DO NOTHING
RETURNING state
"""


def _is_own(account: Account, comment: dict) -> bool:
    """Our own replies arrive as comments too. The handle is checked as well as
    the id, because Instagram Login has more than one id for an account."""
    if account.external_id and comment["commenter_id"] == account.external_id:
        return True
    username = (comment.get("username") or "").lower()
    return bool(username) and username == account.handle.lstrip("@").lower()


def _is_gone(exc: Exception) -> bool:
    if not isinstance(exc, PublishError):
        return False
    return (exc.raw.get("error") or {}).get("error_subcode") == _GONE_SUBCODE


# -- sending -------------------------------------------------------------


@dataclass
class SendStats:
    sent: int = 0
    public: int = 0
    retried: int = 0
    waiting: int = 0
    failed: int = 0
    expired: int = 0
    errors: list[str] = field(default_factory=list)


# in_flight is committed before the network call, as with targets (§6).
# attempts counts sends started, so a crash is counted too.
CLAIM_SQL = """
UPDATE comment_replies r
SET state = 'in_flight', claimed_at = %(now)s, attempts = r.attempts + 1
FROM targets t, posts p, projects j
WHERE t.id = r.target_id AND p.id = t.post_id AND j.id = p.project_id
  AND r.id = (
  SELECT r2.id
  FROM comment_replies r2
  JOIN targets t2 ON t2.id = r2.target_id
  JOIN accounts a ON a.id = t2.account_id
  WHERE r2.state = 'pending'
    AND a.enabled
    AND (r2.next_attempt_at IS NULL OR r2.next_attempt_at <= %(now)s)
  ORDER BY r2.commented_at
  FOR UPDATE OF r2 SKIP LOCKED
  LIMIT 1
)
RETURNING r.id, r.comment_id, r.attempts, t.account_id, p.comment_dm,
  j.public_replies
"""


def send(
    conn: psycopg.Connection,
    resolve,
    *,
    batch: int = 20,
    max_attempts: int = MAX_ATTEMPTS,
    now=utcnow,
) -> SendStats:
    """Send the DMs that are due, one at a time."""
    stats = SendStats()
    _release_stale(conn, now(), max_attempts, stats)
    _expire(conn, now(), stats)

    for _ in range(batch):
        row = conn.execute(CLAIM_SQL, {"now": now()}).fetchone()
        conn.commit()
        if row is None:
            break
        _send_one(conn, resolve, row, stats, max_attempts, now)
    return stats


def _send_one(conn, resolve, row, stats, max_attempts, now) -> None:
    config = row["comment_dm"]
    if not config:
        # Turned off after the comment was recorded.
        _finish(conn, row, "skipped", "comment_dm was removed from the post")
        return

    try:
        publisher = resolve(repo.load_account(conn, row["account_id"]))
    except Exception as exc:  # noqa: BLE001 -- an unreadable token is the
        # account's problem; the person is still owed the message.
        conn.rollback()
        _wait(conn, row, exc, now() + WAIT, stats)
        stats.errors.append(f"reply {row['id']}: {exc}")
        return

    try:
        message_id = _deliver(publisher, row["comment_id"], config)
    except RateLimitedError as exc:
        until = exc.retry_after or (now() + WAIT)
        _wait(conn, row, exc, until, stats)
        _hold_account(conn, row["account_id"], until)
        log.warning("comment replies rate limited until %s", until)
    except AuthError as exc:
        # A lapsed token or a permission that was never granted. Neither is
        # fixed by the sixth try, so no attempt is spent: the DM goes out once
        # the account is re-authorised, or expires with the window. The account
        # is NOT disabled, since publishing may be working perfectly.
        _wait(conn, row, exc, now() + WAIT, stats)
        log.error("ALERT comment replies refused: %s", exc)
        stats.errors.append(f"reply {row['id']}: {exc}")
    except Exception as exc:  # noqa: BLE001
        if _already_replied(exc):
            # An earlier try was delivered and never recorded.
            _mark_sent(conn, row, None)
            stats.sent += 1
            _reply_publicly(conn, publisher, row, stats)
            return
        # Plain PublishError is Instagram refusing this message. Its subclasses
        # and anything unexpected are worth another try.
        permanent = type(exc) is PublishError
        if permanent or row["attempts"] >= max_attempts:
            _finish(conn, row, "failed", str(exc))
            stats.failed += 1
            log.warning("reply %s failed: %s", row["id"], exc)
            return
        conn.execute(
            "UPDATE comment_replies SET state = 'pending', next_attempt_at = %s,"
            " last_error = %s WHERE id = %s",
            (now() + backoff(row["attempts"]), str(exc)[:2000], row["id"]),
        )
        conn.commit()
        stats.retried += 1
    else:
        _mark_sent(conn, row, message_id)
        stats.sent += 1
        _reply_publicly(conn, publisher, row, stats)


def _deliver(publisher, comment_id: str, config: dict) -> str | None:
    """Send the DM, with its button if it has one.

    Meta documents buttons for DMs but not for replies to a comment, where they
    work today (tested 2026-12-26). So a clean refusal falls back to plain
    text. Anything else might have been delivered and is not tried twice here.
    """
    if config.get("button"):
        try:
            return publisher.private_reply(
                comment_id, _fill(config), button=(config["button"], config["link"]))
        except PublishError as exc:
            if type(exc) is not PublishError or _already_replied(exc):
                raise
            log.warning("comment %s: button refused, sending text: %s",
                        comment_id, exc)
    return publisher.private_reply(comment_id, render(config))


def _reply_publicly(conn, publisher, row, stats: SendStats) -> None:
    """Point the commenter at their DMs, where the project wants that.

    Only after the DM is recorded as sent, so it never promises one that is
    not there. Recorded before posting: a lost reply is a shrug, the same
    reply twice under someone's comment is not.
    """
    texts = row["public_replies"]
    if not texts:
        return
    first = conn.execute(
        "UPDATE comment_replies SET public_reply_at = now()"
        " WHERE id = %s AND public_reply_at IS NULL", (row["id"],)
    ).rowcount
    conn.commit()
    if not first:
        return
    try:
        # Rotated, so a thread of them does not read as a bot.
        publisher.public_reply(row["comment_id"], texts[row["id"] % len(texts)])
        stats.public += 1
    except Exception as exc:  # noqa: BLE001 -- the DM is delivered; nothing
        # here may make it look otherwise.
        log.warning("reply %s: DM sent, public reply failed: %s", row["id"], exc)
        conn.execute("UPDATE comment_replies SET last_error = %s WHERE id = %s",
                     (f"public reply: {exc}"[:2000], row["id"]))
        conn.commit()


def _already_replied(exc: Exception) -> bool:
    """Meta does not document a code for this, so it is read from the message.
    Missing it is harmless: the row lands as `failed` instead of `sent`, and
    INGEST_SQL still refuses that person a second DM."""
    return (isinstance(exc, PublishError)
            and re.search(r"already.*(repl|sent|message)", str(exc), re.I)
            is not None)


def _mark_sent(conn, row, message_id: str | None) -> None:
    conn.execute(
        "UPDATE comment_replies SET state = 'sent', sent_at = now(),"
        " message_id = %s, last_error = NULL, next_attempt_at = NULL"
        " WHERE id = %s",
        (message_id, row["id"]),
    )
    conn.commit()


def _finish(conn, row, state: str, reason: str) -> None:
    conn.execute(
        "UPDATE comment_replies SET state = %s, last_error = %s,"
        " next_attempt_at = NULL WHERE id = %s",
        (state, reason[:2000], row["id"]),
    )
    conn.commit()


def _wait(conn, row, exc: Exception, until: datetime, stats: SendStats) -> None:
    """Back to pending with the attempt handed back: nothing was sent."""
    conn.execute(
        "UPDATE comment_replies SET state = 'pending', attempts = attempts - 1,"
        " next_attempt_at = %s, last_error = %s WHERE id = %s",
        (until, str(exc)[:2000], row["id"]),
    )
    conn.commit()
    stats.waiting += 1


def _hold_account(conn, account_id: int, until: datetime) -> None:
    conn.execute(
        "UPDATE comment_replies r SET next_attempt_at = %(until)s FROM targets t"
        " WHERE t.id = r.target_id AND t.account_id = %(account)s"
        " AND r.state = 'pending'"
        " AND (r.next_attempt_at IS NULL OR r.next_attempt_at < %(until)s)",
        {"until": until, "account": account_id},
    )
    conn.commit()


def _release_stale(conn, now: datetime, max_attempts: int, stats) -> None:
    """Reopen sends a dead worker left behind."""
    stats.failed += conn.execute(
        "UPDATE comment_replies SET state = 'failed',"
        " last_error = 'worker died while sending'"
        " WHERE state = 'in_flight' AND claimed_at < %s AND attempts >= %s",
        (now - STALE_AFTER, max_attempts),
    ).rowcount
    conn.execute(
        "UPDATE comment_replies SET state = 'pending', next_attempt_at = NULL"
        " WHERE state = 'in_flight' AND claimed_at < %s",
        (now - STALE_AFTER,),
    )
    conn.commit()


def _expire(conn, now: datetime, stats: SendStats) -> None:
    stats.expired = conn.execute(
        "UPDATE comment_replies SET state = 'expired', next_attempt_at = NULL"
        " WHERE state = 'pending' AND commented_at <= %s",
        (now - REPLY_WINDOW,),
    ).rowcount
    conn.commit()
    if stats.expired:
        log.error("ALERT %s comment replies expired unsent", stats.expired)


# -- housekeeping --------------------------------------------------------


def prune_comments(conn: psycopg.Connection, *, now=utcnow) -> int:
    """Erase who wrote each old comment and what it said, keeping the row.

    What is left (post, dates, matched, state) still answers how many people
    commented and how many were sent a DM. The comment and message ids go too:
    on Instagram they lead straight back to the person.
    """
    erased = conn.execute(
        "UPDATE comment_replies SET text = '', commenter_id = 'erased:' || id,"
        " comment_id = 'erased:' || id, message_id = NULL, last_error = NULL"
        " WHERE received_at < %s AND comment_id NOT LIKE 'erased:%%'",
        (now() - KEEP_FOR,),
    ).rowcount
    conn.commit()
    return erased
