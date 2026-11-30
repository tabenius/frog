-- Additive service schema: task conflicts (from legacy Frog). Symmetric, stored once as
-- the ordered pair task_id < conflicts_with. A task cannot be claimed, and is not ready
-- on the board, while a task it conflicts with is in progress.
CREATE TABLE IF NOT EXISTS frog_model_conflicts (
 workspace_id TEXT NOT NULL,task_id TEXT NOT NULL,conflicts_with TEXT NOT NULL,reason TEXT,
 created_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 PRIMARY KEY(workspace_id,task_id,conflicts_with),
 CHECK(task_id<conflicts_with),
 FOREIGN KEY(workspace_id,task_id) REFERENCES frog_model_tasks(workspace_id,task_id),
 FOREIGN KEY(workspace_id,conflicts_with) REFERENCES frog_model_tasks(workspace_id,task_id));
