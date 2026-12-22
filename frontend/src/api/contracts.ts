// 由 python -m scripts.contract_types 根据接口定义生成，请勿手改。

/** 知识页修订摘要 */
export type PageRevision = {
  /** 本版知识页编号 */
  page_id: string
  /** 显示标题 */
  title: string
  /** 本次修订的文件路径 */
  path: string
  /** 本版修订或删除记录编号 */
  revision_id: string
  /** 是否已删除 */
  deleted: boolean
  /** 产生修订的版本编号 */
  run_id: string
  /** 修订动作 */
  action: string
  /** 修订来源 */
  actor: string
  /** 保存时间 */
  created_at: string
  /** 上一修订编号，首稿为空 */
  parent_revision_id: string | null
  /** 恢复所据历史修订，普通修改为空 */
  restore_from: string | null
}

/** 完整历史修订 */
export type PageRevisionDetail = {
  /** 本版知识页编号 */
  page_id: string
  /** 显示标题 */
  title: string
  /** 本次修订的文件路径 */
  path: string
  /** 本版修订或删除记录编号 */
  revision_id: string
  /** 是否已删除 */
  deleted: boolean
  /** 产生修订的版本编号 */
  run_id: string
  /** 修订动作 */
  action: string
  /** 修订来源 */
  actor: string
  /** 保存时间 */
  created_at: string
  /** 上一修订编号，首稿为空 */
  parent_revision_id: string | null
  /** 恢复所据历史修订，普通修改为空 */
  restore_from: string | null
  /** 保留的历史正文，删除记录为空 */
  content: string | null
  /** 修订正文对应的原文证据 */
  evidence: Array<RevisionEvidence>
}

/** 知识正文中的引证位置 */
export type RevisionEvidence = {
  /** 本版原文行段编号 */
  cid: string
  /** 知识页起行，从一计 */
  start: number
  /** 知识页末行，包含本行 */
  end: number
}

/** 单件原件撤回请求 */
export type WithdrawRequest = {
  /** 选择原件时的当前版 */
  base_run_id: string
  /** 本版要撤回的原件编号 */
  doc_id: string
  /** 已确认本次范围与渠道 */
  confirmed: true
}

/** 撤回任务受理回执 */
export type WithdrawReceipt = {
  /** 撤回任务编号 */
  run_id: string
  /** 撤回一份原件 */
  operation: "withdraw_source"
  /** 撤回基版编号 */
  base_run_id: string
  /** 本次退出的原件编号 */
  doc_id: string
}

/** 本次操作结果 */
export type MaintenanceReceipt = {
  /** 候选版本编号 */
  run_id: string
}

/** 未确定的来源关系 */
export type UnresolvedRelation = {
  /** 已知的页面编号，无法确定时为空 */
  page_id: string | null
  /** 可定位的名称或线索 */
  name: string
  /** 存疑原因 */
  reason: string
  /** 已知的原件编号 */
  doc_ids: Array<string>
}

/** 对照生成时基础版的版本差异 */
export type VersionChanges = {
  /** 本次退出的原件编号 */
  doc_id?: string
  /** 首轮受影响的存续原件编号 */
  affected_doc_ids?: Array<string>
  /** 补查新增的原件编号 */
  late_doc_ids?: Array<string>
  /** 目标版本编号 */
  run_id: string
  /** 所属库编号 */
  library_id: string
  /** 基础版编号，独立构建为空 */
  base_run_id: string | null
  /** 追加、撤回、修订或独立构建 */
  operation: "append" | "withdraw_source" | "page_change" | "build"
  /** 候选、当前、历史或放弃 */
  status: "candidate" | "current" | "historical" | "discarded"
  /** 新增原件编号 */
  added_doc_ids: Array<string>
  /** 退出原件编号 */
  removed_doc_ids: Array<string>
  /** 新增页编号 */
  added_page_ids: Array<string>
  /** 退出页编号 */
  retired_page_ids: Array<string>
  /** 修改页编号 */
  changed_page_ids: Array<string>
  /** 引证变化的页编号 */
  citation_changed_page_ids: Array<string>
  /** 重写页编号 */
  rebuild_page_ids: Array<string>
  /** 已知疑点 */
  unresolved: Array<UnresolvedRelation>
  /** 未核查范围 */
  unchecked: Array<UncheckedRange>
}

/** 编辑知识页 */
export type PageEdit = {
  /** 编辑操作 */
  action: "edit"
  /** 打开时的当前版本编号 */
  base_run_id: string
  /** 打开时的修订或删除记录编号 */
  expected_revision_id: string
  /** 完整正文 */
  content: string
}

