-- 0009_form_candidates: candidate pool and collection budget/idempotency
CREATE TABLE IF NOT EXISTS form_candidates (
  domain       TEXT PRIMARY KEY,
  source       TEXT NOT NULL,
  evidence     TEXT NOT NULL DEFAULT '',
  state        TEXT NOT NULL DEFAULT 'pending',   -- pending | verified | no_form | skipped
  created_at   TEXT NOT NULL,
  verified_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_form_candidates_state ON form_candidates(state, created_at);

CREATE TABLE IF NOT EXISTS source_runs (
  id            TEXT PRIMARY KEY,
  source        TEXT NOT NULL,
  query_hash    TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL,                    -- ok | failed | skipped
  domains       INTEGER NOT NULL DEFAULT 0,
  detail        TEXT NOT NULL DEFAULT '',
  artifact_path TEXT,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_source_runs_lookup ON source_runs(source, query_hash, created_at);
