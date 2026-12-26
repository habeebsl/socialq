"""Comment-to-DM: nobody twice, nobody who did not ask."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest

from socialq.comments import check_config, matches, poll, prune_comments, send
from socialq.publishers import (
    AuthError,
    PublishError,
    RateLimitedError,
    Retryable,
)
from socialq.publishers.instagram import InstagramGraph

from helpers import seed

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
DM = {"keyword": "RULES", "message": "Your scan: {link}",
      "link": "https://x.dev/?utm_campaign=rules"}


def now():
    return NOW


def comment(id="C1", who="U1", text="rules", at=None, username="someone"):
    return {"id": id, "text": text, "commenter_id": who, "username": username,
            "created_at": at or NOW - timedelta(minutes=5)}


class FakeInstagram:
    """Holds comments per post; records or refuses sends."""

    def __init__(self, *comments, errors=()):
        self.all = list(comments)
        self.errors = list(errors)
        self.sent = []
        self.public = []
        self.public_error = None

    def __call__(self, account):          # stands in for the registry
        return self

    @property
    def for_comments(self):
        return self

    def comments(self, media_id):
        return [c for c in self.all if c.get("media", media_id) == media_id]

    def private_reply(self, comment_id, text, button=None):
        if self.errors:
            error = self.errors.pop(0)
            if error:
                raise error
        self.sent.append((comment_id, text, button) if button
                         else (comment_id, text))
        return f"M-{comment_id}"

    def public_reply(self, comment_id, text):
        self.public.append((comment_id, text))
        if self.public_error:
            raise self.public_error


def published(conn, dm=DM, media_id="P1", finished=None, account=None):
    target = seed(conn)
    conn.execute(
        "UPDATE targets SET state = 'published', provider_post_id = %s,"
        " account_id = COALESCE(%s, account_id) WHERE id = %s",
        (media_id, account, target))
    conn.execute(
        "UPDATE posts SET comment_dm = %s WHERE id ="
        " (SELECT post_id FROM targets WHERE id = %s)",
        (json.dumps(dm) if dm else None, target))
    conn.execute(
        "INSERT INTO attempts (target_id, n, idem_key, finished_at)"
        " VALUES (%s, 1, %s, %s)",
        (target, f"t{target}", finished or NOW - timedelta(hours=1)))
    conn.execute("UPDATE accounts SET external_id = 'OWN'")
    conn.commit()
    return target


def rows(conn):
    return {r["comment_id"]: r for r in conn.execute(
        "SELECT * FROM comment_replies").fetchall()}


# -- matching ------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "rules", "RULES!", "rules pls", "🔥 rules 🔥", "🔥rules🔥", "send_rules",
    "@someone rules", "𝗥𝗨𝗟𝗘𝗦",
])
def test_the_keyword_matches_as_a_whole_word(text):
    assert matches(text, "RULES")


@pytest.mark.parametrize("text", ["RULESET", "great video", "", "rule", "r u l e s"])
def test_anything_else_does_not_match(text):
    assert not matches(text, "RULES")


# -- configuration -------------------------------------------------------


def test_a_valid_config_passes():
    assert check_config(DM) is None


@pytest.mark.parametrize("change", [
    {"keyword": "rules"}, {"keyword": "R"}, {"keyword": "TOOLONGWORD"},
    {"keyword": "TWO WORDS"}, {"message": "no placeholder"},
    {"link": "http://x.dev"}, {"link": "https://"}, {"link": "https://x.dev/a b"},
    {"link": None}, {"extra": "x"},
    # 1000 is a limit in bytes: 400 emoji are 400 characters, 1600 bytes.
    {"message": "{link}" + "🔥" * 400},
])
def test_an_invalid_config_is_refused(change):
    assert check_config({**DM, **change})


BUTTON = {**DM, "message": "Your scan is ready", "button": "Get my free scan"}


def test_a_button_config_needs_no_link_in_the_message():
    assert check_config(BUTTON) is None
    assert check_config({**BUTTON, "message": "Here: {link}"}) is None


@pytest.mark.parametrize("change", [
    {"button": ""}, {"button": " "}, {"button": "x" * 21}, {"button": None},
    {"message": " "}, {"message": "x" * 641},
])
def test_an_invalid_button_config_is_refused(change):
    assert check_config({**BUTTON, **change})


def run_button(conn, *errors):
    published(conn, dm=BUTTON)
    ig = FakeInstagram(comment(), errors=errors)
    poll(conn, ig, now=now)
    return ig, send(conn, ig, now=now)


def test_the_button_is_sent_with_the_link(conn):
    ig, stats = run_button(conn)
    assert ig.sent == [
        ("C1", "Your scan is ready", ("Get my free scan", DM["link"]))]
    assert stats.sent == 1


def test_a_refused_button_goes_out_as_text_with_the_link(conn):
    ig, stats = run_button(conn, PublishError("template not supported"))
    assert ig.sent == [("C1", f"Your scan is ready\n\n{DM['link']}")]
    assert stats.sent == 1 and rows(conn)["C1"]["attempts"] == 1


@pytest.mark.parametrize("error", [
    Retryable("timeout"), AuthError("expired"), RateLimitedError("slow down"),
    PublishError("You have already replied to this comment"),
])
def test_only_a_clean_refusal_falls_back_to_text(conn, error):
    ig, _ = run_button(conn, error)
    assert ig.sent == []


# -- ingestion -----------------------------------------------------------


def test_a_keyword_comment_gets_one_dm_with_the_link(conn):
    published(conn)
    ig = FakeInstagram(comment())
    assert poll(conn, ig, now=now).matched == 1
    assert send(conn, ig, now=now).sent == 1
    assert ig.sent == [("C1", "Your scan: https://x.dev/?utm_campaign=rules")]
    row = rows(conn)["C1"]
    assert (row["state"], row["message_id"]) == ("sent", "M-C1")


def test_a_comment_seen_twice_is_one_row_and_one_dm(conn):
    published(conn)
    ig = FakeInstagram(comment())
    for _ in range(3):
        poll(conn, ig, now=now)
        send(conn, ig, now=now)
    assert len(rows(conn)) == 1
    assert len(ig.sent) == 1


def test_one_person_commenting_twice_gets_one_dm(conn):
    published(conn)
    ig = FakeInstagram(comment("C1"), comment("C2"))
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert len(ig.sent) == 1
    assert sorted(r["state"] for r in rows(conn).values()) == ["sent", "skipped"]


def test_the_database_itself_refuses_a_second_dm(conn):
    target = published(conn)
    sql = ("INSERT INTO comment_replies (target_id, comment_id, commenter_id, text,"
           " commented_at, matched, state) VALUES (%s,%s,'U1','x',now(),true,%s)")
    conn.execute(sql, (target, "C1", "sent"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(sql, (target, "C2", "in_flight"))


def test_the_same_person_on_two_posts_gets_two_dms(conn):
    published(conn, media_id="P1")
    published(conn, media_id="P2")
    ig = FakeInstagram({**comment("C1"), "media": "P1"},
                       {**comment("C2"), "media": "P2"})
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert len(ig.sent) == 2


def test_our_own_comment_is_never_answered(conn):
    published(conn)
    ig = FakeInstagram(comment("C1", who="OWN"),
                       comment("C2", who="OTHER-ID", username="Main"))
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert ig.sent == []
    assert {r["state"] for r in rows(conn).values()} == {"skipped"}


def test_a_comment_without_the_keyword_is_recorded_and_not_answered(conn):
    published(conn)
    ig = FakeInstagram(comment(text="nice"))
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    row = rows(conn)["C1"]
    assert (row["matched"], row["state"], ig.sent) == (False, "skipped", [])


def test_a_comment_past_the_window_expires(conn):
    published(conn)
    ig = FakeInstagram(comment(at=NOW - timedelta(days=8)))
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert rows(conn)["C1"]["state"] == "expired"
    assert ig.sent == []


def test_an_unknown_author_is_reported_and_retried_on_the_next_poll(conn):
    published(conn)
    stats = poll(conn, FakeInstagram(comment(who=None)), now=now)
    assert stats.errors and rows(conn) == {}
    assert poll(conn, FakeInstagram(comment()), now=now).matched == 1


@pytest.mark.parametrize("kwargs", [
    {"dm": None}, {"finished": NOW - timedelta(days=31)},
])
def test_posts_without_a_keyword_or_too_old_are_not_polled(conn, kwargs):
    published(conn, **kwargs)
    assert poll(conn, FakeInstagram(comment()), now=now).posts == 0
    assert rows(conn) == {}


def test_a_comments_permission_error_does_not_disable_publishing(conn):
    published(conn)

    class NoPermission(FakeInstagram):
        def comments(self, media_id):
            raise AuthError("missing permission")

    assert poll(conn, NoPermission(), now=now).errors
    assert conn.execute("SELECT enabled FROM accounts").fetchone()["enabled"]


def test_a_post_deleted_on_instagram_is_not_an_error(conn):
    published(conn)

    class Gone(FakeInstagram):
        def comments(self, media_id):
            raise PublishError("gone", raw={"error": {"error_subcode": 33}})

    assert poll(conn, Gone(), now=now).errors == []


# -- sending -------------------------------------------------------------


def test_a_transient_failure_is_retried_later(conn):
    published(conn)
    ig = FakeInstagram(comment(), errors=[Retryable("timeout")])
    poll(conn, ig, now=now)
    assert send(conn, ig, now=now).retried == 1
    assert send(conn, ig, now=now).sent == 0            # backed off
    assert send(conn, ig, now=lambda: NOW + timedelta(hours=1)).sent == 1


def test_a_second_comment_cannot_overtake_a_send_that_may_have_landed(conn):
    published(conn)
    ig = FakeInstagram(comment("C1"), errors=[Retryable("timeout")])
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    ig.all.append(comment("C2"))
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert ig.sent == []
    assert rows(conn)["C2"]["state"] == "skipped"


def test_a_crash_after_the_send_lands_as_sent(conn):
    published(conn)
    ig = FakeInstagram(comment(), errors=[
        PublishError("instagram: This comment has already been replied to")])
    poll(conn, ig, now=now)
    conn.execute("UPDATE comment_replies SET state = 'in_flight', attempts = 1,"
                 " claimed_at = %s", (NOW - timedelta(minutes=20),))
    conn.commit()
    send(conn, ig, now=now)
    assert rows(conn)["C1"]["state"] == "sent"


def test_a_live_send_is_not_taken_over(conn):
    published(conn)
    ig = FakeInstagram(comment())
    poll(conn, ig, now=now)
    conn.execute("UPDATE comment_replies SET state = 'in_flight', attempts = 1,"
                 " claimed_at = %s", (NOW - timedelta(minutes=5),))
    conn.commit()
    send(conn, ig, now=now)
    assert ig.sent == []


def test_an_unrecognised_rejection_after_a_crash_still_blocks_a_second_dm(conn):
    published(conn)
    ig = FakeInstagram(comment("C1"),
                       errors=[Retryable("timeout"), PublishError("code 9999")])
    later = lambda: NOW + timedelta(hours=1)  # noqa: E731
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    send(conn, ig, now=later)
    assert rows(conn)["C1"]["state"] == "failed"
    ig.all.append(comment("C2"))
    poll(conn, ig, now=later)
    send(conn, ig, now=later)
    assert ig.sent == []


def test_a_clean_rejection_lets_the_person_ask_again(conn):
    published(conn)
    ig = FakeInstagram(comment("C1"), errors=[PublishError("comment deleted")])
    poll(conn, ig, now=now)
    assert send(conn, ig, now=now).failed == 1
    ig.all = [comment("C2")]
    poll(conn, ig, now=now)
    assert send(conn, ig, now=now).sent == 1


def test_retries_are_capped(conn):
    published(conn)
    ig = FakeInstagram(comment(), errors=[Retryable("x")] * 10)
    poll(conn, ig, now=now)
    for hour in range(10):
        send(conn, ig, now=lambda h=hour: NOW + timedelta(hours=h * 7))
    row = rows(conn)["C1"]
    assert (row["state"], row["attempts"]) == ("failed", 6)


def test_an_auth_error_waits_without_spending_attempts_or_the_account(conn):
    published(conn)
    ig = FakeInstagram(comment(), errors=[AuthError("no permission")])
    poll(conn, ig, now=now)
    stats = send(conn, ig, now=now)
    assert stats.waiting == 1 and stats.errors
    row = rows(conn)["C1"]
    assert (row["state"], row["attempts"]) == ("pending", 0)
    assert conn.execute("SELECT enabled FROM accounts").fetchone()["enabled"]
    assert send(conn, ig, now=lambda: NOW + timedelta(hours=2)).sent == 1


def test_a_rate_limit_holds_the_whole_account(conn):
    published(conn)
    ig = FakeInstagram(comment("C1", "U1"), comment("C2", "U2"),
                       errors=[RateLimitedError("slow down")])
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert ig.sent == []
    assert send(conn, ig, now=lambda: NOW + timedelta(hours=2)).sent == 2


def test_removing_the_config_stops_dms_already_queued(conn):
    published(conn)
    ig = FakeInstagram(comment())
    poll(conn, ig, now=now)
    conn.execute("UPDATE posts SET comment_dm = NULL")
    conn.commit()
    send(conn, ig, now=now)
    assert ig.sent == []
    assert rows(conn)["C1"]["state"] == "skipped"


def test_old_comments_lose_the_person_and_keep_the_stats(conn):
    published(conn)
    ig = FakeInstagram(comment("C1", "U1"), comment("C2", "U2", text="nice"))
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    conn.execute("UPDATE comment_replies SET received_at = %s", (NOW,))
    assert prune_comments(conn, now=lambda: NOW + timedelta(days=89)) == 0
    assert prune_comments(conn, now=lambda: NOW + timedelta(days=91)) == 2
    kept = conn.execute("SELECT * FROM comment_replies ORDER BY id").fetchall()
    assert [(r["matched"], r["state"]) for r in kept] == [
        (True, "sent"), (False, "skipped")]
    for row in kept:
        assert not {"U1", "U2", "C1", "C2", "M-C1", "rules", "nice"} & {
            str(value) for value in row.values()}
    # A second run finds nothing left to erase.
    assert prune_comments(conn, now=lambda: NOW + timedelta(days=92)) == 0


# -- what Instagram actually receives ------------------------------------


def graph(handler):
    return InstagramGraph("tok", "178", client=httpx.Client(
        transport=httpx.MockTransport(handler)))


def test_comments_are_paged_and_include_replies():
    requests = []

    def handler(request):
        requests.append(request)
        item = {"timestamp": "2026-09-20T11:00:00+0000", "text": "rules"}
        if "after" in request.url.params:
            return httpx.Response(200, json={"data": [
                {**item, "id": "3", "username": "c"}]})
        return httpx.Response(200, json={
            "data": [{**item, "id": "1", "from": {"id": "U1", "username": "a"},
                      "replies": {"data": [{**item, "id": "2",
                                            "from": {"id": "U2"}}]}}],
            "paging": {"cursors": {"after": "XYZ"}, "next": "https://next"}})

    found = graph(handler).comments("P1")
    assert [(c["id"], c["commenter_id"]) for c in found] == [
        ("1", "U1"), ("2", "U2"), ("3", None)]
    assert found[0]["created_at"] == NOW - timedelta(hours=1)
    assert requests[0].url.path.endswith("/P1/comments")
    assert requests[1].url.params["after"] == "XYZ"


def test_the_private_reply_goes_in_the_body_not_the_url():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"recipient_id": "U1", "message_id": "M1"})

    assert graph(handler).private_reply("C1", "hello") == "M1"
    assert seen[0].method == "POST"
    assert seen[0].url.path.endswith("/178/messages")
    assert "hello" not in str(seen[0].url)
    assert json.loads(seen[0].content) == {
        "recipient": {"comment_id": "C1"}, "message": {"text": "hello"}}

    graph(handler).private_reply("C1", "hello", button=("Go", "https://x.dev"))
    assert json.loads(seen[1].content)["message"] == {
        "attachment": {"type": "template", "payload": {
            "template_type": "button", "text": "hello", "buttons": [
                {"type": "web_url", "url": "https://x.dev", "title": "Go"}]}}}


@pytest.mark.parametrize("command", ["reconcile", "comments"])
def test_a_command_sends_what_it_just_read(
    conn, database_url, monkeypatch, command
):
    from socialq import cli

    published(conn, finished=datetime.now(timezone.utc) - timedelta(hours=1))
    ig = FakeInstagram(comment(at=datetime.now(timezone.utc)))
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(cli, "_store", lambda: object())
    monkeypatch.setattr("socialq.registry.Registry", lambda *a, **k: ig)
    assert cli.main([command]) == 0
    assert len(ig.sent) == 1


def test_a_month_old_post_still_answers_new_comments(conn):
    published(conn, finished=NOW - timedelta(days=29))
    ig = FakeInstagram(comment())
    poll(conn, ig, now=now)
    assert send(conn, ig, now=now).sent == 1


# -- the public reply ----------------------------------------------------


def public_replies(conn, *texts):
    conn.execute("UPDATE projects SET public_replies = %s", (json.dumps(texts),))
    conn.commit()


def test_no_public_reply_unless_the_project_asks_for_one(conn):
    published(conn)
    ig = FakeInstagram(comment())
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert (len(ig.sent), ig.public) == (1, [])


def test_public_replies_follow_the_dm_and_rotate(conn):
    published(conn)
    public_replies(conn, "Sent!", "Check your DMs")
    ig = FakeInstagram(comment("C1", "U1"), comment("C2", "U2"),
                       comment("C3", "U3", text="nice"))
    poll(conn, ig, now=now)
    assert send(conn, ig, now=now).public == 2
    assert {c for c, _ in ig.public} == {"C1", "C2"}
    assert {t for _, t in ig.public} == {"Sent!", "Check your DMs"}


def test_no_public_reply_while_the_dm_has_not_gone_out(conn):
    published(conn)
    public_replies(conn, "Sent!")
    ig = FakeInstagram(comment(), errors=[Retryable("timeout")])
    poll(conn, ig, now=now)
    send(conn, ig, now=now)
    assert ig.public == []


def test_a_failed_public_reply_is_not_retried_and_leaves_the_dm_sent(conn):
    published(conn)
    public_replies(conn, "Sent!")
    ig = FakeInstagram(comment())
    ig.public_error = Retryable("timeout")
    poll(conn, ig, now=now)
    for hours in (0, 2, 4):
        stats = send(conn, ig, now=lambda h=hours: NOW + timedelta(hours=h))
        assert stats.errors == []
    assert (len(ig.sent), len(ig.public)) == (1, 1)
    assert rows(conn)["C1"]["state"] == "sent"


def test_public_reply_command_sets_shows_and_clears(
    conn, database_url, monkeypatch, capsys
):
    from socialq.cli import main

    seed(conn)
    monkeypatch.setenv("DATABASE_URL", database_url)
    assert main(["public-reply", "--text", "Sent!", "Check DMs"]) == 0
    assert "on" in capsys.readouterr().out
    assert main(["public-reply", "--text", " "]) == 1
    assert main(["public-reply", "--off"]) == 0
    assert "off" in capsys.readouterr().out
    assert main(["public-reply", "--project", "nope"]) == 1


def test_the_public_reply_request():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "R1"})

    assert graph(handler).public_reply("C1", "Sent! 📩") == "R1"
    assert seen[0].method == "POST"
    assert seen[0].url.path.endswith("/C1/replies")
    assert seen[0].url.params["message"] == "Sent! 📩"


# -- the comments token --------------------------------------------------


def credential(conn, account, publisher, ref):
    row = conn.execute(
        "INSERT INTO publisher_credentials (project_id, publisher, label,"
        " api_key_ref, account_ids) VALUES ('deploysafe', %s, %s, %s, '{}')"
        " RETURNING id", (publisher, ref, ref)).fetchone()
    conn.execute(
        "INSERT INTO publisher_account_ids (credential_id, account_id,"
        " external_id) VALUES (%s, %s, '178')", (row["id"], account.id))


class Secrets:
    def get(self, ref):
        return f"token-{ref}"


def account_row(conn):
    from socialq import repo

    seed(conn)
    return repo.load_account(
        conn, conn.execute("SELECT id FROM accounts").fetchone()["id"])


def test_comments_and_publishing_use_different_tokens_and_hosts(conn):
    from socialq.registry import COMMENTS, Registry

    account = account_row(conn)
    credential(conn, account, COMMENTS, "C")
    credential(conn, account, "instagram_graph", "P")
    registry = Registry(conn, Secrets())
    comments, publishing = registry.for_comments(account), registry(account)
    assert comments.access_token == "token-C"
    assert comments.base_url.startswith("https://graph.facebook.com/")
    assert publishing.access_token == "token-P"
    assert publishing.base_url.startswith("https://graph.instagram.com/")


def test_no_comments_token_is_an_error_not_the_publishing_token(conn):
    from socialq.registry import Registry, UnknownPublisher

    account = account_row(conn)
    credential(conn, account, "instagram_graph", "P")
    with pytest.raises(UnknownPublisher, match="no comments token"):
        Registry(conn, Secrets()).for_comments(account)


def test_a_comments_token_alone_cannot_publish(conn):
    from socialq.registry import COMMENTS, Registry, UnknownPublisher

    account = account_row(conn)
    credential(conn, account, COMMENTS, "C")
    with pytest.raises(UnknownPublisher):
        Registry(conn, Secrets())(account)
