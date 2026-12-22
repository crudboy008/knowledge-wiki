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
    operation TEXT NOT NULL DEFAULT 'append' CHECK(operation IN ('append','page_change','withdraw_source')),
    details TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(details)),
    UNIQUE(library_id,action_key)
) STRICT;

CREATE TABLE IF NOT EXISTS page_revisions (
    revision_id TEXT PRIMARY KEY NOT NULL, -- 本次实际保存的修订编号
    library_id TEXT NOT NULL, -- 所属库
    page_id TEXT NOT NULL, -- 版本内页号
    run_id TEXT NOT NULL, -- 所属操作版本
    parent_revision_id TEXT, -- 前一稿，首稿为空
    restore_from TEXT, -- 恢复来源修订，普通修改为空
    actor TEXT NOT NULL, -- 基线、人工、模型、目录更新
    action TEXT NOT NULL, -- 实际动作
    created_at TEXT NOT NULL, -- 写入时间
    entry TEXT NOT NULL CHECK(json_valid(entry)), -- 页路径及当次完整引证映射
    sha256 TEXT -- 登记的完整正文摘要，删除记录为空
) STRICT;
CREATE TABLE IF NOT EXISTS version_pages (
    run_id TEXT NOT NULL, -- 所属版本
    page_id TEXT NOT NULL, -- 页面编号
    revision_id TEXT NOT NULL, -- 当前修订，含删除记录
    path TEXT, -- 当前有效路径，删除记录为空
    PRIMARY KEY(run_id,page_id),
    UNIQUE(run_id,path COLLATE NOCASE)
) STRICT;
CREATE TABLE IF NOT EXISTS revision_actions (
    run_id TEXT NOT NULL, -- 工作副本编号
    action_key TEXT NOT NULL, -- 工具调用编号
    fingerprint TEXT NOT NULL, -- 变更内容摘要
    PRIMARY KEY(run_id,action_key)
) STRICT;
