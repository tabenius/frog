-- Migration-owned provenance for imported task history: which verified source snapshot,
-- mapping version and importer actor produced the frog_model_task_history rows.
CREATE TABLE frog_migration_history_import (
    workspace_id TEXT NOT NULL PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES frog_migration_sources(source_id),
    mapping_version TEXT NOT NULL,
    actor TEXT NOT NULL,
    rows INTEGER NOT NULL CHECK(rows>=0)
) STRICT;
-- Provenance for imported conflicts (frog_model_conflicts), as for history.
CREATE TABLE frog_migration_conflict_import (
    workspace_id TEXT NOT NULL PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES frog_migration_sources(source_id),
    mapping_version TEXT NOT NULL,
    actor TEXT NOT NULL,
    rows INTEGER NOT NULL CHECK(rows>=0)
) STRICT;
