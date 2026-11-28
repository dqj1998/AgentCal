-- Failure-monitoring agent ledger. One row per diagnosis attempt.
-- The signature groups sibling outlet failures that share a root cause.
CREATE TABLE self_heal_runs (
  id            TEXT PRIMARY KEY,
  signature     TEXT NOT NULL,
  attempt_no    INTEGER NOT NULL DEFAULT 1,
  task_ids      TEXT NOT NULL,          -- JSON array of grouped task ids
  target_agent  TEXT NOT NULL,
  outlets       TEXT NOT NULL,          -- JSON array of affected outlets
  error_class   TEXT NOT NULL,
  detail        TEXT NOT NULL,
  step_kind     TEXT NOT NULL DEFAULT '',
  instruction   TEXT NOT NULL DEFAULT '',
  state         TEXT NOT NULL,          -- proposing|ready|await_instruction|revising|scheduled|committed|failed|canceled|superseded
  proposal_json TEXT,
  backup_json   TEXT,                   -- original file contents, for rollback after a restart
  tests_json    TEXT,
  diagnosis     TEXT NOT NULL DEFAULT '',
  report        TEXT NOT NULL DEFAULT '',
  suggested_at  TEXT,
  error         TEXT NOT NULL DEFAULT '',
  chat_id       TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX ix_selfheal_signature ON self_heal_runs(signature, created_at DESC);
CREATE INDEX ix_selfheal_state ON self_heal_runs(state, updated_at DESC);

CREATE TABLE tg_selfheal_callbacks (
  short_id   TEXT PRIMARY KEY,
  heal_id    TEXT NOT NULL,
  created_at TEXT NOT NULL
);
