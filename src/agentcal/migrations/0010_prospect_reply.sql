-- 0010_prospect_reply: external question/comment discovery and the draft/reply ledger.
-- Candidates are unverified URL hints until the agent qualifies them. A reply is
-- recorded once per (domain, thread) so a replay can never post twice.
CREATE TABLE IF NOT EXISTS reply_candidates (
  id           TEXT PRIMARY KEY,
  product_id   TEXT NOT NULL,
  domain       TEXT NOT NULL,
  thread_id    TEXT NOT NULL,
  url          TEXT NOT NULL,
  title        TEXT NOT NULL DEFAULT '',
  snippet      TEXT NOT NULL DEFAULT '',
  source       TEXT NOT NULL,
  state        TEXT NOT NULL DEFAULT 'pending',  -- pending|qualified|drafted|posted|skipped
  relevance    REAL,
  intent       TEXT,
  reason       TEXT NOT NULL DEFAULT '',
  posted_at    TEXT,
  created_at   TEXT NOT NULL,
  qualified_at TEXT,
  UNIQUE(product_id, domain, thread_id)
);
CREATE INDEX IF NOT EXISTS ix_reply_candidates_state ON reply_candidates(state, created_at);

CREATE TABLE IF NOT EXISTS reply_posts (
  id            TEXT PRIMARY KEY,
  domain        TEXT NOT NULL,
  thread_id     TEXT NOT NULL,
  product_id    TEXT NOT NULL,
  task_id       TEXT NOT NULL,
  draft_sha256  TEXT NOT NULL,
  disclosure_ok INTEGER NOT NULL,
  posted_at     TEXT NOT NULL,
  UNIQUE(domain, thread_id)
);
CREATE INDEX IF NOT EXISTS ix_reply_posts_product ON reply_posts(product_id, posted_at);
