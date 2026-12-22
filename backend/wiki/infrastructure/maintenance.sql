-- 仅登记派生任务。历史全量发布记录无需迁移。
CREATE TABLE IF NOT EXISTS run_derivations (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
    library_id TEXT NOT NULL REFERENCES libraries(library_id),
    base_run_id TEXT NOT NULL REFERENCES runs(run_id),
    origin_run_id TEXT NOT NULL REFERENCES runs(run_id),
    action_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    inherited_count INTEGER NOT NULL,
    new_count INTEGER NOT NULL,
    selection TEXT NOT NULL CHECK(json_valid(selection)),
    disposition TEXT NOT NULL DEFAULT 'candidate' CHECK(disposition IN ('candidate','enabled','discarded')),
    discard_key TEXT,
    UNIQUE(library_id,action_key)
) STRICT;
