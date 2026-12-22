import { api } from './api/client'
import type { Doc, Evidence, Gap, Page, PageLink, Text } from './api/contracts'
import { button, dateTime, Dialog, externalLink, icon, loading, node, pressed, problem, resolveClickableKnowledgeLink, stripKnowledgePageIdWrapper } from './dom'
import {
  createKnowledgePageIndex,
  foldKnowledgeSections,
  groupBuildIssues,
  isSafeChineseKnowledgeAlias,
  pageDescription,
  pagePreview,
  parseKnowledgeLinkMarker,
  replaceKnowledgeLinksInText,
  resolveKnowledgeLinkDisplay,
  separateIndexLinks,
  toHalfwidthAscii as normalizeHalfwidthAscii,
  WIKI_LINK_START_RE,
  type KnowledgePageIndex,
} from './knowledge-reading'
import { markdown, type Reference } from './markdown'
import { Pager } from './pager'; import './knowledge-graph.css'; import { mountKnowledgeGraphInReading } from './knowledge-graph'
import type { ChatGapEntry, ChatGapsState, HistoricalVersionAccess, RunIssuesPayload } from './issue-browser'

const DOC_FILE_PREFIX = /^\d{8}[0-9a-f]+doc-/i
const SECONDARY_DOC_FILE_PREFIX = /^\d{8}[0-9a-f]+-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-/i
const STACKED_FILE_EXT = /(?:\.(?:md|markdown|html?|xhtml|mhtml|pdf|docx?|xlsx?|pptx?|txt|csv|tsv|json|xml|ya?ml|rtf|rst|epub))+$/i
const INTERNAL_ENDPOINT_ID = /^[a-z0-9_.\/#-][a-z0-9_.:\/#-]*$/i

/** 将全角字母、数字、常见符号及全角空格统一为半角，用于内部页名规范化。 */
export function toHalfwidthAscii(value: string): string {
  return normalizeHalfwidthAscii(value)
}

/**
 * 基于同版页面清单构造唯一页 ID 解析器。
 * 支持全角/半角和带空格的内部页名，仅按同版唯一页 ID 命中；
 * 同名目标 ID 失效或存在歧义时返回 null，绝不按标题回退误跳。
 */
export function createUniquePageIdResolver(
  pages: readonly PageLink[],
  resolveLink: (link: PageLink) => PageLink = link => link,
): (targetRef: string) => PageLink | null {
  const index = createKnowledgePageIndex(pages, resolveLink)
  return (targetRef: string): PageLink | null => {
    const result = index.resolve(targetRef)
    return result.status === 'found' ? result.page : null
  }
}

/** 统一清洗指标名称：去除机器文件前缀；空指标名绝不用文档或页面标题回退。 */
export function resolveMetricTitle(rawTitle: string): string {
  const trimmed = rawTitle.trim()
  if (!trimmed) return '未命名指标'
  const hasDocPrefix = DOC_FILE_PREFIX.test(trimmed) || SECONDARY_DOC_FILE_PREFIX.test(trimmed)
  const stripped = trimmed
    .replace(DOC_FILE_PREFIX, '')
    .replace(SECONDARY_DOC_FILE_PREFIX, '')
  const cleaned = (hasDocPrefix ? stripped.replace(STACKED_FILE_EXT, '') : stripped).trim()
  return cleaned || '未命名指标'
}

/** 格式化指标数值，保留原始金额、单位与币种且不重复拼接。 */
export function formatReadingMetricValue(metric: ReadingGraphMetric | undefined): string {
  if (!metric) return '未注明'
  const raw = metric.value.trim()
  if (!raw) return '未注明'
  const parts = [raw]
  const unit = metric.unit?.trim()
  if (unit && !raw.includes(unit)) parts.push(unit)
  const currency = metric.currency?.trim()
  if (currency && currency !== unit && !raw.includes(currency)) parts.push(currency)
  return parts.join(' ')
}

function isMetricSummaryPageLink(link: PageLink | undefined): boolean {
  if (!link) return false
  return detectPageKind(link) === 'metrics' || classifyV2Category(link.category) === 'metric'
}

/** 解析非指标端点名称：去除机器文件前缀，禁止因文件前缀退化成指标汇总页名。 */
function resolveNonMetricEndpointTitle(rawTitle: string, link: PageLink | undefined): string {
  const trimmed = rawTitle.trim()
  if (DOC_FILE_PREFIX.test(trimmed) || SECONDARY_DOC_FILE_PREFIX.test(trimmed)) {
    const cleaned = cleanDocumentName(trimmed)
    if (cleaned) return cleaned
    if (link && !isMetricSummaryPageLink(link)) return link.title
    return '未知对象'
  }
  if (trimmed) return trimmed
  if (link && !isMetricSummaryPageLink(link)) return link.title
  return '未知对象'
}

function resolveUnknownEndpointTitle(endpointId: string): string {
  const trimmed = endpointId.trim()
  if (!trimmed || DOC_FILE_PREFIX.test(trimmed) || SECONDARY_DOC_FILE_PREFIX.test(trimmed) || INTERNAL_ENDPOINT_ID.test(trimmed)) return '未知对象'
  return trimmed
}

export type V2CategoryKind = 'metric' | 'relation' | 'entity'

/** 跨组图谱聚焦事件负载：实体传同版 pageId，关系传原 edge.id。 */
export type WikiFocusRecordDetail =
  | { kind: 'entity'; pageId: string }
  | { kind: 'relation'; edgeId: string }

export interface ReadingGraphMetric {
  value: string
  unit?: string
  currency?: string
  definition?: string
  period?: string
}

export interface ReadingGraphNode {
  id: string
  kind: string
  title: string
  page_id?: string
  citation_ids: string[]
  metric?: ReadingGraphMetric
  entityType?: string
  description?: string
}

export interface ReadingGraphEdge {
  id?: string
  kind: string
  source: string
  target: string
  label: string
  page_id?: string
  citation_ids: string[]
  valid_from?: string
  valid_to?: string
}

export interface ReadingGraphPayload {
  nodes: ReadingGraphNode[]
  edges: ReadingGraphEdge[]
}

export interface MetricTableRow {
  id: string
  title: string
  definition?: string
  value: string
  period: string
  citationIds: string[]
  pageId?: string
  pageLink?: PageLink
}

export interface RelationTableRow {
  key: string
  /** 图谱原始关系边编号，缺失时不猜测构造。 */
  edgeId?: string
  sourceTitle: string
  sourcePageId?: string
  sourceLink?: PageLink
  label: string
  targetTitle: string
  targetPageId?: string
  targetLink?: PageLink
  validity: string
  citationIds: string[]
  pageId?: string
  pageLink?: PageLink
}

export interface EntityTypeEvidence {
  label: string
  confirmed: boolean
  tone: 'teal' | 'amber' | 'blue' | 'plum' | 'sage' | 'pending'
}

export interface EntityTableRow {
  page: PageLink
  typeInfo: EntityTypeEvidence
  description?: string
  citationIds: string[]
}

const ISSUE_TEXT_SHORT_STOPWORDS: ReadonlySet<string> = new Set([
  '说明', '备注', '其他', '相关', '补充', '确认', '问题', '数据', '信息', '内容',
  '明细', '汇总', '统计', '规则', '标准', '要求', '情况', '方式', '时间', '范围',
  '条件', '金额', '比例', '上限', '下限', '口径', '定义', '指标', '实体', '文档',
  '资料', '附件', '表格', '列表', '目录', '首页', '总览', '概览', '待定', '未知',
  '暂无', '正常', '异常', '处理', '审核', '核查', '记录', '需要', '已经', '目前',
  '当前', '本次', '其中', '以及', '是否', '关于', '针对', '根据', '依据', '参考',
  '详见', '方案', '办法',
])

function formatMetricRowDefinitionText(text: string): string {
  const trimmed = text.trim()
  if (!trimmed) return text
  return /^(?:口径|定义)\s*[：:]/.test(trimmed) ? trimmed : `口径：${trimmed}`
}

function formatEntityRowDescriptionText(text: string): string {
  const trimmed = text.trim()
  if (!trimmed) return text
  return /^说明\s*[：:]/.test(trimmed) ? trimmed : `说明：${trimmed}`
}

function isBuildIssueMetricCategory(category: string | null | undefined): boolean {
  const normalized = (category ?? '').trim().toLowerCase()
  if (!normalized) return false
  return (
    normalized === 'metric' ||
    normalized === 'metrics' ||
    normalized === 'kpi' ||
    normalized === 'kpis' ||
    normalized === 'indicator' ||
    normalized === 'indicators' ||
    normalized.includes('metric') ||
    normalized.includes('指标')
  )
}

function cleanBuildIssueDocDisplayName(raw: string): string {
  const trimmed = raw.trim().replace(/\s+/g, ' ')
  if (!trimmed) return ''
  const unwrapped = trimmed.replace(/^[《「『]+/, '').replace(/[》」』]+$/, '').trim()
  const hasExt = /\.(?:pdf|docx?|xlsx?|pptx?|txt|md|markdown|csv|html?|json)$/i.test(unwrapped)
  const looksLikePath =
    unwrapped.includes('\\') ||
    /^(?:[a-zA-Z]:|\/|\.\.?\/)/.test(unwrapped) ||
    (hasExt && unwrapped.includes('/'))
  const base = looksLikePath ? (unwrapped.split(/[\\/]/).pop() ?? '').trim() : unwrapped
  return base.replace(/\.(?:pdf|docx?|xlsx?|pptx?|txt|md|markdown|csv|html?|json)$/i, '').trim()
}

function isBuildIssueRawDocId(name: string): boolean {
  return (
    /^(?:doc|file|source|src|chunk|ref|item|id)[-_:]?[a-z0-9_-]*$/i.test(name) ||
    /^[0-9a-f]{16,}$/i.test(name) ||
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(name) ||
    /^\d+$/.test(name)
  )
}

function isBuildIssueAsciiWordChar(ch: string): boolean {
  return ch.length === 1 && /[A-Za-z0-9_]/.test(ch)
}

function isBuildIssueBoundaryChar(ch: string): boolean {
  return ch === '' || /[\s，。、；：！？（）()[\]【】/|,.;:!?\x22'“”‘’+-]/.test(ch)
}

function formatBuildIssueBodyText(
  text: string,
  relatedLinks: readonly PageLink[],
  docNames?: ReadonlyMap<string, string> | ReadonlyMap<string, string | undefined> | Readonly<Record<string, string | undefined>>,
  protectedTitles?: readonly string[],
): string {
  if (!text.trim()) return text

  interface IssueTermEntry {
    match: string
    replacement: string
    isMetric: boolean
    priority: number
    requireBoundary: boolean
    isProtected?: boolean
  }

  const byMatch = new Map<string, IssueTermEntry>()

  const registerTerm = (
    match: string,
    replacement: string,
    isMetric: boolean,
    priority: number,
    isDoc: boolean,
  ): void => {
    const clean = match.trim().replace(/\s+/g, ' ')
    if (!clean) return
    const hasCjk = /[\u4e00-\u9fff]/.test(clean)
    if (hasCjk) {
      if (clean.length < 2) return
      if (clean.length === 2 && ISSUE_TEXT_SHORT_STOPWORDS.has(clean)) return
    } else if (clean.length < 3) {
      return
    }
    const requireBoundary = isDoc && hasCjk && clean.length === 2
    const existing = byMatch.get(clean)
    if (!existing || priority > existing.priority) {
      byMatch.set(clean, { match: clean, replacement, isMetric, priority, requireBoundary })
    }
  }

  for (const link of relatedLinks) {
    const rawTitle = link.title.trim().replace(/\s+/g, ' ')
    const cleanTitle = rawTitle.replace(/^[「『《]+/, '').replace(/[」』》]+$/, '').trim()
    if (!cleanTitle) continue
    const categoryText: string = link.category ?? ''
    if (isBuildIssueMetricCategory(categoryText)) {
      const display = /指标$/.test(cleanTitle) ? `「${cleanTitle}」` : `「${cleanTitle}·指标」`
      registerTerm(cleanTitle, display, true, 3, false)
    } else {
      registerTerm(cleanTitle, `「${cleanTitle}」`, false, 2, false)
    }
  }

  const rawDocValues: string[] = []
  if (docNames instanceof Map) {
    for (const value of docNames.values()) {
      if (typeof value === 'string') rawDocValues.push(value)
    }
  } else if (docNames && typeof docNames === 'object') {
    for (const value of Object.values(docNames)) {
      if (typeof value === 'string') rawDocValues.push(value)
    }
  }

  for (const rawValue of rawDocValues) {
    const cleanDoc = cleanBuildIssueDocDisplayName(rawValue)
    if (!cleanDoc || isBuildIssueRawDocId(cleanDoc)) continue
    registerTerm(cleanDoc, `《${cleanDoc}》`, false, 1, true)
    const unwrapped = rawValue.trim().replace(/\s+/g, ' ').replace(/^[《「『]+/, '').replace(/[》」』]+$/, '').trim()
    const hasPathSep = unwrapped.includes('\\') || unwrapped.includes('/')
    if (!hasPathSep && unwrapped && unwrapped !== cleanDoc && !isBuildIssueRawDocId(unwrapped)) {
      registerTerm(unwrapped, `《${cleanDoc}》`, false, 1, true)
    }
  }

  const protectedBracketStarts: string[] = []
  if (protectedTitles && protectedTitles.length > 0) {
    for (const rawProtected of protectedTitles) {
      const exact = rawProtected.trim()
      if (!exact) continue
      byMatch.set(exact, {
        match: exact,
        replacement: exact,
        isMetric: false,
        priority: 4,
        requireBoundary: false,
        isProtected: true,
      })
      if (exact.startsWith('「') || exact.startsWith('『') || exact.startsWith('《')) {
        protectedBracketStarts.push(exact)
      }
    }
    protectedBracketStarts.sort((a, b) => b.length - a.length)
  }

  if (byMatch.size === 0) return text

  const candidates = Array.from(byMatch.values()).sort((a, b) => {
    if (b.match.length !== a.match.length) return b.match.length - a.match.length
    return b.priority - a.priority
  })

  const openToClose: Readonly<Record<string, string>> = {
    '「': '」',
    '『': '』',
    '《': '》',
  }

  let out = ''
  let i = 0
  while (i < text.length) {
    const ch = text.charAt(i)
    const closeBracket = openToClose[ch]
    if (closeBracket) {
      const protectedHit = protectedBracketStarts.find(pt => text.startsWith(pt, i))
      if (protectedHit) {
        out += protectedHit
        i += protectedHit.length
        continue
      }
      const closeIdx = text.indexOf(closeBracket, i + 1)
      if (closeIdx !== -1) {
        out += text.slice(i, closeIdx + 1)
        i = closeIdx + 1
        continue
      }
    }

    const prevChar = i > 0 ? text.charAt(i - 1) : ''
    let matched: IssueTermEntry | undefined
    let step = 0

    for (const candidate of candidates) {
      if (!text.startsWith(candidate.match, i)) continue
      if (candidate.isProtected) {
        matched = candidate
        step = candidate.match.length
        break
      }
      if (prevChar === '「' || prevChar === '『' || prevChar === '《') continue
      let endIdx = i + candidate.match.length
      if (
        candidate.isMetric &&
        (text.startsWith('·指标', endIdx) || text.startsWith('・指标', endIdx))
      ) {
        endIdx += 3
      }
      const nextChar = endIdx < text.length ? text.charAt(endIdx) : ''
      if (nextChar === '」' || nextChar === '』' || nextChar === '》') continue
      const firstCh = candidate.match.charAt(0)
      const lastCh = text.charAt(endIdx - 1)
      if (isBuildIssueAsciiWordChar(firstCh) && isBuildIssueAsciiWordChar(prevChar)) continue
      if (isBuildIssueAsciiWordChar(lastCh) && isBuildIssueAsciiWordChar(nextChar)) continue
      if (
        candidate.requireBoundary &&
        (!isBuildIssueBoundaryChar(prevChar) || !isBuildIssueBoundaryChar(nextChar))
      ) {
        continue
      }
      matched = candidate
      step = endIdx - i
      break
    }

    if (matched) {
      out += matched.replacement
      i += step
    } else {
      out += ch
      i += 1
    }
  }

  return out
}

export interface ParsedBuildIssue {
  title: string
  found?: string
  missing?: string
  relatedLinks: PageLink[]
}

export interface V2TableCallbacks {
  focusMetric?: (metricId: string) => void
  focusRecord?: (detail: WikiFocusRecordDetail) => void
  openPage: (pageId: string) => void
  openCitations: (citationIds: readonly string[]) => void
  docNames: ReadonlyMap<string, string>
  bindPreview?: (el: HTMLButtonElement, link: PageLink) => void
}

const GENERIC_ENTITY_TYPES = new Set([
  'entity', '实体', 'page', 'node', 'unknown', 'other', '未知', '未分类', '待确认', 'none', 'null',
])
const ISSUE_FOUND_RE = /^(?:[-*+]\s+|#{1,6}\s+)?(?:\*\*)?(?:已查到|已有说明|当前说明|已知信息|已知|现状|背景|当前发现|已确认|说明)(?:\*\*)?\s*[:：]?\s*(.*)$/
const ISSUE_MISSING_RE = /^(?:[-*+]\s+|#{1,6}\s+)?(?:\*\*)?(?:仍需补充|待补充|待补|待确认|待核实|需补充|需确认|缺失信息|缺失|缺口|未明确|建议补充)(?:\*\*)?\s*[:：]?\s*(.*)$/
const ISSUE_RELATED_RE = /^(?:[-*+]\s+|#{1,6}\s+)?(?:\*\*)?(?:相关知识|相关页面|相关文档|相关条目|关联知识|关联页面|相关)(?:\*\*)?\s*[:：]?\s*(.*)$/
const ISSUE_PROBLEM_PREFIX_RE = /^(?:待解决)?(?:问题|疑问|发现|标题)\s*[:：]\s*/
const ISSUE_META_LINE_RE = /^(?:[-*+]\s+)?(?:\*\*)?(?:编号|id|内部编号|page_id|gap_id|issue_id|来源编号|citation_ids?)(?:\*\*)?\s*[:：]\s*/i
const ISSUE_LEADING_NUM_RE = /^\d+[.、)\]]\s*/
const ISSUE_LEADING_BRACKET_ID_RE = /^[\[\(（]\s*(?:(?:id\s*[:：]\s*)?[A-Za-z]{1,12}[-_][\w-]+|[A-Z]\d+|\d{8}[0-9a-f]+doc-[^\]\)）]*)\s*[\]\)）]\s*[:：\-—]?\s*/i
const ISSUE_LEADING_BARE_ID_RE = /^(?:(?:GAP|ISSUE|ITEM|Q|ID|DOC|PAGE|NODE|EDGE|METRIC|ENTITY|REL|RUN)[-_]?\d[\w-]*|[a-z]{2,12}_[a-z0-9_]+)\s*[:：\-—]?\s*/i
const ISSUE_TRAILING_ID_RE = /\s*[\[\(（]\s*(?:id\s*[:：]\s*)?(?:[A-Za-z]{1,12}[-_][\w-]+|[a-z]{2,12}_[a-z0-9_]+)\s*[\]\)）]\s*$/i
const ISSUE_INLINE_CODE_ID_RE = /`(?:gap|issue|doc|page|run|metric|entity|rel)[-_][a-z0-9_-]+`/gi

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const readText = (value: unknown): string | undefined => {
  if (typeof value !== 'string') return undefined
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : undefined
}

const readScalarText = (value: unknown): string | undefined => {
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  return readText(value)
}

const readUniqueStrings = (value: unknown): string[] => {
  if (!Array.isArray(value)) return []
  const out: string[] = []
  const seen = new Set<string>()
  for (const entry of value) {
    const text = readText(entry)
    if (text && !seen.has(text)) {
      seen.add(text)
      out.push(text)
    }
  }
  return out
}

export function classifyV2Category(rawCategory: string): V2CategoryKind | null {
  const key = rawCategory.trim().toLowerCase()
  if (key === '指标' || key === 'metric' || key === 'metrics') return 'metric'
  if (key === '关系' || key === 'relation' || key === 'relations') return 'relation'
  if (key === '实体' || key === 'entity' || key === 'entities') return 'entity'
  return null
}

const normalizeEntityTypeLabel = (value: unknown): string | undefined => {
  const text = readText(value)
  if (!text) return undefined
  if (GENERIC_ENTITY_TYPES.has(text.toLowerCase())) return undefined
  return text
}

const entityTypeTone = (label: string): EntityTypeEvidence['tone'] => {
  if (/机构|组织|企业|公司|部门|单位|主体/.test(label)) return 'blue'
  if (/产品|服务|项目|活动|方案/.test(label)) return 'teal'
  if (/政策|规则|制度|条款|标准|合同|文档/.test(label)) return 'amber'
  if (/人员|角色|用户|人群|对象/.test(label)) return 'plum'
  if (/地点|区域|地区|渠道|平台|系统/.test(label)) return 'sage'
  const palette: readonly EntityTypeEvidence['tone'][] = ['teal', 'amber', 'blue', 'plum', 'sage']
  let sum = 0
  for (let i = 0; i < label.length; i += 1) sum += label.charCodeAt(i)
  return palette[sum % palette.length] ?? 'teal'
}

export function normalizeReadingGraph(raw: unknown): ReadingGraphPayload | null {
  if (!isRecord(raw)) return null
  if (!Array.isArray(raw.nodes) && !Array.isArray(raw.edges)) return null
  const nodes: ReadingGraphNode[] = []
  if (Array.isArray(raw.nodes)) {
    for (const rawNode of raw.nodes) {
      if (!isRecord(rawNode)) continue
      const id = readText(rawNode.id)
      const kind = (readText(rawNode.kind) ?? '').toLowerCase()
      const rawTitleText = readText(rawNode.title)
      // 指标节点即使原标题为空也保留，交由 resolveMetricTitle 统一展示“未命名指标”，不丢弃或误回退到页名。
      if (!id || (kind !== 'metric' && !rawTitleText)) continue
      const title = rawTitleText ?? ''
      const pageId = readText(rawNode.page_id)
      const citationIds = readUniqueStrings(rawNode.citation_ids)
      let metric: ReadingGraphMetric | undefined
      if (isRecord(rawNode.metric)) {
        const value = readScalarText(rawNode.metric.value)
        if (value !== undefined) {
          const unit = readText(rawNode.metric.unit)
          const currency = readText(rawNode.metric.currency)
          const definition = readText(rawNode.metric.definition)
          const period = readText(rawNode.metric.period)
          metric = {
            value,
            ...(unit !== undefined ? { unit } : {}),
            ...(currency !== undefined ? { currency } : {}),
            ...(definition !== undefined ? { definition } : {}),
            ...(period !== undefined ? { period } : {}),
          }
        }
      }
      const entityObj = isRecord(rawNode.entity) ? rawNode.entity : undefined
      // 实体类型只认后端透传的页首登记字段 graph.nodes.entity_type，不回退 subtype/category/entity.*。
      const entityType = normalizeEntityTypeLabel(rawNode.entity_type)
      const description = readText(rawNode.description) ?? readText(entityObj?.description)
      nodes.push({
        id,
        kind,
        title,
        citation_ids: citationIds,
        ...(pageId !== undefined ? { page_id: pageId } : {}),
        ...(metric !== undefined ? { metric } : {}),
        ...(entityType !== undefined ? { entityType } : {}),
        ...(description !== undefined ? { description } : {}),
      })
    }
  }
  const edges: ReadingGraphEdge[] = []
  if (Array.isArray(raw.edges)) {
    for (const rawEdge of raw.edges) {
      if (!isRecord(rawEdge)) continue
      const source = readText(rawEdge.source)
      const target = readText(rawEdge.target)
      const label = readText(rawEdge.label)
      if (!source || !target || !label) continue
      const kind = (readText(rawEdge.kind) ?? '').toLowerCase()
      const id = readText(rawEdge.id)
      const pageId = readText(rawEdge.page_id)
      const citationIds = readUniqueStrings(rawEdge.citation_ids)
      const validFrom = readText(rawEdge.valid_from)
      const validTo = readText(rawEdge.valid_to)
      edges.push({
        kind,
        source,
        target,
        label,
        citation_ids: citationIds,
        ...(id !== undefined ? { id } : {}),
        ...(pageId !== undefined ? { page_id: pageId } : {}),
        ...(validFrom !== undefined ? { valid_from: validFrom } : {}),
        ...(validTo !== undefined ? { valid_to: validTo } : {}),
      })
    }
  }
  return { nodes, edges }
}

export async function fetchRunGraph(runId: string): Promise<ReadingGraphPayload | null> {
  try {
    const apiWithGraph = api as unknown as { graph?: (id: string) => Promise<unknown> }
    if (typeof apiWithGraph.graph === 'function') {
      return normalizeReadingGraph(await apiWithGraph.graph(runId))
    }
    if (typeof globalThis.fetch !== 'function') return null
    const response = await globalThis.fetch(`/api/v1/runs/${encodeURIComponent(runId)}/graph`, {
      headers: { accept: 'application/json' },
    })
    if (!response.ok) return null
    return normalizeReadingGraph(await response.json())
  } catch {
    return null
  }
}

function extractCitationDocId(citationId: string, docNames?: ReadonlyMap<string, string>): string | undefined {
  const trimmed = citationId.trim()
  if (!trimmed) return undefined
  if (docNames?.has(trimmed)) return trimmed
  const base = trimmed.split(/[#:/@]/)[0] ?? ''
  if (base && docNames?.has(base)) return base
  const chunkMatch = base.match(/^(.+?)-c\d+$/i)
  const chunkDoc = chunkMatch?.[1]
  if (chunkDoc) return chunkDoc
  if (base && base !== trimmed) return base
  return undefined
}

export function resolveCitationLabel(citationId: string, docNames: ReadonlyMap<string, string>): string | undefined {
  const direct = docNames.get(citationId)
  if (direct) return direct
  const prefix = extractCitationDocId(citationId, docNames)
  return prefix ? docNames.get(prefix) : undefined
}

const UNKNOWN_VALIDITY_START_RE = /^(?:未载明|未知|未明确|未约定|未提及|不详|待定|待确认|无|暂无|unknown|n\/a|none|null|-+|—+)$/i

export function formatValidityPeriod(validFrom?: string, validTo?: string): string {
  const from = validFrom?.trim() ?? ''
  const to = validTo?.trim() ?? ''
  const unknownStart = from.length > 0 && UNKNOWN_VALIDITY_START_RE.test(from)
  if (to.toLowerCase() === 'open') {
    if (unknownStart) return '起始日期未载明，未设截止日期'
    return from && from !== '未注明' ? `${from}起，未设截止日期` : '未设截止日期'
  }
  if (from && to) return unknownStart ? `起始日期未载明，至 ${to}` : `${from} 至 ${to}`
  if (from) return unknownStart ? '起始日期未载明' : `${from} 起`
  if (to) return `至 ${to}`
  return '未注明'
}

export function extractEntityTypeEvidence(_page: PageLink, graphNode?: ReadingGraphNode): EntityTypeEvidence {
  // 只认页首真实登记的 graph.nodes.entity_type，绝不从 description/snippet 正文提取或推测。
  const fromGraph = normalizeEntityTypeLabel(graphNode?.entityType)
  if (fromGraph) return { label: fromGraph, confirmed: true, tone: entityTypeTone(fromGraph) }
  return { label: '未分类', confirmed: false, tone: 'pending' }
}

export function buildMetricRows(
  pages: readonly PageLink[],
  graph: ReadingGraphPayload,
  resolveLink: (link: PageLink) => PageLink,
  directoryById: ReadonlyMap<string, PageLink>,
): { rows: MetricTableRow[]; unmatchedPages: PageLink[] } {
  const pageIndex = createKnowledgePageIndex(Array.from(directoryById.values()), resolveLink)
  const seenIds = new Set<string>()
  const matchedPageIds = new Set<string>()
  const rows: MetricTableRow[] = []
  for (const item of graph.nodes) {
    if (item.kind !== 'metric') continue
    if (seenIds.has(item.id)) continue
    seenIds.add(item.id)
    const rawPageId = item.page_id
    const rawLink = rawPageId ? directoryById.get(rawPageId) : undefined
    // 仅当目标页在同版目录有效（或目录未提供）时允许跳转，避免失效目标 ID 误跳。
    const pageId = rawLink ? rawPageId : (directoryById.size === 0 ? rawPageId : undefined)
    if (pageId) matchedPageIds.add(pageId)
    const pageLink = rawLink ? resolveLink(rawLink) : undefined
    const title = replaceKnowledgeLinksInText(resolveMetricTitle(item.title), pageIndex)
    const rawDef = item.metric?.definition
    const definition = rawDef !== undefined ? replaceKnowledgeLinksInText(rawDef, pageIndex) : undefined
    rows.push({
      id: item.id,
      title,
      value: formatReadingMetricValue(item.metric),
      period: item.metric?.period ?? '未注明',
      citationIds: item.citation_ids,
      ...(definition !== undefined ? { definition } : {}),
      ...(pageId !== undefined ? { pageId } : {}),
      ...(pageLink !== undefined ? { pageLink } : {}),
    })
  }
  const unmatchedPages = pages.filter(p => !matchedPageIds.has(p.page_id)).map(p => resolveLink(p))
  return { rows, unmatchedPages }
}

export function buildRelationRows(
  pages: readonly PageLink[],
  graph: ReadingGraphPayload,
  resolveLink: (link: PageLink) => PageLink,
  directoryById: ReadonlyMap<string, PageLink>,
): { rows: RelationTableRow[]; unmatchedPages: PageLink[] } {
  const pageIndex = createKnowledgePageIndex(Array.from(directoryById.values()), resolveLink)
  const nodeById = new Map<string, ReadingGraphNode>()
  for (const item of graph.nodes) nodeById.set(item.id, item)
  const seenEdgeIds = new Set<string>()
  const matchedPageIds = new Set<string>()
  const rows: RelationTableRow[] = []
  const resolveEndpoint = (endpointId: string): { title: string; pageId?: string; link?: PageLink } => {
    const graphNode = nodeById.get(endpointId)
    const candidatePageId = graphNode?.page_id ?? (directoryById.has(endpointId) ? endpointId : undefined)
    const rawLink = candidatePageId ? directoryById.get(candidatePageId) : undefined
    const indexedLookup = !rawLink ? pageIndex.resolve(graphNode?.page_id ?? endpointId) : null
    const verifiedPageId = rawLink
      ? candidatePageId
      : (indexedLookup?.status === 'found' ? indexedLookup.page.page_id : (directoryById.size === 0 ? candidatePageId : undefined))
    const link = rawLink ? resolveLink(rawLink) : (indexedLookup?.status === 'found' ? indexedLookup.page : undefined)
    const rawTitle = graphNode
      ? (graphNode.kind === 'metric'
        ? resolveMetricTitle(graphNode.title)
        : resolveNonMetricEndpointTitle(graphNode.title, link))
      : (link?.title ?? resolveUnknownEndpointTitle(endpointId))
    const title = replaceKnowledgeLinksInText(rawTitle, pageIndex)
    return {
      title,
      ...(verifiedPageId !== undefined ? { pageId: verifiedPageId } : {}),
      ...(link !== undefined ? { link } : {}),
    }
  }
  for (let index = 0; index < graph.edges.length; index += 1) {
    const edge = graph.edges[index]
    if (!edge || edge.kind !== 'relation') continue
    if (edge.id) {
      if (seenEdgeIds.has(edge.id)) continue
      seenEdgeIds.add(edge.id)
    }
    const source = resolveEndpoint(edge.source)
    const target = resolveEndpoint(edge.target)
    const rawPageId = edge.page_id
    const rawLink = rawPageId ? directoryById.get(rawPageId) : undefined
    const pageId = rawLink ? rawPageId : (directoryById.size === 0 ? rawPageId : undefined)
    if (pageId) matchedPageIds.add(pageId)
    const pageLink = rawLink ? resolveLink(rawLink) : undefined
    rows.push({
      key: edge.id ?? `${index}:${edge.source}:${edge.label}:${edge.target}`,
      ...(edge.id !== undefined ? { edgeId: edge.id } : {}),
      sourceTitle: source.title,
      ...(source.pageId !== undefined ? { sourcePageId: source.pageId } : {}),
      ...(source.link !== undefined ? { sourceLink: source.link } : {}),
      label: replaceKnowledgeLinksInText(edge.label, pageIndex),
      targetTitle: target.title,
      ...(target.pageId !== undefined ? { targetPageId: target.pageId } : {}),
      ...(target.link !== undefined ? { targetLink: target.link } : {}),
      validity: formatValidityPeriod(edge.valid_from, edge.valid_to),
      citationIds: edge.citation_ids,
      ...(pageId !== undefined ? { pageId } : {}),
      ...(pageLink !== undefined ? { pageLink } : {}),
    })
  }
  const unmatchedPages = pages.filter(p => !matchedPageIds.has(p.page_id)).map(p => resolveLink(p))
  return { rows, unmatchedPages }
}

export function buildEntityRows(
  pages: readonly PageLink[],
  graph: ReadingGraphPayload | null,
  resolveLink: (link: PageLink) => PageLink,
): EntityTableRow[] {
  const pageIndex = createKnowledgePageIndex(pages, resolveLink)
  const entityNodeByPageId = new Map<string, ReadingGraphNode>()
  const citationsByPageId = new Map<string, string[]>()
  if (graph) {
    for (const item of graph.nodes) {
      if (!item.page_id) continue
      if (item.kind !== 'metric') {
        const prev = entityNodeByPageId.get(item.page_id)
        if (
          !prev ||
          (prev.kind !== 'entity' && item.kind === 'entity') ||
          (prev.kind === item.kind && !prev.entityType && item.entityType)
        ) {
          entityNodeByPageId.set(item.page_id, item)
        }
      }
      if (item.citation_ids.length > 0) {
        const existing = citationsByPageId.get(item.page_id) ?? []
        const seen = new Set(existing)
        for (const cid of item.citation_ids) {
          if (!seen.has(cid)) {
            seen.add(cid)
            existing.push(cid)
          }
        }
        citationsByPageId.set(item.page_id, existing)
      }
    }
  }
  return pages.map(rawPage => {
    const page = resolveLink(rawPage)
    const graphNode = entityNodeByPageId.get(page.page_id)
    const typeInfo = extractEntityTypeEvidence(page, graphNode)
    const rawDesc = pageDescription(page) ?? graphNode?.description
    const description = rawDesc !== undefined ? replaceKnowledgeLinksInText(rawDesc, pageIndex) : undefined
    const citationIds = citationsByPageId.get(page.page_id) ?? []
    return {
      page,
      typeInfo,
      citationIds,
      ...(description !== undefined ? { description } : {}),
    }
  })
}

const stripInlineMarkdown = (raw: string): string =>
  raw
    .replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, '$1')
    .replace(/\[\[([^\]|\n]+)\|([^\]\n]+)\]\]/g, '$2')
    .replace(/\[\[([^\]\n]+)\]\]/g, '$1')
    .replace(ISSUE_INLINE_CODE_ID_RE, '')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/__([^_]+)__/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(DOC_FILE_PREFIX, '')
    .replace(/\s+/g, ' ')
    .trim()

