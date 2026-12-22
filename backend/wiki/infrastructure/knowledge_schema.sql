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

-- 只登记从提取汇合恢复的后继，不改旧任务。首个前驱用原任务编号。
CREATE TABLE IF NOT EXISTS resolver_resumes (
    run_id TEXT PRIMARY KEY NOT NULL, -- 新任务编号
    library_id TEXT NOT NULL, -- 服务端核实的目标库
    source_id TEXT NOT NULL, -- 已完成提取的失败任务
    predecessor TEXT NOT NULL UNIQUE, -- 同一前驱只允许一次人工确认
    preview_digest TEXT NOT NULL UNIQUE, -- 用户核对的预览摘要
    baseline TEXT NOT NULL, -- 不含后继编号的汇合证据摘要
    summary TEXT NOT NULL CHECK(json_valid(summary)), -- 安全的数量汇总
    send_state TEXT NOT NULL DEFAULT 'pending' CHECK(send_state IN ('pending','entered','preflight_failed'))
    -- 尚未进入发送、已进入发送、确认发前失败。状态不从日志缺失推断。
) STRICT;
CREATE INDEX IF NOT EXISTS resolver_sources ON resolver_resumes(library_id,source_id);

CREATE TABLE IF NOT EXISTS interrupted_builds (
    run_id TEXT PRIMARY KEY NOT NULL, -- 启动时确认为上次中断的原任务
    terminal TEXT NOT NULL CHECK(terminal IN ('failed','cancelled')), -- 程序核实的停止状态
    trace_digest TEXT NOT NULL -- 启动时轨迹摘要，空值表示不可核实
) STRICT;

CREATE TABLE IF NOT EXISTS extraction_resumes (
    source_id TEXT PRIMARY KEY NOT NULL, -- 规划或提取中断的同库前驱，最多一个直接后继
    library_id TEXT NOT NULL, -- 已核实授权的库
    preview_digest TEXT NOT NULL, -- 受理时复验的计划、来源和请求终态摘要
    run_id TEXT NOT NULL UNIQUE -- 本次人工确认的后继任务
) STRICT;

CREATE TABLE IF NOT EXISTS resolver_actions (
    library_id TEXT NOT NULL, -- 目标库
    action_digest TEXT NOT NULL, -- 用户动作键摘要
    fingerprint TEXT NOT NULL, -- 同一动作首次确认的输入指纹
    run_id TEXT NOT NULL, -- 已受理的后继编号
    PRIMARY KEY(library_id,action_digest)
) STRICT;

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

-- 每次物理发送独立登记。不保存原文、模型报文、原始会话标识或渠道凭据。
-- 候选写入与提交凭据独立于可供查看的执行档。未提交的跨页组不能作为进度。
CREATE TABLE IF NOT EXISTS candidate_groups (
    run_id TEXT NOT NULL REFERENCES runs(run_id), -- 原构建段
    ordinal INTEGER NOT NULL CHECK(ordinal>0), -- 同段全局提交顺序，不能用批次顺序替代
    group_id TEXT NOT NULL, -- 本段唯一操作号
    payload TEXT NOT NULL, -- 变更前态、后态、读依赖和角色归属的本机受限记录
    receipt TEXT NOT NULL, -- 串联前一凭据与本组内容的摘要
    committed INTEGER NOT NULL DEFAULT 0 CHECK(committed IN (0,1)), -- 已复验并完整提交才为一
    PRIMARY KEY(run_id,ordinal),
    UNIQUE(run_id,group_id)
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS candidate_pending ON candidate_groups(run_id) WHERE committed=0;

CREATE TABLE IF NOT EXISTS candidate_heads (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id), -- 有已提交变更的构建段
    receipt TEXT NOT NULL, -- 最新提交凭据，防止缺失末组
    versions TEXT NOT NULL -- 仅保存各当前对象摘要，冲突核对不回读历史全文
) STRICT;

CREATE TABLE IF NOT EXISTS build_dispatches (
    request_key TEXT PRIMARY KEY NOT NULL, -- 物理请求编号，重试另取新号
    charge_id TEXT NOT NULL UNIQUE, -- 计量预留编号，一笔只结算一次
    run_id TEXT NOT NULL REFERENCES runs(run_id), -- 原始执行段，不随续接迁移
    library_id TEXT NOT NULL REFERENCES libraries(library_id), -- 预留时核实的资料归属
    agent TEXT NOT NULL, -- 实际执行的建库角色
    batch TEXT, -- 批次编号，非分批角色为空
    attempt INTEGER NOT NULL CHECK(attempt>0), -- 逻辑步骤尝试序号
    round_number INTEGER NOT NULL CHECK(round_number>0), -- 本次会话的模型轮次
    physical_attempt INTEGER NOT NULL CHECK(physical_attempt>0), -- 同轮的物理请求序号
    session_digest TEXT NOT NULL, -- 隔离会话摘要，同轮补试不得换会话
    input_hold INTEGER NOT NULL CHECK(input_hold>=0), -- 输入预留词元数
    output_hold INTEGER NOT NULL CHECK(output_hold>=0), -- 输出预留词元数
    state TEXT NOT NULL CHECK(state IN ('prepared','sent','settled','unsent','conflict')),
    -- 分别为已登记未进入发送、可能送达、终态已核实、确证未发、回执矛盾
    input_tokens INTEGER CHECK(input_tokens>=0), -- 实际输入词元数，缺报为空
    output_tokens INTEGER CHECK(output_tokens>=0), -- 实际输出词元数，缺报为空
    terminal_stamp TEXT, -- 外部终态的渠道路由、响应状态与本机拒绝标志摘要，模型直接返回时为空
    transport_ended INTEGER NOT NULL DEFAULT 0 CHECK(transport_ended IN (0,1)), -- 本机已结束等待，不代表渠道已结算
    UNIQUE(run_id,session_digest,round_number,physical_attempt)
) STRICT;
CREATE INDEX IF NOT EXISTS build_dispatch_state ON build_dispatches(run_id,state);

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

