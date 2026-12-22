-- 会话绑定一个成功版本，查询模式归属每轮执行，发布状态由服务校验。
PRAGMA temp_store = MEMORY; -- 仅在打开连接后、创建临时表前执行一次
-- 临时库只复制可引用的键，正文与业务状态仍在主库。启动及每次发布提交前按下方顺序登记。
CREATE TEMP TABLE published_keys (
    run_id TEXT PRIMARY KEY NOT NULL -- 已发布版本编号
) STRICT;
CREATE TEMP TABLE doc_keys (
    run_id TEXT NOT NULL REFERENCES published_keys(run_id), -- 版本编号
    doc_id TEXT NOT NULL, -- 本版本资料编号
    PRIMARY KEY(run_id,doc_id)
) STRICT;
CREATE TEMP TABLE citation_keys (
    run_id TEXT NOT NULL, -- 版本编号
    doc_id TEXT NOT NULL, -- 本版本资料编号
    cid TEXT NOT NULL, -- 该资料的引用编号
    PRIMARY KEY(run_id,doc_id,cid),
    FOREIGN KEY(run_id,doc_id) REFERENCES doc_keys(run_id,doc_id)
) STRICT;

-- 不允许把未发布、缺失或错配的主库编号填进临时键表。
CREATE TEMP TRIGGER check_version BEFORE INSERT ON published_keys
WHEN NOT EXISTS (SELECT 1 FROM main.runs WHERE run_id=NEW.run_id AND status='ready')
BEGIN SELECT RAISE(ABORT,'版本未发布'); END;
CREATE TEMP TRIGGER check_doc BEFORE INSERT ON doc_keys
WHEN NOT EXISTS (SELECT 1 FROM main.documents WHERE run_id=NEW.run_id AND doc_id=NEW.doc_id)
BEGIN SELECT RAISE(ABORT,'资料不属于该版本'); END;
CREATE TEMP TRIGGER check_citation BEFORE INSERT ON citation_keys
WHEN NOT EXISTS (SELECT 1 FROM main.citations WHERE run_id=NEW.run_id AND doc_id=NEW.doc_id AND cid=NEW.cid)
BEGIN SELECT RAISE(ABORT,'引用与原文不匹配'); END;
CREATE TEMP TRIGGER freeze_version BEFORE UPDATE ON published_keys BEGIN SELECT RAISE(ABORT,'禁止改键'); END;
CREATE TEMP TRIGGER freeze_doc BEFORE UPDATE ON doc_keys BEGIN SELECT RAISE(ABORT,'禁止改键'); END;
CREATE TEMP TRIGGER freeze_citation BEFORE UPDATE ON citation_keys BEGIN SELECT RAISE(ABORT,'禁止改键'); END;

CREATE TEMP TABLE chats (
    chat_id TEXT PRIMARY KEY NOT NULL, -- 会话编号，刷新后用于取回对话
    run_id TEXT NOT NULL REFERENCES published_keys(run_id), -- 锁定的成功版本编号
    title TEXT, -- 会话名称，未命名时用首问
    updated_at TEXT NOT NULL, -- 最近更新时间，统一使用协调世界时
    UNIQUE(chat_id,run_id)
) STRICT;

CREATE TEMP TABLE turns (
    chat_id TEXT NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE, -- 所属会话编号
    turn_no INTEGER NOT NULL CHECK (turn_no >= 1), -- 会话内轮次，从一开始
    gap TEXT, -- 知识回答缺失的信息及建议查阅的资料，每项一行，无缺口时为空
    question TEXT NOT NULL, -- 用户原问题
    resolved_question TEXT, -- 补全后的完整问题，尚未明确时为空
    PRIMARY KEY (chat_id, turn_no)
) STRICT;

-- 当前实例内的受理回执和终态。窗口切换、通知失败均可回读，重启随连接关闭。
CREATE TEMP TABLE chat_actions (
    action TEXT NOT NULL,
    scope_chat TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    action_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    snapshot_json TEXT CHECK(json_type(snapshot_json)='object'),
    PRIMARY KEY (action,scope_chat,turn_no,action_key)
) STRICT;

CREATE TEMP TABLE answer_terminals (
    stream_id TEXT PRIMARY KEY NOT NULL,
    chat_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    seq INTEGER NOT NULL CHECK(seq > 0),
    snapshot_json TEXT NOT NULL CHECK(json_type(snapshot_json)='object'),
    FOREIGN KEY (chat_id,turn_no) REFERENCES turns(chat_id,turn_no) ON DELETE CASCADE
) STRICT;

-- 已获一次授权的旧流只能生成一个直接后继。该行与新流一起提交。
CREATE TEMP TABLE raw_retries (
    prior_stream_id TEXT PRIMARY KEY NOT NULL REFERENCES answer_terminals(stream_id) ON DELETE CASCADE,
    stream_id TEXT NOT NULL UNIQUE
) STRICT;