const cleanIssueTitle = (raw: string): string => {
  const plain = stripInlineMarkdown(raw.replace(/^\s*(?:[-*+]\s+|#{1,6}\s+)/, ''))
  let text = plain
  for (let i = 0; i < 6; i += 1) {
    const next = text
      .replace(ISSUE_LEADING_NUM_RE, '')
      .replace(ISSUE_LEADING_BRACKET_ID_RE, '')
      .replace(ISSUE_LEADING_BARE_ID_RE, '')
      .replace(DOC_FILE_PREFIX, '')
      .replace(ISSUE_PROBLEM_PREFIX_RE, '')
      .replace(ISSUE_TRAILING_ID_RE, '').replace(/\s*[（(【\[]\s*(?:(?:[a-z]+_)?id|编号)\s*[:：]\s*[、，,；;\/\-—\s]*[）)】\]]\s*$/i, '')
      .trim()
    if (next === text) break
    text = next
  }
  return text || plain || '待核查事项'
}

export function parseBuildIssueCard(
  rawMarkdown: string,
  resolveTarget?: (target: string, label?: string) => PageLink | null,
  docNames?: ReadonlyMap<string, string> | ReadonlyMap<string, string | undefined> | Readonly<Record<string, string | undefined>>,
  resolveDisplayTarget?: (target: string, label?: string) => PageLink | null,
): ParsedBuildIssue {
  const relatedLinks: PageLink[] = []
  const seenPageIds = new Set<string>()
  const resolveDisplay = resolveDisplayTarget ?? resolveTarget
  const collectLink = (target: string, label?: string) => {
    if (!resolveTarget) return
    const resolved = resolveTarget(target, label)
    if (resolved && !seenPageIds.has(resolved.page_id)) {
      seenPageIds.add(resolved.page_id)
      relatedLinks.push(resolved)
    }
  }
  const mdLinkRe = /\[([^\]\n]+)\]\(([^)\s]+)\)/g
  let mdMatch = mdLinkRe.exec(rawMarkdown)
  while (mdMatch !== null) {
    const label = mdMatch[1]
    const target = mdMatch[2]
    if (label !== undefined && target !== undefined) collectLink(target, label)
    mdMatch = mdLinkRe.exec(rawMarkdown)
  }
  const wikiLinkRe = /(?:\[|［)\s*(?:\[|［)\s*([^\]］|｜\n]+?)(?:\s*(?:\||｜)\s*([^\]］\n]+?))?\s*(?:\]|］)\s*(?:\]|］)/g
  let wikiMatch = wikiLinkRe.exec(rawMarkdown)
  while (wikiMatch !== null) {
    const target = wikiMatch[1]
    const label = wikiMatch[2]
    if (target !== undefined) collectLink(target, label)
    wikiMatch = wikiLinkRe.exec(rawMarkdown)
  }
  let title = ''
  const fmMatch = /^\uFEFF?\s*---[ \t]*\r?\n(?:[\s\S]*?\r?\n)?---[ \t]*(?:\r?\n|$)/.exec(rawMarkdown)
  if (fmMatch) {
    return parseBuildIssueCard(rawMarkdown.slice(fmMatch[0].length), resolveTarget, docNames, resolveDisplayTarget)
  }
  // 严格信任唯一解析器的结果（含歧义拒绝返回的 null），严禁压空格后再次尝试精确命中绕开歧义。
  const resolveTargetStrict = (rawTarget: string, rawLabel?: string): PageLink | null => {
    if (!resolveTarget) return null
    const trimmed = rawTarget.trim()
    if (!trimmed) return null
    return resolveTarget(trimmed, rawLabel)
  }
  const resolveDisplayStrict = (rawTarget: string, rawLabel?: string): PageLink | null => {
    if (!resolveDisplay) return null
    const trimmed = rawTarget.trim()
    if (!trimmed) return null
    return resolveDisplay(trimmed, rawLabel)
  }
  const isInternalToken = (value: string): boolean => {
    const trimmed = value.trim()
    if (!trimmed) return true
    if (/[\u4e00-\u9fff]/.test(trimmed)) return false
    const half = toHalfwidthAscii(trimmed).trim()
    return /^[A-Za-z0-9_./:#\s-]+$/.test(half)
  }
  const ISSUE_TECH_FILE_PREFIX_RE = /^(?:(?:b|d|c|p|doc|batch|chunk|seg|part|file|item|src|raw)[-_]?\d+(?:[-_](?:c|p|s|chunk|seg|part)[-_]?\d+)*[-_]+|[0-9a-f]{8,}[-_]+|\d{10,}[-_]+)+/i
  const ISSUE_STACKED_EXT_RE = /(?:\.(?:md|markdown|txt|pdf|docx?|xlsx?|pptx?|csv|json|html?|rtf|odt|ods|odp))+$/i
  const ISSUE_GENERIC_REF_RE = /^(?:相关知识页|相关资料|原文片段|资料批次|核查指纹|核查依据)(?:[、，,；;和与及/\s]+(?:相关知识页|相关资料|原文片段|资料批次|核查指纹|核查依据))*$/
  const isDocNameMap = (
    value: ReadonlyMap<string, string> | ReadonlyMap<string, string | undefined> | Readonly<Record<string, string | undefined>>,
  ): value is ReadonlyMap<string, string> | ReadonlyMap<string, string | undefined> =>
    typeof (value as ReadonlyMap<string, string | undefined>).get === 'function'
  const cleanIssueDocName = (rawName: string): string => {
    const base = rawName.trim().replace(/^.*[\\/]/, '')
    if (!base) return ''
    const withoutExisting = base
      .replace(DOC_FILE_PREFIX, '')
      .replace(SECONDARY_DOC_FILE_PREFIX, '')
      .replace(STACKED_FILE_EXT, '')
      .trim()
    const cleaned = (withoutExisting || base)
      .replace(ISSUE_TECH_FILE_PREFIX_RE, '')
      .replace(ISSUE_STACKED_EXT_RE, '')
      .replace(/^[-_]+|[-_]+$/g, '')
      .trim()
    return cleaned || base.replace(ISSUE_STACKED_EXT_RE, '').trim()
  }
  const readRawDocName = (key: string): string | undefined => {
    if (!docNames || !key) return undefined
    if (isDocNameMap(docNames)) {
      return docNames.get(key) ?? docNames.get(key.toLowerCase()) ?? docNames.get(key.toUpperCase())
    }
    for (const candidate of [key, key.toLowerCase(), key.toUpperCase()]) {
      if (Object.prototype.hasOwnProperty.call(docNames, candidate)) {
        const hit = docNames[candidate]
        if (typeof hit === 'string' && hit.trim()) return hit
      }
    }
    return undefined
  }
  const lookupDocName = (docRef: string): string | null => {
    const trimmed = docRef.trim()
    if (!trimmed) return null
    const baseMatch = /^((?:doc|document)[-_ ]?\d+|d\d+)(?:[-_#:/](?:c|chunk|p|s)[-_]?\d+.*)?$/i.exec(trimmed)
    const baseId = baseMatch?.[1] ?? trimmed
    const raw = readRawDocName(trimmed) ?? (baseId !== trimmed ? readRawDocName(baseId) : undefined)
    if (!raw) return null
    const cleaned = cleanIssueDocName(raw)
    if (!cleaned || isInternalToken(cleaned)) return null
    return cleaned
  }
  const protectedIssueTitles = new Set<string>()
  const resolveIssueWikiLinks = (value: string, protectTitle?: (title: string) => string): string => {
    const withWiki = value.replace(
      /(?:\[|［)\s*(?:\[|［)\s*([^\]］|｜\n]+?)(?:\s*(?:\||｜)\s*([^\]］\n]+?))?\s*(?:\]|］)\s*(?:\]|］)/g,
      (_match: string, rawTarget: string, rawLabel?: string) => {
        const target = (rawTarget ?? '').trim()
        const label = (rawLabel ?? '').trim()
        const resolved = target ? resolveDisplayStrict(target, label || undefined) : null
        if (resolved?.title?.trim()) {
          const resolvedTitle = resolved.title.trim()
          return protectTitle && /[\u4e00-\u9fff]/.test(resolvedTitle) ? protectTitle(resolvedTitle) : resolvedTitle
        }
        const docName = target ? lookupDocName(toHalfwidthAscii(target).replace(/\s+/g, '')) : null
        if (docName) return docName
        if (label && isSafeChineseKnowledgeAlias(label, target)) return label
        if (target && isSafeChineseKnowledgeAlias(target)) return target
        return '相关知识页'
      },
    )
    return withWiki.replace(
      /(!?)\[([^\]]+)\]\(([^)]+)\)/g,
      (match: string, bang: string, rawLabel: string, rawTarget: string) => {
        if (bang === '!') return ''
        const label = (rawLabel ?? '').trim()
        const target = (rawTarget ?? '').trim()
        const resolved = target ? resolveDisplayStrict(target, label || undefined) : null
        if (resolved?.title?.trim()) return resolved.title.trim()
        const docName = target ? lookupDocName(toHalfwidthAscii(target).replace(/\s+/g, '')) : null
        if (docName) return docName
        if (label && isSafeChineseKnowledgeAlias(label, target)) return label
        return /^https?:\/\//i.test(target) ? match : '相关资料'
      },
    )
  }
  const sanitizeIssueDisplayText = (value: string): string => {
    let cleaned = value
    cleaned = cleaned.replace(
      /(?<![A-Za-z0-9_])(cit|citation|evidence|chunk|page|batch):([A-Za-z0-9_./:#-]+)/gi,
      (_match: string, rawScheme: string, rawRef: string) => {
        const scheme = rawScheme.toLowerCase()
        const ref = rawRef.trim()
        if (scheme === 'page') {
          const resolved = resolveDisplayStrict(ref)
          if (resolved?.title?.trim()) return resolved.title.trim()
          return '相关知识页'
        }
        if (scheme === 'batch') return '资料批次'
        const docName = lookupDocName(ref)
        if (docName) return docName
        const resolved = resolveDisplayStrict(ref)
        if (resolved?.title?.trim()) return resolved.title.trim()
        return scheme === 'chunk' ? '原文片段' : '相关资料'
      },
    )
    cleaned = cleaned.replace(
      /(?<![A-Za-z0-9_:/\\])(?:batches|raw|sources?|docs?|files?|uploads?|evidence|chunks?|pages?)(?:[/\\][^\s，,；;。、）)】\]"']+)+/gi,
      (rawPath: string) => {
        const normalized = rawPath.replace(/\\/g, '/')
        if (/^pages?\//i.test(normalized)) {
          const resolved = resolveDisplayStrict(normalized)
          if (resolved?.title?.trim()) return resolved.title.trim()
          return '相关知识页'
        }
        const segments = normalized.split('/').filter(Boolean)
        const last = segments[segments.length - 1] ?? ''
        const docIdInPath = /(?:^|[/\\_-])((?:doc|document)[-_]?\d+|d0\d{2,})(?:[-_#:/](?:c|chunk|p|s)\d+)?/i.exec(normalized)
        const cleanedFile = cleanIssueDocName(last)
        if (cleanedFile && !isInternalToken(cleanedFile)) return cleanedFile
        if (docIdInPath?.[1]) {
          const docName = lookupDocName(docIdInPath[1])
          if (docName) return docName
        }
        if (/^batches\//i.test(normalized)) return '资料批次'
        return '相关资料'
      },
    )
    cleaned = cleaned.replace(
      /(?<![A-Za-z0-9_:/\\])(?:(?:(?:b|d|c|doc|batch|chunk)[-_]?\d+(?:[-_](?:c|p|s)\d+)*[-_]+)+|[0-9a-f]{8,}[-_]+)[^\s/\\，,；;。、（）()【】\[\]"':：]+(?:\.(?:md|markdown|txt|pdf|docx?|xlsx?|pptx?|csv|json|html?|rtf|odt|ods|odp))+(?![A-Za-z0-9_])/gi,
      (rawFile: string) => {
        const cleanedFile = cleanIssueDocName(rawFile)
        if (cleanedFile && !isInternalToken(cleanedFile)) return cleanedFile
        const docIdMatch = /^((?:doc|document)[-_]?\d+|d0\d{2,})(?:[-_.]|$)/i.exec(rawFile)
        if (docIdMatch?.[1]) {
          const docName = lookupDocName(docIdMatch[1])
          if (docName) return docName
        }
        return '相关资料'
      },
    )
    cleaned = cleaned.replace(
      /(?<![A-Za-z0-9_:/\\])([A-Za-z0-9][A-Za-z0-9_-]*(?:\.(?:md|markdown|txt|pdf|docx?|xlsx?|pptx?|csv|json|html?|rtf|odt|ods|odp))+)(?![A-Za-z0-9_])/gi,
      (rawFile: string) => {
        const resolved = resolveDisplayStrict(rawFile)
        if (resolved?.title?.trim()) return resolved.title.trim()
        const docIdMatch = /^((?:doc|document)[-_]?\d+|d0\d{2,})(?:[-_.]|$)/i.exec(rawFile)
        if (docIdMatch?.[1]) {
          const docName = lookupDocName(docIdMatch[1])
          if (docName) return docName
        }
        const cleanedFile = cleanIssueDocName(rawFile)
        if (cleanedFile && !isInternalToken(cleanedFile)) return cleanedFile
        return '相关资料'
      },
    )
    cleaned = cleaned.replace(
      /(?<=[\u4e00-\u9fff）)】\]])(?:\.(?:md|markdown|txt|pdf|docx?|xlsx?|pptx?|csv|json|html?|rtf|odt|ods|odp))+(?![A-Za-z0-9_])/gi,
      '',
    )
    cleaned = cleaned.replace(
      /[（(【\[]\s*(?:(?:sha(?:256|1|512)|md5|hash|digest|etag|commit|rev)\s*[:=#-]\s*[0-9a-f]{8,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{12,}|(?:Q|ISS|ISSUE|GAP|CHK|EV)[-_]\d{2,}|#?c0\d{2,}|chunk[-_ ]?\d+)\s*[）)】\]]/gi,
      '',
    )
    cleaned = cleaned.replace(
      /(?<![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_:/\\-])[A-Za-zＡ-Ｚａ-ｚ][A-Za-z0-9Ａ-Ｚａ-ｚ０-９]*(?:\s*[-_－＿]\s*[A-Za-z0-9Ａ-Ｚａ-ｚ０-９]+)+(?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_:/\\-])/g,
      (slug: string) => {
        const resolved = resolveDisplayStrict(slug)
        if (resolved?.title?.trim()) return resolved.title.trim()
        const normalizedSlug = toHalfwidthAscii(slug).replace(/\s*([-_])\s*/g, '$1')
        const docName = lookupDocName(normalizedSlug)
        if (docName) return docName
        if (/^(?:(?:doc|document)[-_]?\d+|d\d+)[-_](?:c|chunk|p|s)\d+$/i.test(normalizedSlug)) return normalizedSlug
        if (/[-_](?:d0\d{2,}|b0\d{2,}|c0\d{2,})$/i.test(normalizedSlug)) return '相关知识页'
        return slug
      },
    )
    cleaned = cleaned.replace(
      /(?<![A-Za-z0-9_])((?:doc|document)[-_ ]?\d+|d0\d{2,}|d\d{3,}|d\d+(?=[-_#:/](?:c|chunk|p|s)[-_]?\d+))(?:[-_#:/](?:c|chunk|p|s)[-_]?\d+(?:[-~](?:c|chunk|p|s)?\d+)?)?(?![A-Za-z0-9_])/gi,
      (fullMatch: string, baseDocId: string) => {
        if (/^D[1-9]\d+$/.test(fullMatch)) {
          const known = lookupDocName(fullMatch)
          return known ?? fullMatch
        }
        const docName = lookupDocName(fullMatch) ?? lookupDocName(baseDocId)
        if (docName) return docName
        return '相关资料'
      },
    )
    return cleaned
      .replace(/(?:资料)?批次\s*[:：]?\s*(?:batch[-_ ]?\d+|b0\d{2,})(?![A-Za-z0-9_])/gi, '资料批次')
      .replace(/(?<![A-Za-z0-9_])(?:batch[-_ ]?\d+|b0\d{2,})\s*(?:资料)?批次/gi, '资料批次')
      .replace(/(?<![A-Za-z0-9_])batches(?![A-Za-z0-9_])/gi, '资料批次')
      .replace(/(?<![A-Za-z0-9_])(?:batch[-_ ]?\d+|b0\d{2,})(?![A-Za-z0-9_])/gi, '资料批次')
      .replace(/(?:原文|资料)?片段\s*[:：]?\s*(?:chunk[-_ ]?\d+|seg[-_ ]?\d+|#?c0\d{2,})(?![A-Za-z0-9_])/gi, '原文片段')
      .replace(/(?<![A-Za-z0-9_])(?:chunk[-_ ]?\d+|seg[-_ ]?\d+|#?c0\d{2,})\s*(?:原文|资料)?片段/gi, '原文片段')
      .replace(/(?<![A-Za-z0-9_])(?:chunk[-_ ]?\d+|seg[-_ ]?\d+|#c\d+|c0\d{2,})(?![A-Za-z0-9_])/gi, '原文片段')
      .replace(/(?<![A-Za-z0-9_])(?:sha(?:256|1|512)|md5|hash|digest|etag|commit|rev)\s*[:=#-]\s*[0-9a-f]{8,}(?![A-Za-z0-9_])/gi, '核查指纹')
      .replace(/(?<![A-Za-z0-9_])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![A-Za-z0-9_])/gi, '核查指纹')
      .replace(/(?<![A-Za-z0-9_])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{12,}(?![A-Za-z0-9_])/gi, '核查指纹')
      .replace(/(?<![A-Za-z0-9_])(?:Q|ISS|ISSUE|GAP|CHK|EV)[-_]\d{2,}(?![A-Za-z0-9_])/gi, '')
      .replace(/资料批次\s*[（(【\[]\s*资料批次\s*[）)】\]]/g, '资料批次')
      .replace(/资料批次(?:\s*资料批次)+/g, '资料批次')
      .replace(/原文片段\s*[（(【\[]\s*原文片段\s*[）)】\]]/g, '原文片段')
      .replace(/(?:校验|核查)?指纹\s*[:：]?\s*核查指纹/g, '核查指纹')
  }
  const finalizeIssueTitle = (rawTitle: string): string => {
    const withoutMarkers = rawTitle.replace(/^\s*(?:[-*+]\s+|#{1,6}\s+)/, '')
    let text = cleanIssueTitle(formatIssueText(withoutMarkers))
    const cleanSeeTail = (prefix: string, rawTail: string, wrapped: boolean): string => {
      const cleanPrefix = prefix.replace(/[，,；;：:、—\-\s]+$/, '').trim()
      if (!cleanPrefix) return text
      const tail = rawTail
        .replace(/(?:^|[、，,；;和与及/\s]+)(?:相关知识页|相关资料|原文片段|资料批次|核查指纹|核查依据)(?=$|[、，,；;和与及/\s]+)/g, '')
        .replace(/^[、，,；;：:和与及/\s]+|[、，,；;：:和与及/\s]+$/g, '')
        .trim()
      if (!tail || ISSUE_GENERIC_REF_RE.test(tail)) return cleanPrefix
      return wrapped ? `${cleanPrefix}（见 ${tail}）` : `${cleanPrefix}，见 ${tail}`
    }
    const parenSeeMatch = /^([\s\S]*?)[（(【\[]\s*(?:详|参)?见\s*[:：]?\s*([^）)】\]]*)\s*[）)】\]]\s*[。；;，,、]*$/.exec(text)
    if (parenSeeMatch) {
      text = cleanSeeTail(parenSeeMatch[1] ?? '', parenSeeMatch[2] ?? '', true)
    } else {
      const trailingSeeMatch = /^([\s\S]*?)(?:[，,；;：:、—\-]+\s*(?:详|参)?见\s*[:：]?\s*|(?:(?<=[？?])\s*|\s+)(?:(?:详|参)见\s*[:：]?\s*|见(?:\s+[:：]?|\s*[:：]\s*|(?=[《「『])|$)))([^\n]*?)\s*[。；;，,、]*$/.exec(text)
      if (trailingSeeMatch) {
        text = cleanSeeTail(trailingSeeMatch[1] ?? '', trailingSeeMatch[2] ?? '', false)
      }
    }
    text = text
      .replace(/[（(【\[]\s*(?:详|参)?见\s*[:：]?\s*[）)】\]]\s*$/g, '')
      .replace(/(?:[，,；;：:、—\-]+\s*(?:详|参)?见|\s+(?:详|参)?见)\s*[:：]?\s*$/g, '')
      .replace(/[，,；;：:、\s]+$/, '')
      .trim()
    return text || '待核查事项'
  }
  const formatIssueText = (value: string): string => {
    const protectedSegments: string[] = []
    const protectTitle = (resolvedTitle: string): string => {
      protectedIssueTitles.add(resolvedTitle)
      const token = `\uE000${protectedSegments.length}\uE001`
      protectedSegments.push(resolvedTitle)
      return token
    }
    let preResolved = resolveIssueWikiLinks(value, protectTitle)
    if (protectedIssueTitles.size > 0) {
      const orderedTitles = Array.from(protectedIssueTitles).sort((a, b) => b.length - a.length)
      for (const knownTitle of orderedTitles) {
        if (preResolved.includes(knownTitle)) {
          preResolved = preResolved.split(knownTitle).join(protectTitle(knownTitle))
        }
      }
    }
    const withWikiResolved = preResolved.replace(/\[\[([^\]|]+?)(?:\|([^\]]+?))?\]\]/g, (_match: string, rawTarget: string, rawLabel?: string) => {
      const target = (rawTarget ?? '').trim()
      const label = (rawLabel ?? '').trim()
      const resolved = target ? resolveDisplayStrict(target, label || undefined) : null
      if (resolved?.title?.trim()) {
        const resolvedTitle = resolved.title.trim()
        return /[\u4e00-\u9fff]/.test(resolvedTitle) ? protectTitle(resolvedTitle) : resolvedTitle
      }
      if (label && isSafeChineseKnowledgeAlias(label, target)) return label
      return ''
    })
    const withLinksResolved = withWikiResolved.replace(/(!?)\[([^\]]+)\]\(([^)]+)\)/g, (match: string, bang: string, rawLabel: string, rawTarget: string) => {
      if (bang === '!') return ''
      const label = (rawLabel ?? '').trim()
      const target = (rawTarget ?? '').trim()
      const resolved = target ? resolveDisplayStrict(target, label || undefined) : null
      if (resolved?.title?.trim()) return resolved.title.trim()
      if (label && isSafeChineseKnowledgeAlias(label, target)) return label
      return /^https?:\/\//i.test(target) ? match : ''
    })
    return sanitizeIssueDisplayText(stripInlineMarkdown(withLinksResolved))
      .replace(/[（(【\[]\s*[）)】\]]/g, '')
      .replace(/[、，,；;]\s*([、，,；;])/g, '$1')
      .replace(/\s{2,}/g, ' ')
      .replace(/^[、，,；;\s]+|[、，,；;\s]+$/g, '')
      .replace(/\uE000(\d+)\uE001/g, (_match: string, idx: string) => protectedSegments[Number(idx)] ?? '')
      .trim()
  }
  if (resolveTarget) {
    const verifiedLinks: PageLink[] = []
    const verifiedIds = new Set<string>()
    const addVerified = (target: string, label?: string) => {
      const t = target.trim()
      if (!t) return
      const resolved = resolveTargetStrict(t, label?.trim() || undefined)
      if (!resolved || verifiedIds.has(resolved.page_id)) return
      verifiedIds.add(resolved.page_id)
      verifiedLinks.push(resolved)
    }
    const mdLinkRe = /(!?)\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g
    let mdMatch = mdLinkRe.exec(rawMarkdown)
    while (mdMatch !== null) {
      if (mdMatch[1] !== '!' && mdMatch[3] !== undefined) {
        addVerified(mdMatch[3], mdMatch[2])
      }
      mdMatch = mdLinkRe.exec(rawMarkdown)
    }
    const wikiRe = /(?:\[|［)\s*(?:\[|［)\s*([^\]］|｜\n]+?)(?:\s*(?:\||｜)\s*([^\]］\n]+?))?\s*(?:\]|］)\s*(?:\]|］)/g
    let wMatch = wikiRe.exec(rawMarkdown)
    while (wMatch !== null) {
      if (wMatch[1] !== undefined) {
        addVerified(wMatch[1], wMatch[2])
      }
      wMatch = wikiRe.exec(rawMarkdown)
    }
    // 同步收集标题/正文中全角、半角或带空格的裸内部页名，仅按有效唯一页 ID 命中。
    const bareSlugRe = /(?<![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_:/\\-])[A-Za-zＡ-Ｚａ-ｚ][A-Za-z0-9Ａ-Ｚａ-ｚ０-９]*(?:\s*[-_－＿]\s*[A-Za-z0-9Ａ-Ｚａ-ｚ０-９]+)+(?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_:/\\-])/g
    let bMatch = bareSlugRe.exec(rawMarkdown)
    while (bMatch !== null) {
      if (bMatch[0]) addVerified(bMatch[0])
      bMatch = bareSlugRe.exec(rawMarkdown)
    }
    relatedLinks.splice(0, relatedLinks.length, ...verifiedLinks)
  }
  const isNonePlaceholder = (value: string): boolean =>
    /^(?:无|暂无|无需补充|无须补充|没有|无缺口|已齐备|已补齐|不需要|none|n\/a|null|—|-+)(?:[（(][^）)]*[）)])?$/i.test(value.trim())
  let structuredH2Title = ''
  let structuredH1Title = ''
  let structuredFallbackTitle = ''
  let hasBackendIssueFields = false
  let statusLabel = ''
  let isResolved = false
  const statusReasonParts: string[] = []
  const postGapParts: string[] = []
  const pendingGapParts: string[] = []
  let activeField: 'tech' | 'status' | 'postGap' | 'pending' | null = null
  for (const rawLine of rawMarkdown.split(/\r?\n/)) {
    const trimmed = rawLine.trim()
    if (!trimmed || /^---+$/.test(trimmed)) continue
    const h2Match = /^##\s+(.+)$/.exec(trimmed)
    if (h2Match) {
      if (!structuredH2Title) structuredH2Title = cleanIssueTitle(formatIssueText(h2Match[1] ?? ''))
      activeField = null
      continue
    }
    const h1Match = /^#\s+(.+)$/.exec(trimmed)
    if (h1Match) {
      if (!structuredH1Title) structuredH1Title = cleanIssueTitle(formatIssueText(h1Match[1] ?? ''))
      activeField = null
      continue
    }
    const isBullet = /^[-*+]\s+/.test(trimmed)
    const itemText = trimmed
      .replace(/^[-*+]\s+/, '')
      .replace(/^(?:\*\*|__)([^*_]+?)(?:\*\*|__)/, '$1')
      .trim()
    if (
      /^疑问编号(?:\s*[:：]|\s|$)/.test(itemText)
      || /^发现于(?:提取|核查|提取\/核查|核查\/提取)?(?:阶段|环节)?(?:\s*[:：,，]|（|\(|\s|$)/.test(itemText)
      || /^发现证据(?:\s*[:：]|\s|$)/.test(itemText)
      || /^查证依据(?:\s*[:：]|\s|$)/.test(itemText)
      || /^处置时实际回查(?:\s*[:：]|\s|$)/.test(itemText)
    ) {
      hasBackendIssueFields = true
      activeField = 'tech'
      continue
    }
    const postGapMatch = /^处置后仍待补齐(?:\s*[:：]\s*(.*))?$/.exec(itemText)
    if (postGapMatch) {
      hasBackendIssueFields = true
      activeField = 'postGap'
      const body = formatIssueText(postGapMatch[1] ?? '')
      if (body && !isNonePlaceholder(body)) postGapParts.push(body)
      continue
    }
    const pendingMatch = /^(?:待核事项|待补材料)(?:\s*[:：]\s*(.*))?$/.exec(itemText)
    if (pendingMatch) {
      hasBackendIssueFields = true
      activeField = 'pending'
      const body = formatIssueText(pendingMatch[1] ?? '')
      if (body && !isNonePlaceholder(body)) pendingGapParts.push(body)
      continue
    }
    const statusMatch = /^(?:(?:当前状态|状态|核查状态|处理状态)\s*[:：]\s*)?(当前材料不足|待复核|未处理|已解决)(?:\s*[:：\-—–,，;；]\s*(.*)|\s*[（(]([^）)]+)[）)]\s*|\s*(.+))?$/.exec(itemText)
    if (statusMatch) {
      hasBackendIssueFields = true
      activeField = 'status'
      const matchedStatus = statusMatch[1] ?? ''
      if (matchedStatus) {
        statusLabel = matchedStatus
        if (matchedStatus === '已解决') isResolved = true
      }
      const rawReason = statusMatch[2] ?? statusMatch[3] ?? statusMatch[4] ?? ''
      const cleanedReason = formatIssueText(rawReason)
      if (cleanedReason && !isNonePlaceholder(cleanedReason)) statusReasonParts.push(cleanedReason)
      continue
    }
    if (hasBackendIssueFields) {
      if (activeField === 'tech') continue
      const cont = formatIssueText(itemText)
      if (!cont || isNonePlaceholder(cont)) continue
      if (activeField === 'status') statusReasonParts.push(cont)
      else if (activeField === 'postGap') postGapParts.push(cont)
      else if (activeField === 'pending') pendingGapParts.push(cont)
      continue
    }
    if (!isBullet && !structuredFallbackTitle && !structuredH2Title) {
      structuredFallbackTitle = cleanIssueTitle(formatIssueText(trimmed))
    }
  }
  if (hasBackendIssueFields) {
    const resolvedTitle = finalizeIssueTitle(structuredH2Title || structuredH1Title || structuredFallbackTitle || rawMarkdown)
    const resolvedFound = formatIssueText((statusReasonParts.length > 0 ? statusReasonParts : (statusLabel ? [statusLabel] : [])).join('；'))
    const resolvedMissing = (
      postGapParts.length > 0
        ? postGapParts
        : (!isResolved ? pendingGapParts : [])
    ).join('；').trim()
    return {
      title: resolvedTitle,
      relatedLinks,
      ...(resolvedFound.length > 0 ? { found: resolvedFound } : {}),
      ...(formatIssueText(resolvedMissing).length > 0 ? { missing: formatIssueText(resolvedMissing) } : {}),
    }
  }
  const foundParts: string[] = []
  const missingParts: string[] = []
  const extraParts: string[] = []
  let section: 'found' | 'missing' | 'related' | null = null
  for (const rawLine of rawMarkdown.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line || /^---+$/.test(line) || ISSUE_META_LINE_RE.test(line)) continue
    const foundMatch = ISSUE_FOUND_RE.exec(line)
    if (foundMatch && (/(?:[:：]|^#{1,6}\s)/.test(line) || foundMatch[1] === '')) {
      section = 'found'
      const body = formatIssueText(foundMatch[1] ?? '')
      if (body) foundParts.push(body)
      continue
    }
    const missingMatch = ISSUE_MISSING_RE.exec(line)
    if (missingMatch && (/(?:[:：]|^#{1,6}\s)/.test(line) || missingMatch[1] === '')) {
      section = 'missing'
      const body = formatIssueText(missingMatch[1] ?? '')
      if (body) missingParts.push(body)
      continue
    }
    const relatedMatch = ISSUE_RELATED_RE.exec(line)
    if (relatedMatch && (/(?:[:：]|^#{1,6}\s)/.test(line) || relatedMatch[1] === '')) {
      section = 'related'
      continue
    }
    if (!title) {
      title = finalizeIssueTitle(line)
      continue
    }
    const cleaned = formatIssueText(line.replace(/^[-*+]\s+/, ''))
    if (!cleaned) continue
    if (section === 'found') foundParts.push(cleaned)
    else if (section === 'missing') missingParts.push(cleaned)
    else if (section !== 'related') extraParts.push(cleaned)
  }
  const found = (foundParts.length > 0 ? foundParts : extraParts).join('；').trim()
  const missing = missingParts.join('；').trim()
  return {
    title: title || finalizeIssueTitle(rawMarkdown),
    relatedLinks,
    ...(found.length > 0 ? { found } : {}),
    ...(missing.length > 0 ? { missing } : {}),
  }
}

export function renderSourceCell(
  citationIds: readonly string[],
  callbacks: V2TableCallbacks,
  fallbackPageId?: string,
): HTMLElement {
  if (citationIds.length > 0) {
    const uniqueCitations = Array.from(new Set(citationIds.filter(Boolean)))
    if (uniqueCitations.length === 0) {
      return fallbackPageId
        ? node('div', 'v2-cell v2-cell-source', button('查看原页', () => callbacks.openPage(fallbackPageId), 'v2-source-btn is-fallback'))
        : node('div', 'v2-cell v2-cell-source', node('span', 'v2-muted', '—'))
    }
    const docKeys = new Set(
      uniqueCitations.map(id => {
        const docId = extractCitationDocId(id, callbacks.docNames)
        return docId ? `doc:${docId}` : `cite:${id}`
      }),
    )
    const sourceCount = docKeys.size
    const btn = button(`${sourceCount} 份来源`, () => callbacks.openCitations(uniqueCitations), 'v2-source-btn')
    const names = citationIds
      .map(id => resolveCitationLabel(id, callbacks.docNames))
      .filter((name): name is string => Boolean(name))
    btn.title = names.length > 0 ? Array.from(new Set(names)).join('、') : `${sourceCount} 份原始文档来源`
    return node('div', 'v2-cell v2-cell-source', btn)
  }
  if (fallbackPageId) {
    const btn = button('查看原页', () => callbacks.openPage(fallbackPageId), 'v2-source-btn is-fallback')
    return node('div', 'v2-cell v2-cell-source', btn)
  }
  return node('div', 'v2-cell v2-cell-source', node('span', 'v2-muted', '—'))
}

export function renderMetricTable(rows: readonly MetricTableRow[], callbacks: V2TableCallbacks): HTMLElement {
  const head = node(
    'div',
    'v2-table-head',
    node('span', 'v2-col-head', '指标名称与口径'),
    node('span', 'v2-col-head', '指标值'),
    node('span', 'v2-col-head', '适用期间'),
    node('span', 'v2-col-head', '原始文档'),
    node('span', 'v2-col-head', '查看'),
  )
  const body = rows.map(row => {
    const pageId = row.pageId
    const titleEl = pageId
      ? (() => {
        const btn = button(row.title, () => callbacks.openPage(pageId), 'v2-cell-link v2-metric-title')
        btn.title = row.title
        if (row.pageLink && callbacks.bindPreview) callbacks.bindPreview(btn, row.pageLink)
        return btn
      })()
      : node('strong', 'v2-metric-title', row.title)
    const nameCell = node(
      'div',
      'v2-cell v2-cell-metric-name',
      titleEl,
      row.definition ? node('small', 'v2-metric-def', formatMetricRowDefinitionText(row.definition)) : false,
    )
    const valueCell = node('div', 'v2-cell v2-cell-metric-value', node('strong', 'v2-metric-value', row.value))
    const periodCell = node('div', 'v2-cell v2-cell-period', node('span', 'v2-metric-period', row.period))
    const sourceCell = renderSourceCell(row.citationIds, callbacks)
    const actionEl = pageId
      ? (() => {
        const btn = button('查看详情', () => callbacks.openPage(pageId), 'v2-action-btn')
        btn.setAttribute('aria-label', `查看指标详情：${row.title}`)
        return btn
      })()
      : node('span', 'v2-muted', '—')
    const actionCell = node('div', 'v2-cell v2-cell-action', actionEl)
    const focusMetric = callbacks.focusMetric
    const metricActionCell = focusMetric && row.id
      ? (() => {
        const btn = button('看图谱', () => focusMetric(row.id), 'v2-action-btn')
        btn.setAttribute('aria-label', `在图谱中查看指标：${row.title}`)
        return node('div', 'v2-cell v2-cell-action', btn)
      })()
      : actionCell
    return node('div', 'v2-table-row', nameCell, valueCell, periodCell, sourceCell, metricActionCell)
  })
  return node('section', 'v2-table-card v2-table-metric', head, ...body)
}

const LEADING_DOC_ID_PREFIX_RE = /^((?:doc|document)[-_]?\d+|d\d+)\s+(.+)$/i

function cleanRegisteredChineseDocName(rawName: string, docId: string): string | undefined {
  const base = rawName.trim().replace(/^.*[\\/]/, '').trim()
  if (!base) return undefined
  const escapedDocId = docId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const stripped = base
    .replace(DOC_FILE_PREFIX, '')
    .replace(SECONDARY_DOC_FILE_PREFIX, '')
    .replace(new RegExp(`^${escapedDocId}(?:[-_\\s]+)`, 'i'), '')
    .replace(STACKED_FILE_EXT, '')
    .trim()
  if (!stripped || !/[\u4e00-\u9fff]/.test(stripped)) return undefined
  return stripped
}

/**
 * 仅对可确认“前置内部文档编号 + 空格”的文档页标题展示已登记可读中文名；
 * 不修改原始页面对象与链接身份，且不误删正常名称中的编号。
 */
export function formatReadableEntityTitle(
  rawTitle: string,
  docNames?: ReadonlyMap<string, string>,
  pageId?: string,
): string {
  const trimmed = rawTitle.trim()
  if (!trimmed || !docNames || docNames.size === 0) return rawTitle
  const match = LEADING_DOC_ID_PREFIX_RE.exec(trimmed)
  if (!match || !match[1] || !match[2]) return rawTitle
  const docId = match[1]
  const remainder = match[2].trim()
  const registeredRaw =
    docNames.get(docId) ?? docNames.get(docId.toLowerCase()) ?? docNames.get(docId.toUpperCase())
  if (!registeredRaw) return rawTitle
  const readableName = cleanRegisteredChineseDocName(registeredRaw, docId)
  if (!readableName) return rawTitle
  const cleanRemainder = remainder
    .replace(DOC_FILE_PREFIX, '')
    .replace(SECONDARY_DOC_FILE_PREFIX, '')
    .replace(STACKED_FILE_EXT, '')
    .trim()
  const escapedDocId = docId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const pageMatchesDocId = Boolean(
    pageId && new RegExp(`(?:^|[-_:/])(?:doc|document)?[-_]?${escapedDocId}(?:$|[-_:/])`, 'i').test(pageId.trim()),
  )
  const remainderMatchesDocName =
    cleanRemainder === readableName ||
    cleanRemainder.replace(/\s+/g, '') === readableName.replace(/\s+/g, '') ||
    (cleanRemainder.length >= 2 && (readableName.startsWith(cleanRemainder) || cleanRemainder.startsWith(readableName)))
  if (!pageMatchesDocId && !remainderMatchesDocName) return rawTitle
  return readableName
}

function splitValidityLines(validity: string): string[] {
  const trimmed = validity.trim()
  if (!trimmed) return ['未注明']
  const formatStartLine = (rawStart: string): string => {
    const clean = rawStart.trim().replace(/\s*起$/, '').trim()
    if (!clean || clean === '未注明' || UNKNOWN_VALIDITY_START_RE.test(clean)) return '起始日期未载明'
    if (clean === '起始日期未载明') return clean
    return `${clean} 起`
  }
  const rangeMatch = /^(.+?)\s+至\s+(.+)$/.exec(trimmed)
  if (rangeMatch && rangeMatch[1] && rangeMatch[2]) {
    const end = rangeMatch[2].trim()
    return [formatStartLine(rangeMatch[1]), end.startsWith('至') ? end : `至 ${end}`]
  }
  const openMatch = /^(.+?)(?:起)?[，,]\s*((?:未设截止|至\s*).+)$/.exec(trimmed)
  if (openMatch && openMatch[1] && openMatch[2]) {
    return [formatStartLine(openMatch[1]), openMatch[2].trim()]
  }
  const singleStartMatch = /^(.+?)\s*起$/.exec(trimmed)
  if (singleStartMatch && singleStartMatch[1]) {
    return [formatStartLine(singleStartMatch[1])]
  }
  if (UNKNOWN_VALIDITY_START_RE.test(trimmed)) return ['起始日期未载明']
  return [trimmed]
}

export function renderRelationTable(rows: readonly RelationTableRow[], callbacks: V2TableCallbacks): HTMLElement {
  const head = node(
    'div',
    'v2-table-head',
    node('span', 'v2-col-head', '主体'),
    node('span', 'v2-col-head', '关系'),
    node('span', 'v2-col-head', '对象'),
    node('span', 'v2-col-head', '有效期'),
    node('span', 'v2-col-head', '原始文档'),
  )
  const renderNodeEndpoint = (title: string, pageId?: string, link?: PageLink): HTMLElement => {
    const displayTitle = formatReadableEntityTitle(title, callbacks.docNames, pageId)
    if (pageId) {
      const btn = button(displayTitle, () => callbacks.openPage(pageId), 'v2-cell-link v2-rel-node')
      btn.title = displayTitle
      if (link && callbacks.bindPreview) callbacks.bindPreview(btn, link)
      return btn
    }
    const span = node('span', 'v2-rel-node', displayTitle)
    span.title = displayTitle
    return span
  }
  const body = rows.map(row => {
    const displaySourceTitle = formatReadableEntityTitle(row.sourceTitle, callbacks.docNames, row.sourcePageId)
    const displayTargetTitle = formatReadableEntityTitle(row.targetTitle, callbacks.docNames, row.targetPageId)
    const sourceCell = node('div', 'v2-cell v2-cell-subject', renderNodeEndpoint(row.sourceTitle, row.sourcePageId, row.sourceLink))
    const relPill = row.pageId
      ? (() => {
        const pid = row.pageId
        const btn = button(row.label, () => callbacks.openPage(pid), 'v2-rel-pill')
        btn.title = row.label
        btn.setAttribute('aria-label', `查看关系详情：${row.label}`)
        return btn
      })()
      : (() => {
        const span = node('span', 'v2-rel-pill', row.label)
        span.title = row.label
        return span
      })()
    const relCell = node(
      'div',
      'v2-cell v2-rel-cell',
      relPill,
      node('span', 'v2-rel-arrow', '→'),
    )
    const targetCell = node('div', 'v2-cell v2-cell-object', renderNodeEndpoint(row.targetTitle, row.targetPageId, row.targetLink))
    const validityEl = node(
      'div',
      'v2-rel-validity',
      ...splitValidityLines(row.validity).map(line => node('span', 'v2-rel-validity-line', line)),
    )
    validityEl.title = row.validity
    const validityCell = node('div', 'v2-cell v2-cell-validity', validityEl)
    const sourceDocCell = renderSourceCell(row.citationIds, callbacks, row.pageId)
    const focusRecord = callbacks.focusRecord
    // 关系看图谱严格使用原始 edge.id，置于原始文档列来源按钮下方且不增列；缺失时不猜测构造。
    if (focusRecord && row.edgeId) {
      const edgeId = row.edgeId
      const btn = button('看图谱', () => focusRecord({ kind: 'relation', edgeId }), 'v2-action-btn v2-rel-graph-btn')
      btn.setAttribute('aria-label', `在图谱中查看关系：${displaySourceTitle} ${row.label} ${displayTargetTitle}`)
      sourceDocCell.append(btn)
    } else if (!focusRecord && row.pageId && row.citationIds.length > 0) {
      const pid = row.pageId
      const btn = button('查看详情', () => callbacks.openPage(pid), 'v2-action-btn')
      btn.setAttribute('aria-label', `查看关系详情：${row.label}`)
      sourceDocCell.append(btn)
    }
    return node('div', 'v2-table-row', sourceCell, relCell, targetCell, validityCell, sourceDocCell)
  })
  return node('section', 'v2-table-card v2-table-relation', head, ...body)
}

export function renderEntityTable(rows: readonly EntityTableRow[], callbacks: V2TableCallbacks): HTMLElement {
  const head = node(
    'div',
    'v2-table-head',
    node('span', 'v2-col-head', '类型'),
    node('span', 'v2-col-head', '实体名称与简介'),
    node('span', 'v2-col-head', '原始文档'),
    node('span', 'v2-col-head', '操作'),
  )
  const body = rows.map(row => {
    const badge = node('span', `v2-type-badge v2-tone-${row.typeInfo.tone}`, row.typeInfo.label)
    badge.setAttribute('data-confirmed', row.typeInfo.confirmed ? 'true' : 'false')
    const typeCell = node('div', 'v2-cell v2-cell-type', badge)
    const displayTitle = formatReadableEntityTitle(row.page.title, callbacks.docNames, row.page.page_id)
    const titleBtn = button(displayTitle, () => callbacks.openPage(row.page.page_id), 'v2-cell-link v2-entity-title')
    titleBtn.title = displayTitle
    if (callbacks.bindPreview && (displayTitle.length > 40 || (row.description?.length ?? 0) > 85)) {
      callbacks.bindPreview(titleBtn, row.page)
    }
    const infoCell = node(
      'div',
      'v2-cell v2-cell-entity-info',
      titleBtn,
      row.description ? node('small', 'v2-entity-desc', formatEntityRowDescriptionText(row.description)) : false,
    )
    const sourceCell = renderSourceCell(row.citationIds, callbacks)
    const actionItems: HTMLElement[] = []
    const focusRecord = callbacks.focusRecord
    const entityPageId = row.page.page_id.trim()
    if (focusRecord && entityPageId) {
      const graphBtn = button('看图谱', () => focusRecord({ kind: 'entity', pageId: entityPageId }), 'v2-action-btn')
      graphBtn.setAttribute('aria-label', `在图谱中查看实体：${displayTitle}`)
      actionItems.push(graphBtn)
    }
    const actionBtn = button('查看详情', () => callbacks.openPage(row.page.page_id), 'v2-action-btn')
    actionBtn.setAttribute('aria-label', `查看实体详情：${displayTitle}`)
    actionItems.push(actionBtn)
    const actionCell = node('div', 'v2-cell v2-cell-action v2-action-group', ...actionItems)
    return node('div', 'v2-table-row', typeCell, infoCell, sourceCell, actionCell)
  })
  return node('section', 'v2-table-card v2-table-entity', head, ...body)
}

export function renderUnmatchedPagesSection(
  pages: readonly PageLink[],
  openPage: (pageId: string) => void,
  bindPreview?: (el: HTMLButtonElement, link: PageLink) => void,
): HTMLElement {
  const items = pages.map(page => {
    const row = button('', () => openPage(page.page_id), 'line page-row')
    const description = pageDescription(page)
    const title = node('strong', 'page-row-title', page.title)
    title.title = page.title
    row.append(
      icon('knowledge'),
      node('span', 'page-row-text', title, description ? node('small', 'page-row-description', description) : false),
      node('small', 'line-end', page.category),
      '›',
    )
    if (bindPreview && (page.title.length > 40 || (description?.length ?? 0) > 85)) bindPreview(row, page)
    return row
  })
  return node(
    'section',
    'v2-unmatched-section',
    node('div', 'v2-unmatched-title', `其他相关页面（${pages.length}）`),
    ...items,
  )
}

export function renderBuildIssueCard(
  rawItem: string,
  statusLabel: string,
  renderRaw: () => Node,
  resolveTarget: (target: string, label?: string) => PageLink | null,
  renderPageLink: (link: PageLink) => HTMLElement,
  docNames?: ReadonlyMap<string, string> | ReadonlyMap<string, string | undefined> | Readonly<Record<string, string | undefined>>,
  resolveDisplayTarget?: (target: string, label?: string) => PageLink | null,
): HTMLElement {
  const parsed = parseBuildIssueCard(rawItem, resolveTarget, docNames, resolveDisplayTarget)
  const displayResolver = resolveDisplayTarget ?? resolveTarget
  const resolvedDisplayTitles: string[] = []
  const seenDisplayTitles = new Set<string>()
  const bodyForDisplayRefs = rawItem.replace(/^\uFEFF?\s*---[ \t]*\r?\n(?:[\s\S]*?\r?\n)?---[ \t]*(?:\r?\n|$)/, '')
  const wikiRefRe = /(?:\[|［)\s*(?:\[|［)\s*([^\]］|｜\n]+?)(?:\s*(?:\||｜)\s*([^\]］\n]+?))?\s*(?:\]|］)\s*(?:\]|］)/g
  let wikiRefMatch = wikiRefRe.exec(bodyForDisplayRefs)
  while (wikiRefMatch !== null) {
    const refTarget = (wikiRefMatch[1] ?? '').trim()
    const refLabel = (wikiRefMatch[2] ?? '').trim()
    if (refTarget) {
      const resolved = displayResolver(refTarget, refLabel || undefined)
      const fullTitle = resolved?.title?.trim()
      if (fullTitle && !seenDisplayTitles.has(fullTitle)) {
        seenDisplayTitles.add(fullTitle)
        resolvedDisplayTitles.push(fullTitle)
      }
    }
    wikiRefMatch = wikiRefRe.exec(bodyForDisplayRefs)
  }
  const relatedTitleSet = new Set(parsed.relatedLinks.map(link => link.title.trim()).filter(Boolean))
  const protectedTitles = resolvedDisplayTitles.filter(title => !relatedTitleSet.has(title))
  const head = node(
    'header',
    'v2-issue-head',
    node('h4', 'v2-issue-title', parsed.title),
    statusLabel ? node('span', `v2-issue-status ${statusLabel === '已解决' ? 'is-resolved' : 'is-open'}`, statusLabel) : false,
  )
  const rows: HTMLElement[] = []
  const formattedFound = parsed.found
    ? formatBuildIssueBodyText(parsed.found, parsed.relatedLinks, docNames, protectedTitles)
    : ''
  const formattedMissing = parsed.missing
    ? formatBuildIssueBodyText(parsed.missing, parsed.relatedLinks, docNames, protectedTitles)
    : ''
  if (formattedFound) {
    rows.push(node('div', 'v2-issue-row', node('span', 'v2-issue-label', '已查到'), node('div', 'v2-issue-value', formattedFound)))
  }
  if (formattedMissing) {
    rows.push(node('div', 'v2-issue-row', node('span', 'v2-issue-label is-missing', '仍需补充'), node('div', 'v2-issue-value', formattedMissing)))
  }
  if (!formattedFound && !formattedMissing) {
    rows.push(node(
      'div',
      'v2-issue-row',
      node('span', 'v2-issue-label', '已查到'),
      node('div', 'v2-issue-value v2-muted', '原文未分项标注，请展开核查记录查看完整内容。'),
    ))
  }
  if (parsed.relatedLinks.length > 0) {
    rows.push(node(
      'div',
      'v2-issue-row',
      node('span', 'v2-issue-label', '相关知识'),
      node('div', 'v2-issue-links', ...parsed.relatedLinks.map(link => renderPageLink(link))),
    ))
  }
  const visibleCardText = [
    parsed.title,
    formattedFound,
    formattedMissing,
    ...parsed.relatedLinks.map(link => link.title),
  ].join('\n')
  const missingVisibleTitles = resolvedDisplayTitles.filter(title => !visibleCardText.includes(title))
  if (missingVisibleTitles.length > 0) {
    rows.push(node(
      'div',
      'v2-issue-row',
      node('span', 'v2-issue-label', '提及知识'),
      node('div', 'v2-issue-value', missingVisibleTitles.join('、')),
    ))
  }
  const audit = node(
    'details',
    'v2-issue-audit',
    node('summary', 'v2-issue-audit-summary', '展开核查记录'),
    node('div', 'v2-issue-audit-body', renderRaw()),
  )
  audit.open = false
  return node('article', 'v2-issue-card', head, ...rows, audit)
}

const ISSUE_METRIC_LINK_RE = /(?:\[|［)\s*(?:\[|［)\s*([^\[\]［］|｜\n]+?)(?:\s*(?:\||｜)\s*[^\[\]［］\n]*)?\s*(?:\]|］)\s*(?:\]|］)|\[[^\]\n]+\]\(([^)\s]+)\)/g
const METRIC_HEADER_NAME_RE = /^(?:指标|指标名称|指标名|指标项|关键指标|名称|metric(?:\s*name)?|indicator(?:\s*name)?)$/i
const METRIC_TABLE_NAME_HEADER_RE = /^(?:指标|指标名称|指标名|指标项|关键指标|metric(?:\s*name)?|indicator(?:\s*name)?)$/i
const METRIC_TABLE_VALUE_HEADER_RE = /^(?:指标值|数值|值|金额|数额|比例|比率|上限|下限|标准值|value|amount|metric\s*value)$/i
const METRIC_STRUCTURED_FIELD_RE = /^(币种|单位|计量单位|金额单位|期间|适用期间|口径|定义|性质|事实性质|主体|适用主体|对象|生效|截止|备注)\s*[:：]\s*(.*)$/
const METRIC_STRUCTURED_CORE_KEY_RE = /^(?:币种|单位|计量单位|金额单位|期间|适用期间|口径|定义|性质|事实性质|主体|适用主体)$/
const METRIC_NON_METRIC_NAME_RE = /^(?:说明|备注|注释|核查|实体|问题|疑问|状态|来源|摘要|结论|当前材料不足|待复核|已解决|未处理|发现于提取|发现于核查|发现证据|查证依据|处置后仍待补齐|待核事项|待补材料|name|comment|verify|entity|note|source)$/i
const METRIC_EMPTY_VAL_RE = /^(?:—|-+|无|暂无|n\/a|null)$/i
const METRIC_REF_TOKEN_RE = /\[(?:[a-z0-9_-]+-c\d+|source:\s*[^\]]+)\]/i
const FENCE_OPEN_RE = /^[ \t]{0,3}(?:>\s*)*(`{3,}|~{3,})/

/** 判断 Markdown 指定行是否位于 frontmatter 或围栏代码块内部（含围栏边界行）。 */
function buildMarkdownIgnoredLineMask(rows: readonly string[]): boolean[] {
  const ignored = new Array<boolean>(rows.length).fill(false)
  let startLine = 0
  if (rows.length >= 2 && /^\uFEFF?[ \t]*---[ \t]*$/.test(rows[0] ?? '')) {
    for (let i = 1; i < rows.length; i += 1) {
      if (/^[ \t]*---[ \t]*$/.test(rows[i] ?? '')) {
        for (let j = 0; j <= i; j += 1) ignored[j] = true
        startLine = i + 1
        break
      }
    }
  }
  let fenceChar = ''
  let fenceLen = 0
  for (let i = startLine; i < rows.length; i += 1) {
    const line = rows[i] ?? ''
    if (!fenceChar) {
      const openMatch = FENCE_OPEN_RE.exec(line)
      if (openMatch && openMatch[1]) {
        const marker = openMatch[1]
        const rest = line.slice(openMatch[0].length)
        // 反引号围栏的 info string 不允许包含反引号
        if (marker[0] !== '`' || !rest.includes('`')) {
          fenceChar = marker[0] ?? '`'
          fenceLen = marker.length
          ignored[i] = true
        }
      }
    } else {
      ignored[i] = true
      const closeRe = new RegExp(`^[ \\t]{0,3}(?:>\\s*)*${fenceChar}{${fenceLen},}[ \\t]*$`)
      if (closeRe.test(line)) {
        fenceChar = ''
        fenceLen = 0
      }
    }
  }
  return ignored
}

function cleanIssueMetricNameCell(raw: string): string {
  const cleanedRawName = cleanMetricCell(raw)
  const hasDocPrefix = DOC_FILE_PREFIX.test(cleanedRawName) || SECONDARY_DOC_FILE_PREFIX.test(cleanedRawName)
  const strippedName = cleanedRawName
    .replace(DOC_FILE_PREFIX, '')
    .replace(SECONDARY_DOC_FILE_PREFIX, '')
  return (hasDocPrefix ? strippedName.replace(STACKED_FILE_EXT, '') : strippedName).trim()
}

function parseStructuredMetricLine(rawLine: string): { name: string; value: string; unit?: string; currency?: string } | null {
  if (rawLine.includes('|')) return null
  const withoutBullet = rawLine.trim().replace(/^(?:[-*+]|\d+[.)、])\s+/, '')
  if (!withoutBullet || /^#{1,6}\s/.test(withoutBullet)) return null
  // 去掉行尾句号与引证标记，保留结构化分号字段。
  const withoutRefs = withoutBullet
    .replace(/[。.;；\s]+$/, '')
    .replace(/(?:\s*\[(?:[a-z0-9_-]+-c\d+|source:\s*[^\]]+)\])+\s*$/gi, '')
    .replace(/[。.;；\s]+$/, '')
    .trim()
  if (!withoutRefs || METRIC_REF_TOKEN_RE.test(withoutRefs)) return null
  const segments = withoutRefs.split(/[；;]+/).map(s => s.trim()).filter(Boolean)
  if (segments.length < 2) return null
  const head = segments[0]
  if (!head) return null
  const headMatch = /^([^:：]+?)\s*[:：]\s*(.+)$/.exec(head)
  if (!headMatch || !headMatch[1] || !headMatch[2]) return null
  const name = cleanIssueMetricNameCell(headMatch[1])
  const value = cleanMetricCell(headMatch[2])
  if (!name || !value) return null
  if (METRIC_HEADER_NAME_RE.test(name) || METRIC_NON_METRIC_NAME_RE.test(name) || METRIC_EMPTY_VAL_RE.test(value)) return null
  let hasCoreField = false
  let unit: string | undefined
  let currency: string | undefined
  for (let i = 1; i < segments.length; i += 1) {
    const seg = segments[i]
    if (!seg) return null
    const fieldMatch = METRIC_STRUCTURED_FIELD_RE.exec(seg)
    if (!fieldMatch || !fieldMatch[1]) return null
    const fieldKey = fieldMatch[1]
    const fieldVal = cleanMetricCell(fieldMatch[2] ?? '')
    if (METRIC_STRUCTURED_CORE_KEY_RE.test(fieldKey)) hasCoreField = true
    if (/^(?:单位|计量单位|金额单位)$/.test(fieldKey) && fieldVal && !METRIC_EMPTY_VAL_RE.test(fieldVal)) {
      unit = fieldVal
    } else if (fieldKey === '币种' && fieldVal && !METRIC_EMPTY_VAL_RE.test(fieldVal)) {
      currency = fieldVal
    }
  }
  if (!hasCoreField) return null
  return {
    name,
    value,
    ...(unit !== undefined ? { unit } : {}),
    ...(currency !== undefined ? { currency } : {}),
  }
}

function splitMetricTableCells(line: string): string[] | null {
  const trimmed = line.trim()
  if (!trimmed || !trimmed.includes('|')) return null
  const stripped = trimmed.replace(/^\|/, '').replace(/\|$/, '')
  const cells = stripped.split(/(?<!\\)\|/).map(cell => cell.replace(/\\\|/g, '|').trim())
  return cells.length >= 2 ? cells : null
}

function isMetricTableSeparator(line: string): boolean {
  const cells = splitMetricTableCells(line)
  return cells !== null && cells.every(cell => /^:?-{1,}:?$/.test(cell))
}

function cleanMetricCell(raw: string): string {
  return raw
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/__([^_]+)__/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\s+/g, ' ')
    .trim()
}

/** 从构建疑问原文中提取指向目标指标汇总页的唯一明确行号；缺行号、范围或多行均返回 null。 */
export function findUniqueIssueMetricLine(
  rawItem: string,
  pageId: string,
  resolveTarget?: (target: string) => PageLink | null,
): number | null {
  const refRe = new RegExp(ISSUE_METRIC_LINK_RE.source, 'g')
  const lines = new Set<number>()
  let ambiguous = false
  let match: RegExpExecArray | null
  while ((match = refRe.exec(rawItem)) !== null) {
    const target = (match[1] ?? match[2] ?? '').trim()
    if (!target) continue
    // 提供唯一解析器时严格按解析器结果判定，避免压空格绕开同版歧义拒绝。
    const matchesPage = resolveTarget
      ? resolveTarget(target)?.page_id === pageId
      : (target === pageId || stripKnowledgePageIdWrapper(toHalfwidthAscii(target)).replace(/\s*([-_/:.])\s*/g, '$1') === pageId)
    if (!matchesPage) continue
    const tail = rawItem.slice(match.index + match[0].length)
    const lineMatch = /^\s*第\s*([1-9]\d*)\s*行/.exec(tail)
    if (lineMatch && lineMatch[1]) {
      const afterLine = tail.slice(lineMatch[0].length)
      if (/^\s*(?:[-–—~～]\s*第?\s*\d+\s*行|[、,，和及与/]\s*第\s*\d+\s*行)/.test(afterLine)) {
        ambiguous = true
        break
      }
      lines.add(Number(lineMatch[1]))
      continue
    }
    if (/^\s*第\s*\d+\s*[-–—~～、,，]/.test(tail)) {
      ambiguous = true
      break
    }
  }
  if (ambiguous || lines.size !== 1) return null
  return lines.values().next().value ?? null
}

/**
 * 仅在指标汇总页指定行可核实为真实指标行时返回「统一指标名 · 指标值（含金额单位与币种）」；
 * 拒绝围栏代码块、普通/备注表格、无明确指标/数值表头表格、跨文档或未登记在 page.citations 中的引证，
 * 兼容明确指标表、五列管道指标事实行与结构化中文指标行，绝不虚构数据或回退页面标题。
 */
export function extractIssueMetricLabel(
  markdownText: string,
  pageId: string,
  lineNumber: number,
  pageCitations?: readonly string[],
): string | null {
  const rows = markdownText.split(/\r?\n/)
  const rowIndex = lineNumber - 1
  if (rowIndex < 0 || rowIndex >= rows.length) return null
  const ignoredLines = buildMarkdownIgnoredLineMask(rows)
  if (ignoredLines[rowIndex]) return null
  const rawLine = rows[rowIndex]
  if (rawLine === undefined || /^(?: {4}|\t)/.test(rawLine) || isMetricTableSeparator(rawLine)) return null

  // 1. 核对同行唯一引证、同文档归属及 page.citations 登记一致性。
  const pageDocMatch = /^metrics[-_]([a-z0-9_-]+)$/i.exec(pageId.trim())
  const pageDocId = pageDocMatch?.[1]?.toLowerCase() ?? null
  const cids = new Set<string>()
  const cidDocs = new Set<string>()
  const cidRe = /(?<!\[)\[([a-z0-9_-]+-c\d+)\](?!\])/gi
  let m: RegExpExecArray | null
  while ((m = cidRe.exec(rawLine)) !== null) {
    const cid = m[1]?.toLowerCase()
    if (!cid) continue
    const doc = cid.replace(/-c\d+$/i, '')
    if (!doc) continue
    cids.add(cid)
    cidDocs.add(doc)
  }
  if (cids.size !== 1 || cidDocs.size !== 1) return null
  const cid = cids.values().next().value
  const cidDoc = cidDocs.values().next().value
  if (!cid || !cidDoc) return null
  if (pageDocId !== null && cidDoc !== pageDocId) return null
  if (pageCitations !== undefined) {
    const allowedCitations = new Set(pageCitations.map(item => item.trim().toLowerCase()).filter(Boolean))
    if (!allowedCitations.has(cid)) return null
  }
  const sourceDocs = new Set<string>()
  const sourceRe = /\[source:\s*([^\]]+)\]/gi
  while ((m = sourceRe.exec(rawLine)) !== null) {
    const src = m[1]
    if (!src) continue
    for (const token of src.split(/[\s,，、;；]+/)) {
      const clean = token.trim().toLowerCase()
      if (clean) sourceDocs.add(clean)
    }
  }
  if (sourceDocs.size > 0) {
    if (sourceDocs.size !== 1 || !sourceDocs.has(cidDoc)) return null
  } else if (pageDocId === null && pageCitations === undefined) {
    return null
  }

  // 2. 解析表格/五列事实行，或兼容项目结构化中文指标行（名称：值；币种：...；单位：...；期间：...；口径：...）。
  const cells = splitMetricTableCells(rawLine)
  if (!cells) {
    const structured = parseStructuredMetricLine(rawLine)
    if (!structured) return null
    const formattedValue = formatReadingMetricValue({
      value: structured.value,
      ...(structured.unit !== undefined ? { unit: structured.unit } : {}),
      ...(structured.currency !== undefined ? { currency: structured.currency } : {}),
    })
    return `${structured.name} · ${formattedValue}`
  }

  let headerCells: string[] | null = null
  let hasHeaderAndSeparator = false
  for (let i = rowIndex - 1; i >= 1; i -= 1) {
    if (ignoredLines[i]) break
    const prev = rows[i]
    if (prev === undefined) break
    if (isMetricTableSeparator(prev)) {
      if (ignoredLines[i - 1]) break
      const header = rows[i - 1]
      const parsedHeader = header !== undefined && !isMetricTableSeparator(header) ? splitMetricTableCells(header) : null
      if (parsedHeader !== null) {
        hasHeaderAndSeparator = true
        headerCells = parsedHeader.map(cleanMetricCell)
      }
      break
    }
    if (!splitMetricTableCells(prev)) break
  }

  let nameIdx = 0
  let valueIdx = 1
  if (hasHeaderAndSeparator && headerCells) {
    // Markdown 表格必须具备明确的指标名表头与数值表头，拒绝备注/普通实体表。
    nameIdx = headerCells.findIndex(col => METRIC_TABLE_NAME_HEADER_RE.test(col))
    valueIdx = headerCells.findIndex(col => METRIC_TABLE_VALUE_HEADER_RE.test(col))
    if (nameIdx < 0 || valueIdx < 0 || nameIdx === valueIdx) return null
  } else {
    // 非表格行仅接受标准五列指标事实行（名称 | 数值 | 口径 | 期间 | [cid] [source:...]）。
    if (!(cells.length === 5 && /\[source:\s*[^\s\]][^\]]*\]/i.test(cells[4] ?? ''))) return null
    if (pageDocId === null && pageCitations === undefined) return null
  }

  const rawName = cells[nameIdx]
  const rawValue = cells[valueIdx]
  if (rawName === undefined || rawValue === undefined) return null
  const metricName = cleanIssueMetricNameCell(rawName)
  let metricValue = cleanMetricCell(rawValue)
  if (!metricName || !metricValue) return null
  if (METRIC_HEADER_NAME_RE.test(metricName) || METRIC_NON_METRIC_NAME_RE.test(metricName) || METRIC_EMPTY_VAL_RE.test(metricValue)) {
    return null
  }
  if (/^:?-{1,}:?$/.test(metricName) || /^:?-{1,}:?$/.test(metricValue)) return null
  if (METRIC_REF_TOKEN_RE.test(metricName) || METRIC_REF_TOKEN_RE.test(metricValue)) return null
  if (headerCells) {
    const unitIdx = headerCells.findIndex(col => /^(?:单位|计量单位|金额单位|unit)$/i.test(col))
    const currencyIdx = headerCells.findIndex(col => /^(?:币种|货币|currency)$/i.test(col))
    const unitRaw = unitIdx >= 0 ? cleanMetricCell(cells[unitIdx] ?? '') : ''
    const currencyRaw = currencyIdx >= 0 ? cleanMetricCell(cells[currencyIdx] ?? '') : ''
    const unit = unitRaw && !METRIC_EMPTY_VAL_RE.test(unitRaw) && !METRIC_REF_TOKEN_RE.test(unitRaw) ? unitRaw : undefined
    const currency = currencyRaw && !METRIC_EMPTY_VAL_RE.test(currencyRaw) && !METRIC_REF_TOKEN_RE.test(currencyRaw) ? currencyRaw : undefined
    metricValue = formatReadingMetricValue({
      value: metricValue,
      ...(unit !== undefined ? { unit } : {}),
      ...(currency !== undefined ? { currency } : {}),
    })
  }
  return `${metricName} · ${metricValue}`
}
const CJK_CHAR = /[\u4e00-\u9fff]/
const DOC_ID_ONLY = /^(?:d|doc[-_]?)\d+$/i
const TYPED_DOC_PAGE_ID = /^(?:relations?|metrics?|questions?)-(.+)$/i
const LEADING_DOC_ID = /^(d\d+)(?:[\s:：\-_/—·]+|$)/i