CREATE TABLE IF NOT EXISTS review_proofs (
    run_id TEXT NOT NULL REFERENCES runs(run_id), -- 核查发生的构建编号
    batch_id TEXT NOT NULL, -- 原计划核查批次
    attempt INTEGER NOT NULL CHECK(attempt>0), -- 批内尝试序号
    parent TEXT NOT NULL, -- 完成时已经生效的候选提交凭据
    payload TEXT NOT NULL, -- 覆盖、缺件及原位置查读摘要，不含读到的正文
    receipt TEXT NOT NULL, -- 绑定任务、批次、尝试和候选的摘要
    PRIMARY KEY(run_id,batch_id,attempt)
);

COMMIT;

-- 通用恢复协议。缺少登记的历史任务继续走旧证据规则。
CREATE TABLE IF NOT EXISTS build_recovery_protocols (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id),
    chain_id TEXT NOT NULL REFERENCES runs(run_id),
    destination TEXT NOT NULL CHECK(length(destination)=64),
    version INTEGER NOT NULL,
    started_at REAL
) STRICT;
CREATE INDEX IF NOT EXISTS build_recovery_chain ON build_recovery_protocols(chain_id);

CREATE TABLE IF NOT EXISTS model_legacy_baselines (
    chain_id TEXT PRIMARY KEY NOT NULL REFERENCES build_recovery_protocols(task_id),
    requests INTEGER NOT NULL CHECK(requests >= 0),
    tokens INTEGER NOT NULL CHECK(tokens >= 0),
    seconds REAL NOT NULL CHECK(seconds >= 0)
) STRICT;

CREATE TABLE IF NOT EXISTS model_rounds (
    round_id TEXT PRIMARY KEY NOT NULL,
    chain_id TEXT NOT NULL REFERENCES runs(run_id),
    step TEXT NOT NULL,
    round_no INTEGER NOT NULL CHECK(round_no>0),
    input_digest TEXT NOT NULL,
    input_snapshot TEXT NOT NULL,
    destination TEXT NOT NULL,
    active_task TEXT NOT NULL REFERENCES runs(run_id),
    active_request TEXT,
    selected_request TEXT,
    send_count INTEGER NOT NULL DEFAULT 0 CHECK(send_count>=0),
    ready_after REAL NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    UNIQUE(chain_id,step,round_no),
    CHECK(active_request IS NULL OR selected_request IS NULL)
) STRICT;

CREATE TABLE IF NOT EXISTS model_attempts (
    request_key TEXT PRIMARY KEY NOT NULL,
    round_id TEXT NOT NULL REFERENCES model_rounds(round_id),
    task_id TEXT NOT NULL REFERENCES runs(run_id),
    ordinal INTEGER NOT NULL CHECK(ordinal>0),
    state TEXT NOT NULL CHECK(state IN ('prepared','sent','revoked','selected')),
    extra_grant INTEGER,
    charge_id TEXT UNIQUE,
    sent_at REAL,
    failure TEXT,
    cleanup_pending INTEGER NOT NULL DEFAULT 0 CHECK(cleanup_pending IN (0,1)),
    input_hold INTEGER,
    output_hold INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    metering_conflict INTEGER NOT NULL DEFAULT 0 CHECK(metering_conflict IN (0,1)),
    reply TEXT,
    reply_digest TEXT,
    UNIQUE(round_id,ordinal),
    CHECK ((reply IS NULL)=(reply_digest IS NULL)),
    CHECK ((state='prepared')=(sent_at IS NULL)),
    CHECK ((state='selected')=(reply IS NOT NULL))
) STRICT;
CREATE INDEX IF NOT EXISTS model_attempt_task ON model_attempts(task_id,state);

CREATE TABLE IF NOT EXISTS model_extra_authorizations (
    round_id TEXT NOT NULL REFERENCES model_rounds(round_id),
    task_id TEXT NOT NULL REFERENCES runs(run_id),
    action_digest TEXT NOT NULL,
    preview_digest TEXT NOT NULL,
    consumed_by TEXT UNIQUE REFERENCES model_attempts(request_key),
    PRIMARY KEY(round_id,task_id)
) STRICT;
