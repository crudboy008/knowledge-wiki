import type { TraceDocument, TraceEvidence, TracePageRef } from './contracts'

export const traceStages = ['提取产物', '集中解疑', '核查变更', '全局整理'] as const
export const traceStageName = (stage: number) => traceStages[stage - 1] ?? '准备'

export type TracePage = TracePageRef

type TraceSegment = TraceDocument & {
  /** 分片文件及原文行号（闭区间）。 */
  segment: string
  fragment_id?: string
  start: number
  end: number
}

type TraceStageItem = TracePage & {
  /** 同一路径的实际变更次数与发布状态。 */
  changes: number
  published: boolean
  /** 解疑问题与结论，或合并、异常说明。 */
  description?: string
  detail?: string
  /** 可定位的档案变更序号。 */
  seq?: number
  /** 合并回执编号与核验过的证据编号。 */
  receipt?: number
  /** 采用迁移标记的合并，其标记档案序号。 */
  marker?: number
  codes?: string[]
}

export type TraceCompareType = 'merged' | 'added' | 'kept' | 'lost'

type TraceCompare = {
  /** 按页面路径比对的去向，缺失的一侧为 null。 */
  type: TraceCompareType
  before: TracePage | null
  after: TracePage | null
  /** 当前文档在提取侧页面的首次有据写入。 */
  extract_seq?: number
  /** 同一文档的变更定位、合并回执与所属阶段。 */
  seq?: number
  receipt?: number
  marker?: number
  stage?: number
  /** 已记录的中间合并页路径。 */
  via?: string[]
  /** 可核对本资料的证据行。 */
  evidence: TraceEvidence[]
  evidence_truncated?: boolean
}

type TraceChange = {
  /** 档案变更序号、阶段、批次及操作。全库操作批次为零。 */
  seq: number
  stage: number
  batch: number
  op: string
  /** 增删标记（1/−1）、行号、变更文本。 */
  diff: Array<[number, number, string]>
  diff_truncated?: boolean
  /** 该条差异或快照中已登记的证据编号。 */
  codes?: string[]
  /** 主动定位本次记录时可读取的前后正文。 */
  before?: string
  after?: string
  snapshot_truncated?: boolean
}

type TraceLine = {
  /** 正文行号、正文及当前引文是否命中此行。 */
  line: number
  text: string
  hit?: boolean
  /** 可在同次构建中定位的引用编号。 */
  codes?: string[]
}

type Views = {
  batches: [
    { batch: number; count: number; pages: number; docs: TraceDocument[] },
    { batches: number; documents: number },
  ]
  documents: [TraceDocument, { documents: number; pages: number }]
  segments: [TraceSegment, { documents: number; pages: number }]
  stage: [TraceStageItem, { counts: Record<string, number>; checked_batches?: number[] }]
  compare: [TraceCompare, Record<TraceCompareType | 'extracted' | 'published', number>]
  facts: [TracePage & { evidence: TraceEvidence[]; evidence_truncated?: boolean }, { counts: Record<string, number> }]
  history: [TraceChange, { title: string; published: boolean; destination?: TracePage | null }]
  page: [TraceLine, { title: string }]
  source: [TraceLine, { title: string; range?: [number, number] }]
  published: [TracePage, { pages?: number }]
}

export type TraceView = keyof Views
export type TraceItem<View extends TraceView> = Views[View][0]
export type TraceSummary<View extends TraceView> = Views[View][1]
export type TraceQuery = {
  /** 选择批次（零表示全库）、阶段、资料或页面。 */
  batch?: number
  stage?: number
  doc?: string
  path?: string
  /** 类型筛选和搜索词。 */
  filter?: string
  q?: string
  /** 从一开始的页码、每页条数和跨页定位目标。 */
  page?: number
  size?: number
  focus?: string
}

export type TracePageResult<View extends TraceView> = {
  /** 构建归档是否可读及无法阅读的原因。 */
  available: boolean
  reason: string
  /** 服务端实际返回的页码、页大小及匹配数。 */
  page: number
  size: number
  total: number
  /** 本页记录以及本视图聚合信息。 */
  items: TraceItem<View>[]
  summary?: TraceSummary<View>
}