type PageKind = 'relations' | 'metrics' | 'questions' | 'entity' | 'other'
type RunDocumentsResponse = {
  documents?: ReadonlyArray<{
    doc_id?: string | null | undefined
    name?: string | null | undefined
  }> | null | undefined
}
type RunDocumentsLoader = (runId: string) => Promise<RunDocumentsResponse>

const KIND_LABELS: Record<'relations' | 'metrics' | 'questions', string> = {
  relations: '关系',
  metrics: '指标',
  questions: '疑问',
}

const GENERIC_TITLES = new Set([
  '关系', '关联关系', '实体关系', '关系列表', '关系页', '关系汇总', '知识关系',
  '指标', '核心指标', '关键指标', '数据指标', '指标列表', '指标页', '指标汇总', '度量指标',
  '疑问', '构建疑问', '问题', '待解决问题', '疑问列表', '问题列表', '待确认问题', '疑问页',
  '实体', '实体页', '实体详情', '文档', '资料', '页面', '条目', '未命名', '未命名页面',
])

export function cleanDocumentName(rawName: string): string {
  const base = rawName.trim().replace(/^.*[\\/]/, '')
  if (!base) return ''
  return base
    .replace(DOC_FILE_PREFIX, '')
    .replace(SECONDARY_DOC_FILE_PREFIX, '')
    .replace(STACKED_FILE_EXT, '')
    .trim()
}