/** 改名知识页 */
export type PageRename = {
  /** 改名操作 */
  action: "rename"
  /** 打开时的当前版本编号 */
  base_run_id: string
  /** 打开时的修订或删除记录编号 */
  expected_revision_id: string
  /** 新文件名 */
  name: string
}

/** 删除知识页 */
export type PageDelete = {
  /** 删除操作 */
  action: "delete"
  /** 打开时的当前版本编号 */
  base_run_id: string
  /** 打开时的修订或删除记录编号 */
  expected_revision_id: string
  /** 已确认删除 */
  confirmed: true
}

/** 恢复知识页 */
export type PageRestore = {
  /** 恢复操作 */
  action: "restore"
  /** 打开时的当前版本编号 */
  base_run_id: string
  /** 打开时的修订或删除记录编号 */
  expected_revision_id: string
  /** 要恢复的历史正文修订 */
  revision_id: string
  /** 占名时的新文件名 */
  restore_name?: string | null
}

/** 单次人工维护请求 */
export type PageChange = PageEdit | PageRename | PageDelete | PageRestore

/** 知识库摘要 */
export type Library = {
  /** 已登记但尚未启用的派生候选编号 */
  candidate_run_ids?: Array<string>
  /** 已放弃不可再启用的候选编号 */
  discarded_run_ids?: Array<string>
  /** 稳定的知识库编号 */
  library_id: string
  /** 知识库名称 */
  name: string
  /** 知识库简介 */
  description: string
  /** 是否收藏 */
  favorite: boolean
  /** 是否下架 */
  archived: boolean
  /** 当前使用的已发布任务编号，无版本时为空 */
  current_run_id: string | null
  /** 本库全部构建编号 */
  run_ids: Array<string>
  /** 已绑定首轮档案的发布任务编号，未登记时为空 */
  evaluation_run_id: string | null
  /** 是否已登记本库的静态评测资料 */
  evaluation: boolean
}

/** 新建知识库 */
export type LibraryCreate = {
  /** 知识库名称 */
  name: string
  /** 知识库简介 */
  description: string
}

/** 修改知识库 */
export type LibraryUpdate = {
  /** 切换前维护人在页面实际看到的当前版编号，首次启用派生候选时必填 */
  expected_current_run_id?: string | null
  /** 本次确认候选中列出的撤回疑点 */
  confirm_unresolved?: boolean
  /** 知识库名称 */
  name?: string
  /** 知识库简介 */
  description?: string
  /** 是否收藏 */
  favorite?: boolean
  /** 是否下架 */
  archived?: boolean
  /** 要启用的版本编号，省略时保留当前版本 */
  current_run_id?: string
}

/** 请求失败详情 */
export type Problem = {
  /** 稳定错误码，见中文错误表 */
  code: string
  /** 可直接展示的中文说明 */
  message: string
  /** 请求追踪号 */
  request_id: string
  /** 是否可在条件恢复后重试 */
  retryable: boolean
  /** 无法读取的文件或字段说明，无则空数组 */
  items: Array<string>
}

/** 可读资料条目 */
export type Doc = {
  /** 范围内的资料编号 */
  doc_id: string
  /** 中文名称 */
  name: string
  /** 披露日期，未知为空 */
  date: string | null
  /** 是否模拟材料 */
  synthetic: boolean
  /** 本版是否有可阅读、已校验的英文定位文本，不代表已归档原始网页 */
  has_original: boolean
  /** 中文输入文件字节摘要，不含英文文本 */
  sha256: string
}

/** 内置案例 */
export type Sample = {
  /** 样例编号 */
  sample_id: string
  /** 样例名称 */
  name: string
  /** 样例文件清单 */
  documents: Array<Doc>
}

/** 可用的内置案例 */
export type Samples = Array<Sample>

/** 确认资料并启动完整构建、同库追加或从提取、集中解疑位置续接 */
export type Build = {
  /** 显式同库追加，可提交一份或多份原件 */
  operation?: "append"
  /** 已核对本轮与基版中的同名原件并确认按原名并存 */
  allow_same_name?: boolean
  /** 确认本批资料可外发，必须为真 */
  confirmed: true
  /** 内置样例编号，与旧版本互斥 */
  sample_id?: string
  /** 专用网页同库原任务编号 */
  resume_run_id?: string
  /** 预览后明确目标库，resolver（解疑及后续）或 extractor（规划和提取），旧提取入口可省略 */
  resume_stage?: "resolver" | "extractor"
  /** 确认时回传的完整服务端预览摘要，绑定原汇合点、最近后继及待补轮次 */
  preview_digest?: string
  /** 只在显式续接确认额外发送时填写。完整回传预览给出的待补轮次摘要，每值一个同名多段表单字段。每轮授权新增一次发送，可能重复计费。 */
  extra_rounds?: Array<string>
  /** 复用的成功版本编号 */
  base_run_id?: string
  /** 从旧版本保留的资料编号，允许空数组 */
  keep_ids?: Array<string>
  /** 新增中文文件，可多选 */
  files?: Array<File>
  /** 发布时使用的名称 */
  version_name?: string
}

