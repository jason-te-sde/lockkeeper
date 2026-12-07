CREATE TABLE IF NOT EXISTS lk_tasks (
  task_id text PRIMARY KEY, requester text NOT NULL, request text NOT NULL,
  created_at bigint NOT NULL);
CREATE INDEX IF NOT EXISTS lk_tasks_created ON lk_tasks (created_at DESC);
CREATE TABLE IF NOT EXISTS lk_requests (
  effect_id text PRIMARY KEY, task_id text NOT NULL, plan_hash text NOT NULL,
  opened_at bigint NOT NULL, closed_at bigint);
CREATE TABLE IF NOT EXISTS lk_notifications (
  effect_id text PRIMARY KEY, task_id text NOT NULL, kind text NOT NULL, body text NOT NULL,
  at bigint NOT NULL);
CREATE INDEX IF NOT EXISTS lk_notifications_task ON lk_notifications (task_id, at);
CREATE TABLE IF NOT EXISTS lk_feedback (
  task_id text PRIMARY KEY, user_name text NOT NULL, score bigint NOT NULL,
  correction text NOT NULL, at bigint NOT NULL);