export async function loadRunDocumentNames(
  runId: string,
  loader?: RunDocumentsLoader,
): Promise<Map<string, string>> {
  const names = new Map<string, string>()
  if (typeof loader !== 'function') return names
  try {
    const response = await loader(runId)
    const docs = Array.isArray(response?.documents) ? response.documents : []
    for (const doc of docs) {
      const docId = typeof doc?.doc_id === 'string' ? doc.doc_id.trim().toLowerCase() : ''
      const cleaned = typeof doc?.name === 'string' ? cleanDocumentName(doc.name) : ''
      if (docId && cleaned) names.set(docId, cleaned)
    }
  } catch {
    return names
  }
  return names
}

function normalizeToken(value: string): string {
  return value.trim().toLowerCase().replace(/[\s\-_/:：·]+/g, '')
}

function detectPageKind(page: Pick<PageLink, 'page_id' | 'category'>): PageKind {
  const id = page.page_id.trim().toLowerCase()
  if (/^relations?-/.test(id)) return 'relations'
  if (/^metrics?-/.test(id)) return 'metrics'
  if (/^questions?-/.test(id)) return 'questions'
  const cat = page.category.trim()
  if (cat.includes('关系')) return 'relations'
  if (cat.includes('指标')) return 'metrics'
  if (cat.includes('疑问') || cat.includes('待解决问题')) return 'questions'
  if (cat.includes('实体') || DOC_ID_ONLY.test(id)) return 'entity'
  return 'other'
}

