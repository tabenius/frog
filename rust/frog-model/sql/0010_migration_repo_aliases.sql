-- Migration-owned provenance: every legacy repository path merged into a model repository
-- of the same identity (repo_key), the root path included.
CREATE TABLE frog_migration_repo_aliases (
    workspace_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    is_root INTEGER NOT NULL CHECK(is_root IN (0,1)),
    PRIMARY KEY(workspace_id, source_path),
    FOREIGN KEY(workspace_id, repo_id) REFERENCES frog_model_repos(workspace_id, repo_id)
) STRICT;
