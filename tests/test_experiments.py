"""A/B tests: variants stay trials, and noise is not called a winner."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from socialq.experiments import Variant, collect, load, report, verdict
from socialq.models import RemotePost
from socialq.publishers import AuthError, PublishError
from socialq.publishers.instagram import InstagramGraph

from helpers import seed, target_row
from test_instagram import (
    Recorder,
    image,
    make_post,
    make_target,
    publisher,
    video as reel,
)
from test_reconcile import Remote, crash_mid_publish, reconciler

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
SETTLED = timedelta(hours=73)


# -- publishing ----------------------------------------------------------


def test_a_variant_is_published_as_a_manual_trial_reel():
    rec = Recorder([{"id": "C"}, {"status_code": "FINISHED"}, {"id": "M"}, {}])
    publisher(rec).publish(
        make_target(), make_post(experiment="e", variant="a"), [reel()])
    params = rec.params(0)
    assert params["media_type"] == "REELS"
    assert json.loads(params["trial_params"]) == {"graduation_strategy": "MANUAL"}


def test_an_ordinary_reel_is_not_a_trial():
    rec = Recorder([{"id": "C"}, {"status_code": "FINISHED"}, {"id": "M"}, {}])
    publisher(rec).publish(make_target(), make_post(), [reel()])
    assert "trial_params" not in rec.params(0)


def test_a_variant_that_cannot_be_a_trial_is_never_posted_publicly():
    rec = Recorder([])
    with pytest.raises(PublishError, match="single video"):
        publisher(rec).publish(
            make_target(), make_post(experiment="e", variant="a"), [image()])
    assert rec.requests == []


# -- recovering from a crash ---------------------------------------------


def variant_target(conn, name, experiment="hook"):
    target = seed(conn)
    conn.execute(
        "UPDATE posts SET experiment = %s, variant = %s WHERE id ="
        " (SELECT post_id FROM targets WHERE id = %s)", (experiment, name, target))
    conn.commit()
    return target


def same_account(conn, *targets):
    conn.execute(
        "UPDATE targets SET account_id = (SELECT account_id FROM targets"
        " WHERE id = %s) WHERE id = ANY(%s)", (targets[0], list(targets)))
    conn.commit()


def remote_post(id):
    return RemotePost(id, created_at=NOW - timedelta(hours=2), caption="hi")


def test_a_lone_interrupted_variant_is_recovered(conn):
    target = variant_target(conn, "a")
    crash_mid_publish(conn, target)
    reconciler(conn, Remote([remote_post("R1")])).run_once()
    assert target_row(conn, target)["provider_post_id"] == "R1"


def test_an_interrupted_variant_is_not_mistaken_for_its_sibling(conn):
    a, b = variant_target(conn, "a"), variant_target(conn, "b")
    same_account(conn, a, b)
    conn.execute("UPDATE targets SET state = 'published',"
                 " provider_post_id = 'R1' WHERE id = %s", (a,))
    conn.commit()
    crash_mid_publish(conn, b)
    reconciler(conn, Remote([remote_post("R1")])).run_once()
    row = target_row(conn, b)
    assert (row["state"], row["provider_post_id"]) == ("dead", None)


def test_two_interrupted_variants_are_not_guessed_between(conn):
    a, b = variant_target(conn, "a"), variant_target(conn, "b")
    same_account(conn, a, b)
    conn.execute("UPDATE targets SET state = 'in_flight', claimed_at = %s",
                 (NOW - timedelta(hours=2),))
    conn.commit()
    reconciler(conn, Remote([remote_post("R1"), remote_post("R2")])).run_once()
    assert target_row(conn, a)["state"] == "dead"


# -- reading the numbers -------------------------------------------------


class Insights:
    def __init__(self, metrics=None, error=None):
        self.metrics, self.error, self.calls = metrics, error, 0

    def __call__(self, account):
        return self

    def insights(self, media_id):
        self.calls += 1
        if self.error:
            raise self.error
        return self.metrics


def published_variant(conn, name="a", ago=timedelta(hours=30)):
    target = variant_target(conn, name)
    conn.execute("UPDATE targets SET state = 'published', provider_post_id = %s"
                 " WHERE id = %s", (f"P{target}", target))
    conn.execute("INSERT INTO attempts (target_id, n, idem_key, finished_at)"
                 " VALUES (%s, 1, %s, %s)", (target, f"t{target}", NOW - ago))
    conn.commit()
    return target


def test_each_variant_is_read_once_a_day(conn):
    published_variant(conn)
    ig = Insights({"reach": 100})
    assert collect(conn, ig, now=lambda: NOW).read == 1
    assert collect(conn, ig, now=lambda: NOW + timedelta(minutes=10)).read == 0
    assert collect(conn, ig, now=lambda: NOW + timedelta(hours=25)).read == 1


@pytest.mark.parametrize("ago", [timedelta(hours=2), timedelta(days=15)])
def test_reels_too_new_or_too_old_are_not_read(conn, ago):
    published_variant(conn, ago=ago)
    ig = Insights({"reach": 1})
    collect(conn, ig, now=lambda: NOW)
    assert ig.calls == 0


def test_no_numbers_yet_is_neither_a_reading_nor_an_error(conn):
    published_variant(conn)
    stats = collect(conn, Insights({}), now=lambda: NOW)
    assert (stats.read, stats.errors) == (0, [])


def test_a_missing_insights_permission_is_reported(conn):
    published_variant(conn)
    stats = collect(conn, Insights(error=AuthError("no scope")), now=lambda: NOW)
    assert stats.errors
    assert conn.execute("SELECT enabled FROM accounts").fetchone()["enabled"]


def test_variants_are_judged_at_72_hours_not_at_their_latest(conn):
    published_variant(conn, ago=timedelta(hours=30))
    for hours, reach in ((0, 10), (45, 700), (120, 9000)):
        collect(conn, Insights({"reach": reach}),
                now=lambda h=hours: NOW + timedelta(hours=h))
    (variant,) = load(conn, "deploysafe", "hook")
    assert (variant.reach, variant.ready) == (700, True)


def test_insights_read_both_value_shapes_and_survive_a_refused_metric():
    def handler(request):
        if request.url.params["metric"] == "reels_skip_rate":
            return httpx.Response(400, json={"error": {"code": 100,
                                                       "message": "bad metric"}})
        return httpx.Response(200, json={"data": [
            {"name": "reach", "values": [{"value": 12}]},
            {"name": "views", "total_value": {"value": 20}}]})

    ig = InstagramGraph("tok", "178", client=httpx.Client(
        transport=httpx.MockTransport(handler)))
    assert ig.insights("M") == {"reach": 12, "views": 20}


# -- the verdict ---------------------------------------------------------


def variant(name, reach, likes, age=SETTLED):
    return Variant(name, "published", age=age,
                   metrics={"reach": reach, "likes": likes})


def test_a_large_difference_names_the_winner():
    assert verdict([variant("a", 5000, 100), variant("b", 5000, 250)]).startswith(
        "b leads")


def test_a_small_difference_is_not_a_winner():
    assert "No clear winner" in verdict(
        [variant("a", 1000, 50), variant("b", 1000, 55)])


def test_two_variants_with_no_engagement_are_a_tie():
    assert "a tie" in verdict(
        [variant("a", 1000, 0), variant("b", 1000, 0)])


def test_more_variants_raise_the_bar():
    a, b = variant("a", 1000, 50), variant("b", 1000, 72)
    assert verdict([a, b]).startswith("b leads")
    assert "No clear winner" in verdict([a, b, variant("c", 1000, 50),
                                         variant("d", 1000, 50)])


@pytest.mark.parametrize("variants, reason", [
    ([variant("a", 5000, 1)], "at least two"),
    ([variant("a", 5000, 1), variant("b", 5000, 900, timedelta(hours=30))],
     "Too early"),
    ([variant("a", 5000, 1), variant("b", 40, 30)], "Not enough"),
    ([variant("a", 5000, 1), Variant("b", "dead")], "Too early"),
])
def test_no_verdict_without_the_evidence_for_one(variants, reason):
    assert reason in verdict(variants)


def test_the_report_prints_with_partial_data():
    text = report([variant("a", 5000, 100), Variant("b", "pending")])
    assert "2.00%" in text and "pending" in text