function extractDocId(
  page: Pick<PageLink, 'page_id' | 'category' | 'description'>,
  docNames?: ReadonlyMap<string, string>,
): string | undefined {
  const id = page.page_id.trim()
  const typed = id.match(TYPED_DOC_PAGE_ID)
  if (typed?.[1]) {
    const suffix = typed[1].trim().toLowerCase()
    if (DOC_ID_ONLY.test(suffix) || docNames?.has(suffix)) return suffix
    const descMatch = page.description?.trim().match(LEADING_DOC_ID)
    if (descMatch?.[1]) return descMatch[1].toLowerCase()
    return suffix
  }
  if (DOC_ID_ONLY.test(id)) return id.toLowerCase()
  if (docNames?.has(id.toLowerCase())) return id.toLowerCase()
  const kind = detectPageKind(page)
  if (kind === 'relations' || kind === 'metrics' || kind === 'questions') {
    const descMatch = page.description?.trim().match(LEADING_DOC_ID)
    if (descMatch?.[1]) return descMatch[1].toLowerCase()
  }
  return undefined
}

const PAIRED_MARKS: ReadonlyArray<readonly [string, string]> = [
  ['“', '”'],
  ['‘', '’'],
  ['「', '」'],
  ['『', '』'],
  ['《', '》'],
  ['〈', '〉'],
  ['【', '】'],
]

function omitIndices(text: string, drop: ReadonlySet<number>): string {
  let out = ''
  for (let i = 0; i < text.length; i++) {
    if (!drop.has(i)) out += text[i]
  }
  return out
}

function isMachineFileName(raw: string): boolean {
  const base = raw.trim().replace(/^.*[\\/]/, '')
  if (!base) return false
  return DOC_FILE_PREFIX.test(base)
    || SECONDARY_DOC_FILE_PREFIX.test(base)
    || STACKED_FILE_EXT.test(base)
}

function isGenericOrIdTag(token: string, docId?: string, category?: string): boolean {
  const trimmed = token.trim()
  if (!trimmed) return true
  if (GENERIC_TITLES.has(trimmed)) return true
  if (category && category.trim() && trimmed === category.trim() && category.trim() !== '知识索引') return true
  if (DOC_ID_ONLY.test(trimmed) || TYPED_DOC_PAGE_ID.test(trimmed)) return true
  if (docId && normalizeToken(trimmed) === normalizeToken(docId)) return true
  return false
}

function extractMachineFileCandidate(title: string, docId?: string, category?: string): string {
  let candidate = title.trim()
  if (!candidate) return ''
  for (let pass = 0; pass < 3; pass++) {
    const bracketLead = candidate.match(/^[（(\[]\s*([^）)\]]+)\s*[）)\]]\s*(?:[·:：—–|/-]\s*)?(.+)$/)
    if (bracketLead && bracketLead[1] && bracketLead[2] && isGenericOrIdTag(bracketLead[1], docId, category)) {
      candidate = bracketLead[2].trim()
      continue
    }
    const leadSep = candidate.match(/^([^\s·:：—–|/]+)(?:\s*[·:：—–|]\s*|\s+[-/]\s+|\s+)(.+)$/)
    if (leadSep && leadSep[1] && leadSep[2] && isGenericOrIdTag(leadSep[1], docId, category)) {
      candidate = leadSep[2].trim()
      continue
    }
    const leadHyphen = candidate.match(/^(doc[-_]?\d+|[^\s·:：—–|/-]+)-(.+)$/i)
    if (leadHyphen && leadHyphen[1] && leadHyphen[2] && isGenericOrIdTag(leadHyphen[1], docId, category)) {
      candidate = leadHyphen[2].trim()
      continue
    }
    const bracketTrail = candidate.match(/^(.+?)\s*[（(\[]\s*([^）)\]]+)\s*[）)\]]$/)
    if (bracketTrail && bracketTrail[1] && bracketTrail[2] && isGenericOrIdTag(bracketTrail[2], docId, category)) {
      candidate = bracketTrail[1].trim()
      continue
    }
    const trailSep = candidate.match(/^(.+?)(?:\s*[·:：—–|]\s*|\s+[-/]\s+)([^\s·:：—–|/]+)$/)
    if (trailSep && trailSep[1] && trailSep[2] && isGenericOrIdTag(trailSep[2], docId, category)) {
      candidate = trailSep[1].trim()
      continue
    }
    const trailSpace = candidate.match(/^(.+?)\s+([^\s·:：—–|/]+)$/)
    if (trailSpace && trailSpace[1] && trailSpace[2] && STACKED_FILE_EXT.test(trailSpace[1].trim()) && isGenericOrIdTag(trailSpace[2], docId, category)) {
      candidate = trailSpace[1].trim()
      continue
    }
    break
  }
  return isMachineFileName(candidate) ? candidate : ''
}

function stripUnclosedParenthetical(text: string): string {
  const stack: Array<{ char: string; index: number }> = []
  const unmatchedCloseIndices = new Set<number>()
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (ch === '（' || ch === '(') {
      stack.push({ char: ch, index: i })
    } else if (ch === '）' || ch === ')') {
      const expectedOpen = ch === '）' ? '（' : '('
      let matchIdx = -1
      for (let j = stack.length - 1; j >= 0; j--) {
        const top = stack[j]
        if (top && top.char === expectedOpen) {
          matchIdx = j
          break
        }
      }
      if (matchIdx >= 0) {
        stack.splice(matchIdx, 1)
      } else {
        unmatchedCloseIndices.add(i)
      }
    }
  }

  let result = text
  const firstUnclosed = stack[0]
  if (firstUnclosed !== undefined) {
    const beforeRaw = result.slice(0, firstUnclosed.index)
    const beforeClean = beforeRaw.replace(/[、\s]+$/, '').trim()
    if (beforeClean && CJK_CHAR.test(beforeClean)) {
      result = beforeRaw.replace(/[、\s]+$/, '')
    } else {
      const drop = new Set<number>([...stack.map(item => item.index), ...unmatchedCloseIndices])
      return omitIndices(result, drop).trim()
    }
  }
  if (unmatchedCloseIndices.size > 0) {
    result = omitIndices(result, unmatchedCloseIndices)
  }
  return result.trim()
}

function stripUnbalancedQuotesAndMarks(text: string): string {
  const removeIndices = new Set<number>()
  for (const [open, close] of PAIRED_MARKS) {
    const stack: number[] = []
    for (let i = 0; i < text.length; i++) {
      if (text[i] === open) {
        stack.push(i)
      } else if (text[i] === close) {
        if (stack.length > 0) {
          stack.pop()
        } else {
          removeIndices.add(i)
        }
      }
    }
    for (const idx of stack) {
      removeIndices.add(idx)
    }
  }
  let result = removeIndices.size > 0 ? omitIndices(text, removeIndices) : text
  result = result.trim()
  if (/^"[^"]*"$/.test(result)) {
    result = result.slice(1, -1).trim()
  } else if ((result.match(/"/g)?.length ?? 0) % 2 === 1) {
    result = result.replace(/^"+|"+$/g, '').trim()
  }
  if (/^'[^']*'$/.test(result)) {
    result = result.slice(1, -1).trim()
  } else if (/^'|'$/.test(result) && (result.match(/'/g)?.length ?? 0) % 2 === 1) {
    result = result.replace(/^'+|'+$/g, '').trim()
  }
  return result
}

function isGenericOrMachineTitle(
  title: string,
  pageId: string,
  category: string,
  docId?: string,
): boolean {
  const trimmed = title.trim()
  if (!trimmed) return true
  const normTitle = normalizeToken(trimmed)
  const normId = normalizeToken(pageId)
  if (!normTitle || normTitle === normId) return true
  if (docId && normTitle === normalizeToken(docId)) return true
  if (DOC_ID_ONLY.test(trimmed) || TYPED_DOC_PAGE_ID.test(trimmed)) return true
  if (GENERIC_TITLES.has(trimmed)) return true
  if (category.trim() && trimmed === category.trim() && category.trim() !== '知识索引') return true
  const sourceTitle = trimmed.match(/^(.+?)\s*[（(]\s*(?:来源|文档|source)\s*(?:[:：]\s*|\s+)([^）)\s]+)\s*[）)]$/i)
  if (sourceTitle) {
    const head = (sourceTitle[1] ?? '').trim()
    const ref = (sourceTitle[2] ?? '').trim()
    const genericHead = GENERIC_TITLES.has(head)
      || /^(?:指标|关键指标|关系|实体关系|关联关系|构建疑问|疑问|问题)$/.test(head)
      || (Boolean(category.trim()) && head === category.trim() && category.trim() !== '知识索引')
    const machineRef = DOC_ID_ONLY.test(ref)
      || TYPED_DOC_PAGE_ID.test(ref)
      || /^d\d+$/i.test(ref)
      || Boolean(docId && normalizeToken(ref) === normalizeToken(docId))
    if (genericHead && machineRef) return true
  }
  if (extractMachineFileCandidate(trimmed, docId, category)) return true
  let stripped = trimmed
  if (docId) {
    const escaped = docId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    stripped = stripped.replace(new RegExp(escaped, 'ig'), '')
  }
  stripped = stripped.replace(/\bd\d+\b/ig, '').replace(/^[\s\-_/:：·（）()]+|[\s\-_/:：·（）()]+$/g, '')
  if (!stripped || GENERIC_TITLES.has(stripped)) return true
  return !CJK_CHAR.test(trimmed)
}

function extractChinesePhrase(
  description: string | null | undefined,
  pageId: string,
  rawTitle: string,
  docId?: string,
): string {
  let text = (description ?? '').replace(/\r?\n/g, ' ').replace(/\s+/g, ' ').trim()
  if (!text || !CJK_CHAR.test(text)) return ''

  const prefixes = [docId, pageId, rawTitle]
    .filter((item): item is string => Boolean(item && item.trim()))
    .map(item => item.trim())
  for (let pass = 0; pass < 2; pass++) {
    let changed = false
    const docMatch = text.match(LEADING_DOC_ID)
    if (docMatch?.[0]) {
      text = text.slice(docMatch[0].length).trim()
      changed = true
    }
    for (const prefix of prefixes) {
      if (!prefix || CJK_CHAR.test(prefix)) continue
      const escaped = prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      const re = new RegExp(`^${escaped}(?:\\s*[（(][^）)]*[）)])?(?:[\\s:：\\-—·/]+|$)`, 'i')
      if (re.test(text)) {
        text = text.replace(re, '').trim()
        changed = true
      }
    }
    if (!changed) break
  }
  if (!text || !CJK_CHAR.test(text)) return ''

  const colonIndex = text.search(/[:：]/)
  if (colonIndex > 0) {
    const before = text.slice(0, colonIndex).trim()
    const after = text.slice(colonIndex + 1).trim()
    if (CJK_CHAR.test(before) && before.length <= 24 && !GENERIC_TITLES.has(before)) {
      text = before
    } else if (CJK_CHAR.test(after)) {
      text = after
    }
  }

  const clauses = text.split(/[。！？；，\n]+/).map(part => part.trim()).filter(Boolean)
  let phrase = clauses.find(part => CJK_CHAR.test(part)) ?? text

  const strippedLead = phrase
    .replace(/^(?:(?:本页(?:面)?|该页(?:面)?|此页(?:面)?|本条目|该条目|本实体|该实体|此实体)(?:主要)?(?:用于)?(?:记录|汇总|梳理|整理|描述|说明|介绍|包含|收录|列出|展示|定义|涉及|聚焦|指代|表示|代表|是指|为|是)?(?:了)?|(?:记录|汇总|梳理|整理|描述|说明|介绍|包含|收录|列出|展示)(?:了)?|(?:是指|指代))/, '')
    .trim()
  if (strippedLead && CJK_CHAR.test(strippedLead) && strippedLead.length >= 2) {
    phrase = strippedLead
  }

  phrase = stripUnclosedParenthetical(phrase)

  const withoutTrailParen = phrase
    .replace(/\s*[（(]([^）)]+)[）)]$/, (full, inner: string) => (
      !CJK_CHAR.test(inner) || /^(?:用于|负责|包括|简称|又称|即|指)/.test(inner.trim()) ? '' : full
    ))
    .trim()
  if (withoutTrailParen && CJK_CHAR.test(withoutTrailParen) && withoutTrailParen.length >= 2) {
    phrase = withoutTrailParen
  }

  phrase = stripUnbalancedQuotesAndMarks(phrase)
  if (!phrase || !CJK_CHAR.test(phrase) || GENERIC_TITLES.has(phrase)) return ''
  if (phrase.length > 32) {
    const truncated = stripUnbalancedQuotesAndMarks(
      stripUnclosedParenthetical(phrase.slice(0, 31).trim()),
    )
    if (!truncated || !CJK_CHAR.test(truncated) || GENERIC_TITLES.has(truncated)) return ''
    return `${truncated}…`
  }
  return phrase
}

function appendKindLabel(docName: string, kindLabel: string): string {
  const trimmed = docName.trim()
  if (!trimmed) return ''
  return trimmed.endsWith(kindLabel) ? trimmed : `${trimmed}·${kindLabel}`
}

export function needsDocumentNames(pages: readonly PageLink[]): boolean {
  const titleCounts = new Map<string, number>()
  for (const page of pages) {
    const docId = extractDocId(page)
    if (docId && isGenericOrMachineTitle(page.title, page.page_id, page.category, docId)) return true
    const key = page.title.trim()
    if (key) titleCounts.set(key, (titleCounts.get(key) ?? 0) + 1)
  }
  for (const page of pages) {
    const key = page.title.trim()
    if (key && (titleCounts.get(key) ?? 0) > 1 && extractDocId(page)) return true
  }
  return false
}

export function resolvePageDisplayTitle(
  page: Pick<PageLink, 'page_id' | 'title' | 'category' | 'description'>,
  docNames: ReadonlyMap<string, string> = new Map(),
): string {
  const rawTitle = page.title.trim()
  const kind = detectPageKind(page)
  const docId = extractDocId(page, docNames)
  const docName = docId ? docNames.get(docId) : undefined

  if (kind === 'relations' || kind === 'metrics' || kind === 'questions') {
    const kindLabel = KIND_LABELS[kind]
    if (!isGenericOrMachineTitle(rawTitle, page.page_id, page.category, docId)) {
      return rawTitle
    }
    const machineFile = extractMachineFileCandidate(rawTitle, docId, page.category)
    const titleDocName = machineFile ? cleanDocumentName(machineFile) : ''
    const effectiveDocName = docName && CJK_CHAR.test(docName)
      ? docName
      : (titleDocName && CJK_CHAR.test(titleDocName) ? titleDocName : (docName || titleDocName))
    const descPhrase = extractChinesePhrase(page.description, page.page_id, rawTitle, docId)
    if (effectiveDocName && (CJK_CHAR.test(effectiveDocName) || !descPhrase)) {
      return appendKindLabel(effectiveDocName, kindLabel)
    }
    if (descPhrase) return descPhrase
    if (effectiveDocName) return appendKindLabel(effectiveDocName, kindLabel)
    return page.title
  }

  if (page.category.trim() === '知识索引') return page.title

  if (docId) {
    if (!isGenericOrMachineTitle(rawTitle, page.page_id, page.category, docId)) {
      return rawTitle
    }
    const descPhrase = extractChinesePhrase(page.description, page.page_id, rawTitle, docId)
    if (docName && (CJK_CHAR.test(docName) || !descPhrase)) return docName
    if (descPhrase) return descPhrase
    if (docName) return docName
    return page.title
  }

  const isSlug = !CJK_CHAR.test(rawTitle) && (
    normalizeToken(rawTitle) === normalizeToken(page.page_id)
    || /^[a-z0-9][a-z0-9._/-]*$/i.test(rawTitle)
  )
  const isGeneric = !rawTitle || GENERIC_TITLES.has(rawTitle)
  if (isSlug || isGeneric) {
    const descPhrase = extractChinesePhrase(page.description, page.page_id, rawTitle)
    if (descPhrase) return descPhrase
  }

  return page.title
}

export function formatKnowledgeDirectory(
  pages: readonly PageLink[],
  docNames: ReadonlyMap<string, string> = new Map(),
): PageLink[] {
  const drafts = pages.map(page => {
    const docId = extractDocId(page, docNames)
    const docName = docId ? docNames.get(docId) : undefined
    return { page, docId, docName, title: resolvePageDisplayTitle(page, docNames) }
  })

  const groups = new Map<string, number[]>()
  drafts.forEach((draft, index) => {
    const key = draft.title.trim()
    if (!key) return
    const list = groups.get(key)
    if (list) list.push(index)
    else groups.set(key, [index])
  })

  for (const indices of groups.values()) {
    if (indices.length < 2) continue
    const items = indices.map(i => drafts[i]).filter((item): item is NonNullable<typeof item> => item !== undefined)
    const hasAnySource = items.some(item => Boolean(item.docName?.trim() || item.docId?.trim()))
    if (!hasAnySource) continue

    const withDocName = items.map(item => {
      const label = item.docName?.trim()
      return label && !item.title.includes(label) ? `${item.title}（${label}）` : item.title
    })
    const candidateCounts = new Map<string, number>()
    for (const candidate of withDocName) {
      candidateCounts.set(candidate, (candidateCounts.get(candidate) ?? 0) + 1)
    }

    items.forEach((item, pos) => {
      const candidate = withDocName[pos] ?? item.title
      if ((candidateCounts.get(candidate) ?? 0) === 1) {
        item.title = candidate
      } else if (item.docId) {
        item.title = `${item.title}（${item.docId}）`
      }
    })
  }

  const baseEntries = drafts.map(({ page, title }) => (title === page.title ? page : { ...page, title }))
  const pageIndex = createKnowledgePageIndex(baseEntries)
  return baseEntries.map(entry => {
    const nextTitle = replaceKnowledgeLinksInText(entry.title, pageIndex)
    const nextDescription = typeof entry.description === 'string'
      ? replaceKnowledgeLinksInText(entry.description, pageIndex)
      : entry.description
    const nextSnippet = typeof entry.snippet === 'string'
      ? replaceKnowledgeLinksInText(entry.snippet, pageIndex)
      : entry.snippet
    if (nextTitle === entry.title && nextDescription === entry.description && nextSnippet === entry.snippet) {
      return entry
    }
    return {
      ...entry,
      title: nextTitle,
      snippet: nextSnippet,
      ...(nextDescription !== undefined ? { description: nextDescription } : {}),
    }
  })
}

export function isSamePageHeading(
  headingText: string | null | undefined,
  page: Pick<PageLink, 'page_id' | 'title' | 'category' | 'description'>,
  displayTitle: string,
): boolean {
  const heading = headingText?.trim() ?? ''
  if (!heading) return false
  if (heading === page.title.trim() || heading === displayTitle.trim()) return true
  const normHeading = normalizeToken(heading)
  if (!normHeading) return false
  if (normHeading === normalizeToken(page.title) || normHeading === normalizeToken(page.page_id) || normHeading === normalizeToken(displayTitle)) {
    return true
  }
  const docId = extractDocId(page)
  if (docId && normHeading === normalizeToken(docId)) return true
  return page.title.trim() !== displayTitle.trim() && isGenericOrMachineTitle(heading, page.page_id, page.category, docId)
}

function matchesDisplayTitle(title: string, query: string): boolean {
  const target = title.trim().toLowerCase()
  const needle = query.trim().toLowerCase()
  if (!target || !needle) return false
  if (target.includes(needle)) return true
  const tokens = needle.split(/\s+/).filter(Boolean)
  return tokens.length > 1 && tokens.every(token => target.includes(token))
}

export function mergeKnowledgeSearchResults(
  remote: readonly PageLink[],
  directory: readonly PageLink[],
  query: string,
  resolveLink: (link: PageLink) => PageLink,
): PageLink[] {
  const merged: PageLink[] = []
  const seen = new Set<string>()
  for (const item of remote) {
    if (seen.has(item.page_id)) continue
    seen.add(item.page_id)
    merged.push(resolveLink(item))
  }
  for (const item of directory) {
    if (seen.has(item.page_id)) continue
    if (matchesDisplayTitle(item.title, query) || (typeof item.description === 'string' && matchesDisplayTitle(item.description, query))) {
      seen.add(item.page_id)
      merged.push(item)
    }
  }
  return merged
}

