import './issue-browser.css'
import type { PageLink } from './api/contracts'
import { button, icon, node, pressed, problem } from './dom'
import { replaceKnowledgeLinksInText, toHalfwidthAscii, type KnowledgePageIndex } from './knowledge-reading'

export type IssueStatus =
  | 'resolved'
  | 'unresolvable'
  | 'unselected'
  | 'added'
  | 'unknown'
  | 'still_open'

export interface RunIssueItem {
  issue_id: string
  doc_id: string
  question: string
  status: IssueStatus
  selected: boolean
  reason: string | null
  needed: string | null
  page_id: string | null
  anchor: string | null
  citations: string[]
}

export interface RunIssueRound {
  run_id: string
  label: string
  candidate_count: number | null
  selected_count: number | null
  checked_count: number | null
  items: RunIssueItem[]
}

export interface RunIssuesPayload {
  run_id: string
  rounds: RunIssueRound[]
  items: RunIssueItem[]
  warnings: string[]
}

export interface ChatGapEntry {
  message: string
  chat_id: string | null
  turn_no: number | null
  chat_title?: string
}

export type ChatGapsState =
  | { status: 'loading' }
  | { status: 'ready'; items: readonly ChatGapEntry[] }
  | { status: 'error'; error: unknown; retry: () => void }

export interface HistoricalVersionAccess {
  /** 当前库中可用的已发布版本编号集合（已排除候选、放弃与未就绪任务）。 */
  publishedRunIds: ReadonlySet<string>
  /** 已缓存的各已发布版本页面 ID 集合。 */
  pagesByRunId: ReadonlyMap<string, ReadonlySet<string>>
  /** 按需读取已发布版本的页面 ID 集合；未发布版本不会调用。 */
  ensurePages: (runId: string) => Promise<ReadonlySet<string> | null>
}

export interface IssueBrowserCallbacks {
  openPage: (pageId: string, anchor?: string, targetRunId?: string, targetVersionLabel?: string) => void
  openCitations: (citationIds: readonly string[], targetRunId?: string) => void
  switchToAll: () => void
  switchToSelected: () => void
  openChatGap: (chatId: string, turnNo: number) => void
}

export interface IssueRoundSummary {
  candidateCount: number | null
  selectedCount: number | null
  checkedCount: number | null
  snapshotCount: number
  resolved: number
  unresolvable: number
  stillOpen: number
  unselected: number
  added: number
  unknown: number
}

export interface IssueHistoryEntry {
  roundIndex: number
  roundLabel: string
  runId: string
  isLatest: boolean
  item: RunIssueItem
}

export interface MultiRoundSummary {
  roundCount: number
  uniqueIssueCount: number
  cumulativeSelectedCount: number | null
  hasUnknownSelectedCount: boolean
  recordedSnapshotCount: number
  perIssueHistory: Map<string, IssueHistoryEntry[]>
}

export interface AllIssuesSummary {
  total: number
  resolved: number
  pending: number
  unresolvable: number
  unselected: number
  added: number
  stillOpen: number
  unknown: number
  selectedCount: number
  docCount: number
}

export interface DocumentIssueGroup {
  docId: string
  docLabel: string
  items: RunIssueItem[]
  total: number
  resolved: number
  pending: number
  unresolvable: number
  unselected: number
  added: number
  stillOpen: number
  unknown: number
  selectedCount: number
}

const VALID_STATUSES: ReadonlySet<string> = new Set([
  'resolved',
  'unresolvable',
  'unselected',
  'added',
  'unknown',
  'still_open',
])

const STATUS_LABELS: Record<IssueStatus, string> = {
  resolved: '已解决',
  unresolvable: '材料不足',
  unselected: '未入选',
  added: '核查新增',
  still_open: '仍待查证',
  unknown: '状态未知',
}

const DOC_FILE_PREFIX = /^\d{8}[0-9a-f]+doc-/i
const SECONDARY_DOC_FILE_PREFIX = /^\d{8}[0-9a-f]+-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-/i
const STACKED_FILE_EXT = /(?:\.(?:md|markdown|html?|xhtml|mhtml|pdf|docx?|xlsx?|pptx?|txt|csv|tsv|json|xml|ya?ml|rtf|rst|epub))+$/i
const CJK_RE = /[\u4e00-\u9fff]/
const TECH_ID_RE = /^(?:d\d+|doc[-_]?[a-z0-9_-]+|run[-_]?[a-z0-9_-]+|r\d+|page[-_][a-z0-9_-]+|batch[-_][a-z0-9_-]+|issue[-_][a-z0-9_-]+|fact-[a-f0-9]+|[0-9a-f]{12,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i
const FACT_ANCHOR_RE = /^fact-[a-z0-9_-]{4,}$/i

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value))
}

function asOptionalText(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

function asNullableNonNegInt(value: unknown): number | null {
  if (value === null || value === undefined) return null
  if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) return value
  return null
}

function parseIssueStatus(value: unknown): IssueStatus {
  if (typeof value === 'string' && VALID_STATUSES.has(value)) return value as IssueStatus
  return 'unknown'
}

function parseIssueItem(raw: unknown): RunIssueItem | null {
  if (!isRecord(raw)) return null
  const issueId = typeof raw.issue_id === 'string' ? raw.issue_id.trim() : ''
  const docId = typeof raw.doc_id === 'string' ? raw.doc_id.trim() : ''
  const question = typeof raw.question === 'string' ? raw.question.trim() : ''
  if (!issueId || !question) return null
  const rawCitations = Array.isArray(raw.citations) ? raw.citations : []
  const citations = Array.from(new Set(
    rawCitations
      .filter((entry): entry is string => typeof entry === 'string')
      .map(entry => entry.trim())
      .filter(Boolean),
  ))
  return {
    issue_id: issueId,
    doc_id: docId || 'unknown',
    question,
    status: parseIssueStatus(raw.status),
    selected: Boolean(raw.selected),
    reason: asOptionalText(raw.reason),
    needed: asOptionalText(raw.needed),
    page_id: asOptionalText(raw.page_id),
    anchor: asOptionalText(raw.anchor),
    citations,
  }
}

function parseIssueRound(raw: unknown): RunIssueRound | null {
  if (!isRecord(raw)) return null
  const runId = typeof raw.run_id === 'string' ? raw.run_id.trim() : ''
  if (!runId) return null
  const label = typeof raw.label === 'string' ? raw.label.trim() : ''
  const rawItems = Array.isArray(raw.items) ? raw.items : []
  const items: RunIssueItem[] = []
  for (const entry of rawItems) {
    const parsed = parseIssueItem(entry)
    if (parsed) items.push(parsed)
  }
  return {
    run_id: runId,
    label,
    candidate_count: asNullableNonNegInt(raw.candidate_count),
    selected_count: asNullableNonNegInt(raw.selected_count),
    checked_count: asNullableNonNegInt(raw.checked_count),
    items,
  }
}

export function parseRunIssuesPayload(raw: unknown, expectedRunId: string): RunIssuesPayload {
  if (!isRecord(raw)) throw new Error('收到的疑问清单数据格式无效。')
  const runId = typeof raw.run_id === 'string' ? raw.run_id.trim() : ''
  if (!runId || runId !== expectedRunId) throw new Error('收到的疑问清单与当前知识库版本不一致。')
  if (!Array.isArray(raw.rounds) || !Array.isArray(raw.items)) {
    throw new Error('收到的疑问清单缺少必要字段。')
  }
  const rounds: RunIssueRound[] = []
  for (const entry of raw.rounds) {
    const parsed = parseIssueRound(entry)
    if (parsed) rounds.push(parsed)
  }
  const items: RunIssueItem[] = []
  for (const entry of raw.items) {
    const parsed = parseIssueItem(entry)
    if (parsed) items.push(parsed)
  }
  const rawWarnings = Array.isArray(raw.warnings) ? raw.warnings : []
  const warnings = rawWarnings
    .filter((entry): entry is string => typeof entry === 'string')
    .map(entry => entry.trim())
    .filter(Boolean)
  return { run_id: runId, rounds, items, warnings }
}

