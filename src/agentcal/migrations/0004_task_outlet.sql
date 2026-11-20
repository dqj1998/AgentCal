-- 0004_task_outlet: a marketing task targets exactly one publishing outlet
ALTER TABLE tasks ADD COLUMN outlet TEXT;
CREATE INDEX IF NOT EXISTS ix_tasks_outlet ON tasks(outlet);