/** 本版本未完成核查的正文片段，来源为受理时登记的批次和资料清单 */
export type UncheckedRange = {
  /** 同版本文档编号 */
  doc_id: string
  /** 资料原始显示名称 */
  name: string
  /** 未成功核查的批次编号 */
  batch_id: string
  /** 尚未完成核查的片段编号 */
  fragment_id: string
  /** 中文标准文本起行，从一开始，含本行 */
  start: number
  /** 中文标准文本末行，含本行 */
  end: number
}

/** 构建摘要 */
export type Run = {
  /** 本次退出的原件编号 */
  doc_id?: string
  /** 首轮受影响的存续原件编号 */
  affected_doc_ids?: Array<string> | null
  /** 补查新增的原件编号 */
  late_doc_ids?: Array<string> | null
  /** 退出页号 */
  retired_page_ids?: Array<string> | null
  /** 从头重写的页号 */
  rebuild_page_ids?: Array<string> | null
  /** 已识别但需人确认的关联 */
  unresolved?: Array<UnresolvedRelation> | null
  /** 候选派生类型 */
  operation?: "append" | "withdraw_source" | "page_change" | "build"
  /** 生成候选时的当前版 */
  base_run_id?: string | null
  /** 继承原件数 */
  inherited_count?: number
  /** 新件数 */
  new_count?: number
  /** 构建编号，成功后同时为版本编号 */
  run_id: string
  /** 列表中存在已核实的同库后继时指向最新任务编号，其余省略 */
  latest_run_id?: string
  /** 状态依次为排队、运行、构建完成、失败、不完整、已取消。派生候选完成后须人工启用 */
  status: "queued" | "running" | "ready" | "failed" | "incomplete" | "cancelled"
  /** 自定义版本名，未命名为空 */
  version_name: string | null
  /** 当前阶段，未执行或结束为空 */
  phase: string | null
  /** 创建时间 */
  created_at: string
  /** 终止时间，未结束为空 */
  finished_at: string | null
  /** 已受理取消。排队或运行中表示正在取消，已取消终态保留为真，其他终态为假 */
  cancel_requested: boolean
  /** 发布时未完成核查的片段。旧版可省略，完整核查或未发布时为空列表 */
  unchecked?: Array<UncheckedRange>
}

/** 构建历史，含失败和取消 */
export type Runs = Array<Run>

/** 计划步骤 */
export type Step = {
  /** 步骤编号 */
  id: string
  /** 提取、解疑、核查或整理角色 */
  agent: "extractor" | "resolver" | "analyzer" | "organizer"
  /** 中文任务 */
  task: string
  /** 输入批次编号，列表为分派顺序，完成可交错 */
  inputs: Array<string>
  /** 前置步骤编号 */
  depends_on: Array<string>
}

/** 通过校验的模型计划 */
export type Plan = {
  /** 有序步骤 */
  steps: Array<Step>
}

/** 单次构建中一个角色的累计用量，跨批次和补跑 */
export type RoleUsage = {
  /** 角色，依次为规划、提取、解疑、核查、整理 */
  agent: "builder" | "extractor" | "resolver" | "analyzer" | "organizer"
  /** 已发起请求数，含超时、中断及补跑 */
  requests: number
  /** 输入和输出均有网关用量回执的请求数 */
  reported_requests: number
  /** 网关已返回的输入词元合计，完全未返回为空 */
  input_tokens: number | null
  /** 网关已返回的输出词元合计，完全未返回为空，已包含推理 */
  output_tokens: number | null
  /** 所有请求均返回推理用量才展示累计值，未调用或存在缺报为空，不另计入总数 */
  reasoning_tokens: number | null
  /** 未结算输入估算及输出预留合计，已结算部分不重复计入 */
  estimated_tokens: number
  /** 本角色累计等待模型的毫秒数，含请求失败，不含本地工具 */
  elapsed_ms: number
}