export async function fetchRunIssues(
  runId: string,
  fetcher: typeof fetch = globalThis.fetch,
): Promise<RunIssuesPayload> {
  if (typeof fetcher !== 'function') throw new Error('当前环境无法发起疑问清单请求。')
  const url = `/api/v1/runs/${encodeURIComponent(runId)}/issues`
  let response: Response
  try {
    response = await fetcher(url, { cache: 'no-store' })
  } catch {
    throw new Error('暂时无法连接服务，请检查后端后重试。')
  }
  const body: unknown = await response.json().catch(() => null)
  if (!response.ok || body === null) {
    if (isRecord(body) && typeof body.message === 'string' && body.message.trim()) {
      throw new Error(body.message.trim())
    }
    throw new Error(
      response.status === 404
        ? '服务暂未提供疑问清单接口，请确认后端已更新后重试。'
        : '无法读取疑问清单，请重试。',
    )
  }
  return parseRunIssuesPayload(body, runId)
}

export function statusLabel(status: IssueStatus): string {
  return STATUS_LABELS[status]
}

export function isValidFactAnchor(anchor: string | null | undefined): anchor is string {
  return typeof anchor === 'string' && FACT_ANCHOR_RE.test(anchor.trim())
}

export function cleanDocDisplayName(rawName: string): string {
  const base = rawName.trim().replace(/^.*[\\/]/, '')
  if (!base) return ''
  return base
    .replace(DOC_FILE_PREFIX, '')
    .replace(SECONDARY_DOC_FILE_PREFIX, '')
    .replace(STACKED_FILE_EXT, '')
    .trim()
}

export function formatRoundLabel(round: RunIssueRound, index: number, isLatest: boolean): string {
  const raw = round.label.trim()
  if (raw && !TECH_ID_RE.test(toHalfwidthAscii(raw))) return raw
  return `第 ${index + 1} 轮${isLatest ? '（当前）' : ''}`
}

export function buildIssueDocLabelMap(
  docIds: readonly string[],
  docNames: ReadonlyMap<string, string>,
): Map<string, string> {
  const uniqueIds = Array.from(new Set(docIds.map(id => id.trim()).filter(Boolean)))
  const baseByDocId = new Map<string, string>()
  const unresolved: string[] = []

  const lookup = (docId: string): string | undefined =>
    docNames.get(docId) ?? docNames.get(docId.toLowerCase()) ?? docNames.get(docId.toUpperCase())

  for (const docId of uniqueIds) {
    const rawName = lookup(docId)
    const cleaned = rawName ? cleanDocDisplayName(rawName) : ''
    if (cleaned && !TECH_ID_RE.test(toHalfwidthAscii(cleaned))) {
      baseByDocId.set(docId, cleaned)
      continue
    }
    const cleanedId = cleanDocDisplayName(docId)
    if (cleanedId && CJK_RE.test(cleanedId) && !TECH_ID_RE.test(toHalfwidthAscii(cleanedId))) {
      baseByDocId.set(docId, cleanedId)
      continue
    }
    unresolved.push(docId)
  }

  const result = new Map<string, string>()
  const groups = new Map<string, string[]>()
  for (const [docId, base] of baseByDocId) {
    const list = groups.get(base) ?? []
    list.push(docId)
    groups.set(base, list)
  }
  for (const [base, ids] of groups) {
    if (ids.length === 1 && ids[0]) {
      result.set(ids[0], base)
      continue
    }
    const ordered = [...ids].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))
    ordered.forEach((docId, idx) => {
      result.set(docId, `${base}（同名资料 ${idx + 1}）`)
    })
  }
  if (unresolved.length === 1 && unresolved[0]) {
    result.set(unresolved[0], '来源文档')
  } else {
    const orderedUnresolved = [...unresolved].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))
    orderedUnresolved.forEach((docId, idx) => {
      result.set(docId, `未登记文档 ${idx + 1}`)
    })
  }
  return result
}