-- 每轮默认只有知识库执行。用户点击对照后另建原文执行记录。
CREATE TEMP TABLE answers (
    chat_id TEXT NOT NULL, -- 会话编号
    turn_no INTEGER NOT NULL, -- 对话内的轮次
    mode TEXT NOT NULL CHECK(mode IN ('wiki','raw')), -- 知识库或原文
    status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed','stopped')), -- 排队、执行中、完成、失败、停止
    answer TEXT, -- 成功回答，其他状态为空
    evidence TEXT CHECK(evidence IN ('cited','unverified','supported','partial','conflict','missing','clarify')), -- 已核验引文、未完全核验或旧版判定，未成功为空
    elapsed_ms INTEGER CHECK(elapsed_ms >= 0), -- 本模式耗时毫秒，未知为空
    tokens INTEGER CHECK(tokens >= 0), -- 实际总词元数，网关未返回时为空
    error_json TEXT CHECK(json_valid(error_json) OR error_json IS NULL), -- 仅失败时保存脱敏错误详情
    trace_json TEXT NOT NULL DEFAULT '[]' CHECK(json_type(trace_json)='array'), -- 操作摘要列表
    trace_complete INTEGER NOT NULL DEFAULT 0 CHECK(trace_complete IN (0,1)), -- 一表示检索记录完整
    previous_retrievals_json TEXT NOT NULL DEFAULT '[]' CHECK(json_type(previous_retrievals_json)='array'), -- 原文重试前各流的临时查读记录
    retrieval_events_json TEXT CHECK(json_type(retrieval_events_json)='array'), -- 终态的脱敏检索过程，未采集时为空
    stream_id TEXT NOT NULL UNIQUE, -- 本次执行的唯一流编号，事件缓存按此编号隔离
    CHECK ((status='done')=(answer IS NOT NULL) AND (status='done')=(evidence IS NOT NULL)),
    CHECK ((status='failed')=(error_json IS NOT NULL)),
    PRIMARY KEY (chat_id,turn_no,mode),
    FOREIGN KEY (chat_id,turn_no) REFERENCES turns(chat_id,turn_no) ON DELETE CASCADE
) STRICT;
-- 约束同会话的两种查询模式。重新对照只切换当前流，旧终态保存在 answer_terminals。
CREATE UNIQUE INDEX one_active_answer ON answers(chat_id)
    WHERE status IN ('queued','running');
CREATE TEMP TRIGGER guard_answer_transition BEFORE UPDATE ON answers
WHEN OLD.status IN ('done','stopped','failed')
  OR OLD.stream_id<>NEW.stream_id
  OR (OLD.status='queued' AND NEW.status='done')
  OR (OLD.status='running' AND NEW.status='queued')
BEGIN SELECT RAISE(ABORT,'非法回答迁移'); END;
-- 引用按顺序单独登记，保证每项都受外键约束。

CREATE TEMP TABLE turn_sources (
    chat_id TEXT NOT NULL, -- 会话编号
    turn_no INTEGER NOT NULL, -- 轮次，从一开始
    mode TEXT NOT NULL, -- 所属知识库回答或原文对照
    run_id TEXT NOT NULL, -- 会话绑定版本，参与复合外键
    doc_id TEXT NOT NULL, -- 本版本原始资料编号
    retrieved INTEGER NOT NULL CHECK(retrieved IN (0,1)), -- 有原文命中或读取记录时为一
    FOREIGN KEY(chat_id,run_id) REFERENCES chats(chat_id,run_id) ON DELETE CASCADE,
    FOREIGN KEY(run_id,doc_id) REFERENCES doc_keys(run_id,doc_id),
    UNIQUE(chat_id,turn_no,mode,run_id,doc_id),
    PRIMARY KEY (chat_id,turn_no,mode,doc_id),
    FOREIGN KEY (chat_id,turn_no,mode) REFERENCES answers(chat_id,turn_no,mode) ON DELETE CASCADE
) STRICT;

CREATE TEMP TABLE answer_citations (
    chat_id TEXT NOT NULL, -- 会话编号
    turn_no INTEGER NOT NULL, -- 问答轮次
    mode TEXT NOT NULL, -- 知识库或原文模式
    run_id TEXT NOT NULL, -- 绑定版本编号
    doc_id TEXT NOT NULL, -- 来源资料编号
    cid TEXT NOT NULL, -- 本版本证据编号
    position INTEGER NOT NULL CHECK(position>=1), -- 回答中引用顺序，从一开始
    PRIMARY KEY(chat_id,turn_no,mode,position),
    UNIQUE(chat_id,turn_no,mode,cid),
    FOREIGN KEY(chat_id,turn_no,mode,run_id,doc_id)
      REFERENCES turn_sources(chat_id,turn_no,mode,run_id,doc_id) ON DELETE CASCADE,
    FOREIGN KEY(run_id,doc_id,cid) REFERENCES citation_keys(run_id,doc_id,cid)
) STRICT;

-- 知识侧进入任一终态即可用同一轮的问题对照。不要求已有回答或引证。
CREATE TEMP TRIGGER guard_comparison_insert BEFORE INSERT ON answers
WHEN NEW.mode='raw' AND NOT EXISTS (
    SELECT 1 FROM answers a
    WHERE a.chat_id=NEW.chat_id AND a.turn_no=NEW.turn_no AND a.mode='wiki'
      AND a.status IN ('done','failed','stopped')
)
BEGIN SELECT RAISE(ABORT,'主回答未满足对照条件'); END;

-- 先在同一事务提交成功状态，再登记有效证据。任何一步失败均回滚。
CREATE TEMP TRIGGER guard_citation_insert BEFORE INSERT ON answer_citations
WHEN NOT EXISTS (
    SELECT 1 FROM answers a WHERE a.chat_id=NEW.chat_id AND a.turn_no=NEW.turn_no
    AND a.mode=NEW.mode AND a.status='done' AND a.evidence IN ('cited','unverified','supported','partial','conflict')
)
BEGIN SELECT RAISE(ABORT,'当前回答不能登记引用'); END;


CREATE TEMP TRIGGER keep_published_keys BEFORE DELETE ON published_keys
BEGIN SELECT RAISE(ABORT,'禁止删除当前连接的已发布键'); END;

CREATE TEMP TRIGGER keep_doc_keys BEFORE DELETE ON doc_keys
BEGIN SELECT RAISE(ABORT,'禁止删除当前连接的已发布键'); END;

CREATE TEMP TRIGGER keep_citation_keys BEFORE DELETE ON citation_keys
BEGIN SELECT RAISE(ABORT,'禁止删除当前连接的已发布键'); END;