/** 一次构建截至当前进度的完整累计快照，角色不重复，读取时不得与旧快照相加 */
export type BuildUsage = {
  /** 本次构建的总请求上限，无单独限制时为空 */
  request_limit: number | null
  /** 本次构建的本地词元上限，无单独限制时为空 */
  token_limit: number | null
  /** 截至采样的累计构建费用上限，单位微元，旧记录可空或省略 */
  cost_limit_micro_cny?: number | null
  /** 含历史的累计已结算保守估算，单位微元，非官方账单，旧记录可空或省略 */
  cost_used_micro_cny?: number | null
  /** 累计在途和缺失回执的预留，单位微元，旧记录可空或省略 */
  cost_reserved_micro_cny?: number | null
  /** 本次构建图总时限，毫秒 */
  time_limit_ms: number
  /** 构建图从规划至当前采样点的实际耗时，毫秒，含本地工作 */
  elapsed_ms: number
  /** 五个构建角色各一行，未调用也保留 */
  roles: Array<RoleUsage>
}

/** 可重放的构建事件 */
export type Event = {
  /** 当前任务连续递增序号，从一开始 */
  seq: number
  /** 构建编号 */
  run_id: string
  /** 状态依次为排队、运行、已发布、失败、不完整、已取消 */
  status: "queued" | "running" | "ready" | "failed" | "incomplete" | "cancelled"
  /** 阶段，无则空 */
  phase: string | null
  /** 执行角色，无则空 */
  agent: string | null
  /** 本条事件所属批次编号，无则空 */
  batch: string | null
  /** 批次尝试序号，旧记录或全局事件可省略 */
  attempt?: number
  /** 尝试状态依次为启动、完成、失败、中断。普通工具事件及旧记录可省略 */
  batch_state?: "started" | "succeeded" | "failed" | "interrupted"
  /** 本次涉及的资料编号 */
  doc_ids: Array<string>
  /** 中文操作、结果或失败摘要 */
  message: string
  /** 工具名，非工具事件为空 */
  tool: string | null
  /** 耗时毫秒，未结束或未知为空 */
  elapsed_ms: number | null
  /** 发生时间 */
  at: string
  /** 当次进度的累计用量，缺省或为空时保留前一快照 */
  usage?: BuildUsage | null
}

/** 构建结论 */
export type Report = {
  /** 撤回版本继承范围 */
  withdrawal?: {
  /** 存续原件仍未核查的原范围 */
  inherited_unchecked: Array<UncheckedRange>
}
  /** 追加的继承范围及整理实际读写记录 */
  append?: {
  /** 基版编号 */
  base_run_id: string
  /** 继承原件编号 */
  inherited_doc_ids: Array<string>
  /** 本轮新件编号 */
  new_doc_ids: Array<string>
  /** 旧版未核范围 */
  inherited_unchecked: Array<UncheckedRange>
  /** 整理可见页 */
  organizer_available_pages: Array<string>
  /** 整理实读页 */
  organizer_read_pages: Array<string>
  /** 整理实写页 */
  organizer_written_pages: Array<string>
}
  /** 应处理片段数 */
  expected: number
  /** 提取及核查均完成的不同片段数，允许小于应处理数 */
  covered: number
  /** 按实际未核查批次列出的片段。旧报告或尚无核查结果时可省略 */
  unchecked?: Array<UncheckedRange>
  /** 阻断发布的失败原因及批次，可继续的解疑或核查失败写入检查说明 */
  failures: Array<string>
  /** 只读摘要，已解决项从疑问页链接到答案所在知识页。已合入的构建疑问，每项含中文处置状态、编号、问题和结论或原因。含核查新增的未处理项，不含问答缺口 */
  issues: Array<string>
  /** 已执行检查、实际成功批次、解疑或核查失败原因和待补链接摘要。按 03 的本机构建档案核验，不能仅据此认定覆盖 */
  checks: Array<string>
}

/** 续接前本地核对的计数，缺证时为空 */
export type ResumeCounts = {
  /** 原件数，缺证时为空 */
  source_documents: number | null
  /** 复用提取批数，缺证时为空 */
  reused_batches: number | null
  /** 冻结疑问数，缺证时为空 */
  frozen_issues: number | null
  /** 隔离改动数，缺证时为空 */
  isolated_changes: number | null
  /** 重建派生视图数，缺证时为空 */
  derived_views: number | null
  /** 待核查批数，缺证时为空 */
  pending_checks: number | null
}

/** 提取完成后的构建角色，依次为集中解疑、核查和全库整理 */
export type ResumeDownstreamStage = "resolver" | "analyzer" | "organizer"

