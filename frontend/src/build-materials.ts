import type { Doc } from './api/contracts'
import { button, node } from './dom'
import * as domLinks from './dom'
import type { KnowledgePageIndex } from './dom'
import { Pager } from './pager'

const ISSUE_STATUSES = ['已解决', '当前材料不足', '待复核', '未处理', '未入选', '核查新增'] as const
type IssueStatus = (typeof ISSUE_STATUSES)[number] | '其他'

export interface PageRef {
  readonly page_id: string
  readonly title: string
}

const DOC_PREFIX_AT_RE = /^(?:\d{8}[0-9a-f]+-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-|\d{8}[0-9a-f]+doc-)+/i
const DOC_PREFIX_PLAIN_RE = /^\d{8}[0-9a-f]+doc-/i
const STACKED_EXT_RE = /(?:\.(?:html|pdf|md))+$/i
const INLINE_ARCHIVED_MD_RE =
  /(?<![0-9a-zA-Z_])(?:\d{8}[0-9a-f]+-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-|\d{8}[0-9a-f]+doc-)+([^\s,，。；;：:（）()[\]［］"'<>]*?)(?:\.(?:html|pdf|md))*\.md(?![0-9a-zA-Z_])/gi
const INLINE_PREFIX_AT_RE = /(?<![0-9a-zA-Z_])(?:\d{8}[0-9a-f]+-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-|\d{8}[0-9a-f]+doc-)+/gi
const INLINE_PREFIX_DOC_RE = /(?<![0-9a-zA-Z_])\d{8}[0-9a-f]+doc-/gi
const INLINE_STACKED_EXT_RE = /(?:\.(?:html|pdf|md))+\.md(?![0-9a-zA-Z_])/gi
const BRACKET_REF_RE = /[\[［]\s*[\[［]\s*([^\[\]［］\n]+?)\s*[\]］]\s*[\]］]/g
const INLINE_METRICS_RE = /(?<![0-9a-zA-Z_])metrics-(d\d+)(?:-c\d+)?(?![0-9a-zA-Z_])/gi
const INLINE_DOC_REF_RE = /(?<![0-9a-zA-Z_-])(d\d{3,})(?:-c\d+)?(?![0-9a-zA-Z_])/g
const INLINE_BATCHES_RE = /(?<![0-9a-zA-Z_])batches(?![0-9a-zA-Z_])/gi
const INLINE_BATCH_NUM_RE = /(?<![0-9a-zA-Z_-])b(?=\d{3,}(?![0-9a-zA-Z_]))0*(\d+)/g
const ASCII_SLUG_RE = /^(?=.*[a-z])[a-z0-9][a-z0-9._/-]*$/i

export function cleanDocName(name: string): string {
  const trimmed = name.trim()
  if (!trimmed) return ''
  const cleaned = trimmed
    .replace(DOC_PREFIX_AT_RE, '')
    .replace(DOC_PREFIX_PLAIN_RE, '')
    .replace(STACKED_EXT_RE, '')
    .replace(/\.md$/i, '')
    .trim()
  return cleaned || trimmed
}

function stripArchiveNames(text: string): string {
  return text
    .replace(INLINE_ARCHIVED_MD_RE, (_m, stem: string) => stem || '归档资料')
    .replace(INLINE_PREFIX_AT_RE, '')
    .replace(INLINE_PREFIX_DOC_RE, '')
    .replace(INLINE_STACKED_EXT_RE, '')
}

function bmToHalfwidth(value: string): string {
  if (typeof domLinks.toHalfwidthAscii === 'function') return domLinks.toHalfwidthAscii(value)
  return value.replace(/\u3000/g, ' ').replace(/[\uff01-\uff5e]/g, ch => String.fromCharCode(ch.charCodeAt(0) - 0xfee0)).replace(/\u2212/g, '-')
}

function bmParseLinkInner(inner: string): { target: string; alias: string } {
  if (typeof domLinks.parseKnowledgeLinkInner === 'function') return domLinks.parseKnowledgeLinkInner(inner)
  const pipeIdx = inner.search(/[|｜]/)
  return {
    target: (pipeIdx >= 0 ? inner.slice(0, pipeIdx) : inner).trim(),
    alias: pipeIdx >= 0 ? inner.slice(pipeIdx + 1).trim() : '',
  }
}

function bmIsSafeAlias(value: string, rawTarget?: string): boolean {
  if (typeof domLinks.isSafeChineseKnowledgeAlias === 'function') return domLinks.isSafeChineseKnowledgeAlias(value, rawTarget)
  const trimmed = value.trim()
  return Boolean(trimmed && /[\u4e00-\u9fff]/.test(trimmed))
}

function buildKnowledgePageIndex(
  pages?: readonly PageRef[],
  pageById?: ReadonlyMap<string, string>,
): KnowledgePageIndex<PageRef> {
  const entries: PageRef[] = pages
    ? [...pages]
    : pageById
      ? Array.from(pageById.entries(), ([page_id, title]) => ({ page_id, title }))
      : []
  if (typeof domLinks.createKnowledgePageIndex === 'function') {
    return domLinks.createKnowledgePageIndex(entries)
  }
  const exact = new Map<string, PageRef | null>()
  for (const entry of entries) {
    const key = entry.page_id.trim().toLowerCase()
    if (!key) continue
    const prev = exact.get(key)
    if (prev === undefined) exact.set(key, entry)
    else if (prev !== null && prev.page_id !== entry.page_id) exact.set(key, null)
  }
  return {
    size: exact.size,
    resolve: targetRef => {
      const hit = exact.get(bmToHalfwidth(targetRef).trim().toLowerCase())
      if (hit === undefined) return { status: 'missing' }
      return hit ? { status: 'found', page: hit } : { status: 'ambiguous' }
    },
  }
}

function buildPageTitleMap(pages?: readonly PageRef[]): Map<string, string> {
  const map = new Map<string, string>()
  if (!pages) return map
  for (const page of pages) {
    const id = page.page_id.trim().toLowerCase()
    const title = page.title.trim()
    if (id && title) map.set(id, title)
  }
  return map
}

function resolveMetricsLabel(docId: string, docById: ReadonlyMap<string, Doc>): string {
  const doc = docById.get(docId) ?? docById.get(docId.toLowerCase())
  if (doc) {
    const name = cleanDocName(doc.name)
    if (name) return `${name}·指标`
  }
  return '相关资料指标'
}

function cleanPageTitle(title: string, docById: ReadonlyMap<string, Doc>): string {
  const metricsOrigin = title.match(/^指标\s*[（(]\s*来源\s*(d\d+)(?:-c\d+)?\s*[）)]$/i)
  if (metricsOrigin) return resolveMetricsLabel((metricsOrigin[1] ?? '').toLowerCase(), docById)
  const cleaned = stripArchiveNames(title)
    .replace(INLINE_DOC_REF_RE, (_m, id: string) => {
      const doc = docById.get(id)
      return doc ? cleanDocName(doc.name) : '相关资料'
    })
    .trim()
  return cleaned || '相关知识页'
}

function resolveBracketRef(
  rawRef: string,
  docById: ReadonlyMap<string, Doc>,
  pageById?: ReadonlyMap<string, string>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): string {
  const inner = rawRef.trim()
  if (!inner) return ''
  const { target: rawTarget, alias } = bmParseLinkInner(inner)
  if (!rawTarget) return bmIsSafeAlias(alias) ? alias : ''
  const halfTarget = bmToHalfwidth(rawTarget).replace(/\s*([-_/:.#])\s*/g, '$1').trim()
  const target = (halfTarget.split('#')[0] ?? '').trim()
  const metricsMatch = target.match(/^(?:pages\/)?metrics-(d\d+)(?:-c\d+)?(?:\.md)?$/i)
  if (metricsMatch) return resolveMetricsLabel((metricsMatch[1] ?? '').toLowerCase(), docById)
  const index = pageIndex ?? buildKnowledgePageIndex(undefined, pageById)
  const lookup = index.resolve(rawTarget)
  if (lookup.status === 'found') return cleanPageTitle(lookup.page.title, docById)
  if (lookup.status === 'ambiguous') return bmIsSafeAlias(alias, rawTarget) ? alias : '相关知识页'
  const resolvedDoc = resolveIssueDoc(target, docById)
  if (resolvedDoc) return cleanDocName(resolvedDoc.name)
  const docMatch = target.match(/^(d\d{3,})(?:-c\d+)?$/i)
  if (docMatch) {
    const doc = docById.get((docMatch[1] ?? '').toLowerCase())
    return doc ? cleanDocName(doc.name) : '相关资料'
  }
  if (/^batches$/i.test(target)) return '资料批次'
  const batchMatch = target.match(/^b(?=\d{3,}$)0*(\d+)$/i)
  if (batchMatch) return `第${Number(batchMatch[1])}批`
  if (alias && bmIsSafeAlias(alias, rawTarget)) return alias
  const stripped = cleanDocName(rawTarget)
  if (stripped !== rawTarget && !ASCII_SLUG_RE.test(stripped)) return stripped
  if (/^metrics-/i.test(target)) return '相关资料指标'
  if (bmIsSafeAlias(rawTarget)) return rawTarget
  if (ASCII_SLUG_RE.test(target) || /^[a-z0-9._/:#\s-]+$/i.test(target)) return '相关知识页'
  return stripped
}

export function localizeIssueText(
  text: string,
  docById: ReadonlyMap<string, Doc>,
  pageById?: ReadonlyMap<string, string>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): string {
  if (!text) return text
  const index = pageIndex ?? buildKnowledgePageIndex(undefined, pageById)
  return stripArchiveNames(
    text.replace(BRACKET_REF_RE, (_m, ref: string) => resolveBracketRef(ref, docById, pageById, index)),
  )
    .replace(INLINE_METRICS_RE, (_m, docId: string) => resolveMetricsLabel(docId.toLowerCase(), docById))
    .replace(INLINE_DOC_REF_RE, (_m, docId: string) => {
      const doc = docById.get(docId)
      return doc ? cleanDocName(doc.name) : '相关资料'
    })
    .replace(INLINE_BATCHES_RE, '资料批次')
    .replace(INLINE_BATCH_NUM_RE, (_m, num: string) => `第${Number(num)}批`)
}

const DISPLAY_CJK_RE = /[\u4e00-\u9fff]/
const DISPLAY_BRACKET_REF_RE = /[\[［]\s*[\[［]\s*([^\[\]［］\n]+?)\s*[\]］]\s*[\]］]/g
const DISPLAY_INLINE_ID_RE = /(^|[^a-z0-9-])(metrics-)?(d\d+)(?:-c\d+)?(?=$|[^a-z0-9-])/gi

function escapeDisplayRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function stripOuterDisplayQuotes(text: string): string {
  let current = text.trim()
  while (
    (current.startsWith('「') && current.endsWith('」')) ||
    (current.startsWith('《') && current.endsWith('》'))
  ) {
    current = current.slice(1, -1).trim()
  }
  return current
}

function wrapDocTitle(title: string): string {
  const clean = stripOuterDisplayQuotes(title)
  return clean ? `《${clean}》` : title.trim()
}

function wrapEntityTitle(title: string): string {
  const clean = stripOuterDisplayQuotes(title)
  if (!clean || !DISPLAY_CJK_RE.test(clean)) return title.trim()
  return `「${clean}」`
}

function wrapMetricsTitle(title: string): string {
  const clean = stripOuterDisplayQuotes(title).replace(/\s*·\s*指标$/, '·指标')
  if (!clean) return title.trim()
  const normalized = clean.endsWith('·指标') ? clean : `${clean}·指标`
  return `「${normalized}」`
}

function findDocById(docId: string, docById: ReadonlyMap<string, Doc>): Doc | undefined {
  return docById.get(docId) ?? docById.get(docId.toLowerCase())
}

function addDisplayReplacement(map: Map<string, string>, key: string, value: string): void {
  const normalizedKey = stripOuterDisplayQuotes(key)
  if (normalizedKey.length < 2 || !value || normalizedKey === value) return
  if (!map.has(normalizedKey)) map.set(normalizedKey, value)
}

function applyDisplayReplacements(text: string, replacements: ReadonlyMap<string, string>): string {
  if (!text || replacements.size === 0) return text
  const keys = Array.from(replacements.keys()).sort((a, b) => b.length - a.length)
  const pattern = new RegExp(`「[^」\\r\\n]*」|《[^》\\r\\n]*》|${keys.map(escapeDisplayRegExp).join('|')}`, 'g')
  return text.replace(pattern, (match) => {
    if (match.startsWith('「') || match.startsWith('《')) return match
    return replacements.get(match) ?? match
  })
}

function collectGroundedDisplayReplacements(
  raw: string,
  docById: ReadonlyMap<string, Doc>,
  pageById?: ReadonlyMap<string, string>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): Map<string, string> {
  const replacements = new Map<string, string>()
  if (!raw) return replacements
  const index = pageIndex ?? buildKnowledgePageIndex(undefined, pageById)

  const registerMetricsDoc = (docId: string): void => {
    const doc = findDocById(docId, docById)
    if (!doc) return
    const cleanName = cleanDocName(doc.name).trim()
    if (!cleanName) return
    const target = wrapMetricsTitle(cleanName)
    const resolved = resolveMetricsLabel(docId, docById).trim()
    if (resolved) addDisplayReplacement(replacements, resolved, target)
    const dotted = cleanName.endsWith('·指标') ? cleanName : `${cleanName}·指标`
    addDisplayReplacement(replacements, dotted, target)
  }

  const bracketRe = new RegExp(DISPLAY_BRACKET_REF_RE.source, 'g')
  let match: RegExpExecArray | null
  while ((match = bracketRe.exec(raw)) !== null) {
    const inner = (match[1] ?? '').trim()
    if (!inner) continue
    const { target: rawTarget } = bmParseLinkInner(inner)
    if (!rawTarget) continue
    const halfTarget = bmToHalfwidth(rawTarget).replace(/\s*([-_/:.#])\s*/g, '$1').trim()
    const targetRef = (halfTarget.split('#')[0] ?? '').trim()
    const metricsMatch = targetRef.match(/^(?:pages\/)?metrics-(d\d+)(?:-c\d+)?(?:\.md)?$/i)
    if (metricsMatch) {
      registerMetricsDoc((metricsMatch[1] ?? '').toLowerCase())
      continue
    }
    const lookup = index.resolve(rawTarget)
    if (lookup.status === 'found') {
      const cleaned = cleanPageTitle(lookup.page.title, docById).trim()
      if (cleaned && DISPLAY_CJK_RE.test(cleaned)) {
        const target =
          /^metrics-/i.test(targetRef) || cleaned.endsWith('·指标')
            ? wrapMetricsTitle(cleaned)
            : wrapEntityTitle(cleaned)
        addDisplayReplacement(replacements, cleaned, target)
      }
      continue
    }
    if (lookup.status === 'ambiguous') continue
    const docMatch = targetRef.match(/^(d\d{3,})(?:-c\d+)?$/i)
    if (docMatch) {
      const doc = findDocById((docMatch[1] ?? '').toLowerCase(), docById)
      if (doc) {
        const cleanName = cleanDocName(doc.name).trim()
        if (cleanName) addDisplayReplacement(replacements, cleanName, wrapDocTitle(cleanName))
      }
      continue
    }
    if (/^batches$/i.test(targetRef) || /^b(?=\d{3,}$)0*(\d+)$/i.test(targetRef)) continue
    const stripped = cleanDocName(rawTarget).trim()
    if (!stripped) continue
    let matchedDoc = false
    docById.forEach((doc) => {
      if (!matchedDoc && cleanDocName(doc.name).trim() === stripped) {
        addDisplayReplacement(replacements, stripped, wrapDocTitle(stripped))
        matchedDoc = true
      }
    })
    if (matchedDoc) continue
    if (stripped !== rawTarget && !ASCII_SLUG_RE.test(stripped)) {
      addDisplayReplacement(replacements, stripped, wrapDocTitle(stripped))
      continue
    }
    if (pageById && DISPLAY_CJK_RE.test(stripped)) {
      let matchedPage = false
      pageById.forEach((title) => {
        if (!matchedPage && cleanPageTitle(title, docById).trim() === stripped) {
          const target = stripped.endsWith('·指标') ? wrapMetricsTitle(stripped) : wrapEntityTitle(stripped)
          addDisplayReplacement(replacements, stripped, target)
          matchedPage = true
        }
      })
    }
  }

  const inlineRe = new RegExp(DISPLAY_INLINE_ID_RE.source, 'gi')
  while ((match = inlineRe.exec(raw)) !== null) {
    const isMetrics = Boolean(match[2])
    const docId = (match[3] ?? '').toLowerCase()
    if (!docId) continue
    if (isMetrics) {
      registerMetricsDoc(docId)
    } else if (/^d\d{3,}$/i.test(docId)) {
      const doc = findDocById(docId, docById)
      if (doc) {
        const cleanName = cleanDocName(doc.name).trim()
        if (cleanName) addDisplayReplacement(replacements, cleanName, wrapDocTitle(cleanName))
      }
    }
  }

  return replacements
}

function formatArchivedDocsList(text: string, documents: readonly Doc[]): string {
  const marker = '已归档文件'
  const markerIdx = text.indexOf(marker)
  if (markerIdx < 0) return text
  const prefix = text.slice(0, markerIdx + marker.length)
  const tail = text.slice(markerIdx + marker.length)
  const replacements = new Map<string, string>()
  for (const doc of documents) {
    const cleanName = cleanDocName(doc.name).trim()
    if (!cleanName) continue
    const wrapped = wrapDocTitle(cleanName)
    addDisplayReplacement(replacements, cleanName, wrapped)
    const rawName = doc.name.trim()
    if (rawName && rawName !== cleanName) addDisplayReplacement(replacements, rawName, wrapped)
  }
  return prefix + applyDisplayReplacements(tail, replacements)
}

export function formatIssueDisplayText(
  text: string,
  raw: string,
  docById: ReadonlyMap<string, Doc>,
  pageById?: ReadonlyMap<string, string>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): string {
  if (!text || !raw) return text
  return applyDisplayReplacements(text, collectGroundedDisplayReplacements(raw, docById, pageById, pageIndex))
}

export function formatCheckDisplayText(raw: string, documents: readonly Doc[], pages?: readonly PageRef[]): string {
  const baseSummary = formatCheckText(raw, documents, pages)
  if (!baseSummary) return baseSummary
  const docById = new Map<string, Doc>()
  for (const doc of documents) docById.set(doc.doc_id, { ...doc, name: cleanDocName(doc.name) })
  const pageById = buildPageTitleMap(pages)
  const pageIndex = buildKnowledgePageIndex(pages)
  const withRefs = formatIssueDisplayText(baseSummary, raw, docById, pageById, pageIndex)
  return formatArchivedDocsList(withRefs, documents)
}

export function formatCheckText(raw: string, documents: readonly Doc[], pages?: readonly PageRef[]): string {
  const docById = new Map<string, Doc>()
  for (const doc of documents) docById.set(doc.doc_id, { ...doc, name: cleanDocName(doc.name) })
  const pageById = buildPageTitleMap(pages)
  const pageIndex = buildKnowledgePageIndex(pages)
  return localizeIssueText(raw, docById, pageById, pageIndex)
}

export function checkListItem(raw: string, documents: readonly Doc[], pages?: readonly PageRef[]): HTMLElement {
  const summaryText = formatCheckDisplayText(raw, documents, pages)
  if (summaryText.trim() === raw.trim()) return node('li', '', node('span', '', summaryText))
  const rawNode = node('p', '', raw)
  if (rawNode.style) {
    rawNode.style.whiteSpace = 'pre-wrap'
    rawNode.style.overflowWrap = 'anywhere'
    rawNode.style.wordBreak = 'break-word'
  }
  const details = node('details', '', node('summary', '', '展开核查记录'), rawNode)
  return node('li', '', node('span', '', summaryText), details)
}

export type IssueSourceBadge = {
  readonly label: string
  readonly matched: boolean
  readonly pageRef?: IssuePageLineRef
}

export type IssuePageLineRef = {
  readonly pageId: string
  readonly docId: string
  readonly line: number
}

export type PageLineCitationResult =
  | { readonly ok: true; readonly cid: string }
  | { readonly ok: false; readonly reason: string }

export type IssueDisplayModel = {
  readonly status: IssueStatus
  readonly headline: string
  readonly detailLabel: '尚缺信息' | '核查结论'
  readonly detailText: string
  readonly sources: readonly IssueSourceBadge[]
  readonly hasVerifiableQuote: boolean
  readonly evidenceNote: string
  readonly code: string
  readonly matchedDocs: readonly Doc[]
  readonly unmatchedRefs: readonly string[]
  readonly raw: string
  readonly reliable: boolean
}

type ParsedIssue = {
  readonly raw: string
  readonly status: IssueStatus
  readonly code: string
  readonly headline: string
  readonly detail: string
  readonly docs: readonly Doc[]
  readonly unmatchedRefs: readonly string[]
  readonly reliable: boolean
  readonly searchText: string
  readonly display: IssueDisplayModel
}

const ISSUE_PAGE_SIZE = 5
const UNLINKED_SOURCE = '__unlinked__'
const OUT_OF_SCOPE_DETAIL = '未进入集中解疑的处理范围'
const ISSUE_EVIDENCE_NOTE = '当前构建记录未附带可核验的原文摘录与行号，以下仅展示核查元信息，未将核查结论当作原文引用。'
const PAGE_REF_PENDING_LABEL = '关联知识页（标题待核）'
const SOURCE_REF_PENDING_LABEL = '关联来源（待核）'
const MISSING_SOURCE_LABEL = '来源待核'

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function parseMetricsPageRef(ref: string): { readonly pageId: string; readonly docId: string } | undefined {
  const withoutAlias = (ref.trim().split('|')[0] ?? '').trim()
  const withoutAnchor = (withoutAlias.split('#')[0] ?? '').trim()
  const match = /^(?:pages\/)?(metrics-([a-z0-9_-]+?))(?:\.md)?$/i.exec(withoutAnchor)
  const pageId = match?.[1]?.trim()
  const docId = match?.[2]?.trim()
  if (!pageId || !docId) return undefined
  return { pageId, docId }
}

function extractMetricsPageRefs(raw: string, docById: ReadonlyMap<string, Doc>): IssuePageLineRef[] {
  const refs: IssuePageLineRef[] = []
  const seen = new Set<string>()
  const refRe = /[\[［]\s*[\[［]\s*([^\[\]［］]+?)\s*[\]］]\s*[\]］]/g
  let match = refRe.exec(raw)
  while (match !== null) {
    const ref = (match[1] ?? '').trim()
    const metricsRef = ref ? parseMetricsPageRef(ref) : undefined
    if (metricsRef && docById.has(metricsRef.docId)) {
      const lineMatch = /^\s*第\s*(\d+)\s*行/.exec(raw.slice(refRe.lastIndex))
      const lineNum = lineMatch?.[1] ? Number.parseInt(lineMatch[1], 10) : 0
      if (Number.isInteger(lineNum) && lineNum > 0) {
        const key = `${metricsRef.pageId}#${lineNum}`
        if (!seen.has(key)) {
          seen.add(key)
          refs.push({ pageId: metricsRef.pageId, docId: metricsRef.docId, line: lineNum })
        }
      }
    }
    match = refRe.exec(raw)
  }
  return refs
}

function stripTrailingHeadlineRef(text: string): string {
  return text.replace(
    /([？?])\s*(?:见|详见|参见)\s*(?:[\[［]\s*[\[［]\s*[^\[\]［］]+?\s*[\]］]\s*[\]］](?:\s*[、,，与和及]\s*[\[［]\s*[\[［]\s*[^\[\]［］]+?\s*[\]］]\s*[\]］])*)\s*[。.]?\s*$/,
    '$1',
  )
}

function extractMissingClause(text: string): string {
  const trimmed = text.trim()
  if (!trimmed) return trimmed
  const match =
    /(?:[；;。]\s*(?:(?:但是?|不过|然而)\s*)?|[，,]\s*(?:但是?|不过|然而)\s*)((?:(?:原文|材料|资料|当前材料|当前资料|现有资料|文本|文件)中?)?(?:未载|未记载|未说明|未提及|未明确|未见|未给出|未规定|未列明|未写明|未披露|缺乏|缺少|尚缺|缺漏|缺失|暂无|并无|没有)[^]*)$/.exec(
      trimmed,
    )
  const clause = match?.[1]?.trim()
  if (!clause || clause.length < 4) return trimmed
  return clause
}

export function resolveVerifiedPageLineCitation(
  ref: IssuePageLineRef,
  pageDetail: {
    readonly page?: { readonly page_id?: string }
    readonly markdown?: string
    readonly citations?: readonly string[]
  },
): PageLineCitationResult {
  const actualPageId = pageDetail.page?.page_id?.trim()
  if (actualPageId !== ref.pageId) {
    return { ok: false, reason: '未能核验原文引用：返回指标页编号与来源引用不一致。' }
  }
  const lines = typeof pageDetail.markdown === 'string' ? pageDetail.markdown.split(/\r?\n/) : []
  const lineText = Number.isInteger(ref.line) && ref.line >= 1 ? lines[ref.line - 1] : undefined
  if (lineText === undefined) {
    return { ok: false, reason: `未能核验原文引用：指标页不存在第${ref.line}行。` }
  }
  const sameDocCids = new Set<string>()
  const citRe = /\[([A-Za-z0-9_-]+)-c(\d+)\]/g
  let match = citRe.exec(lineText)
  while (match !== null) {
    const prevCh = match.index > 0 ? lineText[match.index - 1] : ''
    const nextCh = lineText[match.index + match[0].length] ?? ''
    const mDocId = match[1]
    const mChunk = match[2]
    if (prevCh !== '[' && nextCh !== ']' && mDocId === ref.docId && mChunk) {
      sameDocCids.add(`${mDocId}-c${mChunk}`)
    }
    match = citRe.exec(lineText)
  }
  if (sameDocCids.size === 0) {
    return { ok: false, reason: `未能核验原文引用：指标页第${ref.line}行未找到同文档引用编号。` }
  }
  if (sameDocCids.size > 1) {
    return { ok: false, reason: `未能核验原文引用：指标页第${ref.line}行存在多个同文档引用编号，无法唯一确定原文。` }
  }
  const [cid] = sameDocCids
  const citations = Array.isArray(pageDetail.citations) ? pageDetail.citations : []
  if (!cid || !citations.includes(cid)) {
    return { ok: false, reason: `未能核验原文引用：指标页引用列表未包含 ${cid ?? '对应编号'}。` }
  }
  return { ok: true, cid }
}

function resolveIssueDoc(ref: string, docById: ReadonlyMap<string, Doc>): Doc | undefined {
  const cleaned = ref.trim()
  if (!cleaned) return undefined
  const direct = docById.get(cleaned)
  if (direct) return direct
  const withoutAlias = (cleaned.split('|')[0] ?? '').trim()
  const withoutAnchor = (withoutAlias.split('#')[0] ?? '').trim()
  if (!withoutAnchor) return undefined
  const baseMatch = docById.get(withoutAnchor)
  if (baseMatch) return baseMatch
  const sourcePathMatch = /^sources\/([^/]+?)(?:\.md)?$/i.exec(withoutAnchor)
  const sourceId = sourcePathMatch?.[1]?.trim()
  if (sourceId) {
    const sourceDoc = docById.get(sourceId)
    if (sourceDoc) return sourceDoc
  }
  const metricsRef = parseMetricsPageRef(withoutAnchor)
  if (metricsRef) {
    const metricsDoc = docById.get(metricsRef.docId)
    if (metricsDoc) return metricsDoc
  }
  const chunkBaseMatch = /^(d\d+)-c\d+$/.exec(sourceId ?? withoutAnchor)
  const chunkDocId = chunkBaseMatch?.[1]?.trim()
  return chunkDocId ? docById.get(chunkDocId) : undefined
}

export function classifyUnmatchedRef(ref: string): string {
  const withoutAlias = (ref.trim().split('|')[0] ?? '').trim()
  const target = (withoutAlias.split('#')[0] ?? '').trim()
  if (!target) return SOURCE_REF_PENDING_LABEL
  if (/^sources\//i.test(target)) return SOURCE_REF_PENDING_LABEL
  if (/^(?:doc|src|source|file)[_-]/i.test(target)) return SOURCE_REF_PENDING_LABEL
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(target)) return SOURCE_REF_PENDING_LABEL
  if (/^(?=[0-9a-f]{12,}$)(?=.*[a-f])(?=.*\d)[0-9a-f]+$/i.test(target)) return SOURCE_REF_PENDING_LABEL
  if (
    target.includes('/') ||
    /\.(?:md|mdx|html?)$/i.test(target) ||
    /^(?:page|pages|wiki|concept|concepts|entity|entities|topic|topics|note|notes|summary|summaries|overview|index|glossary|faq)(?:[_-].*)?$/i.test(
      target,
    )
  ) {
    return PAGE_REF_PENDING_LABEL
  }
  return SOURCE_REF_PENDING_LABEL
}

export function sanitizeIssueText(
  text: string,
  docById: ReadonlyMap<string, Doc>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): string {
  let result = text.trim()
  if (!result) return ''

  result = result.replace(
    /([。？！?!])\s*(?:(?:目标|来源|参考|见|参见|详见)\s*[:：]?\s*)?(?:[\[［]\s*[\[［][^\[\]［］\n]+[\]］]\s*[\]］](?:\s*[,，、;；·]?\s*)?)+$/g,
    '$1',
  )
  result = result.replace(
    /(?:\s*·\s*|\s+)(?:目标|来源)\s*[:：]?\s*(?:[\[［]\s*[\[［][^\[\]［］\n]+[\]］]\s*[\]］](?:\s*[,，、;；·]?\s*)?)+$/g,
    '',
  )

  result = result.replace(BRACKET_REF_RE, (_full, inner: string | undefined) => {
    const ref = (inner ?? '').trim()
    if (!ref) return ''
    const { target, alias } = bmParseLinkInner(ref)
    const doc = resolveIssueDoc(bmToHalfwidth(target), docById)
    if (doc) return doc.name.trim() || SOURCE_REF_PENDING_LABEL
    if (pageIndex && target) {
      const lookup = pageIndex.resolve(target)
      if (lookup.status === 'found') return cleanPageTitle(lookup.page.title, docById)
      if (lookup.status === 'ambiguous') return bmIsSafeAlias(alias, target) ? alias : '相关知识页'
    }
    if (alias && bmIsSafeAlias(alias, target)) return alias
    return classifyUnmatchedRef(ref)
  })

  result = result.replace(
    /(?<![A-Za-z0-9_/=-])(?<!\b(?:[A-Za-z0-9_-]*(?:_id|_ref|_key|_hash)|hash|sha256|sha1|md5)\s*[:=]\s*)((?:sources|pages|wiki|concepts|entities|topics|summaries|notes|knowledge|reports|artifacts|runs)\/[A-Za-z0-9._/-]+)(?![A-Za-z0-9_/-])/gi,
    (_full, pathRef: string | undefined) => {
      const ref = (pathRef ?? '').trim()
      if (!ref) return ''
      const doc = resolveIssueDoc(ref, docById)
      if (doc) return doc.name.trim() || SOURCE_REF_PENDING_LABEL
      return classifyUnmatchedRef(ref)
    },
  )

  result = result.replace(
    /(?<![A-Za-z0-9_-])(?:(?:[a-z][a-z0-9_-]*(?:_id|_ref|_key|_hash)|hash|sha256|sha1|md5)\s*[:=]\s*|(?:doc|run|chunk|page|issue|trace|span|node|ref|source|src|file|record|item|artifact|evidence|claim|fact|task|job|id)\s*=\s*(?=[A-Za-z0-9_.:\/#-]*[A-Za-z])(?!\d+(?:\.\d+)?[A-Za-z]{1,4}(?![A-Za-z0-9_.:\/#-])|\d{4}[-\/.]\d{1,2}[-\/.]\d{1,2}T\d{2}:\d{2}))\.?[A-Za-z0-9_:/#-]+(?:\.[A-Za-z0-9_:/#-]+)*/gi,
    '',
  )
  const docIds = [...docById.keys()]
    .filter((id) => id.length >= 4 && !/^\d+$/.test(id))
    .sort((a, b) => b.length - a.length)
  if (docIds.length > 0) {
    const docIdRe = new RegExp(`(?<![A-Za-z0-9_/=-])(?<![A-Za-z0-9_-][.:])(${docIds.map(escapeRegExp).join('|')})(-c\\d+)?(?![A-Za-z0-9_/=-]|[.:][A-Za-z0-9_-])`, 'g')
    result = result.replace(docIdRe, (fullMatch, matchedId: string | undefined, chunkSuffix: string | undefined) => {
      if (chunkSuffix && !/^d\d+$/.test(matchedId ?? '')) return fullMatch
      const doc = matchedId ? docById.get(matchedId) : undefined
      return doc ? doc.name.trim() || SOURCE_REF_PENDING_LABEL : fullMatch
    })
  }

  result = result.replace(
    /(?<![A-Za-z0-9_-])(?:doc_id|run_id|chunk_id|page_id|issue_id|trace_id|span_id|node_id|ref_id|hash|sha256|sha1|md5)\s*[:=]\s*[A-Za-z0-9_.:/-]+/gi,
    '',
  )
  result = result.replace(/(?<![A-Za-z0-9-])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![A-Za-z0-9-])/gi, '')
  result = result.replace(
    /(?<![A-Za-z0-9_])(?=[0-9a-f]{12,}(?![A-Za-z0-9_]))(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{12,}(?![A-Za-z0-9_])/gi,
    '',
  )
  result = result.replace(
    /(?<![A-Za-z0-9_/=-])(?<![A-Za-z0-9_-][.:])(?:doc|run|chunk|page|node|src|source|issue|gap|claim|fact|ev|evidence|ref|record|job|task|artifact|trace|span|item)[_-][A-Za-z0-9][A-Za-z0-9_-]{1,}(?:\.[A-Za-z0-9_-]+)*(?![A-Za-z0-9_/=-]|[.:][A-Za-z0-9_-])/gi,
    '',
  )
  result = result.replace(
    /(?<![A-Za-z0-9_/=-])(?:[A-Za-z0-9_-]+[.:])?(?:(?:Q|QA|QST|CHK|ERR|WARN|OPEN[-_]Q)[-_]\d+[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*|[a-z]\d{3,}(?:[-_][a-z]\d{2,})+(?:[-_.:][A-Za-z0-9_-]+)*|[abcdefgijkmnopqrst](?:0\d{2,}|\d{4,})(?:[-_.:][A-Za-z0-9_-]+)*)(?![A-Za-z0-9_/=-]|[.:][A-Za-z0-9_-])/g,
    '',
  )

  result = result.replace(
    /[（(]\s*(?:(?:编号|追踪|哈希|文档编号|来源编号|技术编号|见|参见|详见|来源|引用|ID|hash)\s*[:：]?\s*|[,，、;；\/·\s])*[）)]/gi,
    '',
  )
  result = result.replace(/[【\[]\s*[,，、;；:：\/·\s]*[】\]]/g, '')
  result = result.replace(/\s+([，。；：、！？）)】])/g, '$1')
  result = result.replace(/([（(【])\s+/g, '$1')
  result = result.replace(/([，、；])\s*[，、；]+/g, '$1')
  result = result.replace(/[ \t]{2,}/g, ' ')
  result = result.replace(/^[\s·,，、;；:：]+|[\s·,，、;；:：]+$/g, '')
  return result
}

type ParsedIssueCore = Omit<ParsedIssue, 'searchText' | 'display'>

function toIssueDisplayModel(
  item: ParsedIssueCore,
  docById: ReadonlyMap<string, Doc>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): IssueDisplayModel {
  const detailLabel: '尚缺信息' | '核查结论' =
    item.status === '当前材料不足' || item.status === '待复核' || item.status === '未处理' ? '尚缺信息' : '核查结论'

  const headline = sanitizeIssueText(item.headline, docById, pageIndex) || '待核查问题（详情见原始记录）'
  const sanitizedDetail = sanitizeIssueText(item.detail, docById, pageIndex)
  const cleanedDetail = detailLabel === '尚缺信息' ? extractMissingClause(sanitizedDetail) : sanitizedDetail
  const metricsPageRefs = extractMetricsPageRefs(item.raw, docById)
  const detailText =
    cleanedDetail ||
    (item.reliable
      ? detailLabel === '尚缺信息'
        ? '当前记录暂未补充缺失说明，可展开原始记录核查。'
        : '当前记录暂无补充结论，可展开原始记录核查。'
      : '原记录未按标准格式分栏，可展开原始记录核查全文。')

  const sources: IssueSourceBadge[] = []
  const seenSources = new Set<string>()
  const pushSource = (label: string, matched: boolean) => {
    const key = `${matched ? '1' : '0'}:${label}`
    if (!seenSources.has(key)) {
      seenSources.add(key)
      sources.push({ label, matched })
    }
  }

  for (const doc of item.docs) {
    const name = doc.name.trim()
    if (name) {
      const docPageRefs = metricsPageRefs.filter((ref) => ref.docId === doc.doc_id)
      if (docPageRefs.length > 0) {
        for (const ref of docPageRefs) {
          const label = `${wrapDocTitle(cleanDocName(name))} · 指标页第${ref.line}行`
          if (!sources.some((s) => s.label === label && s.pageRef?.pageId === ref.pageId && s.pageRef?.line === ref.line)) {
            sources.push({ label, matched: true, pageRef: ref })
          }
        }
      } else {
        pushSource(name, true)
      }
    } else {
      pushSource(SOURCE_REF_PENDING_LABEL, false)
    }
  }
  for (const ref of item.unmatchedRefs) {
    const { target, alias } = bmParseLinkInner(ref)
    const lookup = pageIndex && target ? pageIndex.resolve(target) : null
    if (lookup?.status === 'found') {
      pushSource(cleanPageTitle(lookup.page.title, docById), false)
    } else if (alias && bmIsSafeAlias(alias, target)) {
      pushSource(alias, false)
    } else {
      pushSource(classifyUnmatchedRef(ref), false)
    }
  }
  if (sources.length === 0) {
    pushSource(MISSING_SOURCE_LABEL, false)
  }

  return {
    status: item.status,
    headline,
    detailLabel,
    detailText,
    sources,
    hasVerifiableQuote: false,
    evidenceNote: ISSUE_EVIDENCE_NOTE,
    code: item.code,
    matchedDocs: item.docs,
    unmatchedRefs: item.unmatchedRefs,
    raw: item.raw,
    reliable: item.reliable,
  }
}

function parseIssueStatus(segment: string, singlePart: boolean): IssueStatus {
  const text = segment.trim()
  for (const status of ISSUE_STATUSES) {
    if (text === status) return status
  }
  if (text === '材料不足') return '当前材料不足'
  if (text === '未进入处理范围') return '未入选'
  if (singlePart) {
    const prefix = text.match(/^[【\[]?(已解决|当前材料不足|材料不足|待复核|未处理|未入选|未进入处理范围|核查新增)(?:$|[\s:：\-—|·\]】])/)
    const hit = prefix?.[1]
    if (hit === '材料不足') return '当前材料不足'
    if (hit === '未进入处理范围') return '未入选'
    if (hit) return hit as IssueStatus
  }
  return '其他'
}

function parseIssueStatusPrefix(segment: string): { status: IssueStatus; remainder: string } {
  const text = segment.trim()
  const exact = parseIssueStatus(text, false)
  if (exact !== '其他') return { status: exact, remainder: '' }
  const prefix = text.match(/^(?:[【\[]\s*(已解决|当前材料不足|材料不足|待复核|未处理|未入选|未进入处理范围|核查新增)\s*[】\]]\s*(?:[:：\-—|·]\s*)?|(已解决|当前材料不足|材料不足|待复核|未处理|未入选|未进入处理范围|核查新增)(?:$|\s*[:：\-—|·]\s*|\s+))(.*)$/)
  const hit = prefix?.[1] ?? prefix?.[2]
  if (hit) return { status: parseIssueStatus(hit, false), remainder: (prefix?.[3] ?? '').trim() }
  return { status: '其他', remainder: '' }
}

function isIssueCode(text: string): boolean {
  return /^(?:#?[0-9a-fA-F]{32}|#[A-Za-z0-9][A-Za-z0-9._-]{0,31}|[A-Za-z]{1,6}[-_]\d[A-Za-z0-9._-]{0,15}|(?:问题|疑问|疑点|编号)\s*[A-Za-z0-9._-]{1,32})$/.test(text.trim())
}

function isTargetSegment(text: string): boolean {
  return /^(?:目标[\s:：]*)?(?:[\[［]\s*[\[［][^\[\]［］]+[\]］]\s*[\]］](?:[\s,，、;/]+)?)+$/.test(text.trim())
}

function parseIssue(
  raw: string,
  docById: ReadonlyMap<string, Doc>,
  pageById?: ReadonlyMap<string, string>,
  pageIndex?: KnowledgePageIndex<PageRef>,
): ParsedIssue {
  const trimmed = raw.trim()
  const docs: Doc[] = []
  const seenDocs = new Set<string>()
  const unmatchedRefs: string[] = []
  const seenUnmatched = new Set<string>()
  const refRe = /[\[［]\s*[\[［]\s*([^\[\]［］\n]+?)\s*[\]］]\s*[\]］]/g
  let match = refRe.exec(raw)
  while (match !== null) {
    const ref = (match[1] ?? '').trim()
    if (ref) {
      const { target } = bmParseLinkInner(ref)
      const doc = resolveIssueDoc(bmToHalfwidth(target), docById)
      if (doc) {
        if (!seenDocs.has(doc.doc_id)) {
          seenDocs.add(doc.doc_id)
          docs.push(doc)
        }
      } else if (!seenUnmatched.has(ref)) {
        seenUnmatched.add(ref)
        unmatchedRefs.push(ref)
      }
    }
    match = refRe.exec(raw)
  }

  const parts = trimmed ? trimmed.split(' · ').map((part) => part.trim()) : []
  const parsedStatus = parseIssueStatusPrefix(parts[0] ?? '')
  let status: IssueStatus = parsedStatus.status

  let code = ''
  let headline = trimmed || '（空记录）'
  let detail = ''
  let reliable = false

  if ((parts.length >= 2 || parsedStatus.remainder !== '') && status !== '其他') {
    const rest = parsedStatus.remainder ? [parsedStatus.remainder, ...parts.slice(1)] : parts.slice(1)
    const last = rest[rest.length - 1]
    if (last !== undefined && isTargetSegment(last)) rest.pop()

    const maybeCode = rest[0]
    let body = rest
    if (maybeCode !== undefined && rest.length >= 2 && isIssueCode(maybeCode)) {
      code = maybeCode
      body = rest.slice(1)
    }

    if (body.length === 1) {
      headline = body[0] || headline
      reliable = Boolean(code)
    } else if (body.length === 2) {
      headline = body[0] || headline
      detail = body[1] ?? ''
      reliable = true
    } else if (body.length > 2) {
      const qIndices: number[] = []
      for (let i = 0; i < body.length - 1; i += 1) {
        const seg = body[i]
        if (seg !== undefined && /[？?]$/.test(seg)) qIndices.push(i)
      }
      const splitAt = qIndices.length === 1 ? qIndices[0] : undefined
      if (splitAt !== undefined) {
        headline = body.slice(0, splitAt + 1).join(' · ')
        detail = body.slice(splitAt + 1).join(' · ')
        reliable = true
      } else {
        if (status === '未处理' && body[body.length - 1] === OUT_OF_SCOPE_DETAIL) {
          headline = body.slice(0, -1).join(' · ') || headline
          detail = OUT_OF_SCOPE_DETAIL
          reliable = true
        } else {
          headline = body.join(' · ')
        }
      }
    }
  }

  if (status === '未处理' && detail === OUT_OF_SCOPE_DETAIL) status = '未入选'
  const effectiveIndex = pageIndex ?? buildKnowledgePageIndex(undefined, pageById)
  const display = toIssueDisplayModel(
    {
      raw,
      status,
      code,
      headline: localizeIssueText(stripTrailingHeadlineRef(headline), docById, pageById, effectiveIndex),
      detail: localizeIssueText(detail, docById, pageById, effectiveIndex),
      docs,
      unmatchedRefs,
      reliable,
    },
    docById,
    effectiveIndex,
  )
  const searchText = [
    raw,
    status,
    code,
    display.headline,
    display.detailText,
    ...docs.map((doc) => `${doc.doc_id} ${doc.name}`),
    ...display.sources.map((source) => source.label),
  ]
    .join(' ')
    .toLowerCase()
  return { raw, status, code, headline, detail, docs, unmatchedRefs, reliable, searchText, display }
}

export function buildIssueDisplayModels(items: readonly string[], documents: readonly Doc[], pages?: readonly PageRef[]): readonly IssueDisplayModel[] {
  const docById = new Map<string, Doc>()
  for (const doc of documents) docById.set(doc.doc_id, doc)
  const pageById = buildPageTitleMap(pages)
  const pageIndex = buildKnowledgePageIndex(pages)
  return items.map((raw) => parseIssue(raw, docById, pageById, pageIndex).display)
}

export function issuePanel(
  items: readonly string[],
  rawDocuments: readonly Doc[],
  pages?: readonly PageRef[],
  onOpenPageLine?: (ref: IssuePageLineRef, label: string) => void | Promise<void>,
): HTMLElement {
  const documents = rawDocuments.map((doc) => ({ ...doc, name: cleanDocName(doc.name) }))
const originalDocNameById = new Map<string, string>(rawDocuments.map((doc): readonly [string, string] => [doc.doc_id, doc.name]))
const formatOriginalDocIdentity = (docId: string, fallbackName: string): string => {
  const rawName = originalDocNameById.get(docId)
  const displayName = rawName !== undefined && rawName.trim().length > 0 ? rawName : fallbackName
  return `${displayName}（${docId}）`
}
const formatOriginalSourceLabel = (pageRef: { readonly docId: string; readonly line: number } | null | undefined, fallbackLabel: string): string => {
  if (!pageRef || pageRef.docId.trim().length === 0) return fallbackLabel
  const rawName = originalDocNameById.get(pageRef.docId)
  if (rawName === undefined || rawName.trim().length === 0) return fallbackLabel
  return `《${rawName}》（${pageRef.docId}） · 指标页第${pageRef.line}行`
}
  const pageById = buildPageTitleMap(pages)
  const pageIndex = buildKnowledgePageIndex(pages)
  const docById = new Map<string, Doc>()
  for (const doc of documents) docById.set(doc.doc_id, doc)

  const parsed = items.map((raw) => parseIssue(raw, docById, pageById, pageIndex))
  const statusCounts = new Map<IssueStatus, number>()
  for (const status of ISSUE_STATUSES) statusCounts.set(status, 0)
  statusCounts.set('其他', 0)

  const docCounts = new Map<string, number>()
  let unlinkedCount = 0
  for (const item of parsed) {
    statusCounts.set(item.status, (statusCounts.get(item.status) ?? 0) + 1)
    if (!item.docs.length) {
      unlinkedCount += 1
    } else {
      for (const doc of item.docs) docCounts.set(doc.doc_id, (docCounts.get(doc.doc_id) ?? 0) + 1)
    }
  }

  let activeStatus: '全部' | IssueStatus = '全部'
  let activeDocId = ''
  let query = ''
  let page = 0

  const summaryNote = node('span', 'muted')
  const header = node('div', 'row issue-header', node('h3', '', '构建疑问'), summaryNote)
  header.setAttribute('style', 'justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px')

  const statusBar = node('div', 'row issue-statuses')
  statusBar.setAttribute('style', 'flex-wrap:wrap;gap:6px;margin-top:8px')

  const search = node('input', 'issue-search') as HTMLInputElement
  search.setAttribute('type', 'search')
  search.setAttribute('placeholder', '搜索编号、问句、来源或原文…')
  search.setAttribute('aria-label', '搜索构建疑问')
  search.setAttribute('style', 'flex:1;min-width:180px;padding:6px 10px;border:1px solid #dfd6c7;border-radius:8px;background:#fffdf9')

  const makeOption = (value: string, label: string): HTMLOptionElement => {
    const opt = node('option', '', label) as HTMLOptionElement
    opt.value = value
    opt.setAttribute('value', value)
    return opt
  }

  const sourceSelect = node('select', 'issue-source') as HTMLSelectElement
  sourceSelect.setAttribute('aria-label', '按来源资料筛选')
  sourceSelect.setAttribute('style', 'padding:6px 10px;border:1px solid #dfd6c7;border-radius:8px;background:#fffdf9')
  sourceSelect.append(makeOption('', '全部来源'))
  for (const doc of documents) {
    const count = docCounts.get(doc.doc_id) ?? 0
    if (count > 0) sourceSelect.append(makeOption(doc.doc_id, `${formatOriginalDocIdentity(doc.doc_id, doc.name)} (${count})`))
  }
  if (unlinkedCount > 0) sourceSelect.append(makeOption(UNLINKED_SOURCE, `未关联资料 (${unlinkedCount})`))
  sourceSelect.value = ''

  const resetBtn = button('重置', () => {
    activeStatus = '全部'
    activeDocId = ''
    query = ''
    page = 0
    search.value = ''
    sourceSelect.value = ''
    render()
  }, 'link')

  const filterBar = node('div', 'row issue-filters', search, sourceSelect, resetBtn)
  filterBar.setAttribute('style', 'flex-wrap:wrap;align-items:center;gap:8px;margin-top:8px')

  const listBox = node('div', 'issue-list')
  listBox.setAttribute('style', 'display:flex;flex-direction:column;gap:8px;margin-top:10px')
  const pagerBox = node('div', 'row issue-pager')
  pagerBox.setAttribute('style', 'justify-content:space-between;align-items:center;gap:8px;margin-top:10px')

  const onSearch = () => {
    const next = (search.value || '').trim()
    if (next === query) return
    query = next
    page = 0
    render()
  }
  if (typeof search.addEventListener === 'function') {
    search.addEventListener('input', onSearch)
    search.addEventListener('change', onSearch)
  } else {
    search.oninput = onSearch
    search.onchange = onSearch
  }

  const onSource = () => {
    const next = sourceSelect.value || ''
    if (next === activeDocId) return
    activeDocId = next
    page = 0
    render()
  }
  if (typeof sourceSelect.addEventListener === 'function') {
    sourceSelect.addEventListener('change', onSource)
  } else {
    sourceSelect.onchange = onSource
  }

  const renderStatusBar = () => {
    const choices: Array<'全部' | IssueStatus> = ['全部', ...ISSUE_STATUSES]
    if ((statusCounts.get('其他') ?? 0) > 0) choices.push('其他')
    statusBar.replaceChildren(...choices.map((choice) => {
      const count = choice === '全部' ? parsed.length : (statusCounts.get(choice) ?? 0)
      const active = activeStatus === choice
      const btn = button(`${choice} ${count}`, () => {
        activeStatus = choice
        page = 0
        render()
      }, active ? 'chip active' : 'chip')
      btn.setAttribute('aria-pressed', active ? 'true' : 'false')
      if (active) btn.setAttribute('style', 'border-color:#d96b27;color:#b44d12;background:#fff4eb')
      return btn
    }))
  }

  const renderItem = (item: ParsedIssue): HTMLElement => {
    const { display } = item
    const statusBadge = node('span', item.status === '已解决' ? 'tag ok issue-status' : 'tag issue-status', display.status)
    const statusStyle =
      item.status === '已解决'
        ? 'flex-shrink:0;white-space:nowrap;padding:4px 10px;border-radius:6px;font-size:14px;font-weight:700;background:#e6f4f0;color:#167365;border:none'
        : item.status === '当前材料不足'
          ? 'flex-shrink:0;white-space:nowrap;padding:4px 10px;border-radius:6px;font-size:14px;font-weight:700;background:#fae9de;color:#a5492a;border:none'
          : 'flex-shrink:0;white-space:nowrap;padding:4px 10px;border-radius:6px;font-size:14px;font-weight:700;background:#f2efe8;color:#64625b;border:none'
    statusBadge.setAttribute('style', statusStyle)

    const headlineEl = node('div', 'issue-headline', formatIssueDisplayText(display.headline, item.raw, docById, pageById, pageIndex))
    headlineEl.setAttribute('style', 'flex:1;min-width:0;font-size:18px;font-weight:700;line-height:1.45;color:#23201b;word-break:break-word')

    const header = node('div', 'issue-header', statusBadge, headlineEl)
    header.setAttribute('style', 'display:flex;align-items:center;gap:12px;flex-wrap:nowrap')

    const detailLabelEl = node('span', 'issue-detail-label', display.detailLabel)
    detailLabelEl.setAttribute('style', 'flex-shrink:0;white-space:nowrap;font-size:15px;font-weight:700;color:#64625b')

    const detailTextEl = node('p', 'issue-detail-text', formatIssueDisplayText(display.detailText, item.raw, docById, pageById, pageIndex))
    detailTextEl.setAttribute('style', 'margin:0;flex:1;min-width:0;font-size:15px;line-height:1.65;color:#2b2925;word-break:break-word')

    const bodyRow = node('div', 'issue-resolution', detailLabelEl, detailTextEl)
    bodyRow.setAttribute('style', 'display:flex;align-items:baseline;gap:14px;flex-wrap:nowrap')

    const sourceChildren: Array<Node | string | false> = []
    display.sources.forEach((source, index) => {
      if (index > 0) {
        const sep = node('span', 'issue-source-sep', '·')
        sep.setAttribute('style', 'font-size:14px;color:#b2aba0')
        sourceChildren.push(sep)
      }
      if (source.pageRef && onOpenPageLine) {
        const pageRef = source.pageRef
const resolvedSourceLabel = formatOriginalSourceLabel(pageRef, source.label)
        const btn = node('button', 'issue-source-name', resolvedSourceLabel)
        btn.setAttribute('type', 'button')
        btn.setAttribute('title', '点击按需核验指标页对应原文引用')
        btn.setAttribute(
          'style',
          'font-size:15px;font-weight:700;color:#167365;background:none;border:none;padding:0;margin:0;cursor:pointer;text-decoration:underline;text-underline-offset:3px;font-family:inherit;line-height:inherit',
        )
        btn.addEventListener('click', () => {
          void onOpenPageLine(pageRef, resolvedSourceLabel)
        })
        sourceChildren.push(btn)
        return
      }
      const sourceEl = node('span', source.matched ? 'issue-source-name' : 'issue-source-pending', source.label)
      sourceEl.setAttribute(
        'style',
        source.matched ? 'font-size:15px;font-weight:700;color:#167365' : 'font-size:14px;font-weight:600;color:#706d66',
      )
      sourceChildren.push(sourceEl)
    })
    const sourcesEl = node('div', 'issue-sources', ...sourceChildren)
    sourcesEl.setAttribute('style', 'display:flex;align-items:center;flex-wrap:wrap;gap:8px;min-width:0')

    const hasPageRefSource = display.sources.some((source) => Boolean(source.pageRef))
    const evidenceTitle = node('div', 'issue-evidence-title', hasPageRefSource ? '核查细节' : '核查细节（无可靠原文摘录）')
    evidenceTitle.setAttribute('style', 'font-size:14px;font-weight:700;color:#64625b;margin-bottom:4px')

    const evidenceNote = node('p', 'muted issue-evidence-note', hasPageRefSource ? '点击来源名称，按指标页行号核对原文。' : display.evidenceNote)
    evidenceNote.setAttribute('style', 'margin:0 0 8px;font-size:14px;line-height:1.6;color:#5b5852')

    const metaNodes: Array<Node | string | false> = []
    if (display.code) {
      const codeEl = node('p', 'muted issue-meta-code', `技术编号：${display.code}`)
      codeEl.setAttribute('style', 'margin:0 0 6px;font-size:13px;color:#706d66')
      metaNodes.push(codeEl)
    }
    if (display.matchedDocs.length > 0) {
      const docsEl = node(
        'p',
        'muted issue-meta-docs',
        `已匹配文档：${display.matchedDocs.map((doc) => formatOriginalDocIdentity(doc.doc_id, doc.name)).join('、')}`,
      )
      docsEl.setAttribute('style', 'margin:0 0 6px;font-size:13px;color:#706d66')
      metaNodes.push(docsEl)
    }
    if (display.unmatchedRefs.length > 0) {
      const unmatchedEl = node(
        'p',
        'muted issue-meta-unmatched',
        `待核引用：${display.unmatchedRefs.map((ref) => `[[${ref}]]`).join('、')}`,
      )
      unmatchedEl.setAttribute('style', 'margin:0 0 6px;font-size:13px;color:#706d66')
      metaNodes.push(unmatchedEl)
    }

    const rawSummary = node('summary', 'issue-raw-summary', '查看原始记录全文')
    rawSummary.setAttribute('style', 'cursor:pointer;font-size:13px;font-weight:600;color:#64625b')
    const rawContent = node('p', 'muted issue-raw', display.raw)
    rawContent.setAttribute('style', 'margin:8px 0 0;font-size:13px;line-height:1.6;color:#5b5852;white-space:pre-wrap;word-break:break-all')
    const rawDetails = node('details', 'issue-raw-details', rawSummary, rawContent)
    rawDetails.setAttribute('style', 'margin-top:8px;padding-top:8px;border-top:1px solid #e6e0d4')

    const inspectPanel = node('div', 'issue-inspect-panel', evidenceTitle, evidenceNote, ...metaNodes, rawDetails)
    inspectPanel.hidden = true
    inspectPanel.setAttribute('style', 'display:none;margin-top:4px;padding:14px 16px;border-radius:8px;background:#f7f6f0;border-left:3px solid #91b7a8')

    const toggleButton: HTMLButtonElement = button(
      '展开原始记录',
      () => {
        const nextOpen = inspectPanel.hidden
        inspectPanel.hidden = !nextOpen
        inspectPanel.style.display = nextOpen ? 'block' : 'none'
        toggleButton.textContent = nextOpen ? '收起原始记录' : '展开原始记录'
        toggleButton.setAttribute('aria-expanded', nextOpen ? 'true' : 'false')
      },
      'issue-inspect-toggle',
    )
    toggleButton.setAttribute('aria-expanded', 'false')
    toggleButton.setAttribute(
      'style',
      'margin-left:auto;padding:4px 8px;border:none;background:transparent;color:#a5492a;font-size:15px;font-weight:700;cursor:pointer;white-space:nowrap',
    )

    const footer = node('div', 'issue-footer', sourcesEl, toggleButton)
    footer.setAttribute('style', 'display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding-top:2px')

    const card = node('article', 'issue-item issue-card', header, bodyRow, footer, inspectPanel)
    card.setAttribute(
      'style',
      'padding:18px 22px;border:1px solid #d7c4b5;border-radius:12px;background:#fffefa;display:flex;flex-direction:column;gap:12px',
    )
    return card
  }

  const render = () => {
    renderStatusBar()
    const needle = query.toLowerCase()
    const filtered = parsed.filter((item) => {
      if (activeStatus !== '全部' && item.status !== activeStatus) return false
      if (activeDocId === UNLINKED_SOURCE) {
        if (item.docs.length > 0) return false
      } else if (activeDocId && !item.docs.some((doc) => doc.doc_id === activeDocId)) {
        return false
      }
      return !needle || item.searchText.includes(needle)
    })

    const total = filtered.length
    summaryNote.textContent = total === parsed.length ? `共 ${parsed.length} 条` : `显示 ${total} / 共 ${parsed.length} 条`
    if (!parsed.length) {
      listBox.replaceChildren(node('p', 'muted', '暂无构建疑问记录。'))
      pagerBox.replaceChildren()
      return
    }
    if (!total) {
      listBox.replaceChildren(node('p', 'muted', '当前筛选条件下无匹配疑问。'))
      pagerBox.replaceChildren()
      return
    }

    const totalPages = Math.max(1, Math.ceil(total / ISSUE_PAGE_SIZE))
    if (page >= totalPages) page = totalPages - 1
    if (page < 0) page = 0

    const start = page * ISSUE_PAGE_SIZE
    listBox.replaceChildren(...filtered.slice(start, start + ISSUE_PAGE_SIZE).map(renderItem))
    if (totalPages <= 1) {
      pagerBox.replaceChildren()
      return
    }

    const prev = button('上一页', () => {
      if (page <= 0) return
      page -= 1
      render()
    }, 'chip')
    if (page <= 0) {
      (prev as HTMLButtonElement).disabled = true
      prev.setAttribute('disabled', '')
    }
    const next = button('下一页', () => {
      if (page + 1 >= totalPages) return
      page += 1
      render()
    }, 'chip')
    if (page + 1 >= totalPages) {
      (next as HTMLButtonElement).disabled = true
      next.setAttribute('disabled', '')
    }
    pagerBox.replaceChildren(prev, node('span', 'muted', `第 ${page + 1} / ${totalPages} 页 · 共 ${total} 条`), next)
  }

  render()
  return node('section', 'panel issue-panel', header, statusBar, filterBar, listBox, pagerBox)
}

export class BuildMaterials {
  private readonly summary = node('summary')
  private readonly list = node('div')
  readonly element = node('details', 'panel build-materials', this.summary, this.list)
  /** 本次构建的输入清单，由服务端完整返回。 */
  private documents: readonly Doc[] | undefined

  constructor(
    private readonly pager: Pager,
    private readonly showTrace: (doc: Doc) => void,
  ) {}

  update(documents: Doc[]) {
    if (this.documents?.length === documents.length && documents.every((doc, index) => {
      const previous = this.documents?.[index]
      return previous?.doc_id === doc.doc_id && previous.name === doc.name
        && previous.date === doc.date && previous.synthetic === doc.synthetic
    })) return
    this.documents = documents
    this.summary.textContent = `输入资料 · ${documents.length} 份`
    this.render()
  }

  private render() {
    const documents = this.documents ?? []
    if (!documents.length) {
      this.list.replaceChildren(node('p', 'muted', '暂无输入资料记录。'))
      return
    }
    const rows = node('ul', 'build-material-list')
    for (const doc of this.pager.slice(documents)) {
      const trace = button('查看加工轨迹', () => this.showTrace(doc), 'link')
      trace.setAttribute('aria-label', `查看 ${doc.name} 的加工轨迹`)
      rows.append(node('li', '', node('div', 'build-material-name', node('span', '', doc.name),
        doc.synthetic && node('span', 'tag', '模拟材料'), doc.date && node('small', '', doc.date)), trace))
    }
    this.list.replaceChildren(rows, this.pager.controls(documents.length, () => this.render()))
  }
}
