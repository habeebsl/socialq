"""A/B tests on Instagram, run as trial reels.

Each variant is its own post, enqueued with the same `experiment` name and its
own `variant`. Instagram shows a trial reel only to non-followers. Nothing here
shares a winner with followers: that is done by a person, in the app.

This is NOT a randomised test. Instagram decides who sees each reel, and does
not split one audience evenly between them, so a small difference means
nothing and even a clear one is evidence rather than proof.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import NormalDist

import psycopg

from . import repo
from .publishers.base import AuthError, RateLimitedError
from .worker import utcnow

log = logging.getLogger("socialq.experiments")

# Read once a day, from the first day until the numbers have settled.
READ_EVERY = timedelta(hours=24)
READ_FOR = timedelta(days=14)

# Meta's metrics lag by up to 48 hours, so three days is the first age at which
# there is at least a full day of settled data.
COMPARE_AT = timedelta(hours=72)

# Below this many people reached, a rate is mostly noise.
MIN_REACH = 500
CONFIDENCE = 0.95

ENGAGEMENT = ("likes", "comments", "saved", "shares")
GOALS = ("engagement",) + ENGAGEMENT

# Time of the successful publish.
_PUBLISHED_AT = "(SELECT max(x.finished_at) FROM attempts x WHERE x.target_id = t.id)"


# -- collecting ----------------------------------------------------------


@dataclass
class CollectStats:
    read: int = 0
    errors: list[str] = field(default_factory=list)


DUE_SQL = f"""
SELECT t.id, t.account_id, t.provider_post_id
FROM targets t
JOIN posts p ON p.id = t.post_id
JOIN accounts a ON a.id = t.account_id
WHERE p.experiment IS NOT NULL
  AND t.state = 'published'
  AND t.provider_post_id IS NOT NULL
  AND a.publisher = 'instagram_graph'
  AND a.enabled
  AND {_PUBLISHED_AT} BETWEEN %(oldest)s AND %(recent)s
  AND NOT EXISTS (
    SELECT 1 FROM reel_metrics m
    WHERE m.target_id = t.id AND m.captured_at > %(recent)s
  )
ORDER BY t.id
"""


def collect(conn: psycopg.Connection, resolve, *, now=utcnow) -> CollectStats:
    """Store today's numbers for every variant that is due a reading."""
    stats = CollectStats()
    moment = now()
    rows = conn.execute(
        DUE_SQL, {"oldest": moment - READ_FOR, "recent": moment - READ_EVERY}
    ).fetchall()
    conn.commit()
    unusable: set[int] = set()

    for row in rows:
        if row["account_id"] in unusable:
            continue
        try:
            account = repo.load_account(conn, row["account_id"])
            metrics = resolve(account).insights(row["provider_post_id"])
            if not metrics.get("reach"):
                # Instagram sends nothing, not zero, until numbers exist.
                log.info("target %s: no numbers yet", row["id"])
                conn.commit()
                continue
            conn.execute(
                "INSERT INTO reel_metrics (target_id, captured_at, metrics)"
                " VALUES (%s, %s, %s)",
                (row["id"], moment, psycopg.types.json.Json(metrics)),
            )
            conn.commit()
            stats.read += 1
        except Exception as exc:  # noqa: BLE001 -- one bad reel must not stop
            # the others from being read.
            conn.rollback()
            if isinstance(exc, (AuthError, RateLimitedError)):
                unusable.add(row["account_id"])
            log.error("ALERT cannot read insights for target %s: %s",
                      row["id"], exc)
            stats.errors.append(f"insights for target {row['id']}: {exc}")
    return stats


# -- comparing -----------------------------------------------------------


@dataclass
class Variant:
    name: str
    state: str
    permalink: str | None = None
    age: timedelta | None = None        # at the reading, not now
    metrics: dict = field(default_factory=dict)

    @property
    def reach(self) -> int:
        return int(self.metrics.get("reach") or 0)

    @property
    def ready(self) -> bool:
        return self.age is not None and self.age >= COMPARE_AT

    def rate(self, goal: str) -> float:
        """`goal` actions per person reached."""
        names = ENGAGEMENT if goal == "engagement" else (goal,)
        total = sum(self.metrics.get(name) or 0 for name in names)
        return total / self.reach if self.reach else 0.0


