-- Additive service schema: task history imported from legacy Frog, read with the
-- task_history command. One task's rows are ordered by `position` (original time, then
-- source order); `source` and `source_row` identify the legacy row they came from.
CREATE TABLE IF NOT EXISTS frog_model_task_history (
 workspace_id TEXT NOT NULL,task_id TEXT NOT NULL,position INTEGER NOT NULL CHECK(position>0),
 source TEXT NOT NULL CHECK(source IN ('legacy.task_status_history','legacy.event_log','legacy.task_assignments')),
 source_row INTEGER NOT NULL,at TEXT NOT NULL,kind TEXT NOT NULL,actor TEXT,
 workflow_status TEXT,git_status TEXT,summary TEXT,note TEXT,payload TEXT,
 origin_box TEXT,origin_host TEXT,
 PRIMARY KEY(workspace_id,task_id,position),
 UNIQUE(workspace_id,source,source_row),
 FOREIGN KEY(workspace_id,task_id) REFERENCES frog_model_tasks(workspace_id,task_id));