const RISK_ID_RE = /^\s*(?:\d+\s*[|｜]\s*)?(R\d+)(?!\d)/i
const RISK_TOKEN_RE = /^R0*(\d+)$/i
const SEPARATOR_TEXT_RE = /^[\s·•|｜/／,，、;-]*$/
const PURE_NUM_RE = /^\d+$/
const SHARP_NUM_RE = /^#(\d+)$/
const QUOTED_RE = /^(?:"([^"]+)"|'([^']+)'|“([^”]+)”)$/
const CAT_SPLIT_RE = /[·•|｜/／,，、\n]+/
const RISK_CAT_RE = /^(?:(?:类别|分类)\s*[:：]\s*)?风险清单$/
const RISK_H1_RE = /^风险清单(?:\s*[（(【\[：:·—-]|$)/

export function isRiskCategory(category: string | null | undefined): boolean {
  return (category ?? '').trim() === '风险清单'
}

function intAttr(el: HTMLElement, name: string): number | null {
  const v = typeof el.getAttribute === 'function' ? el.getAttribute(name) : null
  const n = v !== null && v.trim() ? Number.parseInt(v, 10) : NaN
  return Number.isFinite(n) ? n : null
}

export function computeOrderedIndices(ol: HTMLElement, items: readonly HTMLElement[]): number[] {
  const a = intAttr(ol, 'start')
  const p = (ol as Partial<HTMLOListElement>).start
  let next = a ?? (typeof p === 'number' && Number.isFinite(p) ? Math.trunc(p) : 1)
  return items.map(li => {
    const av = intAttr(li, 'value')
    const pv = (li as Partial<HTMLLIElement>).value
    const cur = av ?? (typeof pv === 'number' && Number.isFinite(pv) && pv !== 0 ? Math.trunc(pv) : next)
    next = cur + 1
    return cur
  })
}

function setLiNum(li: HTMLElement, n: number) {
  if (typeof li.setAttribute === 'function') li.setAttribute('value', String(n))
  ;(li as Partial<HTMLLIElement>).value = n
}

function setOlStart(ol: HTMLElement, n: number) {
  if (typeof ol.setAttribute === 'function') ol.setAttribute('start', String(n))
  ;(ol as Partial<HTMLOListElement>).start = n
}

export function extractRiskId(text: string): string | null {
  const match = text.match(RISK_ID_RE)
  return match?.[1]?.toUpperCase() ?? null
}

export function isRiskListItems(texts: readonly string[]): boolean {
  if (texts.length < 2) return false
  let matched = 0
  for (const text of texts) {
    if (extractRiskId(text)) matched++
  }
  return matched >= 2 && matched * 2 >= texts.length
}

export function matchesRiskQuery(
  text: string,
  query: string,
  ordinal?: number | null,
  known?: ReadonlySet<number>,
): boolean {
  const trimmed = query.trim()
  if (!trimmed) return true
  const lower = text.toLowerCase()
  const itemId = extractRiskId(text)
  const itemNum = itemId ? Number(itemId.slice(1)) : null
  for (const token of trimmed.split(/\s+/)) {
    const q = token.match(QUOTED_RE)
    if (q) {
      const kw = (q[1] ?? q[2] ?? q[3] ?? '').toLowerCase()
      if (kw && !lower.includes(kw)) return false
      continue
    }
    const sharp = token.match(SHARP_NUM_RE)
    if (sharp) {
      const num = Number(sharp[1])
      if (ordinal === num || (ordinal == null && itemNum === num)) continue
      return false
    }
    if (PURE_NUM_RE.test(token)) {
      const num = Number(token)
      if (typeof ordinal === 'number' && (!known || known.has(num))) {
        if (ordinal === num) continue
        return false
      }
      if (!lower.includes(token.toLowerCase())) return false
      continue
    }
    const riskToken = token.match(RISK_TOKEN_RE)
    if (riskToken) {
      const num = Number(riskToken[1])
      if (itemNum === num || new RegExp(`(?:^|[^a-z0-9])r0*${num}(?!\\d)`, 'i').test(text)) continue
      return false
    }
    if (!lower.includes(token.toLowerCase())) return false
  }
  return true
}

export function splitHeadingNote(text: string): { main: string; note: string } | null {
  const raw = text.trim()
  if (raw.length < 16) return null
  const close = raw[raw.length - 1]
  const open = close === '）' ? '（' : close === ')' ? '(' : ''
  if (!open) return null
  let depth = 0
  let start = -1
  for (let i = raw.length - 1; i >= 0; i--) {
    if (raw[i] === close) depth++
    else if (raw[i] === open && --depth === 0) {
      start = i
      break
    }
  }
  if (start <= 0) return null
  const main = raw.slice(0, start).trim()
  const note = raw.slice(start).trim()
  return main && note.length >= 6 ? { main, note } : null
}

const isRealElement = (value: unknown): value is HTMLElement =>
  typeof HTMLElement !== 'undefined' && value instanceof HTMLElement

const openAncestorDetails = (el: HTMLElement) => {
  for (let cur: HTMLElement | null = el; cur; cur = cur.parentElement) {
    if (cur.tagName === 'DETAILS') (cur as HTMLDetailsElement).open = true
  }
}

const findFactIn = (root: HTMLElement, anchor: string): HTMLElement | null => {
  if (root.getAttribute('data-fact') === anchor) return root
  for (const el of Array.from(root.querySelectorAll<HTMLElement>('[data-fact]'))) {
    if (el.getAttribute('data-fact') === anchor) return el
  }
  return null
}

type PagedOptions = {
  unit: string
  pageSize: number
  anchorHost?: HTMLElement
  filterable?: boolean
  ordered?: boolean
  placeholder?: string
  emptyText?: string
  plainFilter?: boolean
}

function matchesTextQuery(text: string, query: string): boolean {
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!terms.length) return true
  const hay = text.toLowerCase()
  return terms.every(term => hay.includes(term))
}

function mountPagedGroup(container: HTMLElement, items: HTMLElement[], options: PagedOptions) {
  if (items.length <= options.pageSize) return null
  const anchorHost = options.anchorHost ?? container
  const pager = new Pager(options.unit, options.pageSize)
  const ordinals = options.ordered ? computeOrderedIndices(container, items) : null
  const known = ordinals ? new Set(ordinals) : null
  const numMap = ordinals ? new Map<HTMLElement, number>() : null
  if (ordinals && numMap) {
    items.forEach((item, i) => {
      const n = ordinals[i]
      if (n !== undefined) {
        numMap.set(item, n)
        setLiNum(item, n)
      }
    })
  }
  const texts = options.filterable ? items.map(item => item.textContent ?? '') : []
  let query = ''
  let filtered = items
  const topBar = node('div', 'reading-pager-bar')
  const bottomBar = node('div', 'reading-pager-bar reading-pager-bar-bottom')
  const emptyNotice = node('p', 'muted reading-empty', options.emptyText ?? (options.filterable ? '没有匹配的风险条目。' : '暂无条目。'))
  emptyNotice.hidden = true
  let input: HTMLInputElement | null = null
  let clearBtn: HTMLElement | null = null
  let stat: HTMLElement | null = null
  if (options.filterable) {
    const filterBar = node('div', 'reading-filter')
    input = document.createElement('input')
    input.type = 'search'
    input.className = 'reading-filter-input'
    input.placeholder = options.placeholder ?? '筛选风险编号（如 R30）或关键词'
    if (typeof input.setAttribute === 'function') input.setAttribute('aria-label', input.placeholder)
    clearBtn = button('清空', () => {
      if (input) {
        input.value = ''
        applyFilter('')
        if (typeof input.focus === 'function') input.focus()
      }
    }, 'link reading-filter-clear')
    stat = node('span', 'muted reading-filter-stat')
    filterBar.append(input, clearBtn, stat)
    input.addEventListener('input', () => applyFilter(input?.value ?? ''))
    input.addEventListener('keydown', event => {
      if (event.key === 'Escape' && input?.value) {
        event.stopPropagation()
        input.value = ''
        applyFilter('')
      }
    })
    anchorHost.before(filterBar)
  }
  anchorHost.before(topBar)
  anchorHost.after(emptyNotice, bottomBar)
  const setControl = (bar: HTMLElement, control: Node | null | undefined) => {
    if (control) {
      bar.replaceChildren(control)
      bar.hidden = false
    } else {
      bar.replaceChildren()
      bar.hidden = true
    }
  }
  const redraw = () => {
    const visible = pager.slice(filtered)
    if (numMap) {
      const first = visible[0] ? numMap.get(visible[0]) : undefined
      if (first !== undefined) setOlStart(container, first)
      for (const item of visible) {
        const n = numMap.get(item)
        if (n !== undefined) setLiNum(item, n)
      }
    }
    container.replaceChildren(...visible)
    emptyNotice.hidden = filtered.length > 0
    if (stat && clearBtn) {
      const active = query.trim().length > 0
      clearBtn.hidden = !active
      stat.textContent = active ? `匹配 ${filtered.length} / ${items.length} ${options.unit}` : ''
    }
    if (filtered.length > 0) {
      setControl(topBar, pager.controls(filtered.length, redraw, false))
      setControl(bottomBar, visible.length > 3 ? pager.controls(filtered.length, redraw, true) : null)
    } else {
      setControl(topBar, null)
      setControl(bottomBar, null)
    }
  }
  const applyFilter = (next: string) => {
    query = next
    filtered = query.trim()
      ? items.filter((_, i) => options.plainFilter
        ? matchesTextQuery(texts[i] ?? '', query)
        : matchesRiskQuery(texts[i] ?? '', query, ordinals ? ordinals[i] ?? null : null, known ?? undefined))
      : items
    pager.reset()
    redraw()
  }
  redraw()
  return (anchor: string): HTMLElement | null => {
    for (let i = 0; i < items.length; i++) {
      const item = items[i]
      if (!item) continue
      const hit = findFactIn(item, anchor)
      if (hit) {
        if (query.trim()) {
          if (input) input.value = ''
          query = ''
          filtered = items
        }
        pager.locate(i)
        redraw()
        openAncestorDetails(container)
        return hit
      }
    }
    return null
  }
}

function canEnhanceElement(value: unknown): value is HTMLElement {
  if (!isRealElement(value)) return false
  return (
    typeof value.querySelectorAll === 'function' &&
    typeof value.before === 'function' &&
    typeof value.append === 'function' &&
    value.children != null &&
    typeof value.classList?.contains === 'function'
  )
}

function wrapAndPaginate(items: HTMLElement[], unit: string, pageSize = 5) {
  const first = items[0]
  if (!first || items.length <= pageSize || typeof first.before !== 'function') return null
  const host = node('div', 'reading-paged-list')
  first.before(host)
  host.append(...items)
  return mountPagedGroup(host, items, { unit, pageSize })
}

function hasRiskLabel(el: HTMLElement, stop?: HTMLElement, d = 0): boolean {
  if (d > 4 || el === stop || el.tagName === 'BUTTON') return false
  const t = (el.textContent ?? '').trim()
  if (!t) return false
  if (RISK_CAT_RE.test(t)) return true
  const kids = Array.from(el.children ?? []).filter((c): c is HTMLElement => isRealElement(c))
  return kids.length ? kids.some(c => hasRiskLabel(c, stop, d + 1)) : t.split(CAT_SPLIT_RE).some(p => RISK_CAT_RE.test(p.trim()))
}

function isRiskPage(article: HTMLElement, body: HTMLElement, ctx?: string | HTMLElement | null): boolean {
  if (typeof ctx === 'string') return isRiskCategory(ctx)
  const attr = typeof article.getAttribute === 'function' ? article.getAttribute('data-category') : null
  const cat = attr ?? (article as { dataset?: { category?: string } }).dataset?.category
  if (cat && cat.trim()) return isRiskCategory(cat)
  if (ctx && hasRiskLabel(ctx)) return true
  const h1s: HTMLElement[] = []
  for (const c of Array.from(article.children ?? [])) {
    if (!isRealElement(c)) continue
    if (c === body) break
    if (hasRiskLabel(c, body)) return true
    const h = c.tagName === 'H1' ? c : typeof c.querySelector === 'function' ? c.querySelector<HTMLElement>('h1') : null
    if (h) h1s.push(h)
  }
  const bf = Array.from(body.children ?? []).find((c): c is HTMLElement => isRealElement(c))
  if (bf?.tagName === 'H1') h1s.push(bf)
  return h1s.some(h => RISK_H1_RE.test((h.textContent ?? '').trim()))
}

type FactToken = string | Node

function childNodesOf(el: HTMLElement): Node[] {
  const raw = (el as unknown as { childNodes?: ArrayLike<Node>; _nodes?: Node[] }).childNodes
    ?? (el as unknown as { _nodes?: Node[] })._nodes
  return raw ? Array.from(raw) : []
}

function childrenOf(el: HTMLElement): HTMLElement[] {
  const raw = (el as unknown as { children?: ArrayLike<HTMLElement> }).children
  return raw ? Array.from(raw) : childNodesOf(el).filter((n): n is HTMLElement => n.nodeType === 1)
}

function hasClass(el: HTMLElement, name: string): boolean {
  return typeof el.classList?.contains === 'function'
    ? el.classList.contains(name)
    : (el.className || '').split(/\s+/).includes(name)
}

function containsNode(root: HTMLElement, target: HTMLElement): boolean {
  for (let cur: HTMLElement | null = target; cur; cur = cur.parentElement) {
    if (cur === root) return true
  }
  return false
}

function trimCellTokens(tokens: FactToken[]): FactToken[] {
  const out = tokens.slice()
  while (out.length) {
    const first = out[0]
    if (typeof first !== 'string') break
    const t = first.replace(/^\s+/, '')
    if (t) { out[0] = t; break }
    out.shift()
  }
  while (out.length) {
    const last = out[out.length - 1]
    if (typeof last !== 'string') break
    const t = last.replace(/\s+$/, '')
    if (t) { out[out.length - 1] = t; break }
    out.pop()
  }
  return out
}

function cellText(tokens: FactToken[]): string {
  return tokens.map(t => (typeof t === 'string' ? t : (t.textContent ?? ''))).join('').trim()
}

function hasCitation(tokens: FactToken[]): boolean {
  for (const t of tokens) {
    if (typeof t === 'string') { if (/\[?\s*source\s*:/i.test(t)) return true; continue }
    if (t.nodeType === 1) {
      const el = t as HTMLElement
      if (el.tagName === 'BUTTON') return true
      if (typeof el.getAttribute === 'function' && el.getAttribute('data-fact')) return true
      if (typeof el.querySelector === 'function' && el.querySelector('button, [data-fact]')) return true
      if (/\[?\s*source\s*:/i.test(el.textContent ?? '')) return true
    }
  }
  return false
}

function parseFactParagraph(p: HTMLElement, mode: 'metric' | 'relation'): FactToken[][][] | null {
  const lines: FactToken[][] = [[]]
  for (const child of childNodesOf(p)) {
    if (child.nodeType === 3) {
      const parts = (child.textContent ?? '').split(/\r?\n/)
      for (let i = 0; i < parts.length; i++) {
        if (i > 0) lines.push([])
        const part = parts[i]
        if (part) lines[lines.length - 1]?.push(part)
      }
    } else if (child.nodeType === 1 && (child as HTMLElement).tagName === 'BR') {
      lines.push([])
    } else {
      lines[lines.length - 1]?.push(child)
    }
  }
  const nonEmpty = lines.filter(line => line.some(t => (typeof t === 'string' ? t.trim().length > 0 : true)))
  if (!nonEmpty.length) return null
  const expectedCols = mode === 'metric' ? 5 : 6
  const rows: FactToken[][][] = []
  for (const line of nonEmpty) {
    const cells: FactToken[][] = [[]]
    for (const token of line) {
      if (typeof token === 'string') {
        const segs = token.split('|')
        for (let i = 0; i < segs.length; i++) {
          if (i > 0) cells.push([])
          const seg = segs[i]
          if (seg) cells[cells.length - 1]?.push(seg)
        }
      } else {
        cells[cells.length - 1]?.push(token)
      }
    }
    if (cells.length !== expectedCols) return null
    const cols = cells.map(trimCellTokens)
    if (mode === 'metric') {
      const [name, value, , , source] = cols
      if (!name || !value || !source || !cellText(name) || !cellText(value) || !hasCitation(source)) return null
      // 统一清洗指标事实行首列文件前缀；清洗后若指标名为空则不渲染伪指标行。
      const firstToken = name[0]
      if (typeof firstToken === 'string' && (DOC_FILE_PREFIX.test(firstToken) || SECONDARY_DOC_FILE_PREFIX.test(firstToken))) {
        const cleanedFirst = firstToken
          .replace(DOC_FILE_PREFIX, '')
          .replace(SECONDARY_DOC_FILE_PREFIX, '')
          .replace(STACKED_FILE_EXT, '')
          .trimStart()
        if (cleanedFirst) name[0] = cleanedFirst
        else name.shift()
        if (!cellText(name)) return null
      }
    } else {
      const [subj, rel, obj, from, to, source] = cols
      if (!subj || !rel || !obj || !from || !to || !source) return null
      if (!cellText(subj) || !cellText(rel) || !cellText(obj)) return null
      if (!/^valid_from\s*=/i.test(cellText(from)) || !/^valid_to\s*=/i.test(cellText(to)) || !hasCitation(source)) return null
    }
    rows.push(cols)
  }
  return rows
}

function stripFieldPrefix(tokens: FactToken[], prefix: RegExp): FactToken[] {
  const out = tokens.slice()
  const first = out[0]
  if (typeof first === 'string') {
    const rest = first.replace(prefix, '').trimStart()
    if (rest) out[0] = rest
    else if (out.length > 1) out.shift()
  }
  return out
}

function appendTokens(target: HTMLElement, tokens: FactToken[]) {
  for (const token of tokens) {
    target.append(typeof token === 'string' ? document.createTextNode(token) : token)
  }
}

function buildFactField(label: string, tokens: FactToken[], extra = ''): HTMLElement {
  const field = node('span', extra ? `reading-fact-field ${extra}` : 'reading-fact-field', node('span', 'reading-fact-label', label))
  const val = node('span', 'reading-fact-text')
  appendTokens(val, tokens)
  field.append(val)
  return field
}

function buildFactRow(cells: FactToken[][], mode: 'metric' | 'relation'): HTMLElement {
  const row = node('div', 'reading-fact-row')
  if (mode === 'metric') {
    const head = node('div', 'reading-fact-head')
    const name = node('span', 'reading-fact-name')
    const value = node('span', 'reading-fact-value')
    appendTokens(name, cells[0] ?? [])
    appendTokens(value, cells[1] ?? [])
    head.append(name, value)
    const meta = node('div', 'reading-fact-meta')
    if (cellText(cells[2] ?? [])) meta.append(buildFactField('口径', cells[2] ?? []))
    if (cellText(cells[3] ?? [])) meta.append(buildFactField('期间', cells[3] ?? []))
    meta.append(buildFactField('来源', cells[4] ?? [], 'reading-fact-source'))
    row.append(head, meta)
  } else {
    const head = node('div', 'reading-fact-head reading-fact-relation')
    const subj = node('span', 'reading-fact-entity')
    const rel = node('span', 'reading-fact-rel')
    const obj = node('span', 'reading-fact-entity')
    appendTokens(subj, cells[0] ?? [])
    appendTokens(rel, cells[1] ?? [])
    appendTokens(obj, cells[2] ?? [])
    head.append(subj, rel, obj)
    const meta = node('div', 'reading-fact-meta')
    meta.append(
      buildFactField('生效', stripFieldPrefix(cells[3] ?? [], /^valid_from\s*=\s*/i)),
      buildFactField('截止', stripFieldPrefix(cells[4] ?? [], /^valid_to\s*=\s*/i)),
      buildFactField('来源', cells[5] ?? [], 'reading-fact-source'),
    )
    row.append(head, meta)
  }
  return row
}

function enhanceFactParagraphs(
  body: HTMLElement,
  mode: 'metric' | 'relation',
  enhanced: Set<HTMLElement>,
  insideBlocked: (el: HTMLElement, stopAt: HTMLElement) => boolean,
  locators: Array<(anchor: string) => HTMLElement | null>,
) {
  const paragraphs = typeof body.querySelectorAll === 'function'
    ? Array.from(body.querySelectorAll<HTMLElement>('p'))
    : childrenOf(body).filter(el => el.tagName === 'P')
  for (const p of paragraphs) {
    if (enhanced.has(p) || insideBlocked(p, body)) continue
    if (typeof p.closest === 'function' && p.closest('.reading-fact-list')) continue
    const parsed = parseFactParagraph(p, mode)
    if (!parsed) continue
    const list = node('div', `reading-fact-list reading-${mode}-list`)
    if (p.id) list.id = p.id
    const rows = parsed.map(cells => buildFactRow(cells, mode))
    list.append(...rows)
    p.before(list)
    if (typeof p.remove === 'function') p.remove()
    else if (p.parentElement && typeof p.parentElement.removeChild === 'function') p.parentElement.removeChild(p)
    enhanced.add(list)
    const locate = mountPagedGroup(list, rows, {
      unit: mode === 'metric' ? '条指标' : '条关系',
      pageSize: 5,
      filterable: true,
      plainFilter: true,
      placeholder: mode === 'metric' ? '筛选指标名称、口径或期间' : '筛选实体、关系或时间',
      emptyText: mode === 'metric' ? '没有匹配的指标条目。' : '没有匹配的关系条目。',
    })
    if (locate) locators.push(locate)
  }
}

export function enhanceKnowledgeArticle(
  article: HTMLElement,
  body: HTMLElement,
  index: boolean,
  context?: string | HTMLElement | null,
) {
  if (!canEnhanceElement(article) || !canEnhanceElement(body)) return () => null
  const riskPage = isRiskPage(article, body, context)
  const locators: Array<(anchor: string) => HTMLElement | null> = []
  const enhanced = new Set<HTMLElement>()
  const insideBlocked = (el: HTMLElement, stopAt: HTMLElement) => {
    for (let cur = el.parentElement; cur && cur !== stopAt; cur = cur.parentElement) {
      if (cur.tagName === 'LI' || cur.tagName === 'TD' || cur.tagName === 'TH' || enhanced.has(cur)) return true
    }
    return false
  }
  for (const h2 of Array.from(body.querySelectorAll<HTMLElement>('h2'))) {
    if (h2.childElementCount > 0) continue
    const parts = splitHeadingNote(h2.textContent ?? '')
    if (parts) h2.replaceChildren(node('span', 'reading-heading-main', parts.main), node('span', 'reading-heading-note', parts.note))
  }
  for (const list of Array.from(body.querySelectorAll<HTMLElement>('ul, ol'))) {
    if (insideBlocked(list, body)) continue
    const items = Array.from(list.children).filter((child): child is HTMLElement => isRealElement(child) && child.tagName === 'LI')
    if (items.length <= 5) continue
    const isOl = list.tagName === 'OL'
    const numbered = isRiskListItems(items.map(item => item.textContent ?? ''))
    const orderedRisk = isOl && riskPage
    const filterable = orderedRisk || (!isOl && numbered)
    if (isOl) {
      list.classList.add('reading-paged-ol')
      if (orderedRisk) list.classList.add('reading-risk-ol')
    } else list.classList.add(numbered ? 'reading-risk-list' : 'reading-paged-ul')
    const opts: PagedOptions = { unit: '条', pageSize: 5, filterable, ordered: isOl }
    if (orderedRisk) opts.placeholder = '筛选序号（如 12）或关键词（搜数字如 "12"）'
    const locator = mountPagedGroup(list, items, opts)
    if (locator) {
      enhanced.add(list)
      locators.push(locator)
    }
  }
  for (const table of Array.from(body.querySelectorAll<HTMLTableElement>('table'))) {
    if (insideBlocked(table, body)) continue
    const tbody = table.tBodies[0]
    if (!tbody) continue
    const rows = Array.from(tbody.children).filter((child): child is HTMLElement => isRealElement(child) && child.tagName === 'TR')
    if (rows.length <= 5) continue
    const locator = mountPagedGroup(tbody, rows, { unit: '行', pageSize: 5, anchorHost: table })
    if (locator) {
      enhanced.add(table)
      enhanced.add(tbody)
      locators.push(locator)
    }
  }
  for (const rel of Array.from(article.querySelectorAll<HTMLElement>('.related'))) {
    if (insideBlocked(rel, article)) continue
    const items = Array.from(rel.children).filter(isRealElement)
    const pageSize = items.every(item => item.classList.contains('chip')) ? 10 : 5
    if (items.length <= pageSize) continue
    const locator = mountPagedGroup(rel, items, { unit: '项', pageSize })
    if (locator) {
      enhanced.add(rel)
      locators.push(locator)
    }
  }
  const category = typeof context === 'string' ? context.trim() : ''
  const factMode = !index ? (category === '指标' ? 'metric' : category === '关系' ? 'relation' : null) : null
  if (factMode) enhanceFactParagraphs(body, factMode, enhanced, insideBlocked, locators)
  for (const block of Array.from(body.querySelectorAll<HTMLElement>('p, div'))) {
    if (enhanced.has(block) || block.closest('.reading-pager-bar, .reading-filter, .reading-fact-list, [data-pager]') || block.classList.contains('related') || insideBlocked(block, body)) continue
    const links = Array.from(block.children).filter((child): child is HTMLElement =>
      isRealElement(child) && (child.tagName === 'A' || child.tagName === 'BUTTON'))
    if (links.length <= 10 || links.length !== block.childElementCount) continue
    const separatorOnly = Array.from(block.childNodes).every(child =>
      child.nodeType === 1 || (child.nodeType === 3 && SEPARATOR_TEXT_RE.test(child.textContent ?? '')))
    if (separatorOnly) {
      block.classList.add('reading-dense-links')
      const locator = mountPagedGroup(block, links, { unit: '项', pageSize: 10 })
      if (locator) {
        enhanced.add(block)
        locators.push(locator)
      }
    } else {
      block.classList.add('reading-scroll-box')
      enhanced.add(block)
    }
  }
  let skipScopes = false
  if (!index && category === '构建疑问') {
    const existing = typeof body.querySelector === 'function' ? body.querySelector('.reading-question-list') : null
    if (!existing) {
      const questionSections = childrenOf(body).filter(
        el => el.tagName === 'DETAILS' && hasClass(el, 'knowledge-section'),
      ) as HTMLDetailsElement[]
      if (questionSections.length) {
        for (const section of questionSections) {
          if (section.open) {
            section.open = false
            if (typeof Event === 'function' && typeof section.dispatchEvent === 'function') section.dispatchEvent(new Event('toggle'))
          }
        }
        const ns = childNodesOf(body).filter(n => n.nodeType !== 8 && (n.nodeType !== 3 || (n.textContent ?? '').trim() !== ''))
        const i0 = questionSections[0] ? ns.indexOf(questionSections[0]) : -1
        if (questionSections.length > 5 && i0 >= 0 && questionSections.every((el, i) => ns[i0 + i] === el)) {
          const group = node('div', 'reading-question-list')
          questionSections[0]?.before(group)
          group.append(...questionSections)
          enhanced.add(group)
          const locate = mountPagedGroup(group, questionSections, {
            unit: '条疑问',
            pageSize: 5,
            filterable: true,
            plainFilter: true,
            placeholder: '搜索疑问标题或正文关键词',
            emptyText: '没有匹配的疑问条目。',
          })
          if (locate) {
            locators.push(anchor => {
              const hit = locate(anchor)
              if (hit) {
                const owner = questionSections.find(section => containsNode(section, hit))
                if (owner && !owner.open) {
                  owner.open = true
                  if (typeof Event === 'function' && typeof owner.dispatchEvent === 'function') owner.dispatchEvent(new Event('toggle'))
                }
              }
              return hit
            })
          }
        }
        skipScopes = true
      }
    }
  }
  const scopes: HTMLElement[] = skipScopes ? [] : [body, ...Array.from(body.querySelectorAll<HTMLElement>('details.knowledge-section'))]
  for (const scope of scopes) {
    let run: HTMLElement[] = []
    const flush = () => {
      if (run.length > 8) {
        const indexLinks = index && run.filter(p => p.querySelector('a, button')).length * 2 >= run.length
        if (indexLinks) {
          const locator = wrapAndPaginate(run, '条', 5)
          if (locator) locators.push(locator)
        } else {
          const first = run[0]
          if (first && typeof first.before === 'function') {
            const box = node('div', 'reading-scroll-box')
            first.before(box)
            box.append(...run)
          }
        }
      }
      run = []
    }
    for (const child of Array.from(scope.children)) {
      if (isRealElement(child) && child.tagName === 'P' && !enhanced.has(child) && !child.classList.contains('reading-empty')) run.push(child)
      else flush()
    }
    flush()
    if (scope !== body && !scope.querySelector('.reading-pager-bar, .reading-scroll-box')) {
      const contentNodes = Array.from(scope.children).filter((child): child is HTMLElement =>
        isRealElement(child) && child.tagName !== 'SUMMARY')
      const first = contentNodes[0]
      if (first && contentNodes.length > 12 && typeof first.before === 'function') {
        const box = node('div', 'reading-scroll-box')
        first.before(box)
        box.append(...contentNodes)
      }
    }
  }
  return (anchor: string): HTMLElement | null => {
    for (const locate of locators) {
      const hit = locate(anchor)
      if (hit) return hit
    }
    const direct = findFactIn(body, anchor)
    if (direct) openAncestorDetails(direct)
    return direct
  }
}

function enhanceIssueStatus(status: HTMLElement) {
  if (!canEnhanceElement(status)) return
  const items = Array.from(status.children).filter((child): child is HTMLElement =>
    isRealElement(child) && child.tagName !== 'SUMMARY')
  wrapAndPaginate(items, '条', 5)
}

function enhanceGapSection(section: HTMLElement) {
  if (!canEnhanceElement(section)) return
  const rows = Array.from(section.children).filter((child): child is HTMLElement =>
    isRealElement(child) && child.classList.contains('gap-row'))
  wrapAndPaginate(rows, '条', 5)
}

function enhanceFindingsSection(findings: HTMLElement) {
  if (!canEnhanceElement(findings)) return
  const groups = Array.from(findings.children).filter((child): child is HTMLElement =>
    isRealElement(child) && child.tagName === 'DETAILS' && !child.classList.contains('knowledge-extra'))
  wrapAndPaginate(groups, '组', 5)
  for (const extra of Array.from(findings.querySelectorAll<HTMLElement>('details.knowledge-extra'))) {
    const paras = Array.from(extra.children).filter((child): child is HTMLElement =>
      isRealElement(child) && child.tagName === 'P')
    wrapAndPaginate(paras, '条', 5)
  }
}

export function documentRow(doc: Doc, open: () => void) {
  const row = button('', open, 'line')
  row.append(icon('documents'), node('strong', '', doc.name))
  if (doc.synthetic) row.append(node('span', 'tag', '模拟材料'))
  row.append(node('small', 'line-end', doc.date ?? ''), '›')
  return row
}

type Reader = {
  /** 版本编号，确保语言和定位均在同一范围内。 */
  version: string
  /** 当前材料及语种可用性。 */
  document: Doc
  /** 同版重名时带编号的原名。 */
  label?: string
  /** 引用的中英文定位，整份资料阅读时为空。 */
  evidence?: Evidence
}

export function documentReader(options: Reader) {
  const { version, document: doc, evidence } = options
  const reader = node('section', 'document-reader')
  const controls = node('div', 'row')
  const information = node('div')
  const content = node('div')
  let revision = 0
  let lang: Text['lang'] = 'zh'
  const select = async (language: Text['lang']) => {
    lang = language
    const request = ++revision
    const locator = language === 'zh' ? evidence?.zh : evidence?.original
    controls.replaceChildren(node('span', 'tag', language === 'zh' ? '中文正文' : '英文正文'))
    if (doc.has_original) {
      controls.append(button(language === 'zh' ? '查看英文正文' : '查看中文正文', () =>
        void select(lang === 'zh' ? 'en' : 'zh'), 'chip'))
    }
    information.replaceChildren()
    if (evidence?.as_of) information.append(node('p', 'muted', `事实截至日期 · ${evidence.as_of}`))
    if (evidence?.basis) information.append(node('p', 'muted', `统计口径 · ${evidence.basis}`))
    if (locator) {
      information.append(node('blockquote', 'notice', node('small', '', locator.start === locator.end ? `第 ${locator.start} 行` : `第 ${locator.start}–${locator.end} 行`),
        node('p', '', locator.excerpt)))
    } else if (evidence && language === 'en') {
      information.append(node('p', 'notice', '此引用没有已核验的英文行段。下方可阅读英文全文。'))
    }
    content.replaceChildren(loading('正在读取资料正文…'))
    try {
      const text = await api.text(version, doc.doc_id, language)
      if (request !== revision) return
      if (text.doc_id !== doc.doc_id || text.lang !== language) throw new Error('资料正文与当前选中的资料或语种不一致。')
      if (text.url) {
        const link = externalLink(text.url, '打开登记的原件 ↗')
        if (link) controls.append(link)
      }
      const lines = node('ol', 'source-lines')
      text.lines.forEach((line, index) => {
        const selected = locator && index + 1 >= locator.start && index + 1 <= locator.end
        const row = node('li', selected ? 'located' : '', node('span', '', line))
        if (selected && index + 1 === locator.start) row.dataset.locator = 'start'
        lines.append(row)
      })
      content.replaceChildren(lines)
      if (locator) {
        // 保留上方引用信息，仅在正文范围内滚动到行段。
        const start = lines.querySelector<HTMLElement>('[data-locator]')
        if (start) lines.scrollTop = Math.max(0, start.offsetTop - lines.offsetTop - 45)
      }
    } catch (error) {
      if (revision === request) content.replaceChildren(problem(error, () => void select(language)))
    }
  }
  reader.append(node('h2', '', options.label ?? doc.name), controls, information, content)
  void select('zh')
  return reader
}

export function evidenceReader(version: string, citation: string) {
  const body = node('div')
  const load = async () => {
    body.replaceChildren(loading('正在定位引用…'))
    try {
      const [evidence, detail] = await Promise.all([api.citation(version, citation), api.runDocuments(version)])
      const doc = detail.documents.find(item => item.doc_id === evidence.doc_id)
      if (detail.run_id !== version || evidence.cid !== citation || !doc) {
        throw new Error('当前版本中无法核对该引用的资料归属。')
      }
      body.replaceChildren(documentReader({ version, document: doc, evidence }))
    } catch (error) {
      body.replaceChildren(problem(error, () => void load()))
    }
  }
  void load()
  return body
}

const documentPages = new Map<string, Pager>()

export function renderDocuments(target: HTMLElement, version: string, dialog: Dialog, add: () => void) {
  const content = node('div')
  target.replaceChildren(node('div', 'wrap',
    node('div', 'row documents-heading', node('h1', '', '原始资料'), button('添加文档', add, 'chip documents-add')),
    content))
  const load = async () => {
    content.replaceChildren(loading())
    try {
      const detail = await api.runDocuments(version)
      if (detail.run_id !== version) throw new Error('资料清单与当前版本不一致。')
      const pager = documentPages.get(version) ?? new Pager('份', 5)
      documentPages.set(version, pager)
      const draw = () => {
        content.replaceChildren(node('p', 'muted', `当前版本的全部 ${detail.documents.length} 份输入资料。`),
          pager.controls(detail.documents.length, draw),
          ...pager.slice(detail.documents).map(doc => documentRow(doc, () =>
            dialog.show('资料详情', documentReader({ version, document: doc })))),
          pager.controls(detail.documents.length, draw, true))
      }
      draw()
    } catch (error) {
      content.replaceChildren(problem(error, () => void load()))
    }
  }
  void load()
}

export function renderArchives(target: HTMLElement, dialog: Dialog) {
  const content = node('div')
  target.replaceChildren(node('div', 'wrap', node('h1', '', '历史演示材料'),
    node('p', 'muted', '单独准备的历史记录 · 离线阅读'), content))
  const load = async () => {
    content.replaceChildren(loading())
    try {
      const archives = await api.archives()
      if (!archives.length) content.replaceChildren(node('div', 'panel muted', '暂无已登记的历史演示材料。'))
      else content.replaceChildren(...archives.map(archive => {
        const item = button('', () => dialog.show(archive.title,
          node('section', '', node('p', 'tag', '历史演示材料'), markdown(archive.markdown))), 'line')
        item.append(node('strong', '', archive.title), node('small', 'line-end', dateTime(archive.recorded_at)),
          node('span', 'tag', '历史材料'), '›')
        return item
      }))
    } catch (error) {
      content.replaceChildren(problem(error, () => void load()))
    }
  }
  void load()
}

// 仅缩短显示文字。跳转仍按本页已登记的编号，完整标题保留在提示中。
export function pageLinkLabel(title: string) {
  if (title.length <= 30) return title
  const number = title.match(/(?:制度编号[：:\s]*|^本行制度\s+)([A-Z]+\d+)\b/)?.[1]
  const name = title.match(/《([^《》]{2,36})》/)?.[1]
    ?? title.match(/制定的([^，。；（(]{2,36})[（(]制度编号/)?.[1]
  if (name && number) return number + ' ' + name
  return title
}

type KnowledgeVersion = {
  /** 当前选择的发布版本编号，用于同版目录、正文和证据查询。 */
  runId: string
  /** 由工作区给出的知识库名称和版本序号，用于阅读页与链接预览。 */
  label: string
}

export function renderKnowledge(
  target: HTMLElement, { runId: version, label: versionLabel }: KnowledgeVersion, dialog: Dialog,
  openChat: (id: string, turn: number, gap: { current: () => boolean, refresh: () => void }) => void,
) {
  const search = node('input', 'search')
  search.type = 'search'
  search.placeholder = '搜索本版知识标题或关键词'
  search.setAttribute('aria-label', '搜索本版知识')
  const tabs = node('nav', 'tabs')
  tabs.setAttribute('aria-label', '知识分类')
  const content = node('div')
  const wrap = node('div', 'wrap knowledge-reader', node('h1', '', '知识页面'), search, tabs, content)
  target.replaceChildren(wrap)
  const preview = pagePreview(wrap, target, versionLabel)
  const pager = new Pager('条')
  let directory: PageLink[] = []
  let directoryById = new Map<string, PageLink>()
  let directoryIndex: KnowledgePageIndex<PageLink> = createKnowledgePageIndex([])
  let resolvedDocNames: ReadonlyMap<string, string> = new Map()
  let docNamesPromise: Promise<Map<string, string>> | undefined
  const ensureDocNames = (): Promise<Map<string, string>> => {
    if (docNamesPromise) return docNamesPromise
    const loader = typeof api.runDocuments === 'function' ? (runId: string) => api.runDocuments(runId) : undefined
    docNamesPromise = loadRunDocumentNames(version, loader).then(names => {
      resolvedDocNames = names
      return names
    })
    return docNamesPromise
  }
  const resolveLinkSync = (link: PageLink): PageLink => {
    const known = directoryById.get(link.page_id)
    const baseTitle = known ? known.title : resolvePageDisplayTitle(link, resolvedDocNames)
    const title = replaceKnowledgeLinksInText(baseTitle, directoryIndex)
    const rawDescription = link.description !== undefined ? link.description : known?.description
    const description = typeof rawDescription === 'string'
      ? replaceKnowledgeLinksInText(rawDescription, directoryIndex)
      : rawDescription
    const snippet = typeof link.snippet === 'string'
      ? replaceKnowledgeLinksInText(link.snippet, directoryIndex)
      : link.snippet
    if (title === link.title && description === link.description && snippet === link.snippet) return link
    return {
      ...link,
      title,
      snippet,
      ...(description !== undefined ? { description } : {}),
    }
  }
  let category = ''
  let revision = 0
  let debounce: number | undefined
  const history: { nodes: Node[], scroll: number, focus?: HTMLElement }[] = []

  const back = (home: boolean) => {
    const screen = home ? history.shift() : history.pop()
    if (!screen) return
    if (home) history.length = 0
    ++revision
    preview.hide()
    content.replaceChildren(...screen.nodes)
    target.scrollTop = screen.scroll
    screen.focus?.focus({ preventScroll: true })
  }

  const openPage = (id: string, anchor?: string, targetRunId = version, targetVersionLabel = versionLabel) => {
    window.clearTimeout(debounce)
    const focus = document.activeElement
    history.push({ nodes: Array.from(content.childNodes), scroll: target.scrollTop,
      ...(focus instanceof HTMLElement && content.contains(focus) ? { focus } : {}) })
    void showPage(id, anchor, targetRunId, targetVersionLabel)
  }

  const pageControl = (link: PageLink, label = pageLinkLabel(link.title), targetRunId = version, targetVersionLabel = versionLabel) => {
    const control = button(label, () => openPage(link.page_id, undefined, targetRunId, targetVersionLabel), 'chip knowledge-related-link')
    control.setAttribute('aria-label', link.title)
    preview.bind(control, link)
    return control
  }

  let pageDialogRevision = 0
  const invalidatePageDialog = () => { pageDialogRevision += 1 }

  const cite = (citation: string, targetRunId = version) => {
    invalidatePageDialog()
    dialog.show('引用详情', evidenceReader(targetRunId, citation))
  }

  let runGraphCache: Promise<ReadingGraphPayload | null> | undefined
  const ensureRunGraph = (): Promise<ReadingGraphPayload | null> => {
    if (runGraphCache) return runGraphCache
    const pending = fetchRunGraph(version).then(graph => {
      if (!graph && runGraphCache === pending) runGraphCache = undefined
      return graph
    })
    runGraphCache = pending
    return pending
  }

  const openCitations = (citationIds: readonly string[], targetRunId = version) => {
    const unique = Array.from(new Set(citationIds.filter(Boolean)))
    const first = unique[0]
    if (!first) return
    if (unique.length === 1) {
      cite(first, targetRunId)
      return
    }
    invalidatePageDialog()
    const list = node('div', 'v2-citation-dialog', ...unique.map((citationId, index) => {
      const label = resolveCitationLabel(citationId, resolvedDocNames) ?? `原始来源 ${index + 1}`
      return button(label, () => cite(citationId, targetRunId), 'line v2-citation-item')
    }))
    dialog.show('原始文档来源', list)
  }

  const splitIssueDocSuffix = (title: string): { prefix: string; docId: string } | null => {
    const match = title.match(/^(.+?)（([^（）]+)）$/)
    if (!match) return null
    const prefix = match[1]
    const docId = match[2]
    if (!prefix || !docId) return null
    if (!resolvedDocNames.has(docId) && !/^(?:d[-_]?\d+|doc[-_][a-z0-9_-]+|doc\d+)$/i.test(docId)) return null
    return { prefix, docId }
  }
  const formatIssueTitle = (title: string): string => {
    const parsed = splitIssueDocSuffix(title)
    if (!parsed) return title
    const docIds = new Set<string>([parsed.docId])
    for (const item of directory) {
      const other = splitIssueDocSuffix(item.title)
      if (other && other.prefix === parsed.prefix) docIds.add(other.docId)
    }
    const ordered = [...docIds].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }) || (a < b ? -1 : a > b ? 1 : 0))
    const index = ordered.indexOf(parsed.docId) + 1
    return `${parsed.prefix}（同名资料 ${index}）`
  }
  const formatIssuePageLink = (resolved: PageLink): PageLink => {
    const title = formatIssueTitle(resolved.title)
    return title === resolved.title ? resolved : { ...resolved, title }
  }
  // 仅按同版唯一页 ID 解析构建疑问中的内部页名：可点击白名单严格限于本页登记 links，纯展示按同版完整目录补全中文名。
  const createIssueLinkResolver = (allowedPages?: readonly PageLink[]) => {
    if (!allowedPages) {
      return (targetRef: string): PageLink | null => {
        const lookup = directoryIndex.resolve(targetRef)
        return lookup.status === 'found' ? formatIssuePageLink(lookup.page) : null
      }
    }
    return (targetRef: string): PageLink | null => {
      const resolved = resolveClickableKnowledgeLink(targetRef, allowedPages, directoryIndex, resolveLinkSync)
      return resolved ? formatIssuePageLink(resolved) : null
    }
  }
  const createIssueDisplayResolver = (extraPages?: readonly PageLink[]) => {
    const extraIndex = extraPages && extraPages.length > 0 ? createKnowledgePageIndex(extraPages, resolveLinkSync) : null
    return (targetRef: string): PageLink | null => {
      const dirHit = directoryIndex.resolve(targetRef)
      if (dirHit.status === 'found') return formatIssuePageLink(dirHit.page)
      if (dirHit.status === 'ambiguous') return null
      const extraHit = extraIndex?.resolve(targetRef)
      return extraHit?.status === 'found' ? formatIssuePageLink(extraHit.page) : null
    }
  }

  const issueMetricPageCache = new Map<string, Promise<{ markdown: string; citations: readonly string[] } | null>>()
  const loadIssueMetricPage = (pageId: string): Promise<{ markdown: string; citations: readonly string[] } | null> => {
    const cacheKey = `${version}\0${pageId}`
    const cached = issueMetricPageCache.get(cacheKey)
    if (cached) return cached
    const pending = Promise.resolve()
      .then(() => api.page(version, pageId))
      .then(page => (
        page && page.page && page.page.page_id === pageId && typeof page.markdown === 'string'
          ? { markdown: page.markdown, citations: Array.isArray(page.citations) ? page.citations : [] }
          : null
      ))
      .catch(() => null)
    issueMetricPageCache.set(cacheKey, pending)
    return pending
  }
  const buildIssueCard = (
    rawItem: string,
    statusLabel: string,
    format: Parameters<typeof markdown>[1],
    pageLinks?: readonly PageLink[],
  ) =>
    {
      const resolveIssueLink = createIssueLinkResolver(pageLinks)
      const resolveIssueDisplay = createIssueDisplayResolver(pageLinks)
      const metricEntries: Array<{
        link: PageLink
        control: HTMLElement
        initialBodyToken: string
        summaryLabel: string
      }> = []
      const card = renderBuildIssueCard(rawItem, statusLabel, () => markdown(rawItem, format, true), resolveIssueLink, link => {
        const control = pageControl(link)
        if (isBuildIssueMetricCategory(link.category) || /^metrics(?:[-_:]|$)/i.test(link.page_id.trim())) {
          const rawTitle = link.title.trim().replace(/\s+/g, ' ')
          const cleanTitle = rawTitle.replace(/^[「『《]+/, '').replace(/[」』》]+$/, '').trim()
          if (cleanTitle) {
            const baseTitle = cleanTitle
              .replace(/\s*(?:[·•・:：\-—]\s*)?指标(?:汇总页?)?$/, '')
              .replace(/^[「『《]+/, '')
              .replace(/[」』》]+$/, '')
              .trim() || cleanTitle
            const initialBodyToken = isBuildIssueMetricCategory(link.category)
              ? (/指标$/.test(cleanTitle) ? `「${cleanTitle}」` : `「${cleanTitle}·指标」`)
              : `「${cleanTitle}」`
            metricEntries.push({
              link,
              control,
              initialBodyToken,
              summaryLabel: `《${baseTitle}》指标汇总页`,
            })
          }
        }
        return control
      }, resolvedDocNames, resolveIssueDisplay)
      const tokenCounts = new Map<string, number>()
      for (const entry of metricEntries) {
        tokenCounts.set(entry.initialBodyToken, (tokenCounts.get(entry.initialBodyToken) ?? 0) + 1)
      }
      const replaceCardText = (fromText: string, toText: string) => {
        if (!fromText || fromText === toText || typeof card.querySelectorAll !== 'function') return
        for (const valueEl of Array.from(card.querySelectorAll<HTMLElement>('.v2-issue-value'))) {
          if (valueEl.childElementCount > 0) continue
          const text = valueEl.textContent ?? ''
          if (text.includes(fromText)) valueEl.textContent = text.split(fromText).join(toText)
        }
      }
      for (const entry of metricEntries) {
        const canReplaceBody = tokenCounts.get(entry.initialBodyToken) === 1
        const summaryBodyToken = `「${entry.summaryLabel}」`
        entry.control.textContent = entry.summaryLabel
        entry.control.setAttribute('aria-label', entry.summaryLabel)
        if (canReplaceBody) replaceCardText(entry.initialBodyToken, summaryBodyToken)
        const lineNumber = findUniqueIssueMetricLine(rawItem, entry.link.page_id, resolveIssueLink)
        if (lineNumber === null) continue
        void loadIssueMetricPage(entry.link.page_id).then(metricPage => {
          if (!metricPage || card.isConnected === false) return
          const metricLabel = extractIssueMetricLabel(metricPage.markdown, entry.link.page_id, lineNumber, metricPage.citations)
          if (!metricLabel) return
          entry.control.textContent = metricLabel
          entry.control.setAttribute('aria-label', metricLabel)
          if (canReplaceBody) replaceCardText(summaryBodyToken, `「${metricLabel}」`)
        })
      }
      return card
    }

  const renderV2Directory = (
    kind: V2CategoryKind,
    pages: PageLink[],
    graph: ReadingGraphPayload | null,
    draw: () => void,
  ): boolean => {
    const callbacks: V2TableCallbacks = {
      openPage: id => openPage(id),
      openCitations,
      docNames: resolvedDocNames,
      bindPreview: (el, link) => preview.bind(el, link),
      focusMetric: metricId => {
        const event = typeof CustomEvent === 'function'
          ? new CustomEvent('wiki-focus-metric', { detail: metricId, bubbles: true })
          : Object.assign(new Event('wiki-focus-metric', { bubbles: true }), { detail: metricId })
        wrap.dispatchEvent(event)
      },
      focusRecord: detail => {
        const event = typeof CustomEvent === 'function'
          ? new CustomEvent('wiki-focus-record', { detail, bubbles: true })
          : Object.assign(new Event('wiki-focus-record', { bubbles: true }), { detail })
        wrap.dispatchEvent(event)
      },
    }
    if (kind === 'metric') {
      if (!graph) return false
      const { rows, unmatchedPages } = buildMetricRows(pages, graph, resolveLinkSync, directoryById)
      if (!rows.length) return false
      const visible = pager.slice(rows)
      content.replaceChildren(
        pager.controls(rows.length, draw),
        renderMetricTable(visible, callbacks),
        pager.controls(rows.length, draw, true),
        ...(unmatchedPages.length > 0 ? [renderUnmatchedPagesSection(unmatchedPages, id => openPage(id), (el, link) => preview.bind(el, link))] : []),
      )
      return true
    }
    if (kind === 'relation') {
      if (!graph) return false
      const { rows, unmatchedPages } = buildRelationRows(pages, graph, resolveLinkSync, directoryById)
      if (!rows.length) return false
      const visible = pager.slice(rows)
      content.replaceChildren(
        pager.controls(rows.length, draw),
        renderRelationTable(visible, callbacks),
        pager.controls(rows.length, draw, true),
        ...(unmatchedPages.length > 0 ? [renderUnmatchedPagesSection(unmatchedPages, id => openPage(id), (el, link) => preview.bind(el, link))] : []),
      )
      return true
    }
    if (!pages.length) return false
    const rows = buildEntityRows(pages, graph, resolveLinkSync)
    const visible = pager.slice(rows)
    content.replaceChildren(
      pager.controls(rows.length, draw),
      renderEntityTable(visible, callbacks),
      pager.controls(rows.length, draw, true),
    )
    return true
  }

  const leadingWikiMarkerRe = /^[\[［]\s*[\[［]\s*[^\[\]［］\n]+?\s*[\]］]\s*[\]］]/

  const references = (
    page: Page,
    issue = false,
    openTarget: (id: string, anchor?: string) => void = openPage,
    openCite: (citation: string) => void = cite,
    pageIndex: KnowledgePageIndex<PageLink> = directoryIndex,
    resolvePageLink: (link: PageLink) => PageLink = resolveLinkSync,
  ): Reference => {
    return {
      pattern: issue
        ? /[\[［]\s*[\[［]\s*[^\[\]［］\n]+?\s*[\]］]\s*[\]］](?: \[定位事实\]\(\.\.\/(?:wiki\/)?(?:entities|relations|metrics|open_questions)\/[a-zA-Z0-9_-]+\.md#fact-[a-f0-9]{32}\))?|\[[^\[\]\n]+\]/g
        : /[\[［]\s*[\[［]\s*[^\[\]［］\n]+?\s*[\]］]\s*[\]］]|\[[^\[\]\n]+\]/g,
      resolve: marker => {
        if (WIKI_LINK_START_RE.test(marker)) {
          // 路径只用于识别事实定位标记，跳转严格使用当前详情登记的同版唯一目标编号。
          const wikiPart = leadingWikiMarkerRe.exec(marker)?.[0]
          const parsed = wikiPart ? parseKnowledgeLinkMarker(wikiPart) : null
          if (!parsed?.target) return null
          const link = resolveClickableKnowledgeLink(parsed.target, page.links, pageIndex, resolvePageLink)
          if (!link) return null
          const anchor = issue ? /#(fact-[a-f0-9]{32})\)$/.exec(marker)?.[1] : undefined
          const short = pageLinkLabel(link.title)
          const caption = page.page.category === '知识索引' || short.length <= 30 ? short : `${short.slice(0, 29)}…`
          const label = anchor ? `${caption} · 定位事实` : caption
          return { label, title: `查看${link.title}${anchor ? '并定位事实' : ''}`, pageLink: true,
            preview: control => preview.bind(control, link), open: () => openTarget(link.page_id, anchor) }
        }
        const raw = marker.slice(1, -1)
        const index = /^[1-9]\d*$/.test(raw) ? Number(raw) - 1 : page.citations.indexOf(raw)
        const citation = page.citations[index]
        const label = issue ? `核对原文 [${index + 1}]` : marker
        return citation ? { label, title: `查看引用 ${marker}`, open: () => openCite(citation) } : null
      },
      plainText: marker => {
        if (!WIKI_LINK_START_RE.test(marker)) return null
        const wikiPart = leadingWikiMarkerRe.exec(marker)?.[0]
        if (!wikiPart) return null
        return resolveKnowledgeLinkDisplay(wikiPart, pageIndex)
      },
    }
  }

  const detailGroup = (label: string, ...children: HTMLElement[]) => node('details', 'knowledge-extra',
    node('summary', '', label), node('div', 'related', ...children))

  /** 图谱知识页弹窗：复用同版 API、安全 Markdown 渲染与 Dialog，关闭后保持图谱画布状态，并过滤异步过期请求。 */
  const openPageDialog = async (id: string, anchor?: string): Promise<void> => {
    const pageId = id.trim()
    if (!pageId || typeof dialog?.show !== 'function') return
    const request = ++pageDialogRevision
    preview.hide()
    const host = node('div', 'v2-page-dialog', loading('正在读取知识页面…'))
    const initialTitle = directoryById.get(pageId)?.title ?? '知识页面'
    dialog.show(initialTitle, host)
    const dialogEl = dialog.element as (HTMLDialogElement | undefined)
    if (dialogEl && typeof dialogEl.addEventListener === 'function') {
      dialogEl.addEventListener('close', () => {
        if (request === pageDialogRevision) invalidatePageDialog()
      }, { once: true })
    }
    const isActive = (): boolean => {
      if (request !== pageDialogRevision) return false
      if (wrap.isConnected === false) return false
      if (dialogEl && typeof dialogEl.showModal === 'function' && !dialogEl.open) return false
      const dialogBody = dialog.body as (HTMLElement | undefined)
      if (dialogBody && typeof dialogBody.contains === 'function' && !dialogBody.contains(host)) return false
      return true
    }
    try {
      const page = await api.page(version, pageId)
      if (page.page.page_id !== pageId) throw new Error('收到的页面与当前知识条目不一致。')
      if (!isActive()) return
      const missingLinks = [page.page, ...page.links, ...(page.backlinks ?? []), ...(page.split_pages ?? [])]
        .filter(link => !directoryById.has(link.page_id))
      if (missingLinks.length && needsDocumentNames(missingLinks)) {
        await ensureDocNames()
        if (!isActive()) return
      }
      const resolvedPage = resolveLinkSync(page.page)
      const displayTitle = resolvedPage.title
      const openInDialog = (nextId: string, nextAnchor?: string) => {
        void openPageDialog(nextId, nextAnchor)
      }
      const dialogPageControl = (link: PageLink, label = pageLinkLabel(link.title)) => {
        const control = button(label, () => openInDialog(link.page_id), 'chip knowledge-related-link')
        control.setAttribute('aria-label', link.title)
        preview.bind(control, link)
        return control
      }
      const index = page.page.category === '知识索引'
      const body = markdown(page.markdown, references(page, page.page.category === '构建疑问', openInDialog), true)
      const first = body.firstElementChild
      const heading = first?.tagName === 'H1' && isSamePageHeading(first.textContent, page.page, displayTitle) ? first : null
      if (heading && heading.textContent !== displayTitle) {
        if (typeof heading.replaceChildren === 'function') heading.replaceChildren(displayTitle)
        else heading.textContent = displayTitle
      }
      const title = heading ?? node('h1', '', displayTitle)
      if (index) separateIndexLinks(body)
      const sections = foldKnowledgeSections(body, index)
      const actions = node('div', 'knowledge-actions v2-page-dialog-actions')
      let syncSections: (() => void) | null = null
      if (sections.length) {
        const toggle = button('全部收起', () => {
          const open = sections.every(section => !section.open)
          for (const section of sections) section.open = open
          update()
        }, 'chip')
        const update = () => { toggle.textContent = sections.some(section => section.open) ? '全部收起' : '全部展开' }
        syncSections = update
        for (const section of sections) section.addEventListener('toggle', update)
        update()
        actions.append(toggle)
      }
      const description = pageDescription(resolvedPage)
      const aliases = page.aliases ?? []
      const pageInfo = node('details', 'knowledge-page-info', node('summary', '', '页面信息'),
        node('div', '', node('div', '', `页面编号 · ${pageId}`),
          aliases.length > 0 && node('div', '', `别名 · ${aliases.join('、')}`)))
      pageInfo.name = 'knowledge-page-meta'
      const meta = node('div', 'knowledge-meta', node('small', '', `${page.page.category} · ${versionLabel}`), pageInfo)
      const backlinks = page.backlinks
      const splits = page.split_pages ?? []
      const observation = [backlinks && `引用此页 · ${backlinks.length}`, splits.length && '拆分记录'].filter(Boolean).join(' / ')
      if (observation) {
        const trace = node('details', 'knowledge-observation', node('summary', '', observation),
          splits.length > 0 && node('section', '', node('strong', '', '拆分记录'),
            node('div', 'related', ...splits.map(link => dialogPageControl(resolveLinkSync(link))))),
          backlinks && node('section', '', node('strong', '', '引用此页的知识页面'),
            backlinks.length ? node('div', 'related', ...backlinks.map(link => dialogPageControl(resolveLinkSync(link))))
              : node('p', 'muted', '暂无反向引用。')))
        trace.name = pageInfo.name
        meta.append(trace)
      }
      const article = node('article', 'knowledge-article v2-page-dialog-article', title,
        description && node('p', 'knowledge-description', description), meta, body)
      if (!index && page.links.length) {
        article.append(detailGroup('关联页面', ...page.links.map(link => dialogPageControl(resolveLinkSync(link)))))
      }
      if (page.citations.length) {
        article.append(detailGroup('来源', ...page.citations.map((citation, position) =>
          button(`引用 ${position + 1}`, () => cite(citation), 'chip'))))
      }
      const revealFact = enhanceKnowledgeArticle(article, body, index, page.page.category)
      syncSections?.()
      host.replaceChildren(...(actions.childNodes.length ? [actions, article] : [article]))
      if (displayTitle !== initialTitle && isActive()) {
        dialog.show(displayTitle, host)
      }
      if (anchor) {
        const fact = revealFact(anchor) ?? (typeof body.querySelector === 'function' ? body.querySelector<HTMLElement>(`[data-fact="${anchor}"]`) : null)
        if (fact) {
          const section = typeof fact.closest === 'function' ? fact.closest('details') : null
          if (section) section.open = true
          syncSections?.()
          if (fact.classList && typeof fact.classList.add === 'function') fact.classList.add('fact-located')
          if (typeof fact.scrollIntoView === 'function') fact.scrollIntoView({ block: 'center' })
        } else {
          article.prepend(node('p', 'notice', '当前知识页没有登记的事实位置。'))
        }
      }
    } catch (error) {
      if (isActive()) host.replaceChildren(problem(error, () => void openPageDialog(pageId, anchor)))
    }
  }

  const showPage = async (id: string, anchor?: string, targetRunId = version, targetVersionLabel = versionLabel) => {
    const request = ++revision
    preview.hide()
    const backLabel = category === '已选中疑问'
      ? '← 返回已选中疑问'
      : category === '全部疑问'
        ? '← 返回全部疑问'
        : category === '待解决问题'
          ? '← 返回构建发现'
          : '← 返回目录'
    const actions = node('div', 'knowledge-actions', button(backLabel, () => back(true), 'link'))
    if (history.length > 1) actions.append(button('返回上一页', () => back(false), 'link'))
    content.replaceChildren(actions, loading('正在读取知识页面…'))
    target.scrollTop = 0
    const isCurrentVersion = targetRunId === version
    try {
      const page = await api.page(targetRunId, id)
      if (page.page.page_id !== id) throw new Error('收到的页面与当前知识条目不一致。')
      if (request !== revision) return
      let resolveForPage = resolveLinkSync
      let indexForPage = directoryIndex
      if (isCurrentVersion) {
        const missingLinks = [page.page, ...page.links, ...(page.backlinks ?? []), ...(page.split_pages ?? [])]
          .filter(link => !directoryById.has(link.page_id))
        if (missingLinks.length && needsDocumentNames(missingLinks)) {
          await ensureDocNames()
          if (request !== revision) return
        }
      } else {
        const loader = typeof api.runDocuments === 'function' ? (runId: string) => api.runDocuments(runId) : undefined
        const histDocNames = await loadRunDocumentNames(targetRunId, loader)
        if (request !== revision) return
        const histLinks = [page.page, ...page.links, ...(page.backlinks ?? []), ...(page.split_pages ?? [])]
        const histIndex = createKnowledgePageIndex(histLinks, link => ({
          ...link,
          title: resolvePageDisplayTitle(link, histDocNames),
        }))
        indexForPage = histIndex
        resolveForPage = (link: PageLink) => {
          const title = replaceKnowledgeLinksInText(resolvePageDisplayTitle(link, histDocNames), histIndex)
          return title === link.title ? link : { ...link, title }
        }
      }
      const resolvedPage = resolveForPage(page.page)
      const displayTitle = resolvedPage.title
      const index = page.page.category === '知识索引'
      const openInTarget = (nextId: string, nextAnchor?: string) => openPage(nextId, nextAnchor, targetRunId, targetVersionLabel)
      const citeInTarget = (citation: string) => cite(citation, targetRunId)
      const body = markdown(page.markdown, references(page, page.page.category === '构建疑问', openInTarget, citeInTarget, indexForPage, resolveForPage), true)
      const first = body.firstElementChild
      const heading = first?.tagName === 'H1' && isSamePageHeading(first.textContent, page.page, displayTitle) ? first : null
      if (heading && heading.textContent !== displayTitle) {
        if (typeof heading.replaceChildren === 'function') heading.replaceChildren(displayTitle)
        else heading.textContent = displayTitle
      }
      const title = heading ?? node('h1', '', displayTitle)
      if (index) separateIndexLinks(body)
      const sections = foldKnowledgeSections(body, index)
      let syncSections: (() => void) | null = null
      if (sections.length) {
        const toggle = button('全部收起', () => {
          const open = sections.every(section => !section.open)
          for (const section of sections) section.open = open
          update()
        }, 'chip')
        const update = () => { toggle.textContent = sections.some(section => section.open) ? '全部收起' : '全部展开' }
        syncSections = update
        for (const section of sections) section.addEventListener('toggle', update)
        update()
        actions.append(toggle)
      }
      const description = pageDescription(resolvedPage)
      const aliases = page.aliases ?? []
      const pageInfo = node('details', 'knowledge-page-info', node('summary', '', '页面信息'),
        node('div', '', node('div', '', `页面编号 · ${id}`),
          aliases.length > 0 && node('div', '', `别名 · ${aliases.join('、')}`)))
      pageInfo.name = 'knowledge-page-meta'
      const meta = node('div', 'knowledge-meta', node('small', '', `${page.page.category} · ${targetVersionLabel}`),
        pageInfo)
      const backlinks = page.backlinks
      const splits = page.split_pages ?? []
      const observation = [backlinks && `引用此页 · ${backlinks.length}`, splits.length && '拆分记录'].filter(Boolean).join(' / ')
      if (observation) {
        const trace = node('details', 'knowledge-observation', node('summary', '', observation),
          splits.length > 0 && node('section', '', node('strong', '', '拆分记录'),
            node('div', 'related', ...splits.map(link => pageControl(resolveForPage(link), undefined, targetRunId, targetVersionLabel)))),
          backlinks && node('section', '', node('strong', '', '引用此页的知识页面'),
            backlinks.length ? node('div', 'related', ...backlinks.map(link => pageControl(resolveForPage(link), undefined, targetRunId, targetVersionLabel)))
              : node('p', 'muted', '暂无反向引用。')))
        trace.name = pageInfo.name
        meta.append(trace)
      }
      const article = node('article', 'panel knowledge-article', title,
        description && node('p', 'knowledge-description', description), meta, body)
      if (!index && page.links.length) article.append(detailGroup('关联页面', ...page.links.map(link => pageControl(resolveForPage(link), undefined, targetRunId, targetVersionLabel))))
      if (page.citations.length) article.append(detailGroup('来源', ...page.citations.map((citation, position) =>
        button(`引用 ${position + 1}`, () => citeInTarget(citation), 'chip'))))
      const revealFact = enhanceKnowledgeArticle(article, body, index, page.page.category)
      syncSections?.()
      content.replaceChildren(actions, article)
      if (anchor) {
        const fact = revealFact(anchor) ?? body.querySelector<HTMLElement>(`[data-fact="${anchor}"]`)
        if (fact) {
          const section = fact.closest('details')
          if (section) section.open = true
          syncSections?.()
          fact.classList.add('fact-located')
          fact.scrollIntoView({ block: 'center' })
        } else article.prepend(node('p', 'notice', '当前知识页没有登记的事实位置。'))
      }
    } catch (error) {
      if (request === revision) content.replaceChildren(actions, problem(error, () => void showPage(id, anchor, targetRunId, targetVersionLabel)))
    }
  }

  const gapList = (title: string, items: Gap[]) => node('section', 'panel',
    node('h2', '', title),
    ...(items.length ? items.map(gap => node('div', 'gap-row', node('p', '', gap.message),
      gap.chat_id !== null && gap.turn_no !== null && button(`返回原始问题 · 第 ${gap.turn_no} 轮`, () => {
        const request = revision
        if (gap.chat_id !== null && gap.turn_no !== null) openChat(gap.chat_id, gap.turn_no, {
          current: () => wrap.isConnected && request === revision && category === '全部疑问',
          refresh: () => void showIssues('all', { retryChatGaps: true }),
        })
      }, 'link'),
    )) : [node('p', 'muted', '暂无记录。')]),
  )

  // 从同版的已发布疑问页读取允许跳转的目标。报告摘要和临时缺口仅显示文字。
  const getIssueCardVisibleText = (card: HTMLElement): string => {
    const parts: string[] = []
    for (const child of Array.from(card.childNodes ?? [])) {
      if (child && typeof child === 'object' && 'tagName' in child && (child as HTMLElement).tagName === 'DETAILS') {
        continue
      }
      parts.push(child.textContent ?? '')
    }
    return parts.join(' ')
  }

  const issueGroup = (entry: PageLink, initiallyOpen: boolean) => {
    const body = node('div', 'gap-row')
    const group = node('details', '', node('summary', '', formatIssueTitle(entry.title)), body)
    const load = async () => {
      body.replaceChildren(loading('正在读取构建疑问…'))
      try {
        const page = await api.page(version, entry.page_id)
        if (page.page.page_id !== entry.page_id) throw new Error('收到的疑问页与当前知识条目不一致。')
        const format = references(page, true)
        const grouped = groupBuildIssues(page.markdown).map(({ label, items }) => ({
          label,
          cards: items.map(item => buildIssueCard(item, label, format, page.links)),
        }))
        const totalCards = grouped.reduce((sum, item) => sum + item.cards.length, 0)
        const listHost = node('div', 'v2-issue-groups')
        const renderGrouped = (query: string): number => {
          const trimmed = query.trim()
          if (!trimmed) {
            listHost.replaceChildren(...grouped.map(({ label, cards }) => {
              const status = node('details', 'knowledge-issue-status', node('summary', '', `${label} · ${cards.length}`), ...cards)
              status.open = label !== '已解决'
              enhanceIssueStatus(status)
              return status
            }))
            return totalCards
          }
          let matchedCount = 0
          const filteredSections: HTMLElement[] = []
          for (const { label, cards } of grouped) {
            const matched = cards.filter(card => matchesTextQuery(getIssueCardVisibleText(card), trimmed))
            if (!matched.length) continue
            matchedCount += matched.length
            const status = node('details', 'knowledge-issue-status', node('summary', '', `${label} · ${matched.length}`), ...matched)
            status.open = true
            filteredSections.push(status)
          }
          listHost.replaceChildren(...(filteredSections.length ? filteredSections : [node('p', 'muted reading-empty', '没有匹配的疑问条目。')]))
          return matchedCount
        }
        renderGrouped('')
        if (totalCards > 0) {
          const filterBar = node('div', 'reading-filter v2-issue-filter')
          const input = node('input', 'reading-filter-input')
          input.type = 'search'
          input.placeholder = '搜索疑问标题、正文或关联知识'
          input.setAttribute('aria-label', input.placeholder)
          const stat = node('span', 'muted reading-filter-stat')
          const clearBtn = button('清空', () => {
            input.value = ''
            apply('')
            if (typeof input.focus === 'function') input.focus()
          }, 'link reading-filter-clear')
          clearBtn.hidden = true
          const apply = (next: string) => {
            const matched = renderGrouped(next)
            const active = next.trim().length > 0
            clearBtn.hidden = !active
            stat.textContent = active ? `匹配 ${matched} / ${totalCards} 条疑问` : ''
          }
          input.addEventListener('input', () => apply(input.value))
          input.addEventListener('keydown', event => {
            if (event.key === 'Escape' && input.value) {
              event.stopPropagation()
              input.value = ''
              apply('')
            }
          })
          filterBar.append(input, clearBtn, stat)
          body.replaceChildren(filterBar, listHost)
        } else {
          body.replaceChildren(listHost)
        }
      } catch (error) {
        body.replaceChildren(problem(error, () => void load()))
      }
    }
    group.addEventListener('toggle', () => {
      if (group.open && !body.hasChildNodes()) void load()
    })
    group.open = initiallyOpen
    return group
  }

  let issueBrowserModulePromise: Promise<typeof import('./issue-browser')> | undefined
  let issuesPayload: RunIssuesPayload | null = null
  let issuesPromise: Promise<RunIssuesPayload> | undefined
  let issueTabCounts: { selectedCount: number | null; totalCount: number } | null = null
  let publishedRunIdsPromise: Promise<ReadonlySet<string>> | undefined
  const historicalPagesByRun = new Map<string, ReadonlySet<string>>()
  const historicalPagesPromises = new Map<string, Promise<ReadonlySet<string> | null>>()
  let chatGapsState: ChatGapsState = { status: 'loading' }
  let chatGapsLoaded = false

  const isDisconnected = (): boolean => wrap.isConnected === false
  void [gapList, issueGroup, enhanceGapSection, enhanceFindingsSection]

  const loadIssueBrowser = () => {
    if (!issueBrowserModulePromise) {
      issueBrowserModulePromise = import('./issue-browser').catch(error => {
        issueBrowserModulePromise = undefined
        throw error
      })
    }
    return issueBrowserModulePromise
  }

  const ensureRunIssues = async (): Promise<{
    mod: typeof import('./issue-browser')
    payload: RunIssuesPayload
  }> => {
    const mod = await loadIssueBrowser()
    if (!issuesPromise) {
      const pending = mod.fetchRunIssues(version).then(payload => {
        issuesPayload = payload
        issueTabCounts = mod.resolveIssueTabCounts(payload)
        return payload
      }).catch(error => {
        if (issuesPromise === pending) issuesPromise = undefined
        throw error
      })
      issuesPromise = pending
    }
    const [payload] = await Promise.all([issuesPromise, ensureDocNames().catch(() => resolvedDocNames)])
    return { mod, payload }
  }

  const ensurePublishedRunIds = (): Promise<ReadonlySet<string>> => {
    if (publishedRunIdsPromise) return publishedRunIdsPromise
    const pending = Promise.all([api.libraries(), api.runs()]).then(([libraries, runs]) => {
      const ids = new Set<string>([version])
      const owner = libraries.find(lib => !lib.archived && lib.run_ids.includes(version))
      if (!owner) return ids
      const unavailable = new Set<string>([
        ...(owner.candidate_run_ids ?? []),
        ...(owner.discarded_run_ids ?? []),
      ])
      const ready = new Set<string>(runs.filter(run => run.status === 'ready').map(run => run.run_id))
      for (const runId of owner.run_ids) {
        if (ready.has(runId) && !unavailable.has(runId)) ids.add(runId)
      }
      return ids
    }).catch(() => new Set<string>([version]))
    publishedRunIdsPromise = pending
    return pending
  }

  const buildHistoricalAccess = async (payload: RunIssuesPayload): Promise<HistoricalVersionAccess> => {
    const hasHistorical = payload.rounds.some(round => round.run_id !== version)
    const publishedRunIds = hasHistorical ? await ensurePublishedRunIds() : new Set<string>([version])
    historicalPagesByRun.set(version, new Set(directoryById.keys()))
    const ensurePages = (runId: string): Promise<ReadonlySet<string> | null> => {
      if (!publishedRunIds.has(runId)) return Promise.resolve(null)
      const cached = historicalPagesByRun.get(runId)
      if (cached) return Promise.resolve(cached)
      const existing = historicalPagesPromises.get(runId)
      if (existing) return existing
      const pending = api.pages(runId).then(pages => {
        const ids = new Set(pages.map(page => page.page_id))
        historicalPagesByRun.set(runId, ids)
        return ids
      }).catch(() => {
        historicalPagesPromises.delete(runId)
        return null
      })
      historicalPagesPromises.set(runId, pending)
      return pending
    }
    return { publishedRunIds, pagesByRunId: historicalPagesByRun, ensurePages }
  }

  const loadChatGaps = async (force = false): Promise<ChatGapsState> => {
    if (chatGapsLoaded && !force && chatGapsState.status === 'ready') return chatGapsState
    chatGapsState = { status: 'loading' }
    try {
      const [gaps, chats] = await Promise.all([api.gaps(version), api.chats(version)])
      const names = new Map(chats.map(chat => [chat.chat_id, chat.title]))
      const entries: ChatGapEntry[] = gaps
        .filter(gap => gap.origin === 'chat')
        .map(gap => {
          const title = gap.chat_id ? names.get(gap.chat_id) : undefined
          return {
            message: gap.message,
            chat_id: gap.chat_id,
            turn_no: gap.turn_no,
            ...(title ? { chat_title: title } : {}),
          }
        })
      chatGapsLoaded = true
      chatGapsState = { status: 'ready', items: entries }
      return chatGapsState
    } catch (error) {
      chatGapsLoaded = false
      chatGapsState = {
        status: 'error',
        error,
        retry: () => { void showIssues('all', { retryChatGaps: true }) },
      }
      return chatGapsState
    }
  }

  const showIssues = async (mode: 'selected' | 'all', options?: { retryChatGaps?: boolean }) => {
    category = mode === 'selected' ? '已选中疑问' : '全部疑问'
    search.value = ''
    window.clearTimeout(debounce)
    history.length = 0
    preview.hide()
    drawTabs()
    const request = ++revision
    if (!issuesPayload) content.replaceChildren(loading('正在读取疑问清单…'))
    target.scrollTop = 0
    try {
      const issuesTask = ensureRunIssues()
      const chatTask = mode === 'all' ? loadChatGaps(Boolean(options?.retryChatGaps)) : null
      const [{ mod, payload }, chatState] = await Promise.all([
        issuesTask,
        chatTask ?? Promise.resolve<ChatGapsState>({ status: 'loading' }),
      ])
      if (request !== revision || isDisconnected()) return
      const historicalAccess = await buildHistoricalAccess(payload)
      if (request !== revision || isDisconnected()) return
      drawTabs()
      const callbacks = {
        openPage: (pageId: string, anchor?: string, targetRunId?: string, targetVersionLabel?: string) => {
          openPage(pageId, anchor, targetRunId ?? version, targetVersionLabel ?? versionLabel)
        },
        openCitations: (citationIds: readonly string[], targetRunId?: string) => {
          openCitations(citationIds, targetRunId ?? version)
        },
        switchToAll: () => void showIssues('all'),
        switchToSelected: () => void showIssues('selected'),
        openChatGap: (chatId: string, turnNo: number) => {
          openChat(chatId, turnNo, {
            current: () => !isDisconnected() && request === revision && category === '全部疑问',
            refresh: () => void showIssues('all', { retryChatGaps: true }),
          })
        },
      }
      const view = mode === 'selected'
        ? mod.renderSelectedIssuesView({
          payload,
          currentRunId: version,
          versionLabel,
          directory,
          directoryIndex,
          docNames: resolvedDocNames,
          historicalAccess,
          callbacks,
        })
        : mod.renderAllIssuesView({
          payload,
          currentRunId: version,
          versionLabel,
          directory,
          directoryIndex,
          docNames: resolvedDocNames,
          historicalAccess,
          chatGaps: chatState,
          callbacks,
        })
      content.replaceChildren(view)
    } catch (error) {
      if (request !== revision || isDisconnected()) return
      content.replaceChildren(problem(error, () => void showIssues(mode, options)))
    }
  }

  const categoryOrder = ['知识规范', '知识索引', '阅读指南', '风险清单', '实体', '关系', '指标']
  const specialTabs = new Set(['构建疑问', '待解决问题', '已选中疑问', '全部疑问'])

  function issueTabButton(label: string, count: number | null | undefined, active: boolean, onClick: () => void) {
    const btn = button('', onClick, active ? 'current' : '')
    btn.append(label)
    if (typeof count === 'number') btn.append(' ', node('span', 'ib-tab-count', String(count)))
    return pressed(btn, active)
  }

  function drawTabs() {
    const seen = new Set(directory.map(page => page.category))
    for (const special of specialTabs) seen.delete(special)
    for (const name of categoryOrder) seen.delete(name)
    const categories = [...categoryOrder, ...seen]
    const selected = search.value.trim() ? '' : category
    tabs.replaceChildren(
      ...categories.map(name => pressed(button(name, () => {
        category = name
        search.value = ''
        window.clearTimeout(debounce)
        pager.reset()
        void showDirectory()
      }, selected === name ? 'current' : ''), selected === name)),
      issueTabButton('已选中疑问', issueTabCounts?.selectedCount, selected === '已选中疑问', () => void showIssues('selected')),
      issueTabButton('全部疑问', issueTabCounts?.totalCount, selected === '全部疑问', () => void showIssues('all')),
    )
  }

  async function showDirectory() {
    const request = ++revision
    history.length = 0
    preview.hide()
    const query = search.value.trim()
    content.replaceChildren(loading(query ? '正在搜索…' : '正在读取目录…'))
    target.scrollTop = 0
    try {
      const results = query ? await api.pages(version, query) : directory
      const v2Kind = !query ? classifyV2Category(category) : null
      let v2Graph: ReadingGraphPayload | null = null
      if (v2Kind) {
        const [graph] = await Promise.all([ensureRunGraph(), ensureDocNames().catch(() => resolvedDocNames)])
        v2Graph = graph
      }
      if (request !== revision) return
      const pages = query ? mergeKnowledgeSearchResults(results, directory, query, resolveLinkSync)
        : results.filter(page => !category || page.category === category)
      drawTabs()
      const draw = () => {
        preview.hide()
        if (v2Kind && renderV2Directory(v2Kind, pages, v2Graph, draw)) return
        const rows = pager.slice(pages).map(page => {
          const row = button('', () => openPage(page.page_id), 'line page-row')
          const description = pageDescription(page)
          const highlight = (value: string) => {
            const index = query ? value.toLowerCase().indexOf(query.toLowerCase()) : -1
            return index < 0 ? [value] : [value.slice(0, index), node('mark', '', value.slice(index, index + query.length)),
              value.slice(index + query.length)]
          }
          const title = node('strong', 'page-row-title', ...highlight(page.title))
          title.title = page.title
          const queryLabel = query.toLowerCase()
          const snippet = query && page.snippet && !page.title.toLowerCase().includes(queryLabel)
            && !description?.toLowerCase().includes(queryLabel) && page.snippet
          row.append(icon('knowledge'), node('span', 'page-row-text', title,
            description && node('small', 'page-row-description', ...highlight(description)),
            snippet && node('small', 'page-row-snippet', ...highlight(snippet))),
          node('small', 'line-end', page.category), '›')
          if (page.title.length > 40 || (description?.length ?? 0) > 85) preview.bind(row, page)
          return row
        })
        content.replaceChildren(...(rows.length ? [pager.controls(pages.length, draw), ...rows, pager.controls(pages.length, draw, true)]
          : [node('div', 'panel muted', query ? '没有匹配的知识页面。' : '暂无知识页面。')]))
      }
      draw()
    } catch (error) {
      if (request === revision) content.replaceChildren(problem(error, () => void showDirectory()))
    }
  }

  const start = async () => {
    content.replaceChildren(loading())
    search.disabled = true
    try {
      const rawDirectory = await api.pages(version)
      const docNames = needsDocumentNames(rawDirectory) ? await ensureDocNames() : resolvedDocNames
      directory = formatKnowledgeDirectory(rawDirectory, docNames)
      directoryById = new Map(directory.map(page => [page.page_id, page]))
      directoryIndex = createKnowledgePageIndex(directory)
      category = directory.find(page => page.category === '知识索引')?.category
        ?? directory.find(page => !specialTabs.has(page.category))?.category ?? ''
      search.disabled = false
      void showDirectory()
    } catch (error) {
      content.replaceChildren(problem(error, () => void start()))
    }
  }
  search.addEventListener('input', () => {
    window.clearTimeout(debounce)
    revision += 1
    pager.reset()
    preview.hide()
    if (specialTabs.has(category)) category = directory.find(page => !specialTabs.has(page.category))?.category ?? ''
    debounce = window.setTimeout(() => void showDirectory(), 240)
  })
  mountKnowledgeGraphInReading({
    target, wrap, content, preview, search, tabs, runId: version, versionLabel, openPage, openCitation: cite,
    ...{ getPageLabels: () => directory, openPageDialog },
  }); void start()
}