VARIANTS_SQL = f"""
SELECT p.variant, t.id, t.state, t.permalink, {_PUBLISHED_AT} AS published_at
FROM posts p JOIN targets t ON t.post_id = p.id
WHERE p.project_id = %s AND p.experiment = %s
ORDER BY p.variant
"""


def load(conn: psycopg.Connection, project: str, experiment: str) -> list[Variant]:
    """Each variant with the reading to judge it by: the first one at least
    COMPARE_AT old, or the latest if none is that old yet."""
    variants = []
    for row in conn.execute(VARIANTS_SQL, (project, experiment)).fetchall():
        variant = Variant(row["variant"], row["state"], row["permalink"])
        if row["state"] == "published" and row["published_at"]:
            for reading in conn.execute(
                "SELECT captured_at, metrics FROM reel_metrics"
                " WHERE target_id = %s ORDER BY captured_at", (row["id"],)
            ).fetchall():
                variant.age = reading["captured_at"] - row["published_at"]
                variant.metrics = reading["metrics"]
                if variant.ready:
                    break
        variants.append(variant)
    return variants


def verdict(variants: list[Variant], goal: str = "engagement") -> str:
    """One sentence: the winner, or why there is not one."""
    if len(variants) < 2:
        return "Needs at least two variants."
    waiting = [v.name for v in variants if not v.ready]
    if waiting:
        return (f"Too early: {', '.join(waiting)} has no reading at "
                f"{COMPARE_AT.total_seconds() / 3600:.0f} hours yet.")
    small = [v.name for v in variants if v.reach < MIN_REACH]
    if small:
        return (f"Not enough people reached to compare: {', '.join(small)} is "
                f"under {MIN_REACH}.")

    ranked = sorted(variants, key=lambda v: v.rate(goal), reverse=True)
    best, rest = ranked[0], ranked[1:]
    # More variants mean more chances of a lucky one, so the bar rises.
    allowed = (1 - CONFIDENCE) / len(rest)
    if any(p_value(best, other, goal) > allowed for other in rest):
        if best.rate(goal) == rest[0].rate(goal):
            return f"No clear winner on {goal}: it is a tie."
        return f"No clear winner on {goal}; {best.name} is ahead, within noise."
    return (f"{best.name} leads on {goal}: {best.rate(goal):.2%} against "
            f"{rest[0].rate(goal):.2%} for {rest[0].name}. To share it with "
            "followers, open the trial reel in the Instagram app.")


def p_value(a: Variant, b: Variant, goal: str) -> float:
    """Two-sided two-proportion z-test on actions per person reached.

    One person can like and share, so for `engagement` this is approximate and
    slightly overconfident.
    """
    x, y = min(a.rate(goal), 1.0), min(b.rate(goal), 1.0)
    pooled = (x * a.reach + y * b.reach) / (a.reach + b.reach)
    spread = (pooled * (1 - pooled) * (1 / a.reach + 1 / b.reach)) ** 0.5
    if spread == 0:
        return 1.0
    return 2 * (1 - NormalDist().cdf(abs(x - y) / spread))


def report(variants: list[Variant], goal: str = "engagement") -> str:
    lines = [f"{'variant':<14}{'state':<11}{'age':>6}{'reach':>9}{'views':>9}"
             f"{goal + ' rate':>17}{'avg watch':>11}{'skipped':>9}"]
    for v in variants:
        if v.age is None:
            lines.append(f"{v.name:<14}{v.state:<11}{'-':>6}")
            continue
        watch = v.metrics.get("ig_reels_avg_watch_time")
        skipped = v.metrics.get("reels_skip_rate")
        lines.append(
            f"{v.name:<14}{v.state:<11}"
            f"{f'{v.age.total_seconds() / 3600:.0f}h':>6}"
            f"{v.reach:>9}{v.metrics.get('views') or 0:>9}{v.rate(goal):>17.2%}"
            # Milliseconds, per Meta's reference.
            f"{f'{watch / 1000:.1f}s' if watch is not None else '-':>11}"
            f"{f'{skipped:.1f}%' if skipped is not None else '-':>9}"
        )
    return "\n".join(lines + ["", verdict(variants, goal)])