export function sanitizeIssueText(
  raw: string,
  directoryIndex: KnowledgePageIndex<PageLink>,
  docLabels: ReadonlyMap<string, string>,
): string {
  if (!raw.trim()) return ''
  let text = replaceKnowledgeLinksInText(raw, directoryIndex)
  const lookupDoc = (token: string): string | null => {
    const trimmed = token.trim()
    if (!trimmed) return null
    const baseMatch = /^((?:doc|document)[-_]?\d+|d\d+)(?:[-_#:/](?:c|chunk|p|s)[-_]?\d+.*)?$/i.exec(trimmed)
    const base = baseMatch?.[1] ?? trimmed
    return docLabels.get(trimmed)
      ?? docLabels.get(trimmed.toLowerCase())
      ?? docLabels.get(base)
      ?? docLabels.get(base.toLowerCase())
      ?? null
  }
  text = text.replace(
    /(?<![A-Za-z0-9_])(cit|citation|evidence|chunk|page|batch):([A-Za-z0-9_./:#-]+)/gi,
    (_m, rawScheme: string, rawRef: string) => {
      const scheme = rawScheme.toLowerCase()
      if (scheme === 'page') {
        const hit = directoryIndex.resolve(rawRef)
        return hit.status === 'found' ? hit.page.title : '相关知识页'
      }
      if (scheme === 'batch') return '资料批次'
      const docName = lookupDoc(rawRef)
      if (docName) return docName
      return scheme === 'chunk' ? '原文片段' : '原文依据'
    },
  )
  // 替换类似 [d0001-c0001] 或裸 d0001-c0001 的引证技术编号
  text = text.replace(
    /\[?\b(?:d\d+|doc[-_]?\d+)-c\d+\b\]?/gi,
    match => {
      const bare = match.replace(/^\[|\]$/g, '')
      const docName = lookupDoc(bare)
      return docName ? `${docName}原文` : '原文依据'
    },
  )
  // 去除机器文件名哈希前缀
  text = text.replace(
    /\d{8}[0-9a-f]+(?:doc-|-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-)([^\s，。；、）)】\]]+)/gi,
    (_m, tail: string) => cleanDocDisplayName(tail) || '来源文档',
  )
  // 替换已知文档编号和裸 fact-/uuid 技术编号
  text = text.replace(/\bfact-[a-f0-9]{8,}\b/gi, '定位事实')
  text = text.replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi, '内部记录')
  text = text.replace(/(?<![A-Za-z0-9_-])(d\d+|doc[-_]\d+)(?![A-Za-z0-9_-])/gi, (match, id: string) => {
    const docName = lookupDoc(id)
    if (docName) return docName
    return /^(?:d0\d{2,}|doc[-_]\d+)$/i.test(id) ? '来源文档' : match
  })
  return text.trim()
}

export function resolveIssueTabCounts(payload: RunIssuesPayload): {
  selectedCount: number | null
  totalCount: number
} {
  const latest = payload.rounds.at(-1)
  let selectedCount: number | null = null
  if (latest) {
    if (latest.selected_count !== null) selectedCount = latest.selected_count
    else if (latest.items.length > 0) selectedCount = latest.items.length
  }
  return {
    selectedCount,
    totalCount: payload.items.length,
  }
}

export function summarizeRound(round: RunIssueRound): IssueRoundSummary {
  let resolved = 0
  let unresolvable = 0
  let stillOpen = 0
  let unselected = 0
  let added = 0
  let unknown = 0
  for (const item of round.items) {
    switch (item.status) {
      case 'resolved': resolved += 1; break
      case 'unresolvable': unresolvable += 1; break
      case 'still_open': stillOpen += 1; break
      case 'unselected': unselected += 1; break
      case 'added': added += 1; break
      case 'unknown': unknown += 1; break
    }
  }
  return {
    candidateCount: round.candidate_count,
    selectedCount: round.selected_count,
    checkedCount: round.checked_count,
    snapshotCount: round.items.length,
    resolved,
    unresolvable,
    stillOpen,
    unselected,
    added,
    unknown,
  }
}

export function summarizeMultiRound(rounds: readonly RunIssueRound[]): MultiRoundSummary {
  const uniqueIds = new Set<string>()
  const perIssueHistory = new Map<string, IssueHistoryEntry[]>()
  let hasUnknownSelectedCount = false
  let cumulativeSum = 0
  let recordedSnapshotCount = 0

  rounds.forEach((round, index) => {
    const isLatest = index === rounds.length - 1
    const roundLabel = formatRoundLabel(round, index, isLatest)
    if (round.selected_count === null) hasUnknownSelectedCount = true
    else cumulativeSum += round.selected_count
    recordedSnapshotCount += round.items.length
    for (const item of round.items) {
      uniqueIds.add(item.issue_id)
      const list = perIssueHistory.get(item.issue_id) ?? []
      list.push({
        roundIndex: index,
        roundLabel,
        runId: round.run_id,
        isLatest,
        item,
      })
      perIssueHistory.set(item.issue_id, list)
    }
  })

  return {
    roundCount: rounds.length,
    uniqueIssueCount: uniqueIds.size,
    cumulativeSelectedCount: hasUnknownSelectedCount ? null : cumulativeSum,
    hasUnknownSelectedCount,
    recordedSnapshotCount,
    perIssueHistory,
  }
}

export function summarizeAllIssues(items: readonly RunIssueItem[]): AllIssuesSummary {
  let resolved = 0
  let unresolvable = 0
  let unselected = 0
  let added = 0
  let stillOpen = 0
  let unknown = 0
  let selectedCount = 0
  const docs = new Set<string>()

  for (const item of items) {
    docs.add(item.doc_id)
    if (item.selected) selectedCount += 1
    switch (item.status) {
      case 'resolved': resolved += 1; break
      case 'unresolvable': unresolvable += 1; break
      case 'unselected': unselected += 1; break
      case 'added': added += 1; break
      case 'still_open': stillOpen += 1; break
      case 'unknown': unknown += 1; break
    }
  }
  const pending = unresolvable + unselected + added + stillOpen
  return {
    total: items.length,
    resolved,
    pending,
    unresolvable,
    unselected,
    added,
    stillOpen,
    unknown,
    selectedCount,
    docCount: docs.size,
  }
}

export function groupIssuesByDocument(
  items: readonly RunIssueItem[],
  docLabels: ReadonlyMap<string, string>,
): DocumentIssueGroup[] {
  const byDoc = new Map<string, DocumentIssueGroup>()
  for (const item of items) {
    let group = byDoc.get(item.doc_id)
    if (!group) {
      group = {
        docId: item.doc_id,
        docLabel: docLabels.get(item.doc_id) ?? '来源文档',
        items: [],
        total: 0,
        resolved: 0,
        pending: 0,
        unresolvable: 0,
        unselected: 0,
        added: 0,
        stillOpen: 0,
        unknown: 0,
        selectedCount: 0,
      }
      byDoc.set(item.doc_id, group)
    }
    group.items.push(item)
    group.total += 1
    if (item.selected) group.selectedCount += 1
    switch (item.status) {
      case 'resolved': group.resolved += 1; break
      case 'unresolvable': group.unresolvable += 1; group.pending += 1; break
      case 'unselected': group.unselected += 1; group.pending += 1; break
      case 'added': group.added += 1; group.pending += 1; break
      case 'still_open': group.stillOpen += 1; group.pending += 1; break
      case 'unknown': group.unknown += 1; break
    }
  }
  return Array.from(byDoc.values())
}

export function findDocIssuePage(
  docId: string,
  docLabel: string,
  directory: readonly PageLink[],
  totalDocGroups: number,
): PageLink | null {
  const issuePages = directory.filter(page => page.category === '构建疑问')
  if (!issuePages.length) return null
  const lowerId = docId.trim().toLowerCase()
  const exact = issuePages.find(page => {
    const pid = page.page_id.trim().toLowerCase()
    return pid === `questions-${lowerId}` || pid === `question-${lowerId}` || pid === lowerId
  })
  if (exact) return exact
  const byDesc = issuePages.find(page => {
    const desc = page.description?.trim().toLowerCase() ?? ''
    return desc === lowerId || desc.startsWith(`${lowerId} `) || desc.startsWith(`${lowerId}·`) || desc.startsWith(`${lowerId}:`)
  })
  if (byDesc) return byDesc
  const cleanLabel = docLabel.replace(/（同名资料 \d+）$/, '').trim()
  if (cleanLabel && cleanLabel !== '来源文档') {
    const byTitle = issuePages.find(page => page.title.includes(cleanLabel))
    if (byTitle) return byTitle
  }
  if (issuePages.length === 1 && totalDocGroups === 1) return issuePages[0] ?? null
  return null
}

function makeStatusPill(status: IssueStatus): HTMLElement {
  return node('span', `ib-status-pill is-${status}`, node('span', `ib-dot is-${status}`), statusLabel(status))
}

function formatNullableCount(value: number | null): string {
  return value === null ? '未知' : String(value)
}

function formatCheckedProgress(checked: number | null, selected: number | null): string {
  if (checked === null) return '未知'
  if (selected === null) return `${checked} / 未知`
  return `${checked} / ${selected}`
}

function renderWarnings(
  warnings: readonly string[],
  directoryIndex: KnowledgePageIndex<PageLink>,
  docLabels: ReadonlyMap<string, string>,
): HTMLElement | null {
  const cleaned = warnings.map(w => sanitizeIssueText(w, directoryIndex, docLabels)).filter(Boolean)
  if (!cleaned.length) return null
  return node(
    'div',
    'notice ib-warnings',
    ...cleaned.map(line => node('p', '', line)),
  )
}

interface RenderItemDetailOptions {
  item: RunIssueItem
  targetRunId: string
  targetVersionLabel: string
  isCurrentVersion: boolean
  publishedPages: ReadonlySet<string> | null
  isPublishedVersion: boolean
  directoryIndex: KnowledgePageIndex<PageLink>
  docLabels: ReadonlyMap<string, string>
  callbacks: IssueBrowserCallbacks
  historyEntries?: readonly IssueHistoryEntry[]
  historicalAccess?: HistoricalVersionAccess
}

function renderIssueItemBody(options: RenderItemDetailOptions): HTMLElement {
  const {
    item,
    targetRunId,
    targetVersionLabel,
    isCurrentVersion,
    publishedPages,
    isPublishedVersion,
    directoryIndex,
    docLabels,
    callbacks,
    historyEntries,
    historicalAccess,
  } = options
  const body = node('div', 'ib-issue-body')
  const reasonText = item.reason ? sanitizeIssueText(item.reason, directoryIndex, docLabels) : ''
  const neededText = item.needed ? sanitizeIssueText(item.needed, directoryIndex, docLabels) : ''

  if (item.status === 'resolved') {
    body.append(node(
      'div',
      'ib-detail-row',
      node('span', 'ib-detail-label', '查证结论'),
      node('div', 'ib-detail-value', reasonText || '已查证解决，请查看对应知识页与原文依据。'),
    ))
  } else if (item.status === 'unresolvable') {
    body.append(node(
      'div',
      'ib-detail-row',
      node('span', 'ib-detail-label', '查证结果'),
      node('div', 'ib-detail-value', reasonText || '当前材料不足，无法得出确切结论。'),
    ))
    if (neededText) {
      body.append(node(
        'div',
        'ib-detail-row',
        node('span', 'ib-detail-label', '还需补充'),
        node('div', 'ib-detail-value', neededText),
      ))
    }
  } else {
    const fallbackNote = item.status === 'unknown'
      ? '历史资料不足以还原该疑问的处理结论。'
      : item.status === 'still_open'
        ? '该疑问已入选查证，目前仍待进一步查证。'
        : item.status === 'added'
          ? '核查阶段新发现该疑问，尚未完成集中解疑。'
          : '本轮未入选集中解疑，可在后续轮次继续处理。'
    body.append(node(
      'div',
      'ib-detail-row',
      node('span', 'ib-detail-label', item.status === 'still_open' || item.status === 'unknown' ? '查证说明' : '当前说明'),
      node('div', 'ib-detail-value', reasonText || fallbackNote),
    ))
    if (neededText) {
      body.append(node(
        'div',
        'ib-detail-row',
        node('span', 'ib-detail-label', '还需补充'),
        node('div', 'ib-detail-value', neededText),
      ))
    }
  }

  const validAnchor = isValidFactAnchor(item.anchor) ? item.anchor.trim() : undefined
  const verifiedPageId = isPublishedVersion && item.page_id && publishedPages?.has(item.page_id) ? item.page_id : null
  const validCitations = isPublishedVersion ? item.citations : []

  const actions = node('div', 'ib-issue-actions')
  if (verifiedPageId) {
    const pageLabel = item.status === 'resolved' ? '查看答案所在知识页 ›' : '查看相关知识页 ›'
    const btn = button('', () => {
      callbacks.openPage(verifiedPageId, validAnchor, targetRunId, targetVersionLabel)
    }, 'ib-action-link')
    btn.append(icon('knowledge'), pageLabel)
    actions.append(btn)
  }
  if (validCitations.length > 0) {
    const btn = button('查看原文依据 ›', () => {
      callbacks.openCitations(validCitations, targetRunId)
    }, 'ib-action-link')
    actions.append(btn)
  }
  if (actions.childNodes.length > 0) {
    body.append(actions)
  } else if (!isCurrentVersion && !isPublishedVersion && (item.page_id || item.citations.length > 0)) {
    body.append(node('small', 'muted', '该历史轮次未对应可用已发布版本，暂不支持直接跳转知识页或原文依据。'))
  }

  if (historyEntries && historyEntries.length > 0) {
    const ordered = [...historyEntries].reverse()
    const list = node('ul', 'ib-history-list')
    for (const entry of ordered) {
      const entryReason = entry.item.reason
        ? sanitizeIssueText(entry.item.reason, directoryIndex, docLabels)
        : ''
      const row = node(
        'li',
        'ib-history-entry',
        node('span', 'ib-history-round', entry.roundLabel),
        makeStatusPill(entry.item.status),
        entryReason ? node('span', 'muted', entryReason) : false,
      )
      const entryPublished = entry.runId === targetRunId
        || Boolean(historicalAccess?.publishedRunIds.has(entry.runId))
      const entryPages = entry.runId === targetRunId
        ? publishedPages
        : historicalAccess?.pagesByRunId.get(entry.runId) ?? null
      const entryAnchor = isValidFactAnchor(entry.item.anchor) ? entry.item.anchor.trim() : undefined
      if (entryPublished && entry.item.page_id && entryPages?.has(entry.item.page_id)) {
        const jumpPageId = entry.item.page_id
        row.append(button('查看该轮知识页 ›', () => {
          callbacks.openPage(jumpPageId, entryAnchor, entry.runId, entry.roundLabel)
        }, 'ib-action-link'))
      } else if (!entryPublished && (entry.item.page_id || entry.item.citations.length > 0)) {
        row.append(node('small', 'muted', '未对应可用已发布版本'))
      }
      list.append(row)
    }
    body.append(node('div', 'ib-history-block', node('span', 'ib-history-title', '历次入选记录'), list))
  }

  return body
}

function renderIssueRow(options: {
  item: RunIssueItem
  docLabel: string
  showDocName: boolean
  showSelectedBadge: boolean
  roundHistoryCount: number
  detailOptions: Omit<RenderItemDetailOptions, 'item'>
}): HTMLElement {
  const { item, docLabel, showDocName, showSelectedBadge, roundHistoryCount, detailOptions } = options
  const questionText = sanitizeIssueText(item.question, detailOptions.directoryIndex, detailOptions.docLabels)
  const main = node(
    'span',
    'ib-issue-main',
    node('span', 'ib-issue-question', questionText),
    showSelectedBadge && item.selected ? node('span', 'ib-selected-badge', '本轮已选中') : false,
    roundHistoryCount > 0 ? node('span', 'ib-history-badge', `历次入选 ${roundHistoryCount} 轮`) : false,
  )
  const docEl = showDocName
    ? node('span', 'ib-issue-doc', icon('documents'), docLabel)
    : false
  if (docEl) docEl.title = docLabel
  const summary = node(
    'summary',
    'ib-issue-summary',
    makeStatusPill(item.status),
    main,
    docEl,
    node('span', 'ib-chevron', '⌄'),
  )
  const bodySlot = renderIssueItemBody({ ...detailOptions, item })
  const details = node(
    'details',
    'ib-issue-item',
    summary,
    bodySlot,
  )
  details.open = false
  if (detailOptions.historyEntries?.length && detailOptions.historicalAccess) {
    let historyLoaded = false
    const access = detailOptions.historicalAccess
    const entries = detailOptions.historyEntries
    details.addEventListener('toggle', () => {
      if (!details.open || historyLoaded) return
      const missingRuns = Array.from(new Set(
        entries
          .map(e => e.runId)
          .filter(rid => rid !== detailOptions.targetRunId && access.publishedRunIds.has(rid) && !access.pagesByRunId.has(rid)),
      ))
      if (!missingRuns.length) {
        historyLoaded = true
        return
      }
      historyLoaded = true
      void Promise.all(missingRuns.map(rid => access.ensurePages(rid))).then(() => {
        if (details.isConnected === false) return
        const nextBody = renderIssueItemBody({ ...detailOptions, item })
        details.replaceChildren(summary, nextBody)
      })
    })
  }
  return details
}

type SelectedFilterKey = 'all' | 'resolved' | 'unresolvable' | 'still_open' | 'unknown'

export interface RenderSelectedIssuesOptions {
  payload: RunIssuesPayload
  currentRunId: string
  versionLabel: string
  directory: readonly PageLink[]
  directoryIndex: KnowledgePageIndex<PageLink>
  docNames: ReadonlyMap<string, string>
  historicalAccess: HistoricalVersionAccess
  callbacks: IssueBrowserCallbacks
}

export function renderSelectedIssuesView(options: RenderSelectedIssuesOptions): HTMLElement {
  const {
    payload,
    currentRunId,
    versionLabel,
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    callbacks,
  } = options
  const allDocIds = [
    ...payload.items.map(i => i.doc_id),
    ...payload.rounds.flatMap(r => r.items.map(i => i.doc_id)),
  ]
  const docLabels = buildIssueDocLabelMap(allDocIds, docNames)
  const currentPages = new Set(directory.map(page => page.page_id))
  const allSummary = summarizeAllIssues(payload.items)
  const isMultiRound = payload.rounds.length > 1
  const root = node('div', 'ib-root')

  if (payload.rounds.length === 0) {
    const head = node(
      'div',
      'ib-summary-head',
      node('div', 'ib-title-group', node('h2', 'ib-title', '已选中疑问'), node('span', 'ib-subtitle', '本轮集中解疑')),
      button(`查看全部 ${allSummary.total} 条疑问 →`, () => callbacks.switchToAll(), 'ib-switch-link'),
    )
    root.append(
      node('section', 'ib-summary-card', head, node('p', 'ib-summary-note', '当前版本暂无入选解疑记录。')),
    )
    const warningsEl = renderWarnings(payload.warnings, directoryIndex, docLabels)
    if (warningsEl) root.append(warningsEl)
    return root
  }

  let activeFilter: SelectedFilterKey = 'all'

  if (!isMultiRound) {
    const singleRound = payload.rounds[0]!
    const roundSummary = summarizeRound(singleRound)
    const isRoundCurrent = singleRound.run_id === currentRunId
    const isPublished = isRoundCurrent || historicalAccess.publishedRunIds.has(singleRound.run_id)
    const roundPages = isRoundCurrent
      ? currentPages
      : historicalAccess.pagesByRunId.get(singleRound.run_id) ?? null
    const roundLabel = formatRoundLabel(singleRound, 0, true)

    const kpiRow = node(
      'div',
      'ib-kpi-row',
      node('div', 'ib-kpi', '候选疑问', node('strong', `ib-kpi-num${roundSummary.candidateCount === null ? ' is-unknown' : ''}`, formatNullableCount(roundSummary.candidateCount))),
      node('div', 'ib-kpi', '本轮选中', node('strong', `ib-kpi-num${roundSummary.selectedCount === null ? ' is-unknown' : ''}`, formatNullableCount(roundSummary.selectedCount))),
      node('div', 'ib-kpi', '已查证', node('strong', `ib-kpi-num${roundSummary.checkedCount === null ? ' is-unknown' : ' is-resolved'}`, formatCheckedProgress(roundSummary.checkedCount, roundSummary.selectedCount))),
      node('div', 'ib-kpi', node('span', 'ib-dot is-resolved'), '已解决', node('strong', 'ib-kpi-num is-resolved', String(roundSummary.resolved))),
      node('div', 'ib-kpi', node('span', 'ib-dot is-unresolvable'), '材料不足', node('strong', 'ib-kpi-num is-unresolvable', String(roundSummary.unresolvable))),
      roundSummary.stillOpen > 0
        ? node('div', 'ib-kpi', node('span', 'ib-dot is-still_open'), '仍待查证', node('strong', 'ib-kpi-num is-still_open', String(roundSummary.stillOpen)))
        : false,
      roundSummary.unknown > 0
        ? node('div', 'ib-kpi', node('span', 'ib-dot is-unknown'), '状态未知', node('strong', 'ib-kpi-num is-unknown', String(roundSummary.unknown)))
        : false,
    )

    const noteParts: string[] = []
    if (roundSummary.selectedCount !== null) {
      noteParts.push(`从全部文档中按优先级选出 ${roundSummary.selectedCount} 条查证。`)
    } else if (roundSummary.snapshotCount > 0) {
      noteParts.push(`当前可还原 ${roundSummary.snapshotCount} 条本轮选中疑问。`)
    } else {
      noteParts.push('本轮入选计数未知，当前无可还原明细。')
    }
    const extraParts: string[] = []
    if (allSummary.unselected > 0) extraParts.push(`未入选的 ${allSummary.unselected} 条`)
    if (allSummary.added > 0) extraParts.push(`核查新增的 ${allSummary.added} 条`)
    if (extraParts.length > 0) {
      noteParts.push(`${extraParts.join('和')}可在「全部疑问」中查看。`)
    }

    const summaryCard = node(
      'section',
      'ib-summary-card',
      node(
        'div',
        'ib-summary-head',
        node('div', 'ib-title-group', node('h2', 'ib-title', '已选中疑问'), node('span', 'ib-subtitle', '本轮集中解疑')),
        button(`查看全部 ${allSummary.total} 条疑问 →`, () => callbacks.switchToAll(), 'ib-switch-link'),
      ),
      kpiRow,
      node('p', 'ib-summary-note', node('i', 'ib-note-mark', 'i'), noteParts.join('')),
    )
    root.append(summaryCard)

    const warningsEl = renderWarnings(payload.warnings, directoryIndex, docLabels)
    if (warningsEl) root.append(warningsEl)

    const filtersHost = node('div', 'ib-filters')
    const toolbar = node(
      'div',
      'ib-toolbar',
      filtersHost,
      node('span', 'ib-toolbar-hint', '展开疑问查看结论、依据或待补材料'),
    )
    const listHost = node('div', 'ib-issue-list')
    root.append(toolbar, listHost)

    const filterOptions: Array<{ key: SelectedFilterKey; label: string; count: number; always: boolean }> = [
      { key: 'all', label: '全部', count: singleRound.items.length, always: true },
      { key: 'resolved', label: '已解决', count: roundSummary.resolved, always: true },
      { key: 'unresolvable', label: '材料不足', count: roundSummary.unresolvable, always: true },
      { key: 'still_open', label: '仍待查证', count: roundSummary.stillOpen, always: false },
      { key: 'unknown', label: '状态未知', count: roundSummary.unknown, always: false },
    ]

    const drawSingle = () => {
      filtersHost.replaceChildren(
        ...filterOptions
          .filter(opt => opt.always || opt.count > 0)
          .map(opt => pressed(
            button(`${opt.label} ${opt.count}`, () => {
              activeFilter = opt.key
              drawSingle()
            }, 'ib-filter-btn'),
            activeFilter === opt.key,
          )),
      )
      const visible = activeFilter === 'all'
        ? singleRound.items
        : singleRound.items.filter(item => item.status === activeFilter)
      if (!visible.length) {
        listHost.replaceChildren(node('div', 'ib-empty', singleRound.items.length === 0
          ? '本轮暂无可展示的入选疑问记录。'
          : '当前筛选条件下没有匹配的疑问。'))
        return
      }
      listHost.replaceChildren(...visible.map(item => renderIssueRow({
        item,
        docLabel: docLabels.get(item.doc_id) ?? '来源文档',
        showDocName: true,
        showSelectedBadge: false,
        roundHistoryCount: 0,
        detailOptions: {
          targetRunId: singleRound.run_id,
          targetVersionLabel: isRoundCurrent ? versionLabel : roundLabel,
          isCurrentVersion: isRoundCurrent,
          publishedPages: roundPages,
          isPublishedVersion: isPublished,
          directoryIndex,
          docLabels,
          callbacks,
        },
      })))
    }

    drawSingle()
    return root
  }

  // 多轮入选视图：区分累计入选次数与去重后实际疑问数，按历史轮次倒序分组且默认仅展开最新一轮。
  const multiSummary = summarizeMultiRound(payload.rounds)
  const latestRound = payload.rounds.at(-1)!
  const latestSummary = summarizeRound(latestRound)

  const cumulativeDisplay = multiSummary.cumulativeSelectedCount !== null
    ? `${multiSummary.cumulativeSelectedCount} 次`
    : `未知（已记录 ${multiSummary.recordedSnapshotCount} 条快照）`

  const multiKpis = node(
    'div',
    'ib-kpi-row',
    node('div', 'ib-kpi', '历史轮次', node('strong', 'ib-kpi-num', `${multiSummary.roundCount} 轮`)),
    node('div', 'ib-kpi', '累计入选次数', node('strong', `ib-kpi-num${multiSummary.cumulativeSelectedCount === null ? ' is-unknown' : ''}`, cumulativeDisplay)),
    node('div', 'ib-kpi', '实际入选疑问数（去重）', node('strong', 'ib-kpi-num', `${multiSummary.uniqueIssueCount} 条`)),
    node('div', 'ib-kpi', '最新轮已解决', node('strong', 'ib-kpi-num is-resolved', String(latestSummary.resolved))),
    node('div', 'ib-kpi', '最新轮材料不足', node('strong', 'ib-kpi-num is-unresolvable', String(latestSummary.unresolvable))),
  )

  const multiNote = `共经历 ${multiSummary.roundCount} 轮集中解疑：累计入选次数按各轮入选数量合计，实际入选疑问数按同一疑问去重统计；当前知识库全部疑问共 ${allSummary.total} 条。`
  root.append(node(
    'section',
    'ib-summary-card',
    node(
      'div',
      'ib-summary-head',
      node('div', 'ib-title-group', node('h2', 'ib-title', '已选中疑问'), node('span', 'ib-subtitle', `多轮集中解疑 · 共 ${multiSummary.roundCount} 轮`)),
      button(`查看全部 ${allSummary.total} 条疑问 →`, () => callbacks.switchToAll(), 'ib-switch-link'),
    ),
    multiKpis,
    node('p', 'ib-summary-note', node('i', 'ib-note-mark', 'i'), multiNote),
  ))

  const warningsEl = renderWarnings(payload.warnings, directoryIndex, docLabels)
  if (warningsEl) root.append(warningsEl)

  const filtersHost = node('div', 'ib-filters')
  const toolbar = node(
    'div',
    'ib-toolbar',
    filtersHost,
    node('span', 'ib-toolbar-hint', '默认展开最新轮次，可展开历史轮次核对当轮快照'),
  )
  const roundsHost = node('div', 'ib-rounds-stack')
  root.append(toolbar, roundsHost)

  const allRoundItems = payload.rounds.flatMap(r => r.items)
  const totalFilterCounts = {
    all: allRoundItems.length,
    resolved: allRoundItems.filter(i => i.status === 'resolved').length,
    unresolvable: allRoundItems.filter(i => i.status === 'unresolvable').length,
    still_open: allRoundItems.filter(i => i.status === 'still_open').length,
    unknown: allRoundItems.filter(i => i.status === 'unknown').length,
  }
  const openStateByRound = new Map<string, boolean>()
  payload.rounds.forEach((round, index) => {
    openStateByRound.set(`${index}:${round.run_id}`, index === payload.rounds.length - 1)
  })

  const drawMulti = () => {
    const filterOpts: Array<{ key: SelectedFilterKey; label: string; count: number; always: boolean }> = [
      { key: 'all', label: '全部快照', count: totalFilterCounts.all, always: true },
      { key: 'resolved', label: '已解决', count: totalFilterCounts.resolved, always: true },
      { key: 'unresolvable', label: '材料不足', count: totalFilterCounts.unresolvable, always: true },
      { key: 'still_open', label: '仍待查证', count: totalFilterCounts.still_open, always: false },
      { key: 'unknown', label: '状态未知', count: totalFilterCounts.unknown, always: false },
    ]
    filtersHost.replaceChildren(
      ...filterOpts
        .filter(opt => opt.always || opt.count > 0)
        .map(opt => pressed(
          button(`${opt.label} ${opt.count}`, () => {
            activeFilter = opt.key
            drawMulti()
          }, 'ib-filter-btn'),
          activeFilter === opt.key,
        )),
    )

    // 从最新到最早排列，默认展开最新轮次。
    const orderedRounds = payload.rounds
      .map((round, index) => ({ round, index, isLatest: index === payload.rounds.length - 1 }))
      .reverse()

    roundsHost.replaceChildren(...orderedRounds.map(({ round, index, isLatest }) => {
      const roundKey = `${index}:${round.run_id}`
      const rs = summarizeRound(round)
      const label = formatRoundLabel(round, index, isLatest)
      const isRoundCurrent = round.run_id === currentRunId
      const isPublished = isRoundCurrent || historicalAccess.publishedRunIds.has(round.run_id)
      const roundBody = node('div', 'ib-round-body')
      const roundGroup = node('details', 'ib-round-group')
      roundGroup.open = openStateByRound.get(roundKey) ?? isLatest

      const metricItems: Array<HTMLElement | string | false> = [
        node('span', '', `候选 ${formatNullableCount(rs.candidateCount)}`),
        node('span', '', `本轮选中 ${formatNullableCount(rs.selectedCount)}`),
        node('span', '', `已查证 ${formatCheckedProgress(rs.checkedCount, rs.selectedCount)}`),
        node('span', 'ib-num-resolved', `已解决 ${rs.resolved}`),
        node('span', 'ib-num-unresolvable', `材料不足 ${rs.unresolvable}`),
        rs.stillOpen > 0 ? node('span', 'ib-num-still_open', `仍待查证 ${rs.stillOpen}`) : false,
        rs.unknown > 0 ? node('span', 'ib-num-unknown', `状态未知 ${rs.unknown}`) : false,
        node('span', 'ib-chevron', '⌄'),
      ]

      const summary = node(
        'summary',
        'ib-round-summary',
        node(
          'span',
          'ib-round-title-wrap',
          node('span', 'ib-round-title', label),
          node('span', isLatest ? 'ib-selected-badge' : 'ib-history-badge', isLatest ? '当前轮' : '历史轮'),
        ),
        node('span', 'ib-round-metrics', ...metricItems),
      )

      const populateRoundBody = (pages: ReadonlySet<string> | null) => {
        const children: HTMLElement[] = []
        if (rs.selectedCount === null && rs.snapshotCount === 0) {
          children.push(node('p', 'ib-round-note', '该轮历史资料不足以还原入选明细。'))
        } else if (rs.selectedCount !== null && rs.snapshotCount < rs.selectedCount) {
          children.push(node('p', 'ib-round-note', `该轮入选 ${rs.selectedCount} 条，当前可还原 ${rs.snapshotCount} 条快照。`))
        }
        const visible = activeFilter === 'all'
          ? round.items
          : round.items.filter(item => item.status === activeFilter)
        if (!visible.length) {
          children.push(node('div', 'ib-empty', round.items.length === 0
            ? '该轮暂无可还原的疑问条目。'
            : '该轮在当前筛选条件下无匹配疑问。'))
        } else {
          children.push(node('div', 'ib-issue-list', ...visible.map(item => renderIssueRow({
            item,
            docLabel: docLabels.get(item.doc_id) ?? '来源文档',
            showDocName: true,
            showSelectedBadge: false,
            roundHistoryCount: 0,
            detailOptions: {
              targetRunId: round.run_id,
              targetVersionLabel: isRoundCurrent ? versionLabel : label,
              isCurrentVersion: isRoundCurrent,
              publishedPages: pages,
              isPublishedVersion: isPublished,
              directoryIndex,
              docLabels,
              callbacks,
            },
          }))))
        }
        roundBody.replaceChildren(...children)
      }

      const initialPages = isRoundCurrent
        ? currentPages
        : historicalAccess.pagesByRunId.get(round.run_id) ?? null
      populateRoundBody(initialPages)

      let pagesRequested = isRoundCurrent || initialPages !== null || !isPublished
      const ensureHistoricalPages = () => {
        if (pagesRequested || !isPublished) return
        pagesRequested = true
        void historicalAccess.ensurePages(round.run_id).then(loaded => {
          if (loaded && roundBody.isConnected !== false) populateRoundBody(loaded)
        })
      }
      if (roundGroup.open) ensureHistoricalPages()

      roundGroup.addEventListener('toggle', () => {
        openStateByRound.set(roundKey, roundGroup.open)
        if (roundGroup.open) ensureHistoricalPages()
      })

      roundGroup.append(summary, roundBody)
      return roundGroup
    }))
  }

  drawMulti()
  return root
}

type AllFilterKey =
  | 'all'
  | 'resolved'
  | 'pending'
  | 'unresolvable'
  | 'unselected'
  | 'added'
  | 'still_open'
  | 'unknown'
  | 'selected'

function matchesAllFilter(item: RunIssueItem, filter: AllFilterKey): boolean {
  switch (filter) {
    case 'all': return true
    case 'resolved': return item.status === 'resolved'
    case 'pending': return item.status === 'unresolvable' || item.status === 'unselected' || item.status === 'added' || item.status === 'still_open'
    case 'unresolvable': return item.status === 'unresolvable'
    case 'unselected': return item.status === 'unselected'
    case 'added': return item.status === 'added'
    case 'still_open': return item.status === 'still_open'
    case 'unknown': return item.status === 'unknown'
    case 'selected': return item.selected
  }
}

export interface RenderAllIssuesOptions {
  payload: RunIssuesPayload
  currentRunId: string
  versionLabel: string
  directory: readonly PageLink[]
  directoryIndex: KnowledgePageIndex<PageLink>
  docNames: ReadonlyMap<string, string>
  historicalAccess: HistoricalVersionAccess
  chatGaps: ChatGapsState
  callbacks: IssueBrowserCallbacks
}

export function renderAllIssuesView(options: RenderAllIssuesOptions): HTMLElement {
  const {
    payload,
    currentRunId,
    versionLabel,
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    chatGaps,
    callbacks,
  } = options

  const allDocIds = [
    ...payload.items.map(i => i.doc_id),
    ...payload.rounds.flatMap(r => r.items.map(i => i.doc_id)),
  ]
  const docLabels = buildIssueDocLabelMap(allDocIds, docNames)
  const currentPages = new Set(directory.map(page => page.page_id))
  const summary = summarizeAllIssues(payload.items)
  const multiSummary = summarizeMultiRound(payload.rounds)
  const docGroups = groupIssuesByDocument(payload.items, docLabels)
  const latestRound = payload.rounds.at(-1)
  const latestSummary = latestRound ? summarizeRound(latestRound) : null
  const tabCounts = resolveIssueTabCounts(payload)

  const root = node('div', 'ib-root')

  const switchLabel = tabCounts.selectedCount !== null
    ? `查看本轮选中的 ${tabCounts.selectedCount} 条 →`
    : '查看已选中疑问 →'

  const breakdownItems: Array<HTMLElement | false> = [
    node('span', 'ib-kpi-breakdown-item is-unresolvable', node('span', 'ib-dot is-unresolvable'), '材料不足', node('strong', '', String(summary.unresolvable))),
    node('span', 'ib-kpi-breakdown-item', node('span', 'ib-dot is-unselected'), '未入选', node('strong', '', String(summary.unselected))),
    node('span', 'ib-kpi-breakdown-item is-added', node('span', 'ib-dot is-added'), '核查新增', node('strong', '', String(summary.added))),
    summary.stillOpen > 0
      ? node('span', 'ib-kpi-breakdown-item is-still_open', node('span', 'ib-dot is-still_open'), '仍待查证', node('strong', '', String(summary.stillOpen)))
      : false,
  ]

  const kpiRow = node(
    'div',
    'ib-kpi-row',
    node('div', 'ib-kpi', '疑问总数', node('strong', 'ib-kpi-num', String(summary.total))),
    node('div', 'ib-kpi', node('span', 'ib-dot is-resolved'), '已解决', node('strong', 'ib-kpi-num is-resolved', String(summary.resolved))),
    node('div', 'ib-kpi', node('span', 'ib-dot is-pending'), '待解决', node('strong', 'ib-kpi-num is-pending', String(summary.pending))),
    node('div', 'ib-kpi-breakdown', '其中', ...breakdownItems),
    summary.unknown > 0
      ? node('div', 'ib-kpi', node('span', 'ib-dot is-unknown'), '状态未知', node('strong', 'ib-kpi-num is-unknown', String(summary.unknown)))
      : false,
  )

  const notePieces: string[] = [`共涉及 ${summary.docCount} 份文档、${summary.total} 条疑问。`]
  if (payload.rounds.length > 1) {
    const cumText = multiSummary.cumulativeSelectedCount !== null
      ? `多轮累计入选 ${multiSummary.cumulativeSelectedCount} 次`
      : `多轮已记录 ${multiSummary.recordedSnapshotCount} 条入选快照`
    notePieces.push(`${cumText}，去重后涉及 ${multiSummary.uniqueIssueCount} 条入选疑问，下方展示当前有效状态。`)
  } else if (latestSummary && latestSummary.selectedCount !== null) {
    notePieces.push(
      `本轮选中的 ${latestSummary.selectedCount} 条均已收录，其中 ${latestSummary.resolved} 条已解决，${latestSummary.unresolvable} 条因材料不足仍待解决。`,
    )
  }

  root.append(node(
    'section',
    'ib-summary-card',
    node(
      'div',
      'ib-summary-head',
      node('div', 'ib-title-group', node('h2', 'ib-title', '全部疑问'), node('span', 'ib-subtitle', versionLabel || '当前知识库版本')),
      button(switchLabel, () => callbacks.switchToSelected(), 'ib-switch-link'),
    ),
    kpiRow,
    node('p', 'ib-summary-note', node('i', 'ib-note-mark', 'i'), notePieces.join('')),
  ))

  const warningsEl = renderWarnings(payload.warnings, directoryIndex, docLabels)
  if (warningsEl) root.append(warningsEl)

  if (chatGaps.status === 'error') {
    const errWrap = node('div', 'ib-chat-error')
    errWrap.append(problem(chatGaps.error, chatGaps.retry))
    root.append(errWrap)
  }

  const hasChatGaps = chatGaps.status === 'ready' && chatGaps.items.length > 0
  let activeSubTab: 'build' | 'chat' = 'build'
  let activeFilter: AllFilterKey = 'all'
  const expandedDocs = new Set<string>()

  const subtabsBar = node('div', 'ib-subtabs-bar')
  const panelHost = node('div', 'ib-root')
  root.append(subtabsBar, panelHost)

  const showStillOpenCol = summary.stillOpen > 0
  const showUnknownCol = summary.unknown > 0
  const totalCols = 8 + (showStillOpenCol ? 1 : 0) + (showUnknownCol ? 1 : 0)

  const renderCountCell = (value: number, cls: string, useDashForZero: boolean, extraClass = ''): HTMLElement => {
    const base = useDashForZero && value === 0 ? 'ib-num-dash' : cls
    const fullClass = [base, extraClass].filter(Boolean).join(' ')
    return node('td', fullClass, useDashForZero && value === 0 ? '—' : String(value))
  }

  const drawSubtabs = () => {
    if (hasChatGaps && chatGaps.status === 'ready') {
      const buildBtn = pressed(
        button(`构建发现 ${summary.total}`, () => {
          activeSubTab = 'build'
          drawAll()
        }, `ib-subtab${activeSubTab === 'build' ? ' current' : ''}`),
        activeSubTab === 'build',
      )
      const chatBtn = pressed(
        button(`会话发现 ${chatGaps.items.length}`, () => {
          activeSubTab = 'chat'
          drawAll()
        }, `ib-subtab${activeSubTab === 'chat' ? ' current' : ''}`),
        activeSubTab === 'chat',
      )
      const rightMeta = activeSubTab === 'build'
        ? `按文档查看 · 共 ${summary.docCount} 份文档 · ${summary.total} 条疑问`
        : `历史会话缺口 · 共 ${chatGaps.items.length} 条`
      subtabsBar.replaceChildren(
        node('div', 'ib-subtabs', buildBtn, chatBtn),
        node('span', 'ib-doc-count-meta', rightMeta),
      )
      return
    }
    // 无历史会话缺口时彻底隐藏“会话发现”，不显示“会话发现 0”。
    subtabsBar.replaceChildren(
      node('span', 'ib-subtab-title', `构建发现 ${summary.total}`),
      node('span', 'ib-doc-count-meta', `按文档查看 · 共 ${summary.docCount} 份文档 · ${summary.total} 条疑问`),
    )
  }

  const drawBuildView = () => {
    const filterOptions: Array<{ key: AllFilterKey; label: string; count: number; always: boolean }> = [
      { key: 'all', label: '全部', count: summary.total, always: true },
      { key: 'resolved', label: '已解决', count: summary.resolved, always: true },
      { key: 'pending', label: '待解决', count: summary.pending, always: true },
      { key: 'unresolvable', label: '材料不足', count: summary.unresolvable, always: true },
      { key: 'unselected', label: '未入选', count: summary.unselected, always: true },
      { key: 'added', label: '核查新增', count: summary.added, always: true },
      { key: 'still_open', label: '仍待查证', count: summary.stillOpen, always: false },
      { key: 'unknown', label: '状态未知', count: summary.unknown, always: false },
      { key: 'selected', label: '本轮已选中', count: summary.selectedCount, always: false },
    ]

    const filters = node(
      'div',
      'ib-filters',
      ...filterOptions
        .filter(opt => opt.always || opt.count > 0)
        .map(opt => pressed(
          button(`${opt.label} ${opt.count}`, () => {
            activeFilter = opt.key
            drawBuildView()
          }, 'ib-filter-btn'),
          activeFilter === opt.key,
        )),
    )
    const toolbar = node(
      'div',
      'ib-toolbar',
      filters,
      node('span', 'ib-toolbar-hint', '点击文档行展开逐条疑问及处理状态'),
    )

    const visibleGroups = docGroups
      .map(group => ({
        group,
        matched: group.items.filter(item => matchesAllFilter(item, activeFilter)),
      }))
      .filter(({ matched }) => activeFilter === 'all' || matched.length > 0)

    if (!visibleGroups.length) {
      panelHost.replaceChildren(
        toolbar,
        node('div', 'ib-doc-table-card', node('div', 'ib-empty', summary.total === 0
          ? '当前版本暂无构建疑问记录。'
          : '当前筛选条件下没有匹配的疑问。')),
      )
      return
    }

    const headRow1 = node('tr')
    const thName = node('th', 'ib-th-name', '文档名称')
    thName.setAttribute('rowspan', '2')
    const thProcess = node('th', 'ib-th-group', '处理情况')
    thProcess.setAttribute('colspan', '3')
    const thDetail = node('th', 'ib-th-group ib-col-sep', '待解决明细')
    thDetail.setAttribute('colspan', String(3 + (showStillOpenCol ? 1 : 0) + (showUnknownCol ? 1 : 0)))
    const thExpand = node('th', '')
    thExpand.setAttribute('rowspan', '2')
    thExpand.setAttribute('aria-label', '展开')
    headRow1.append(thName, thProcess, thDetail, thExpand)

    const headRow2 = node(
      'tr',
      '',
      node('th', '', '疑问总数'),
      node('th', '', node('span', 'ib-th-label', node('span', 'ib-dot is-resolved'), '已解决')),
      node('th', '', node('span', 'ib-th-label', node('span', 'ib-dot is-pending'), '待解决')),
      node('th', 'ib-col-sep', node('span', 'ib-th-label', node('span', 'ib-dot is-unresolvable'), '材料不足')),
      node('th', '', node('span', 'ib-th-label', node('span', 'ib-dot is-unselected'), '未入选')),
      node('th', '', node('span', 'ib-th-label', node('span', 'ib-dot is-added'), '核查新增')),
      showStillOpenCol ? node('th', '', node('span', 'ib-th-label', node('span', 'ib-dot is-still_open'), '仍待查证')) : false,
      showUnknownCol ? node('th', '', node('span', 'ib-th-label', node('span', 'ib-dot is-unknown'), '状态未知')) : false,
    )

    const tbody = node('tbody')
    for (const { group, matched } of visibleGroups) {
      const isOpen = expandedDocs.has(group.docId)
      const toggleBtn = button('', () => {
        if (expandedDocs.has(group.docId)) expandedDocs.delete(group.docId)
        else expandedDocs.add(group.docId)
        drawBuildView()
      }, 'ib-doc-toggle')
      toggleBtn.setAttribute('aria-expanded', String(isOpen))
      toggleBtn.append(icon('documents'), node('span', 'ib-doc-name-text', group.docLabel))
      if (activeFilter !== 'all') toggleBtn.append(node('span', 'ib-doc-match-tag', `匹配 ${matched.length}`))

      const docRow = node(
        'tr',
        `ib-doc-row${isOpen ? ' is-open' : ''}`,
        node('td', 'ib-td-name', toggleBtn),
        renderCountCell(group.total, 'ib-num-total', false),
        renderCountCell(group.resolved, 'ib-num-resolved', false),
        renderCountCell(group.pending, 'ib-num-pending', false),
        renderCountCell(group.unresolvable, 'ib-num-unresolvable', true, 'ib-col-sep'),
        renderCountCell(group.unselected, '', true),
        renderCountCell(group.added, 'ib-num-added', true),
        showStillOpenCol ? renderCountCell(group.stillOpen, 'ib-num-still_open', true) : false,
        showUnknownCol ? renderCountCell(group.unknown, 'ib-num-unknown', true) : false,
        node('td', 'ib-td-chevron', node('span', 'ib-chevron', '›')),
      )
      tbody.append(docRow)

      if (isOpen) {
        const docIssuePage = findDocIssuePage(group.docId, group.docLabel, directory, docGroups.length)
        const drawerHead = node(
          'div',
          'ib-doc-drawer-head',
          node('span', '', activeFilter === 'all'
            ? `共 ${group.total} 条疑问`
            : `当前筛选显示 ${matched.length} / ${group.total} 条疑问`),
          docIssuePage
            ? button('查看原文档疑问页 ›', () => callbacks.openPage(docIssuePage.page_id), 'ib-action-link')
            : false,
        )
        const issueList = node('div', 'ib-issue-list', ...matched.map(item => {
          const historyEntries = payload.rounds.length > 1
            ? multiSummary.perIssueHistory.get(item.issue_id)
            : undefined
          return renderIssueRow({
            item,
            docLabel: group.docLabel,
            showDocName: false,
            showSelectedBadge: true,
            roundHistoryCount: historyEntries?.length ?? 0,
            detailOptions: {
              targetRunId: currentRunId,
              targetVersionLabel: versionLabel,
              isCurrentVersion: true,
              publishedPages: currentPages,
              isPublishedVersion: true,
              directoryIndex,
              docLabels,
              callbacks,
              ...(historyEntries && historyEntries.length > 0 ? { historyEntries, historicalAccess } : {}),
            },
          })
        }))
        const td = node('td', '', node('div', 'ib-doc-drawer', drawerHead, issueList))
        td.setAttribute('colspan', String(totalCols))
        tbody.append(node('tr', 'ib-doc-drawer-row', td))
      }
    }

    const table = node('table', 'ib-doc-table', node('thead', '', headRow1, headRow2), tbody)
    panelHost.replaceChildren(toolbar, node('div', 'ib-doc-table-card', node('div', 'ib-doc-table-wrap', table)))
  }

  const drawChatView = () => {
    if (chatGaps.status !== 'ready' || !chatGaps.items.length) {
      panelHost.replaceChildren()
      return
    }
    const rows = chatGaps.items.map(gap => {
      const displayMsg = sanitizeIssueText(
        gap.chat_title ? `${gap.chat_title} · ${gap.message}` : gap.message,
        directoryIndex,
        docLabels,
      )
      const chatId = gap.chat_id
      const turnNo = gap.turn_no
      const jumpBtn = chatId !== null && turnNo !== null
        ? button(`返回原始问题 · 第 ${turnNo} 轮`, () => {
          callbacks.openChatGap(chatId, turnNo)
        }, 'link')
        : false
      return node('div', 'ib-chat-gap-row', node('p', 'ib-chat-gap-text', displayMsg), jumpBtn)
    })
    panelHost.replaceChildren(node('section', 'ib-chat-gaps', ...rows))
  }

  const drawAll = () => {
    drawSubtabs()
    if (activeSubTab === 'chat' && hasChatGaps) drawChatView()
    else drawBuildView()
  }

  drawAll()
  return root
}
