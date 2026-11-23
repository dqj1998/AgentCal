CREATE TABLE IF NOT EXISTS campaigns (
  id            TEXT PRIMARY KEY,
  product_id    TEXT NOT NULL,
  playbook      TEXT NOT NULL,
  stage         TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL DEFAULT 'active',
  approval_mode TEXT NOT NULL DEFAULT 'auto_low_risk',
  daily_cap     INTEGER NOT NULL DEFAULT 2,
  weekly_cap    INTEGER NOT NULL DEFAULT 8,
  config_json   TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_campaigns_active_product
  ON campaigns(product_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS campaign_plans (
  id            TEXT PRIMARY KEY,
  campaign_id   TEXT NOT NULL REFERENCES campaigns(id),
  task_id       TEXT NOT NULL UNIQUE,
  artifact_path TEXT NOT NULL,
  horizon_start TEXT NOT NULL,
  horizon_end   TEXT NOT NULL,
  state         TEXT NOT NULL,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_items (
  id            TEXT PRIMARY KEY,
  campaign_id   TEXT NOT NULL REFERENCES campaigns(id),
  plan_id       TEXT NOT NULL REFERENCES campaign_plans(id),
  item_key      TEXT NOT NULL,
  channel       TEXT NOT NULL,
  stage         TEXT NOT NULL,
  kind          TEXT NOT NULL,
  title         TEXT NOT NULL,
  brief         TEXT NOT NULL,
  due_at        TEXT NOT NULL,
  priority      INTEGER NOT NULL DEFAULT 3,
  state         TEXT NOT NULL DEFAULT 'planned',
  metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE(campaign_id, item_key)
);

CREATE TABLE IF NOT EXISTS publish_requests (
  id                TEXT PRIMARY KEY,
  campaign_id       TEXT NOT NULL REFERENCES campaigns(id),
  item_id           TEXT NOT NULL REFERENCES campaign_items(id),
  product_id        TEXT NOT NULL,
  outlet            TEXT NOT NULL,
  language          TEXT NOT NULL DEFAULT 'en',
  title             TEXT NOT NULL,
  brief             TEXT NOT NULL,
  content_hash      TEXT NOT NULL,
  canonical_url     TEXT,
  canonical_from    TEXT,
  depends_on        TEXT,
  source_refs_json  TEXT NOT NULL DEFAULT '[]',
  local_media_json  TEXT NOT NULL DEFAULT '[]',
  source_as_copy    INTEGER NOT NULL DEFAULT 0,
  due_at            TEXT NOT NULL,
  state             TEXT NOT NULL DEFAULT 'proposed',
  approved_by       TEXT,
  approved_at       TEXT,
  dispatch_task_id  TEXT,
  dispatched_at     TEXT,
  result_url        TEXT,
  error             TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  UNIQUE(item_id, outlet)
);

CREATE TABLE IF NOT EXISTS campaign_events (
  id          TEXT PRIMARY KEY,
  campaign_id TEXT NOT NULL,
  request_id  TEXT,
  actor       TEXT NOT NULL,
  action      TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_campaign_items_due ON campaign_items(state, due_at);
CREATE INDEX IF NOT EXISTS ix_publish_requests_due ON publish_requests(state, due_at);
CREATE INDEX IF NOT EXISTS ix_publish_requests_dispatched ON publish_requests(campaign_id, dispatched_at);
CREATE INDEX IF NOT EXISTS ix_publish_requests_hash
  ON publish_requests(product_id, outlet, content_hash);