/** 仅本地核对同库续接条件，预览不占用构建名额 */
export type ResumePreview = {
  /** 是否允许人工确认 */
  eligible: boolean
  /** extractor（继续提取）、resolver（从集中解疑续接）、resolver_restart（从原提取汇合点重新开始）或 unavailable（不可确认） */
  mode: "extractor" | "resolver" | "resolver_restart" | "unavailable"
  /** 阻断原因或历史档案提示 */
  reasons: Array<string>
  /** 续接来源编号；不允许从后继确认时指向同库原提取汇合任务 */
  resume_run_id: string
  /** 解疑或提取入口 */
  resume_stage: "resolver" | "extractor"
  /** 绑定本次阶段、任务和待补轮次的确认摘要，无法确认或旧提取预览时为空 */
  preview_digest: string | null
  /** 已用尽自动发送名额且仍未获得结果的逻辑轮次摘要。只有预览允许确认时可提交额外授权。 */
  extra_rounds?: Array<string>
  /** 新版建库历史尝试的计量状态，confirmed（已核实）或 unknown（存在未知用量）。 */
  metering_status?: "confirmed" | "unknown"
  /** 规划和提取续接时，是否尚未取得有效计划，需另发规划请求 */
  planning_required?: boolean
  /** 已受理后继任务编号，无后继时为空 */
  successor_run_id: string | null
  /** 最近后继已进入的阶段，resolver（集中解疑）、analyzer（核查）、organizer（全库整理）；旧模式为空列表 */
  executed_stages: Array<ResumeDownstreamStage>
  /** 仅已核实整理交付、旧请求终态及全部核查时返回真。本次只在本机复验并登记，不请求模型，待执行阶段为空。 */
  local_publish?: boolean
  /** 本次还需发起的阶段，按 resolver（集中解疑）、analyzer（核查）、organizer（全库整理）的顺序给出连续尾段，已核实的阶段省略，核查仅补待查批次。旧模式为空列表 */
  restart_stages: Array<ResumeDownstreamStage>
  /** 旧请求送达终态 confirmed（已核实）或 uncertain（未明）；旧模式为空 */
  delivery_status: "confirmed" | "uncertain" | null
  /** 原件数，缺证时为空 */
  source_documents: number | null
  /** 复用提取批数，缺证时为空 */
  reused_batches: number | null
  /** 冻结疑问数，缺证时为空 */
  frozen_issues: number | null
  /** 隔离改动数，缺证时为空 */
  isolated_changes: number | null
  /** 重建派生视图数，缺证时为空 */
  derived_views: number | null
  /** 待核查批数，缺证时为空 */
  pending_checks: number | null
}

/** 同库实际任务的一段，复用不重复计量 */
export type HistorySegment = {
  /** 本段任务编号 */
  run_id: string
  /** 本段实际状态 */
  status: string
  /** 本段时长毫秒，缺证时为空 */
  elapsed_ms: number | null
  /** 实发请求数，缺证时为空 */
  requests: number | null
  /** 输入词元，缺证时为空 */
  input_tokens: number | null
  /** 输出词元，缺证时为空 */
  output_tokens: number | null
}

/** 同库续接链计时与缺口 */
export type BuildHistory = {
  /** 各段实际用量 */
  segments: Array<HistorySegment>
  /** 历史记录缺口 */
  gaps: Array<string>
  /** 经过时间毫秒，缺证时为空 */
  elapsed_ms: number | null
  /** 运行时间并集毫秒，缺证时为空 */
  active_ms: number | null
  /** 间隔毫秒，缺证时为空 */
  gap_ms: number | null
  /** 模型请求区间并集毫秒，缺证时为空 */
  model_ms: number | null
}

/** 进度快照及历史详情 */
export type RunDetail = {
  /** 当前任务 */
  run: Run
  /** 进度快照暂未核对完整历史档案时为真，可按需读取完整详情 */
  history_pending?: boolean
  /** 本次全部材料 */
  documents: Array<Doc>
  /** 已校验计划，生成前或非法为空 */
  plan: Plan | null
  /** 核查报告，尚无报告为空 */
  report: Report | null
  /** 本次构建最近的用量快照，未进入构建图或旧任务无记录时为空或缺省 */
  usage?: BuildUsage | null
  /** 截至快照的完整脱敏事件 */
  events: Array<Event>
  /** 快照最后序号，尚无事件为零 */
  last_seq: number
  /** 本段所用原任务编号 */
  resume_run_id?: string
  /** 最新后继编号 */
  successor_run_id?: string
  /** 本次从解疑或提取续接 */
  resume_stage?: "resolver" | "extractor"
  /** 同库续接链时间与用量 */
  history?: BuildHistory
  /** 原件数，缺证时为空 */
  source_documents?: number | null
  /** 复用提取批数，缺证时为空 */
  reused_batches?: number | null
  /** 冻结疑问数，缺证时为空 */
  frozen_issues?: number | null
  /** 隔离改动数，缺证时为空 */
  isolated_changes?: number | null
  /** 重建派生视图数，缺证时为空 */
  derived_views?: number | null
  /** 待核查批数，缺证时为空 */
  pending_checks?: number | null
}

