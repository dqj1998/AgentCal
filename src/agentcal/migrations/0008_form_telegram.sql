-- 0008_form_telegram: Telegram review callbacks and one-time notification marker
CREATE TABLE IF NOT EXISTS tg_form_callbacks (
  short_id      TEXT PRIMARY KEY,
  submission_id TEXT NOT NULL,
  created_at    TEXT NOT NULL
);
ALTER TABLE form_submissions ADD COLUMN notified_at TEXT;
