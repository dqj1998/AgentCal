-- 0007_form_outreach: public contact-form discovery and one-copy-per-site ledger
CREATE TABLE IF NOT EXISTS form_sites (
  id            TEXT PRIMARY KEY,
  domain        TEXT NOT NULL,
  form_url      TEXT NOT NULL,
  page_url      TEXT NOT NULL,
  title         TEXT NOT NULL DEFAULT '',
  method        TEXT NOT NULL DEFAULT 'post',
  fields_json   TEXT NOT NULL DEFAULT '[]',
  status        TEXT NOT NULL DEFAULT 'open',   -- open | blocked_captcha
  note          TEXT NOT NULL DEFAULT '',
  first_seen_at TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  UNIQUE(domain, form_url)
);
CREATE INDEX IF NOT EXISTS ix_form_sites_status ON form_sites(status, domain);

CREATE TABLE IF NOT EXISTS form_submissions (
  id            TEXT PRIMARY KEY,
  site_id       TEXT NOT NULL REFERENCES form_sites(id),
  domain        TEXT NOT NULL,
  task_id       TEXT NOT NULL,
  copy_hash     TEXT NOT NULL,
  copy_text     TEXT NOT NULL,
  values_json   TEXT NOT NULL DEFAULT '{}',
  artifact_path TEXT NOT NULL,
  state         TEXT NOT NULL DEFAULT 'proposed',  -- proposed | approved | submitted | skipped
  approved_by   TEXT,
  approved_at   TEXT,
  submitted_at  TEXT,
  note          TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE(domain, copy_hash)
);
CREATE INDEX IF NOT EXISTS ix_form_submissions_state ON form_submissions(state, created_at);

CREATE TABLE IF NOT EXISTS form_suppressions (
  domain     TEXT PRIMARY KEY,
  reason     TEXT NOT NULL,
  created_at TEXT NOT NULL
);
