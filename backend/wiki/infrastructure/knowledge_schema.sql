PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS runs (
    -- 构建任务编号，隔离不同版本
    run_id TEXT PRIMARY KEY NOT NULL,
    -- 任务状态，决定版本是否允许问答
    status TEXT NOT NULL CHECK (status IN
        ('queued','running','ready','failed','incomplete','cancelled')),
    version_name TEXT, -- 成功版本显示名，可空，未命名时用构建编号
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)), -- 一表示已接受取消，直到终态保留
    -- 当前执行阶段
    phase TEXT,
    -- 任务创建时间
    created_at TEXT NOT NULL,
    -- 任务终止时间，执行期间为空
    finished_at TEXT,
    -- 最终仍未解决的执行错误列表
    failures_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(failures_json) AND json_type(failures_json) = 'array'),
    CHECK ((status IN ('queued','running')) = (finished_at IS NULL)),
    CHECK (finished_at IS NULL OR finished_at >= created_at),
    CHECK (status <> 'ready' OR json_array_length(failures_json) = 0),
    CHECK (status IN ('queued','running') OR cancel_requested = (status='cancelled')),
    CHECK (status='running' OR phase IS NULL)
) STRICT;

-- 单进程也须防止两个请求同时抢占构建名额。活动任务索引键固定为一。
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs((1))
    WHERE status IN ('queued','running');

-- 允许同状态更新进度和修改名称。取消先受理就不能再启动或发布。
CREATE TRIGGER IF NOT EXISTS guard_run_transition BEFORE UPDATE ON runs
WHEN (OLD.cancel_requested=1 AND NEW.cancel_requested=0)
  OR (OLD.cancel_requested=1 AND NEW.status NOT IN (OLD.status,'cancelled'))
  OR (OLD.status<>NEW.status AND NOT (
       (OLD.status='queued' AND NEW.status IN ('running','failed','cancelled')) OR
       (OLD.status='running' AND NEW.status IN ('ready','failed','incomplete','cancelled'))))
BEGIN SELECT RAISE(ABORT,'非法构建迁移'); END;

-- 只标记本数据目录已经启用独立费用账本。丢失账本时禁止按零重新开账。
CREATE TABLE IF NOT EXISTS build_funds_binding (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1) -- 仅有一条已绑定记录，首次接入前为空。
) STRICT;

CREATE TABLE IF NOT EXISTS build_usage (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE, -- 构建任务编号，每次构建仅有一份最新用量。
    snapshot_json TEXT NOT NULL -- 固定角色与累计数字，未进入构建图或旧任务无登记记录。
        CHECK (json_valid(snapshot_json) AND json_type(snapshot_json) = 'object')
) STRICT;

CREATE TABLE IF NOT EXISTS documents (
    -- 构建任务编号，隔离不同版本
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    -- 本次构建内的文档编号
    doc_id TEXT NOT NULL,
    -- 页面展示的原始文件名
    display_name TEXT NOT NULL,
    -- 原文披露日期
    source_date TEXT,
    -- 中文输入文件的字节摘要，不含英文文件
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    PRIMARY KEY (run_id, doc_id)
) STRICT;

CREATE TABLE IF NOT EXISTS citations (
    -- 构建任务编号，隔离不同版本
    run_id TEXT NOT NULL,
    -- 本版本内的证据编号
    cid TEXT NOT NULL,
    -- 本次构建内的文档编号
    doc_id TEXT NOT NULL,
    -- 标准文本引用起始行，含本行
    line_start INTEGER NOT NULL CHECK (line_start >= 1),
    -- 标准文本引用结束行，含本行
    line_end INTEGER NOT NULL CHECK (line_end >= line_start),
    -- 英文定位文本行号，格式见双语来源清单，未配对为空
    original_location TEXT,
    -- 该事实的截至日期
    as_of TEXT,
    PRIMARY KEY (run_id, cid),
    FOREIGN KEY (run_id, doc_id) REFERENCES documents(run_id, doc_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_citations_document ON citations(run_id, doc_id);
CREATE INDEX IF NOT EXISTS idx_ready_time ON runs(finished_at DESC, run_id DESC)
    WHERE status = 'ready';

CREATE VIEW IF NOT EXISTS wiki_versions AS
    SELECT run_id, finished_at AS published_at
    FROM runs WHERE status = 'ready';

CREATE TABLE IF NOT EXISTS libraries (
    library_id TEXT PRIMARY KEY NOT NULL, -- 知识库编号，既有构建登记使用固定的默认库。
    name TEXT NOT NULL, -- 知识库显示名称。
    name_key TEXT NOT NULL UNIQUE, -- 去除首尾空白并折叠大小写的名称，用于全局防重。
    description TEXT NOT NULL, -- 知识库描述，未填写时为空字符串。
    favorite INTEGER NOT NULL DEFAULT 0 CHECK(favorite IN (0,1)), -- 是否收藏。
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)), -- 是否下架，可恢复。
    current_run_id TEXT REFERENCES runs(run_id) -- 当前使用的已发布构建编号，首次发布前为空。
) STRICT;