/** 修改显示名称 */
export type Rename = {
  /** 去空白后的新名称 */
  name: string
}

/** 可跳转的知识条目 */
export type PageLink = {
  /** 版本内页面编号 */
  page_id: string
  /** 页面标题 */
  title: string
  /** 中文分类 */
  category: string
  /** 搜索片段，无则空 */
  snippet: string | null
  /** 模型编写的用途说明，未登记时为空 */
  description?: string | null
}

/** 目录或搜索结果 */
export type Pages = Array<PageLink>

/** 同一已发布版本的节点与有向边 */
export type KnowledgeGraph = {
  nodes: Array<GraphNode>
  edges: Array<GraphEdge>
}

export type GraphNode = {
  /** 同版图谱节点编号，指标编号独立于所在页 */
  id: string
  /** 知识页标题或事实行中的指标名称 */
  title: string
  /** 实体、指标、文档或普通知识页 */
  kind: "entity" | "metric" | "document" | "page"
  /** 跳转知识详情时使用的同版知识页编号 */
  page_id: string
  /** 实体知识页首 metadata.type 登记值，缺失时省略 */
  entity_type?: string
  /** 指标采用本指标行的引用，其他节点采用所在页面引用 */
  citation_ids?: Array<string>
  metric?: GraphMetric
}

export type GraphMetric = {
  /** 指标行实际记录的数值，保留原精度及同列单位 */
  value: string
  /** 指标行单独列明的币种 */
  currency?: string
  /** 单独列明的原单位 */
  unit?: string
  /** 指标行明示的期间 */
  period?: string
  /** 指标行明示的定义或口径 */
  definition?: string
  /** 指标行明示的事实性质，例如披露或合同约定 */
  nature?: string
}

export type GraphEdge = {
  /** 同版图谱边编号 */
  id: string
  /** 起点节点编号 */
  source: string
  /** 终点节点编号 */
  target: string
  /** 业务关系、指标归属或知识页链接 */
  kind: "relation" | "metric" | "link"
  /** 业务关系表述或导航类别 */
  label?: string
  /** 事实或页间链接所在的同版页面编号 */
  page_id?: string
  /** 业务边的同一事实行引用，可逐项回查。知识页链接没有此字段。 */
  citation_ids?: Array<string>
  /** 中文字段式关系行保留的原有效区间 */
  effective?: string
  /** 分列关系行保留的有效起始日期原文 */
  valid_from?: string
  /** 分列关系行保留的有效截止日期原文 */
  valid_to?: string
  /** 中文字段式关系行声明的限制或争议口径 */
  qualifier?: string
}

/** 只读知识详情 */
export type Page = {
  /** 当前页面 */
  page: PageLink
  /** 按 04 将唯一解析的裸名转为双括号内按路径段编码的页面编号，仅在正文副本替换，净化后只跳同版关联页。引用另定位原文 */
  markdown: string
  /** 关联页 */
  links: Array<PageLink>
  /** 本版页面已登记的别名 */
  aliases?: Array<string>
  /** 同版实际引用本页的页面 */
  backlinks?: Array<PageLink>
  /** 同版可追溯的拆分来源或去向 */
  split_pages?: Array<PageLink>
  /** 版本内引用编号 */
  citations: Array<string>
}

/** 同一份材料中的行定位 */
export type Locator = {
  /** 起始行，从一开始 */
  start: number
  /** 结束行，包含本行 */
  end: number
  /** 对应文本片段 */
  excerpt: string
}

/** 单条引用 */
export type Evidence = {
  /** 版本内引用编号 */
  cid: string
  /** 来源资料编号 */
  doc_id: string
  /** 中文定位 */
  zh: Locator
  /** 同一资料的英文文本独立行段，未配对时为空 */
  original: Locator | null
  /** 事实截至日期，未知为空 */
  as_of: string | null
  /** 统计口径，不适用为空 */
  basis: string | null
}

