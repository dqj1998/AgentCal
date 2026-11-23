CREATE TABLE IF NOT EXISTS tg_campaign_callbacks (
  short_id   TEXT PRIMARY KEY,
  request_id TEXT NOT NULL,
  created_at TEXT NOT NULL
);
