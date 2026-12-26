-- Comment-to-DM on Instagram. See SOCIALQ_COMMENT_DM_HANDOVER.md.
--
-- comment_dm is configuration for one post: {keyword, message, link}. NULL
-- means no auto-reply, which is every post enqueued before this existed.

ALTER TABLE posts ADD COLUMN comment_dm JSONB;

CREATE TYPE reply_state AS ENUM
  ('pending','in_flight','sent','skipped','failed','expired');

CREATE TABLE comment_replies (
  id              BIGSERIAL PRIMARY KEY,
  target_id       BIGINT NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
  comment_id      TEXT NOT NULL UNIQUE,     -- makes ingestion idempotent
  commenter_id    TEXT NOT NULL,            -- Instagram-scoped user id
  text            TEXT NOT NULL,
  commented_at    TIMESTAMPTZ NOT NULL,
  matched         BOOLEAN NOT NULL,
  state           reply_state NOT NULL,
  attempts        INT NOT NULL DEFAULT 0,
  next_attempt_at TIMESTAMPTZ,
  claimed_at      TIMESTAMPTZ,              -- finds sends a dead worker left
  last_error      TEXT,
  message_id      TEXT,
  received_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  sent_at         TIMESTAMPTZ
);

-- One DM per person per post, however many times they comment.
--
-- `pending` is included on purpose. If two comments by one person could both
-- wait, a send that timed out after being delivered would leave the second one
-- free to go out as a second DM.
CREATE UNIQUE INDEX comment_replies_one_per_person
  ON comment_replies (target_id, commenter_id)
  WHERE state IN ('pending','in_flight','sent');

CREATE INDEX ON comment_replies (state, next_attempt_at);
CREATE INDEX ON comment_replies (received_at);

ALTER TABLE comment_replies ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    REVOKE ALL ON comment_replies FROM anon;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    REVOKE ALL ON comment_replies FROM authenticated;
  END IF;
END
$$;