/** 按资料加载原文 */
export type Text = {
  /** 资料编号 */
  doc_id: string
  /** 中文或英文 */
  lang: "zh" | "en"
  /** 按原顺序保留空行，数组首项为第一行 */
  lines: Array<string>
  /** 已登记的官方链接，无则空 */
  url: string | null
}

/** 新会话 */
export type NewChat = {
  /** 绑定的已发布版本编号 */
  run_id: string
}

/** 服务运行期的对话 */
export type Chat = {
  /** 对话编号 */
  chat_id: string
  /** 绑定版本编号 */
  run_id: string
  /** 展示名称 */
  title: string
  /** 最近更新时间 */
  updated_at: string
}

/** 当前版本的会话列表 */
export type Chats = Array<Chat>

/** 用户提交的单次问题 */
export type Ask = {
  /** 去除首尾空白后非空的问题 */
  question: string
}

/** 当前问答执行中可安全展示的一次检索或交付事件 */
export type RetrievalEvent = {
  /** 中文事件标题 */
  title: string
  /** 经脱敏的查读内容、范围、回执或失败详情，仅按纯文本显示 */
  detail: string
  /** 可安全显示的上游调用编号，无适用编号时省略 */
  call_id?: string
}

/** 同一轮原文对照重试前的单次执行，仅随临时会话留存 */
export type PreviousRetrieval = {
  /** 原执行流编号 */
  stream_id: string
  /** 该次失败或停止 */
  status: "failed" | "stopped"
  /** 该次执行的后端耗时，毫秒。未采集时为空，旧记录可缺省 */
  elapsed_ms?: number | null
  /** 该次执行已取得的脱敏查读事件 */
  retrieval_events: Array<RetrievalEvent>
}

/** 某一查询模式的执行快照 */
export type Answer = {
  /** 知识库或原文 */
  mode: "wiki" | "raw"
  /** 排队、执行中、完成、失败或已停止 */
  status: "queued" | "running" | "done" | "failed" | "stopped"
  /** 自然语言正文。真实引用按首次出现排序，未成功为空 */
  answer: string | null
  /** 程序核对引文后填写。cited（引文已核验）或 unverified（没有或存在未核验引文），仅证明来源定位。保留旧五态，未成功为空 */
  evidence: "cited" | "unverified" | "supported" | "partial" | "conflict" | "missing" | "clarify" | null
  /** 仅列当前回答的已读证据，按正文首次出现排序去重 */
  citations: Array<Evidence>
  /** 实际耗时毫秒，未知为空 */
  elapsed_ms: number | null
  /** 实际总词元数，未返回为空 */
  tokens: number | null
  /** 仅失败时有错误详情 */
  error: Problem | null
  /** 本模式的脱敏检索步骤摘要 */
  trace: Array<string>
  /** 本侧按实际执行顺序记录的临时查读详情，旧快照可缺省 */
  retrieval_events?: Array<RetrievalEvent>
  /** 仅原文对照重试时保留的过往执行，按发生顺序逐次独立显示 */
  previous_retrievals?: Array<PreviousRetrieval>
  /** 本次执行的流编号，重试生成新编号 */
  stream_id: string
}

/** 一轮问答和独立原文对照 */
export type Turn = {
  /** 会话编号 */
  chat_id: string
  /** 会话内轮次，从一开始 */
  turn_no: number
  /** 用户原始问题 */
  question: string
  /** 补全后的完整问题，未补全时可为空。原文对照此时使用本轮原问题 */
  resolved_question: string | null
  /** 知识库执行结果 */
  wiki: Answer
  /** 用户尚未启动对照时为空 */
  raw: Answer | null
  /** 旧版部分或全部未找到时保留的缺口。新回答由正文说明，字段为空 */
  gap: string | null
}

/** 按轮次从早到晚返回 */
export type Turns = Array<Turn>

/** 单轮资料使用情况 */
export type Use = {
  /** 轮次编号 */
  turn_no: number
  /** 知识库或原文对照 */
  mode: "wiki" | "raw"
  /** 是否有真实原文命中或读取记录 */
  retrieved: boolean
  /** 此轮此模式是否引用 */
  cited: boolean
}

/** 会话级资料聚合 */
export type Source = {
  /** 原始资料 */
  document: Doc
  /** 涉及轮次和模式 */
  uses: Array<Use>
  /** 已引用或仅检索 */
  category: "cited" | "retrieved"
}

/** 资料汇总 */
export type Sources = {
  /** 检索记录是否完备，否时保留已核实的引用和检索记录，提示仅统计已确认资料 */
  complete: boolean
  /** 按资料去重的清单 */
  items: Array<Source>
}

