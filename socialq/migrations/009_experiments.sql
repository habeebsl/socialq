-- A/B tests on Instagram, run as trial reels: each variant is its own post,
-- shown only to people who do not follow the account.
--
-- NULL means an ordinary post, which is every post enqueued before this.

ALTER TABLE posts ADD COLUMN experiment TEXT;
ALTER TABLE posts ADD COLUMN variant TEXT;
ALTER TABLE posts ADD CONSTRAINT posts_experiment_has_variant
  CHECK ((experiment IS NULL) = (variant IS NULL));

CREATE UNIQUE INDEX posts_one_post_per_variant
  ON posts (project_id, experiment, variant) WHERE experiment IS NOT NULL;

-- Daily readings, kept rather than overwritten: variants are compared at the
-- same age, not at whatever age they have when someone looks.
CREATE TABLE reel_metrics (
  target_id    BIGINT NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
  captured_at  TIMESTAMPTZ NOT NULL,
  metrics      JSONB NOT NULL,
  PRIMARY KEY (target_id, captured_at)
);

ALTER TABLE reel_metrics ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    REVOKE ALL ON reel_metrics FROM anon;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    REVOKE ALL ON reel_metrics FROM authenticated;
  END IF;
END
$$;