-- 旧版尚无单独的当前版本指针，初次接入沿用最近发布的版本。
INSERT OR IGNORE INTO libraries(library_id,name,name_key,description,current_run_id)
    VALUES ('default','默认知识库','默认知识库','',
            (SELECT run_id FROM runs WHERE status='ready' ORDER BY finished_at DESC, run_id DESC LIMIT 1));

CREATE TABLE IF NOT EXISTS library_run_membership (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE, -- 构建编号，最多归属一库。
    library_id TEXT NOT NULL REFERENCES libraries(library_id) -- 新构建的目标知识库编号。
) STRICT;

-- 旧登记及既有离线工具直接登记的构建原位归属默认库。
CREATE VIEW IF NOT EXISTS library_run_index AS
    SELECT runs.run_id, COALESCE(library_run_membership.library_id, 'default') AS library_id
    FROM runs LEFT JOIN library_run_membership USING(run_id);

-- 只登记已由档案核对的评测目标。普通管理接口不写入此表。
CREATE TABLE IF NOT EXISTS library_evaluation_runs (
    library_id TEXT NOT NULL REFERENCES libraries(library_id), -- 评测对象所属知识库编号。
    run_id TEXT NOT NULL REFERENCES runs(run_id), -- 原始档案明确标注的受评版本编号。
    PRIMARY KEY(library_id,run_id)
) STRICT;

CREATE TABLE IF NOT EXISTS run_packages (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id), -- 资料清单归属的构建编号
    confirmed_at TEXT NOT NULL, -- 本批外发确认的协调世界时时间
    destination TEXT NOT NULL, -- 本批确认的应用模型渠道
    sources_sha256 TEXT, -- 来源清单摘要，未开始时为空
    batches_sha256 TEXT, -- 批次清单摘要，未开始时为空
    CHECK ((sources_sha256 IS NULL) = (batches_sha256 IS NULL))
) STRICT;

CREATE TABLE IF NOT EXISTS published_files (
    run_id TEXT NOT NULL REFERENCES runs(run_id), -- 冻结的成功版本编号
    relative_path TEXT NOT NULL, -- 版本目录内的受控相对路径
    sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'), -- 文件字节摘要
    PRIMARY KEY(run_id,relative_path)
) STRICT;

CREATE TRIGGER IF NOT EXISTS freeze_ready_run BEFORE UPDATE ON runs
WHEN OLD.status='ready' AND (
    OLD.run_id IS NOT NEW.run_id OR OLD.status IS NOT NEW.status OR
    OLD.cancel_requested IS NOT NEW.cancel_requested OR OLD.phase IS NOT NEW.phase OR
    OLD.created_at IS NOT NEW.created_at OR OLD.finished_at IS NOT NEW.finished_at OR
    OLD.failures_json IS NOT NEW.failures_json
)
BEGIN SELECT RAISE(ABORT,'只允许修改已发布版本的显示名称'); END;

CREATE TRIGGER IF NOT EXISTS keep_ready_run BEFORE DELETE ON runs
WHEN OLD.status='ready'
BEGIN SELECT RAISE(ABORT,'禁止删除已发布版本'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_package BEFORE UPDATE ON run_packages
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id, NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的资料清单'); END;

CREATE TRIGGER IF NOT EXISTS register_package_before_publish BEFORE INSERT ON run_packages
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id=NEW.run_id AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止在发布后补写资料清单'); END;

CREATE TRIGGER IF NOT EXISTS keep_ready_package BEFORE DELETE ON run_packages
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id=OLD.run_id AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止删除已发布版本的资料清单'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_documents_insert BEFORE INSERT ON documents
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_documents_update BEFORE UPDATE ON documents
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id, NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_documents_delete BEFORE DELETE ON documents
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_citations_insert BEFORE INSERT ON citations
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_citations_update BEFORE UPDATE ON citations
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id, NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_citations_delete BEFORE DELETE ON citations
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_published_files_insert BEFORE INSERT ON published_files
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_published_files_update BEFORE UPDATE ON published_files
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id, NEW.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

CREATE TRIGGER IF NOT EXISTS freeze_ready_published_files_delete BEFORE DELETE ON published_files
WHEN EXISTS (SELECT 1 FROM runs WHERE run_id IN (OLD.run_id) AND status='ready')
BEGIN SELECT RAISE(ABORT,'禁止修改已发布版本的登记'); END;

COMMIT;