/** 版本内的待解决问题 */
export type Gap = {
  /** 构建发现或会话发现 */
  origin: "build" | "chat"
  /** 构建问题或知识侧未找到的信息和建议材料，对照后保留原说明 */
  message: string
  /** 原会话编号，构建发现为空 */
  chat_id: string | null
  /** 原轮次，构建发现为空 */
  turn_no: number | null
}

/** 按来源展示的知识缺口 */
export type Gaps = Array<Gap>

/** 独立准备的演示材料 */
export type Archive = {
  /** 标题 */
  title: string
  /** 原始记录时间 */
  recorded_at: string
  /** 已脱敏的历史演示内容，禁止作为实时回复 */
  markdown: string
}

/** 仅包含单独准备的历史材料 */
export type Archives = Array<Archive>

/** 单一回答执行的流消息 */
export type AnswerEvent = {
  /** 会话编号 */
  chat_id: string
  /** 轮次 */
  turn_no: number
  /** 知识库或原文对照 */
  mode: "wiki" | "raw"
  /** 本次执行唯一标识，重试时重新分配 */
  stream_id: string
  /** 流内连续序号，从一开始 */
  seq: number
  /** 查读记录、检索结束、临时正文、已核验正文增量、成功、失败或已停止 */
  kind: "retrieval" | "retrieval_done" | "preview" | "delta" | "done" | "failed" | "stopped"
  /** 仅查读记录事件携带一条已脱敏的查读动作或回执 */
  retrieval?: RetrievalEvent
  /** 正文片段保留换行与空格。临时正文的空值用于撤回本轮预览 */
  delta: string | null
  /** 仅终态返回本侧完整结果 */
  result: Answer | null
}

/** 已发布版本的疑问轮次与当前疑问一览 */
export type RunIssues = {
  /** 已发布版本编号 */
  run_id: string
  /** 从早到晚的已发布轮次，含当前轮 */
  rounds: Array<IssueRound>
  /** 当前版本全部疑问去重后的最新有效状态 */
  items: Array<IssueItem>
  /** 历史缺失或无法还原时的提示 */
  warnings: Array<string>
}

/** 该版本所对应的一轮集中解疑 */
export type IssueRound = {
  /** 该轮可打开的已发布版本编号 */
  run_id: string
  /** 中文轮次名称 */
  label: string
  /** 冻结候选条数，未知为空 */
  candidate_count: number | null
  /** 实际入选条数，未知为空 */
  selected_count: number | null
  /** 得出处置结论的条数，未知为空 */
  checked_count: number | null
  /** 仅本轮有入选依据的问题快照 */
  items: Array<IssueItem>
}

/** 疑问在某一已发布版本中的处置快照 */
export type IssueItem = {
  /** 疑问编号 */
  issue_id: string
  /** 发现来源资料编号，无法还原时为空字符串 */
  doc_id: string
  /** 疑问原文 */
  question: string
  /** 已解决、材料不足、未入选、核查新增、资料不足以还原、仍待查证 */
  status: "resolved" | "unresolvable" | "unselected" | "added" | "unknown" | "still_open"
  /** 是否在本轮确实入选 */
  selected: boolean
  /** 发布视图中的处置依据或未处理说明 */
  reason: string | null
  /** 处置后仍待补齐或登记时的待核事项 */
  needed: string | null
  /** 已核实存在的同版知识页编号 */
  page_id: string | null
  /** 已核实存在于该页的 fact- 锚名 */
  anchor: string | null
  /** 同版可定位的处置证据编号 */
  citations: Array<string>
}

/** 追溯资料 */
export type TraceDocument = {
  /** 构建内文档编号 */
  id: string
  /** 资料显示编号 */
  code: string
  /** 资料名称 */
  name: string
  /** 本次所在批次 */
  batch: number
  /** 提取时引用页数 */
  extracted?: number
  /** 发布时引用页数 */
  published?: number
}

/** 页面定位 */
export type TracePageRef = {
  /** 档案内已登记的页面路径 */
  path: string
  /** 标题 */
  title: string
  /** 分类 */
  kind: string
}

/** 文档证据，提取按档案序号，发布按正文行号 */
export type TraceEvidence = {
  /** 行号，从一开始 */
  line: number
  /** 可展示的文本 */
  text: string
  /** 本次构建内的证据编号 */
  codes: Array<string>
  /** 档案序号或发布正文行号 */
  origin: "archive" | "published"
  /** 证据编号对应的原文起止行，含两端 */
  ranges: Record<string, [number, number]>
}
