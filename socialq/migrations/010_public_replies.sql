-- The public "check your DMs" reply that can follow a comment DM.
--
-- Per project and off by default: public_replies is a JSON list of wordings
-- to rotate through, NULL for none. In the database rather than the code so
-- it can be turned off without a deploy (`socialq public-reply --off`).

ALTER TABLE projects ADD COLUMN public_replies JSONB;

-- Set BEFORE the reply is posted. Unlike a DM, nothing stops the same public
-- reply being posted twice, so each comment gets one try and no retry.
ALTER TABLE comment_replies ADD COLUMN public_reply_at TIMESTAMPTZ;
