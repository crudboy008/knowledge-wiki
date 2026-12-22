export type GraphNodeKind = 'entity' | 'metric' | 'document' | 'page'
export type GraphEdgeKind = 'relation' | 'source' | 'metric' | 'link'

export interface RunDocumentItem {
  doc_id: string
  name: string
}

export interface RenderableGraphEdge {
  edge: GraphEdge
  memberEdgeIds: string[]
  mergedCount: number
  isMergedRelation: boolean
}

export interface MetricDocumentSourceSummary {
  docNode: GraphNode
  citationIds: string[]
}

export interface GraphMetricInfo {
  value: string
  unit?: string | undefined
  period?: string | undefined
  currency?: string | undefined
  effective?: string | undefined
  definition?: string | undefined
}

export interface GraphNode {
  id: string
  title: string
  kind: GraphNodeKind
  page_id: string
  citation_ids?: string[] | undefined
  metric?: GraphMetricInfo | undefined
}

export interface GraphEdge {
  id: string
  source: string
  target: string
  kind: GraphEdgeKind
  label?: string | undefined
  page_id?: string | undefined
  citation_ids?: string[] | undefined
  effective?: string | undefined
  valid_from?: string | undefined
  valid_to?: string | undefined
  qualifier?: string | undefined
}

export interface KnowledgeGraphPayload {
  nodes: GraphNode[]
  edges: GraphEdge[]
}

export type EnabledEdgeKinds = Record<GraphEdgeKind, boolean>

export interface GraphPoint {
  x: number
  y: number
}

export interface GraphViewState {
  mode: 'full' | 'local'
  hops: 1 | 2
  selectedId: string | null
  selectedEdgeId?: string | null | undefined
  focusId: string | null
  searchQuery: string
  enabledEdges: EnabledEdgeKinds
}

export type WikiFocusRecordDetail =
  | { kind: 'entity'; pageId: string }
  | { kind: 'relation'; edgeId: string }

export interface RelationDetailModel {
  focusEdge: GraphEdge
  sourceNode: GraphNode
  targetNode: GraphNode
  sameDirectionEdges: GraphEdge[]
  reverseDirectionEdges: GraphEdge[]
}

export interface SourceDocumentDisplayInfo {
  nodeId: string
  docId: string | null
  rawName: string
  cleanName: string
  displayName: string
  duplicateIndex: number | null
  duplicateCount: number
}

export interface LocalSubgraphResult {
  focusId: string
  hops: 1 | 2
  nodes: GraphNode[]
  edges: GraphEdge[]
  distances: Map<string, number>
  crossEdgeIds: Set<string>
}

export interface SelectionHighlight {
  selectedId: string | null
  neighborIds: Set<string>
  activeNodeIds: Set<string>
  activeEdgeIds: Set<string>
}

export interface DetailRelationItem {
  edge: GraphEdge
  neighbor: GraphNode
  direction: 'out' | 'in'
}

export interface NodeDetailModel {
  node: GraphNode
  linkedMetrics: DetailRelationItem[]
  relations: DetailRelationItem[]
  hiddenEdgeCount: number
  citations: string[]
  primaryPageId: string
}

export interface GraphPageLabelEntry {
  page_id: string
  title: string
}

export interface CitationSnippetPayload {
  doc_id?: string | undefined
  zh?: {
    start?: number | undefined
    end?: number | undefined
    excerpt?: string | undefined
  } | undefined
}

export interface FormattedCitationSnippet {
  lineLabel: string
  excerpt: string
}

export interface CoCitedMetricItem {
  metricNode: GraphNode
  sharedCitationIds: string[]
}

export interface GraphViewTransform {
  x: number
  y: number
  scale: number
}

export interface GraphViewSnapshot {
  state: GraphViewState
  viewTransform: GraphViewTransform
  savedFullTransform: GraphViewTransform | null
  savedFullEnabledEdges: EnabledEdgeKinds | null
  hasTemporaryLocalFilter: boolean
  temporaryLocalNotice: string | null
  manualStatusNotice: string | null
}

export interface KnowledgeGraphViewOptions {
  container: HTMLElement
  graph: KnowledgeGraphPayload
  runId?: string | undefined
  pageLabels?: readonly GraphPageLabelEntry[] | undefined
  watermarkUrl?: string | undefined
  initialState?: Partial<GraphViewState> | undefined
  initialSnapshot?: GraphViewSnapshot | undefined
  onOpenPage?: ((pageId: string, anchor?: string) => unknown) | undefined
  onOpenPageDialog?: ((pageId: string) => unknown) | undefined
  onOpenCitation?: ((citationId: string) => unknown) | undefined
  onStateChange?: ((state: GraphViewState) => void) | undefined
}

export interface KnowledgeGraphController {
  getState: () => GraphViewState
  getViewSnapshot: () => GraphViewSnapshot
  selectNode: (nodeId: string | null) => void
  selectEdge: (edgeId: string | null) => void
  focusEntityByPageId: (pageId: string) => boolean
  focusRelation: (edgeId: string) => boolean
  showStatusNotice: (message: string | null) => void
  enterLocal: (hops?: 1 | 2, focusId?: string) => void
  returnToFull: () => void
  setHops: (hops: 1 | 2) => void
  setEdgeFilter: (kind: GraphEdgeKind, enabled: boolean) => void
  fitToView: () => void
  destroy: () => void
}

export interface ReadingGraphMountOptions {
  target: HTMLElement
  wrap: HTMLElement
  content: HTMLElement
  preview: { hide: () => void }
  search: HTMLElement
  tabs: HTMLElement
  runId: string
  versionLabel?: string | undefined
  getPageLabels?: (() => readonly { page_id: string; title: string }[]) | undefined
  openPage: (id: string, anchor?: string) => unknown
  openPageDialog?: ((id: string) => unknown) | undefined
  openCitation: (cid: string) => unknown
}

export function buildPageTitleMap(
  pageLabels?: readonly GraphPageLabelEntry[] | undefined,
): Map<string, string> {
  const map = new Map<string, string>()
  if (!pageLabels) return map
  for (const entry of pageLabels) {
    const pid = entry.page_id.trim()
    const title = entry.title.trim()
    if (pid && title) {
      map.set(pid, title)
    }
  }
  return map
}

export function applyPageLabelsToGraph(
  graph: KnowledgeGraphPayload,
  pageLabels?: readonly GraphPageLabelEntry[] | undefined,
): KnowledgeGraphPayload {
  const titleMap = buildPageTitleMap(pageLabels)
  if (titleMap.size === 0) return graph
  let changed = false
  const nextNodes = graph.nodes.map((node) => {
    if (node.kind === 'metric') return node
    const pid = node.page_id.trim()
    if (!pid) return node
    const mapped = titleMap.get(pid)
    if (!mapped || mapped === node.title) return node
    changed = true
    return { ...node, title: mapped }
  })
  return changed ? { ...graph, nodes: nextNodes } : graph
}

export function selectDefaultFocalNodeId(
  graph: KnowledgeGraphPayload,
  enabledEdges?: Partial<Record<GraphEdgeKind, boolean>> | undefined,
): string | null {
  const nodeMap = new Map<string, GraphNode>()
  for (const node of graph.nodes) {
    nodeMap.set(node.id, node)
  }
  const neighborsById = new Map<string, Set<string>>()
  const labeledEdgeCount = new Map<string, number>()

  for (const edge of graph.edges) {
    if (enabledEdges && enabledEdges[edge.kind] === false) continue
    if (edge.source === edge.target) continue
    if (!nodeMap.has(edge.source) || !nodeMap.has(edge.target)) continue

    let srcSet = neighborsById.get(edge.source)
    if (!srcSet) {
      srcSet = new Set<string>()
      neighborsById.set(edge.source, srcSet)
    }
    srcSet.add(edge.target)

    let tgtSet = neighborsById.get(edge.target)
    if (!tgtSet) {
      tgtSet = new Set<string>()
      neighborsById.set(edge.target, tgtSet)
    }
    tgtSet.add(edge.source)

    if (edge.label && edge.label.trim().length > 0) {
      labeledEdgeCount.set(edge.source, (labeledEdgeCount.get(edge.source) ?? 0) + 1)
      labeledEdgeCount.set(edge.target, (labeledEdgeCount.get(edge.target) ?? 0) + 1)
    }
  }

  interface FocalCandidate {
    node: GraphNode
    neighborCount: number
    hasCitations: boolean
    inIdealRange: boolean
    isEntity: boolean
    isNonMetric: boolean
    labeledEdges: number
    hasPage: boolean
    citationCount: number
  }

  const candidates: FocalCandidate[] = []
  for (const node of graph.nodes) {
    const neighborCount = neighborsById.get(node.id)?.size ?? 0
    if (neighborCount <= 0) continue
    const citationCount = (node.citation_ids ?? []).filter((id) => id.trim().length > 0).length
    candidates.push({
      node,
      neighborCount,
      hasCitations: citationCount > 0,
      inIdealRange: neighborCount >= 3 && neighborCount <= 6,
      isEntity: (node.kind as string) === 'entity',
      isNonMetric: node.kind !== 'metric',
      labeledEdges: labeledEdgeCount.get(node.id) ?? 0,
      hasPage: node.page_id.trim().length > 0,
      citationCount,
    })
  }

  if (candidates.length === 0) return null

  const tierOf = (c: FocalCandidate): number => {
    if (c.isEntity && c.hasCitations && c.inIdealRange) return 0
    if (c.isNonMetric && c.hasCitations && c.inIdealRange) return 1
    if (c.isEntity && c.hasCitations) return 2
    if (c.isNonMetric && c.hasCitations) return 3
    if (c.isEntity && c.inIdealRange) return 4
    if (c.isNonMetric && c.inIdealRange) return 5
    if (c.isNonMetric) return 6
    return 7
  }

  candidates.sort((a, b) => {
    const tierDiff = tierOf(a) - tierOf(b)
    if (tierDiff !== 0) return tierDiff
    const distDiff = Math.abs(a.neighborCount - 4.5) - Math.abs(b.neighborCount - 4.5)
    if (distDiff !== 0) return distDiff
    if (b.labeledEdges !== a.labeledEdges) return b.labeledEdges - a.labeledEdges
    if (Number(b.hasPage) !== Number(a.hasPage)) return Number(b.hasPage) - Number(a.hasPage)
    if (b.citationCount !== a.citationCount) return b.citationCount - a.citationCount
    return a.node.id.localeCompare(b.node.id)
  })

  const best = candidates[0]
  return best ? best.node.id : null
}

export function computeFocusCenteredLayout(
  graph: KnowledgeGraphPayload,
  basePositions: ReadonlyMap<string, { x: number; y: number }>,
  focusId: string,
  width: number,
  height: number,
): Map<string, { x: number; y: number }> {
  const result = new Map<string, { x: number; y: number }>()
  for (const [id, pt] of basePositions.entries()) {
    result.set(id, { x: pt.x, y: pt.y })
  }

  const nodeIds = new Set(graph.nodes.map((n) => n.id))
  if (!nodeIds.has(focusId)) return result

  const neighborSet = new Set<string>()
  for (const edge of graph.edges) {
    if (edge.source === focusId && edge.target !== focusId && nodeIds.has(edge.target)) {
      neighborSet.add(edge.target)
    } else if (edge.target === focusId && edge.source !== focusId && nodeIds.has(edge.source)) {
      neighborSet.add(edge.source)
    }
  }
  if (neighborSet.size === 0) return result

  const cx = width / 2
  const cy = height / 2
  const focusOrig = basePositions.get(focusId) ?? { x: cx, y: cy }

  result.set(focusId, { x: cx, y: cy })

  const neighbors = Array.from(neighborSet).sort((a, b) => {
    const pa = basePositions.get(a) ?? focusOrig
    const pb = basePositions.get(b) ?? focusOrig
    const angA = Math.atan2(pa.y - focusOrig.y, pa.x - focusOrig.x)
    const angB = Math.atan2(pb.y - focusOrig.y, pb.x - focusOrig.x)
    if (Math.abs(angA - angB) > 1e-4) return angA - angB
    return a.localeCompare(b)
  })

  const nCount = neighbors.length
  const baseRx = Math.min(width * (nCount > 8 ? 0.34 : 0.29), Math.max(width * 0.22, 145 + nCount * 12))
  const baseRy = Math.min(height * (nCount > 8 ? 0.32 : 0.27), Math.max(height * 0.21, 118 + nCount * 9))
  const startAngle =
    nCount === 4 ? -Math.PI / 4 : -Math.PI / 2 + (nCount % 2 === 0 ? Math.PI / nCount : 0)

  for (let i = 0; i < nCount; i++) {
    const nid = neighbors[i]
    if (!nid) continue
    const angle = startAngle + (i * Math.PI * 2) / nCount
    // 邻接节点密集时采用内外错层排布，降低标签与连线遮挡
    const ringScale = nCount > 8 ? (i % 2 === 1 ? 1.24 : 0.94) : nCount > 7 && i % 2 === 1 ? 1.18 : 1
    result.set(nid, {
      x: cx + Math.cos(angle) * baseRx * ringScale,
      y: cy + Math.sin(angle) * baseRy * ringScale,
    })
  }

  const backgroundIds = graph.nodes
    .map((n) => n.id)
    .filter((id) => id !== focusId && !neighborSet.has(id))
    .sort((a, b) => {
      const pa = basePositions.get(a) ?? { x: cx, y: cy }
      const pb = basePositions.get(b) ?? { x: cx, y: cy }
      const angA = Math.atan2(pa.y - focusOrig.y, pa.x - focusOrig.x)
      const angB = Math.atan2(pb.y - focusOrig.y, pb.x - focusOrig.x)
      if (Math.abs(angA - angB) > 1e-4) return angA - angB
      return a.localeCompare(b)
    })

  const bgCount = backgroundIds.length
  if (bgCount > 0) {
    const outerRxMin = Math.max(baseRx * (nCount > 8 ? 1.44 : nCount > 7 ? 1.36 : 1.38), width * 0.43)
    const outerRyMin = Math.max(baseRy * (nCount > 8 ? 1.42 : nCount > 7 ? 1.36 : 1.38), height * 0.41)
    const outerRxMax = Math.min(width * 0.49, Math.max(outerRxMin + 28, width * 0.48))
    const outerRyMax = Math.min(height * 0.48, Math.max(outerRyMin + 22, height * 0.47))

    for (let i = 0; i < bgCount; i++) {
      const bid = backgroundIds[i]
      if (!bid) continue
      const angle = -Math.PI + (i * Math.PI * 2) / bgCount + 0.17
      const rx = i % 2 === 0 ? outerRxMin : outerRxMax
      const ry = i % 2 === 0 ? outerRyMin : outerRyMax
      result.set(bid, {
        x: cx + Math.cos(angle) * rx,
        y: cy + Math.sin(angle) * ry,
      })
    }
  }

  return result
}

function measureEdgeLabelUnits(text: string): number {
  let units = 0
  for (const ch of text) {
    units += ch.charCodeAt(0) > 0x7f ? 1 : 0.56
  }
  return units
}

export function formatShortEdgeLabel(rawLabel: string | undefined, maxUnits = 8): string {
  if (!rawLabel) return ''
  const clean = rawLabel.trim().replace(/\s+/g, ' ')
  if (!clean) return ''
  if (measureEdgeLabelUnits(clean) <= maxUnits) return clean

  let out = ''
  let used = 0
  const budget = Math.max(2, maxUnits - 1)
  for (const ch of clean) {
    const w = ch.charCodeAt(0) > 0x7f ? 1 : 0.56
    if (used + w > budget) break
    out += ch
    used += w
  }
  const trimmed = out.trimEnd()
  return trimmed ? `${trimmed}…` : `${Array.from(clean)[0] ?? ''}…`
}

export function buildCitationSnippetUrl(runId: string, citationId: string): string {
  return `/api/v1/runs/${encodeURIComponent(runId)}/citations/${encodeURIComponent(citationId)}`
}

export function formatCitationSnippet(
  payload: unknown,
  maxChars = 140,
): FormattedCitationSnippet | null {
  if (!payload || typeof payload !== 'object') return null
  const zh = (payload as CitationSnippetPayload).zh
  if (!zh || typeof zh !== 'object') return null
  const rawExcerpt = typeof zh.excerpt === 'string' ? zh.excerpt.trim().replace(/\s+/g, ' ') : ''
  if (!rawExcerpt) return null

  const chars = Array.from(rawExcerpt)
  const excerpt =
    chars.length > maxChars ? `${chars.slice(0, Math.max(1, maxChars - 1)).join('')}…` : rawExcerpt

  const hasStart = typeof zh.start === 'number' && Number.isFinite(zh.start)
  const hasEnd = typeof zh.end === 'number' && Number.isFinite(zh.end)
  let lineLabel = ''
  if (hasStart && hasEnd) {
    lineLabel = zh.start === zh.end ? `第 ${zh.start} 行` : `第 ${zh.start}-${zh.end} 行`
  } else if (hasStart) {
    lineLabel = `第 ${zh.start} 行`
  }

  return { lineLabel, excerpt }
}

export function findCoCitedMetricNodes(
  graph: KnowledgeGraphPayload,
  node: GraphNode,
  maxItems = 3,
): CoCitedMetricItem[] {
  if (node.kind === 'metric' || maxItems <= 0) return []
  const nodeCitationIds = new Set(
    (node.citation_ids ?? []).map((id) => id.trim()).filter((id) => id.length > 0),
  )
  if (nodeCitationIds.size === 0) return []

  const matches: Array<CoCitedMetricItem & { exactMatch: boolean }> = []
  for (const candidate of graph.nodes) {
    if (candidate.id === node.id || candidate.kind !== 'metric') continue
    const candIds = new Set((candidate.citation_ids ?? []).map((id) => id.trim()).filter((id) => id.length > 0))
    const shared = Array.from(candIds).filter((cid) => nodeCitationIds.has(cid))
    if (shared.length > 0) {
      matches.push({
        metricNode: candidate,
        sharedCitationIds: shared,
        exactMatch: shared.length === nodeCitationIds.size && shared.length === candIds.size,
      })
    }
  }
  matches.sort((a, b) => {
    if (Number(b.exactMatch) !== Number(a.exactMatch)) return Number(b.exactMatch) - Number(a.exactMatch)
    if (b.sharedCitationIds.length !== a.sharedCitationIds.length) return b.sharedCitationIds.length - a.sharedCitationIds.length
    const d = Number(Boolean(b.metricNode.metric)) - Number(Boolean(a.metricNode.metric))
    return d !== 0 ? d : a.metricNode.id.localeCompare(b.metricNode.id)
  })
  const deduped: CoCitedMetricItem[] = []
  const seen = new Set<string>()
  for (const item of matches) {
    const key = metricDedupeKey(item.metricNode)
    if (seen.has(key)) continue
    seen.add(key)
    deduped.push({ metricNode: item.metricNode, sharedCitationIds: item.sharedCitationIds })
    if (deduped.length >= maxItems) break
  }
  return deduped
}

export const COCITED_EDGE_ID_PREFIX = '__cocited__:'
export interface CoCitedEntityItem { entityNode: GraphNode; sharedCitationIds: string[] }

export function isCoCitedVirtualEdge(edge: GraphEdge): boolean {
  return edge.id.startsWith(COCITED_EDGE_ID_PREFIX)
}

export const SOURCE_DOCUMENT_NODE_ID_PREFIX = 'source-doc:'
export const SOURCE_EDGE_ID_PREFIX = 'source-edge:'

export function isSourceDocumentNode(node: GraphNode): boolean {
  return node.id.startsWith(SOURCE_DOCUMENT_NODE_ID_PREFIX)
}

export function extractSourceDocumentId(node: GraphNode): string | null {
  if (!isSourceDocumentNode(node)) return null
  const docId = node.id.slice(SOURCE_DOCUMENT_NODE_ID_PREFIX.length).trim()
  return docId || null
}

// 去除来源文档名称中的技术前缀（日期哈希、批次号、文档编号等），保留真实文件名
const SOURCE_TECH_PREFIX_PATTERNS: readonly RegExp[] = [
  /^\d{8}[0-9a-f]+doc-/i,
  /^\d{8}[0-9a-f]+-@[a-z][a-z0-9_]*-[a-z][a-z0-9_]*-/i,
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[\s_:\-：·./]+/i,
  /^(?:(?:b|d|c|p|doc|document|batch|chunk|seg|part|file|item|src|raw)[-_]?\d+(?:[-_](?:c|p|s|chunk|seg|part)[-_]?\d+)*)[\s_:\-：·./]+/i,
  /^(?:(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{8,}|\d{10,})[\s_:\-：·./]+/i,
  /^(?:[a-z]{1,2}\d{3,6}|[A-Z]\d{3,6})[\s_:\-：·./]+/,
]

export function stripTechnicalSourcePrefix(rawName: string): string {
  const trimmed = rawName.trim()
  if (!trimmed) return ''
  // 若包含路径分隔符，先取文件名本身
  let current = trimmed.replace(/^.*[\\/]/, '').trim() || trimmed
  for (let pass = 0; pass < 4; pass += 1) {
    let changed = false
    for (const pattern of SOURCE_TECH_PREFIX_PATTERNS) {
      const next = current.replace(pattern, '').trim()
      if (next && next !== current) {
        current = next
        changed = true
      }
    }
    if (!changed) break
  }
  return current || trimmed
}

export function buildSourceDocumentDisplayMap(
  nodes: readonly GraphNode[],
): Map<string, SourceDocumentDisplayInfo> {
  const result = new Map<string, SourceDocumentDisplayInfo>()
  const groups = new Map<string, Array<{ node: GraphNode; docId: string | null; rawName: string; cleanName: string }>>()

  for (const node of nodes) {
    if (!isSourceDocumentNode(node)) continue
    const rawName = node.title.trim()
    const cleanName = stripTechnicalSourcePrefix(rawName) || rawName
    const docId = extractSourceDocumentId(node)
    const bucket = groups.get(cleanName)
    const entry = { node, docId, rawName, cleanName }
    if (bucket) bucket.push(entry)
    else groups.set(cleanName, [entry])
  }

  for (const bucket of groups.values()) {
    bucket.sort((a, b) => {
      const ka = a.docId ?? a.node.id
      const kb = b.docId ?? b.node.id
      return ka.localeCompare(kb, 'en', { numeric: true }) || a.node.id.localeCompare(b.node.id)
    })
    const duplicateCount = bucket.length
    bucket.forEach((entry, idx) => {
      const duplicateIndex = duplicateCount > 1 ? idx + 1 : null
      const displayName =
        duplicateIndex !== null ? `${entry.cleanName}（同名 ${duplicateIndex}）` : entry.cleanName
      result.set(entry.node.id, {
        nodeId: entry.node.id,
        docId: entry.docId,
        rawName: entry.rawName,
        cleanName: entry.cleanName,
        displayName,
        duplicateIndex,
        duplicateCount,
      })
    })
  }

  return result
}

// 精确计算节点与文档的引证交集，防止多文档指标混用其他文档引证或补入非本节点引证
export function resolveNodeDocumentCitations(
  node: GraphNode,
  docNode: GraphNode,
  edge?: GraphEdge,
): string[] {
  const normalizeUnique = (list?: readonly string[]): string[] => {
    if (!list || list.length === 0) return []
    const seen = new Set<string>()
    const out: string[] = []
    for (const raw of list) {
      const cid = raw.trim()
      if (!cid || seen.has(cid)) continue
      seen.add(cid)
      out.push(cid)
    }
    return out
  }

  const nodeCids = normalizeUnique(node.citation_ids)
  // 节点本身无引证时严格返回空集，绝不从来源边反补不存在于节点的引证
  if (nodeCids.length === 0) return []

  const docCids = normalizeUnique(docNode.citation_ids)
  const edgeCids = normalizeUnique(edge?.citation_ids)
  const sourceDocId = extractSourceDocumentId(docNode)

  let candidates = nodeCids
  if (sourceDocId) {
    candidates = candidates.filter((cid) => parseCitationDocId(cid) === sourceDocId)
  } else {
    // 非 source-doc 节点按文档自身引证与节点引证严格求交集
    if (docCids.length === 0) return []
  }
  if (docCids.length > 0) {
    const docSet = new Set(docCids)
    candidates = candidates.filter((cid) => docSet.has(cid))
  }
  if (edgeCids.length > 0) {
    const edgeSet = new Set(edgeCids)
    candidates = candidates.filter((cid) => edgeSet.has(cid))
  }
  return candidates
}

export function isSourceEdge(edge: GraphEdge): boolean {
  return edge.kind === 'source'
}

export function isRealMetricAttributionEdge(edge: GraphEdge): boolean {
  return edge.kind === 'metric' && !isCoCitedVirtualEdge(edge)
}

export function hasRealMetricAttribution(graph: KnowledgeGraphPayload): boolean {
  return graph.edges.some(isRealMetricAttributionEdge)
}

export function getAvailableFilterEdgeKinds(graph: KnowledgeGraphPayload): GraphEdgeKind[] {
  const kinds: GraphEdgeKind[] = ['relation', 'source']
  if (hasRealMetricAttribution(graph)) {
    kinds.push('metric')
  }
  kinds.push('link')
  return kinds
}

export function parseCitationDocId(citationId: string): string | null {
  const match = /^(d\d+)-c\d+$/.exec(citationId.trim())
  return match?.[1] ?? null
}

export async function fetchRunDocuments(
  runId: string,
  signal?: AbortSignal,
): Promise<RunDocumentItem[]> {
  const trimmedRunId = runId.trim()
  if (!trimmedRunId) return []
  const init: RequestInit = signal ? { signal } : {}
  const response = await fetch(
    `/api/v1/runs/${encodeURIComponent(trimmedRunId)}/documents`,
    init,
  )
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`)
  }
  const raw: unknown = await response.json()
  if (!raw || typeof raw !== 'object') return []
  const record = raw as Record<string, unknown>
  if (typeof record['run_id'] !== 'string' || record['run_id'].trim() !== trimmedRunId) {
    return []
  }
  const rawDocs = record['documents']
  if (!Array.isArray(rawDocs)) return []
  const seenDocIds = new Set<string>()
  const documents: RunDocumentItem[] = []
  for (const entry of rawDocs) {
    if (!entry || typeof entry !== 'object') continue
    const item = entry as Record<string, unknown>
    const docId = typeof item['doc_id'] === 'string' ? item['doc_id'].trim() : ''
    const name = typeof item['name'] === 'string' ? item['name'].trim() : ''
    if (!docId || !name || seenDocIds.has(docId)) continue
    seenDocIds.add(docId)
    documents.push({ doc_id: docId, name })
  }
  return documents
}

export function enrichGraphWithSourceDocuments(
  graph: KnowledgeGraphPayload,
  documents: readonly RunDocumentItem[],
): KnowledgeGraphPayload {
  const docById = new Map<string, RunDocumentItem>()
  for (const doc of documents) {
    const docId = doc.doc_id.trim()
    const name = doc.name.trim()
    if (!docId || !name || docById.has(docId)) continue
    docById.set(docId, { doc_id: docId, name })
  }
  if (docById.size === 0) return graph

  const existingNodeIds = new Set(graph.nodes.map((node) => node.id))
  const existingEdgeIds = new Set(graph.edges.map((edge) => edge.id))
  const addedDocNodes = new Map<string, GraphNode>()
  const addedEdges: GraphEdge[] = []

  for (const node of graph.nodes) {
    if (node.kind !== 'metric') continue
    const citationsByDocId = new Map<string, string[]>()
    const seenByDocId = new Map<string, Set<string>>()
    for (const rawCid of node.citation_ids ?? []) {
      const cid = rawCid.trim()
      if (!cid) continue
      const docId = parseCitationDocId(cid)
      if (!docId || !docById.has(docId)) continue
      let seen = seenByDocId.get(docId)
      let list = citationsByDocId.get(docId)
      if (!seen || !list) {
        seen = new Set<string>()
        list = []
        seenByDocId.set(docId, seen)
        citationsByDocId.set(docId, list)
      }
      if (seen.has(cid)) continue
      seen.add(cid)
      list.push(cid)
    }

    for (const [docId, citationIds] of citationsByDocId) {
      const doc = docById.get(docId)
      if (!doc) continue
      const docNodeId = `${SOURCE_DOCUMENT_NODE_ID_PREFIX}${doc.doc_id}`
      if (!existingNodeIds.has(docNodeId) && !addedDocNodes.has(docNodeId)) {
        addedDocNodes.set(docNodeId, {
          id: docNodeId,
          title: doc.name,
          kind: 'document',
          page_id: '',
        })
      }
      const edgeId = `${SOURCE_EDGE_ID_PREFIX}${JSON.stringify([node.id, doc.doc_id])}`
      if (existingEdgeIds.has(edgeId)) continue
      existingEdgeIds.add(edgeId)
      addedEdges.push({
        id: edgeId,
        source: node.id,
        target: docNodeId,
        kind: 'source',
        label: '来源',
        citation_ids: citationIds,
      })
    }
  }

  if (addedDocNodes.size === 0 && addedEdges.length === 0) return graph
  return {
    nodes: [...graph.nodes, ...addedDocNodes.values()],
    edges: [...graph.edges, ...addedEdges],
  }
}

export function buildRenderableEdges(edges: readonly GraphEdge[]): RenderableGraphEdge[] {
  const relationGroups = new Map<string, GraphEdge[]>()
  for (const edge of edges) {
    if (edge.kind !== 'relation') continue
    const dirKey = JSON.stringify([edge.source, edge.target])
    const bucket = relationGroups.get(dirKey)
    if (bucket) {
      bucket.push(edge)
    } else {
      relationGroups.set(dirKey, [edge])
    }
  }

  const emittedRelationDirs = new Set<string>()
  const result: RenderableGraphEdge[] = []

  for (const edge of edges) {
    if (edge.kind !== 'relation') {
      result.push({
        edge,
        memberEdgeIds: [edge.id],
        mergedCount: 1,
        isMergedRelation: false,
      })
      continue
    }

    const dirKey = JSON.stringify([edge.source, edge.target])
    if (emittedRelationDirs.has(dirKey)) continue
    emittedRelationDirs.add(dirKey)

    const group = relationGroups.get(dirKey) ?? [edge]
    const first = group[0] ?? edge
    if (group.length <= 1) {
      result.push({
        edge: first,
        memberEdgeIds: [first.id],
        mergedCount: 1,
        isMergedRelation: false,
      })
      continue
    }

    result.push({
      edge: {
        ...first,
        label: `${group.length} 条业务关系`,
      },
      memberEdgeIds: group.map((item) => item.id),
      mergedCount: group.length,
      isMergedRelation: true,
    })
  }

  return result
}

export function collectMetricDocumentSources(
  relations: ReadonlyArray<{ edge: GraphEdge; neighbor: GraphNode }>,
  focusNode?: GraphNode,
): MetricDocumentSourceSummary[] {
  const byDocNodeId = new Map<
    string,
    { docNode: GraphNode; citationIds: string[]; seen: Set<string> }
  >()
  for (const item of relations) {
    if (item.edge.kind !== 'source' || !isSourceDocumentNode(item.neighbor)) continue
    let entry = byDocNodeId.get(item.neighbor.id)
    if (!entry) {
      entry = { docNode: item.neighbor, citationIds: [], seen: new Set<string>() }
      byDocNodeId.set(item.neighbor.id, entry)
    }
    const sourceDocId = extractSourceDocumentId(item.neighbor)
    const allowedCids = focusNode
      ? resolveNodeDocumentCitations(focusNode, item.neighbor, item.edge)
      : (item.edge.citation_ids ?? []).filter((rawCid) => {
          const cid = rawCid.trim()
          if (!cid) return false
          if (sourceDocId && parseCitationDocId(cid) !== sourceDocId) return false
          if (item.neighbor.citation_ids && item.neighbor.citation_ids.length > 0) {
            return item.neighbor.citation_ids.some((docCid) => docCid.trim() === cid)
          }
          return true
        })
    for (const cid of allowedCids) {
      const trimmed = cid.trim()
      if (!trimmed || entry.seen.has(trimmed)) continue
      entry.seen.add(trimmed)
      entry.citationIds.push(trimmed)
    }
  }
  return Array.from(byDocNodeId.values(), ({ docNode, citationIds }) => ({
    docNode,
    citationIds,
  }))
}

const _coPref = new WeakMap<KnowledgeGraphPayload, { id: string; c: string[] }>()
const isCoEnt = (k: GraphNode['kind']) => k === 'entity' || k === 'document'
const _cid = (x: unknown) => typeof x === 'string' ? x.trim() : String((x as Record<string, unknown> | null)?.id ?? (x as Record<string, unknown> | null)?.citation_id ?? '').trim()
const _sid = (s: unknown) => String((s as Record<string, unknown> | null)?.selectedNodeId ?? (s as Record<string, unknown> | null)?.selectedId ?? '')
export function prioritizeCoCitedCitations<T>(a: readonly T[], s: string[]): T[] {
  const m = new Set(s.map((v) => v.trim()).filter(Boolean))
  return m.size && a.length > 1 ? [...a.filter((x) => m.has(_cid(x))), ...a.filter((x) => !m.has(_cid(x)))] : [...a]
}
export function sanitizeGraphNodeLabel(r: string, l: string): string {
  const f = r.trim(), c = l.trim()
  if (!c || c === f || (!c.endsWith('…') && !c.endsWith('...'))) return c
  const s = f.replace(/\s*[（(][^（()）]*[）)]\s*$/, '').trim()
  if (s && s !== f) return s.length <= c.length ? s : `${s.slice(0, Math.max(1, c.length - 1)).trimEnd()}…`
  const i = c.search(/[（(][^）)]*(?:…|\.\.\.)$/)
  return i > 0 && c.slice(0, i).trimEnd() ? `${c.slice(0, i).trimEnd()}…` : c
}
function metricDedupeKey(node: GraphNode): string {
  const titleKey = node.title.trim().replace(/\s+/g, ' ')
  if (!node.metric) return titleKey
  const parts = Object.entries(node.metric as unknown as Record<string, unknown>)
    .filter(([k, v]) => !/^(?:id|metric_id|node_id|page_id|citation_ids)$/i.test(k) && v !== undefined && v !== null)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([k, v]) => `${k}=${(typeof v === 'object' ? JSON.stringify(v) : String(v)).trim().replace(/\s+/g, ' ')}`)
    .filter((s) => !s.endsWith('='))
  return `${titleKey}||${parts.join('|')}`
}

export function findCoCitedEntityNodes(graph: KnowledgeGraphPayload, node: GraphNode, maxItems = 4): CoCitedEntityItem[] {
  if (node.kind !== 'metric' || maxItems <= 0) return []
  const nodeIds = new Set((node.citation_ids ?? []).map((id) => id.trim()).filter((id) => id.length > 0))
  if (nodeIds.size === 0) return []
  const matches: Array<CoCitedEntityItem & { exactMatch: boolean }> = []
  for (const cand of graph.nodes) {
    if (cand.id === node.id || !isCoEnt(cand.kind)) continue
    const candIds = new Set((cand.citation_ids ?? []).map((id) => id.trim()).filter((id) => id.length > 0))
    const shared = Array.from(candIds).filter((cid) => nodeIds.has(cid))
    if (shared.length > 0) {
      matches.push({ entityNode: cand, sharedCitationIds: shared, exactMatch: shared.length === nodeIds.size && shared.length === candIds.size })
    }
  }
  matches.sort((a, b) => {
    if (Number(b.exactMatch) !== Number(a.exactMatch)) return Number(b.exactMatch) - Number(a.exactMatch)
    if (b.sharedCitationIds.length !== a.sharedCitationIds.length) return b.sharedCitationIds.length - a.sharedCitationIds.length
    return a.entityNode.id.localeCompare(b.entityNode.id)
  })
  return matches.slice(0, maxItems).map(({ entityNode, sharedCitationIds }) => ({ entityNode, sharedCitationIds }))
}

export function augmentFullViewWithCoCited(
  graph: KnowledgeGraphPayload,
  visibleNodes: GraphNode[],
  visibleEdges: GraphEdge[],
  selectedId: string | null | undefined,
  _enabledEdges?: { metric?: boolean },
): { nodes: GraphNode[]; edges: GraphEdge[]; hasCoCitedSelection: boolean } {
  if (!selectedId) return { nodes: visibleNodes, edges: visibleEdges, hasCoCitedSelection: false }
  const nodeById = new Map(graph.nodes.map((n) => [n.id, n]))
  const selected = nodeById.get(selectedId)
  if (!selected || isSourceDocumentNode(selected)) {
    return { nodes: visibleNodes, edges: visibleEdges, hasCoCitedSelection: false }
  }
  const hasDirect = graph.edges.some((e) => {
    if (e.kind === 'source' || isCoCitedVirtualEdge(e)) return false
    if (e.source !== selected.id && e.target !== selected.id) return false
    const other = nodeById.get(e.source === selected.id ? e.target : e.source)
    if (!other || isSourceDocumentNode(other)) return false
    return selected.kind === 'metric'
      ? other.kind !== 'metric'
      : isRealMetricAttributionEdge(e) || other.kind === 'metric'
  })
  if (hasDirect) return { nodes: visibleNodes, edges: visibleEdges, hasCoCitedSelection: false }
  const nextNodes = [...visibleNodes]
  const nextEdges = [...visibleEdges]
  const seen = new Set(nextNodes.map((n) => n.id))
  const add = (n: GraphNode) => { if (!seen.has(n.id)) { seen.add(n.id); nextNodes.push(n) } }
  if (selected.kind !== 'metric') {
    if (!isCoEnt(selected.kind)) return { nodes: visibleNodes, edges: visibleEdges, hasCoCitedSelection: false }
    const items = findCoCitedMetricNodes(graph, selected, 2)
    if (items.length === 0) return { nodes: visibleNodes, edges: visibleEdges, hasCoCitedSelection: false }
    add(selected)
    for (const item of items) {
      add(item.metricNode)
      nextEdges.push({ id: `${COCITED_EDGE_ID_PREFIX}${selected.id}::${item.metricNode.id}`, source: selected.id, target: item.metricNode.id, kind: 'metric', label: '同一引证', citation_ids: item.sharedCitationIds })
    }
    return { nodes: nextNodes, edges: nextEdges, hasCoCitedSelection: true }
  }
  const items = findCoCitedEntityNodes(graph, selected, 4)
  if (items.length === 0) return { nodes: visibleNodes, edges: visibleEdges, hasCoCitedSelection: false }
  add(selected)
  for (const item of items) {
    add(item.entityNode)
    nextEdges.push({ id: `${COCITED_EDGE_ID_PREFIX}${item.entityNode.id}::${selected.id}`, source: item.entityNode.id, target: selected.id, kind: 'metric', label: '同一引证', citation_ids: item.sharedCitationIds })
  }
  return { nodes: nextNodes, edges: nextEdges, hasCoCitedSelection: true }
}

export function buildDisambiguatedNodeLabels(nodes: GraphNode[], selectedId: string | null): Map<string, string> {
  const unit = (ch: string) => (/[\u0000-\u00ff]/.test(ch) ? 0.56 : 1)
  const sourceDisplayMap = buildSourceDocumentDisplayMap(nodes)
  const truncateByUnits = (text: string, maxUnits: number): { out: string; trunc: boolean } => {
    let acc = 0
    let out = ''
    let trunc = false
    for (const ch of text) {
      if (acc + unit(ch) > maxUnits) {
        out = `${out.trimEnd()}…`
        trunc = true
        break
      }
      acc += unit(ch)
      out += ch
    }
    return { out, trunc }
  }
  const prelim = nodes.map((n) => {
    // 来源名及带技术前缀的标题先去技术前缀再截断
    const sourceInfo = sourceDisplayMap.get(n.id)
    const base = sourceInfo?.cleanName || stripTechnicalSourcePrefix(n.title) || n.title.trim()
    const dupSuffix = sourceInfo?.duplicateIndex != null ? `（#${sourceInfo.duplicateIndex}）` : ''
    const max = selectedId === n.id ? 12 : 9.5
    const effectiveMax = dupSuffix ? Math.max(4.5, max - 2.6) : max
    const { out, trunc } = truncateByUnits(base, effectiveMax)
    return { id: n.id, base, max, dupSuffix, out: dupSuffix ? `${out}${dupSuffix}` : out, trunc }
  })
  const counts = new Map<string, number>()
  for (const p of prelim) counts.set(p.out, (counts.get(p.out) ?? 0) + 1)
  const res = new Map<string, string>()
  for (const p of prelim) {
    if (p.dupSuffix || !p.trunc || (counts.get(p.out) ?? 0) <= 1) {
      res.set(p.id, p.out)
      continue
    }
    const chars = Array.from(p.base)
    const hMax = Math.max(2.2, (p.max - 0.8) * 0.36)
    const tMax = Math.max(3, p.max - 0.8 - hMax)
    let h = ''
    let hu = 0
    let t = ''
    let tu = 0
    for (const ch of chars) {
      if (hu + unit(ch) > hMax) break
      hu += unit(ch)
      h += ch
    }
    for (let i = chars.length - 1; i >= 0; i--) {
      const ch = chars[i]
      if (ch === undefined || tu + unit(ch) > tMax) break
      tu += unit(ch)
      t = ch + t
    }
    res.set(p.id, `${h.trimEnd()}…${t.trimStart()}`)
  }
  return res
}

function snapshotPositions<P extends { x: number; y: number }>(
  positions: Map<string, P> | Record<string, P>,
): Map<string, { x: number; y: number }> {
  const snap = new Map<string, { x: number; y: number }>()
  if (positions instanceof Map) {
    for (const [id, pt] of positions.entries()) {
      snap.set(id, { x: pt.x, y: pt.y })
    }
  } else {
    for (const [id, pt] of Object.entries(positions)) {
      snap.set(id, { x: pt.x, y: pt.y })
    }
  }
  return snap
}

function applyPositionsToCollection<P extends { x: number; y: number }>(
  target: Map<string, P> | Record<string, P>,
  source: ReadonlyMap<string, { x: number; y: number }>,
): void {
  if (target instanceof Map) {
    for (const [id, pt] of source.entries()) {
      const prev = target.get(id)
      if (prev) {
        target.set(id, { ...prev, x: pt.x, y: pt.y })
      }
    }
  } else {
    for (const [id, pt] of source.entries()) {
      const prev = target[id]
      if (prev) {
        target[id] = { ...prev, x: pt.x, y: pt.y }
      }
    }
  }
}

const NODE_KINDS = new Set<GraphNodeKind>(['entity', 'metric', 'document', 'page'])
const EDGE_KINDS = new Set<GraphEdgeKind>(['relation', 'metric', 'link', 'source'])

export const NODE_KIND_LABELS: Record<GraphNodeKind, string> = {
  entity: '实体',
  metric: '指标',
  document: '制度文档',
  page: '知识页',
}

export const EDGE_KIND_LABELS: Record<GraphEdgeKind, string> = {
  relation: '业务关系',
  source: '来源',
  metric: '指标归属',
  link: '知识页链接',
}

const BASE_WIDTH = 1120
const BASE_HEIGHT = 700
const SVG_NS = 'http://www.w3.org/2000/svg'

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function normalizeStringArray(raw: unknown): string[] | undefined {
  if (!Array.isArray(raw)) return undefined
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const trimmed = item.trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    out.push(trimmed)
  }
  return out.length > 0 ? out : undefined
}

function normalizeMetricInfo(raw: unknown): GraphMetricInfo | undefined {
  if (!isRecord(raw)) return undefined
  const rawValue = raw['value']
  const value = typeof rawValue === 'string' || typeof rawValue === 'number' ? String(rawValue).trim() : ''
  if (!value) return undefined
  const unit = typeof raw['unit'] === 'string' && raw['unit'].trim() ? raw['unit'].trim() : undefined
  const period = typeof raw['period'] === 'string' && raw['period'].trim() ? raw['period'].trim() : undefined
  const currency = typeof raw['currency'] === 'string' && raw['currency'].trim() ? raw['currency'].trim() : undefined
  const rawEff = raw['effective'] ?? raw['effective_date']
  const effective = typeof rawEff === 'string' && rawEff.trim() ? rawEff.trim() : undefined
  const definition =
    typeof raw['definition'] === 'string' && raw['definition'].trim() ? raw['definition'].trim() : undefined
  const metric: GraphMetricInfo = { value }
  if (unit !== undefined) metric.unit = unit
  if (period !== undefined) metric.period = period
  if (currency !== undefined) metric.currency = currency
  if (effective !== undefined) metric.effective = effective
  if (definition !== undefined) metric.definition = definition
  return metric
}

export function normalizeKnowledgeGraph(raw: unknown): KnowledgeGraphPayload {
  if (!isRecord(raw) || !Array.isArray(raw['nodes']) || !Array.isArray(raw['edges'])) {
    throw new Error('图谱数据格式无效：缺少 nodes 或 edges 数组')
  }

  const nodes: GraphNode[] = []
  const nodeIds = new Set<string>()

  for (const item of raw['nodes']) {
    if (!isRecord(item)) continue
    const id = typeof item['id'] === 'string' ? item['id'].trim() : ''
    if (!id || nodeIds.has(id)) continue
    const title = typeof item['title'] === 'string' && item['title'].trim() ? item['title'].trim() : id
    const rawKind = item['kind']
    const kind: GraphNodeKind =
      typeof rawKind === 'string' && NODE_KINDS.has(rawKind as GraphNodeKind)
        ? (rawKind as GraphNodeKind)
        : 'entity'
    const pageId = typeof item['page_id'] === 'string' ? item['page_id'].trim() : ''
    const citations = normalizeStringArray(item['citation_ids'])
    const metric = normalizeMetricInfo(item['metric'])

    const node: GraphNode = { id, title, kind, page_id: pageId }
    if (citations !== undefined) node.citation_ids = citations
    if (metric !== undefined) node.metric = metric
    nodeIds.add(id)
    nodes.push(node)
  }

  const edges: GraphEdge[] = []
  const edgeIds = new Set<string>()

  for (let i = 0; i < raw['edges'].length; i += 1) {
    const item = raw['edges'][i]
    if (!isRecord(item)) continue
    const source = typeof item['source'] === 'string' ? item['source'].trim() : ''
    const target = typeof item['target'] === 'string' ? item['target'].trim() : ''
    if (!source || !target || source === target) continue
    if (!nodeIds.has(source) || !nodeIds.has(target)) continue
    const rawKind = item['kind']
    if (typeof rawKind !== 'string' || !EDGE_KINDS.has(rawKind as GraphEdgeKind)) continue
    const kind = rawKind as GraphEdgeKind
    const rawId = typeof item['id'] === 'string' && item['id'].trim() ? item['id'].trim() : `e-${i}-${source}-${target}`
    if (edgeIds.has(rawId)) continue

    const edge: GraphEdge = { id: rawId, source, target, kind }
    if (typeof item['label'] === 'string' && item['label'].trim()) {
      edge.label = item['label'].trim()
    }
    if (typeof item['page_id'] === 'string' && item['page_id'].trim()) {
      edge.page_id = item['page_id'].trim()
    }
    if (typeof item['effective'] === 'string' && item['effective'].trim()) {
      edge.effective = item['effective'].trim()
    }
    if (typeof item['valid_from'] === 'string' && item['valid_from'].trim()) {
      edge.valid_from = item['valid_from'].trim()
    }
    if (typeof item['valid_to'] === 'string' && item['valid_to'].trim()) {
      edge.valid_to = item['valid_to'].trim()
    }
    if (typeof item['qualifier'] === 'string' && item['qualifier'].trim()) {
      edge.qualifier = item['qualifier'].trim()
    }
    const citations = normalizeStringArray(item['citation_ids'])
    if (citations !== undefined) edge.citation_ids = citations
    edgeIds.add(rawId)
    edges.push(edge)
  }

  return { nodes, edges }
}

export function createDefaultEnabledEdges(): EnabledEdgeKinds {
  return { relation: true, source: true, metric: true, link: false }
}

export function formatMetricValue(metric: GraphMetricInfo): string {
  const raw = metric.value
  const parts = [raw]
  if (metric.unit && !raw.endsWith(metric.unit)) {
    parts.push(metric.unit)
  }
  if (metric.currency && !raw.endsWith(metric.currency) && metric.currency !== metric.unit) {
    parts.push(metric.currency)
  }
  return parts.join(' ')
}

export function createInitialGraphState(overrides?: Partial<GraphViewState>): GraphViewState {
  const base: GraphViewState = {
    mode: 'full',
    hops: 1,
    selectedId: null,
    selectedEdgeId: null,
    focusId: null,
    searchQuery: '',
    enabledEdges: createDefaultEnabledEdges(),
  }
  if (!overrides) return base
  return {
    mode: overrides.mode ?? base.mode,
    hops: overrides.hops ?? base.hops,
    selectedId: overrides.selectedId !== undefined ? overrides.selectedId : base.selectedId,
    selectedEdgeId: overrides.selectedEdgeId !== undefined ? overrides.selectedEdgeId : base.selectedEdgeId,
    focusId: overrides.focusId !== undefined ? overrides.focusId : base.focusId,
    searchQuery: overrides.searchQuery ?? base.searchQuery,
    enabledEdges: overrides.enabledEdges ? { ...overrides.enabledEdges } : base.enabledEdges,
  }
}

export function filterGraphEdges(edges: readonly GraphEdge[], enabledEdges: EnabledEdgeKinds): GraphEdge[] {
  return edges.filter((edge) => enabledEdges[edge.kind])
}

export function computeNodeDegrees(graph: KnowledgeGraphPayload, enabledEdges?: EnabledEdgeKinds): Map<string, number> {
  const degrees = new Map<string, number>()
  for (const node of graph.nodes) {
    degrees.set(node.id, 0)
  }
  const activeEdges = enabledEdges ? filterGraphEdges(graph.edges, enabledEdges) : graph.edges
  for (const edge of activeEdges) {
    degrees.set(edge.source, (degrees.get(edge.source) ?? 0) + 1)
    degrees.set(edge.target, (degrees.get(edge.target) ?? 0) + 1)
  }
  return degrees
}

export function pickDefaultFocusNodeId(graph: KnowledgeGraphPayload, enabledEdges?: EnabledEdgeKinds): string | null {
  if (graph.nodes.length === 0) return null
  const degrees = computeNodeDegrees(graph, enabledEdges)
  let best = graph.nodes[0]
  if (!best) return null
  let bestScore = (degrees.get(best.id) ?? 0) * 10 + (best.kind === 'entity' ? 2 : best.kind === 'document' ? 1 : 0)
  for (let i = 1; i < graph.nodes.length; i += 1) {
    const candidate = graph.nodes[i]
    if (!candidate) continue
    const score =
      (degrees.get(candidate.id) ?? 0) * 10 +
      (candidate.kind === 'entity' ? 2 : candidate.kind === 'document' ? 1 : 0)
    if (score > bestScore) {
      best = candidate
      bestScore = score
    }
  }
  return best.id
}

export function selectNodeState(state: GraphViewState, nodeId: string | null): GraphViewState {
  return { ...state, selectedId: nodeId, selectedEdgeId: null }
}

export function selectEdgeState(state: GraphViewState, edgeId: string | null): GraphViewState {
  return { ...state, selectedId: null, selectedEdgeId: edgeId }
}

// 严格解析列表派发的 wiki-focus-record 事件载体
export function parseWikiFocusRecordDetail(raw: unknown): WikiFocusRecordDetail | null {
  if (!isRecord(raw)) return null
  if (raw['kind'] === 'entity' && typeof raw['pageId'] === 'string') {
    const pageId = raw['pageId'].trim()
    return pageId ? { kind: 'entity', pageId } : null
  }
  if (raw['kind'] === 'relation' && typeof raw['edgeId'] === 'string') {
    const edgeId = raw['edgeId'].trim()
    return edgeId ? { kind: 'relation', edgeId } : null
  }
  return null
}

// 按唯一 page_id 严格查找实体节点；缺失或多条重名时不猜测
export function findUniqueEntityNodeByPageId(
  graph: KnowledgeGraphPayload,
  pageId: string,
): GraphNode | null {
  const pid = pageId.trim()
  if (!pid) return null
  const matches = graph.nodes.filter((node) => node.kind === 'entity' && node.page_id.trim() === pid)
  return matches.length === 1 ? (matches[0] ?? null) : null
}

// 按原 edge.id 精确定位业务关系边；找不到不猜测
export function findRelationEdgeById(
  graph: KnowledgeGraphPayload,
  edgeId: string,
): GraphEdge | null {
  const eid = edgeId.trim()
  if (!eid) return null
  return graph.edges.find((edge) => edge.id === eid && edge.kind === 'relation') ?? null
}

// 构建关系详情模型：包含当前定位边、同向多条业务关系与反向业务关系
export function buildRelationDetailModel(
  graph: KnowledgeGraphPayload,
  edgeId: string,
): RelationDetailModel | null {
  const eid = edgeId.trim()
  if (!eid) return null
  const focusEdge = graph.edges.find((edge) => edge.id === eid) ?? null
  if (!focusEdge) return null
  const nodeMap = new Map(graph.nodes.map((node) => [node.id, node]))
  const sourceNode = nodeMap.get(focusEdge.source)
  const targetNode = nodeMap.get(focusEdge.target)
  if (!sourceNode || !targetNode) return null

  const sameDirectionEdges: GraphEdge[] = [focusEdge]
  const reverseDirectionEdges: GraphEdge[] = []

  if (focusEdge.kind === 'relation') {
    for (const edge of graph.edges) {
      if (edge.kind !== 'relation' || edge.id === focusEdge.id) continue
      if (edge.source === focusEdge.source && edge.target === focusEdge.target) {
        sameDirectionEdges.push(edge)
      } else if (edge.source === focusEdge.target && edge.target === focusEdge.source) {
        reverseDirectionEdges.push(edge)
      }
    }
  }

  return {
    focusEdge,
    sourceNode,
    targetNode,
    sameDirectionEdges,
    reverseDirectionEdges,
  }
}

// 未连线节点进入一层局部时，临时补开与该节点直接相连的边类型（如知识页链接）
export function computeTemporaryUnlinkedEdgeFilter(
  graph: KnowledgeGraphPayload,
  nodeId: string,
  currentEnabled: EnabledEdgeKinds,
): {
  enabledEdges: EnabledEdgeKinds
  hasDirectEdges: boolean
  temporarilyEnabledKinds: GraphEdgeKind[]
} {
  const enabledEdges: EnabledEdgeKinds = { ...currentEnabled }
  const temporarilyEnabledKinds: GraphEdgeKind[] = []
  const addedKinds = new Set<GraphEdgeKind>()
  let hasDirectEdges = false

  for (const edge of graph.edges) {
    if (edge.source !== nodeId && edge.target !== nodeId) continue
    hasDirectEdges = true
    if (!enabledEdges[edge.kind]) {
      enabledEdges[edge.kind] = true
      if (!addedKinds.has(edge.kind)) {
        addedKinds.add(edge.kind)
        temporarilyEnabledKinds.push(edge.kind)
      }
    }
  }

  return { enabledEdges, hasDirectEdges, temporarilyEnabledKinds }
}

export function enterLocalModeState(
  state: GraphViewState,
  graph: KnowledgeGraphPayload,
  hops?: 1 | 2,
  explicitFocusId?: string,
): GraphViewState {
  const validIds = new Set(graph.nodes.map((n) => n.id))
  const candidate =
    (explicitFocusId && validIds.has(explicitFocusId) ? explicitFocusId : null) ??
    (state.selectedId && validIds.has(state.selectedId) ? state.selectedId : null) ??
    (state.focusId && validIds.has(state.focusId) ? state.focusId : null) ??
    pickDefaultFocusNodeId(graph, state.enabledEdges)
  if (!candidate) {
    return { ...state, mode: 'full', focusId: null, selectedId: null, selectedEdgeId: null }
  }
  return {
    ...state,
    mode: 'local',
    hops: hops ?? state.hops,
    focusId: candidate,
    selectedId: candidate,
    selectedEdgeId: null,
  }
}

export function returnToFullModeState(state: GraphViewState): GraphViewState {
  return {
    ...state,
    mode: 'full',
  }
}

export function setLocalHopsState(state: GraphViewState, hops: 1 | 2): GraphViewState {
  return { ...state, hops }
}

export function toggleEdgeKindState(state: GraphViewState, kind: GraphEdgeKind): GraphViewState {
  return {
    ...state,
    enabledEdges: {
      ...state.enabledEdges,
      [kind]: !state.enabledEdges[kind],
    },
  }
}

export function extractLocalSubgraph(
  graph: KnowledgeGraphPayload,
  focusId: string,
  hops: 1 | 2,
  enabledEdges: EnabledEdgeKinds,
): LocalSubgraphResult {
  const nodeMap = new Map<string, GraphNode>()
  for (const node of graph.nodes) {
    nodeMap.set(node.id, node)
  }

  const distances = new Map<string, number>()
  const crossEdgeIds = new Set<string>()

  if (!nodeMap.has(focusId)) {
    return { focusId, hops, nodes: [], edges: [], distances, crossEdgeIds }
  }

  const visibleEdges = filterGraphEdges(graph.edges, enabledEdges)
  const adjacency = new Map<string, string[]>()
  for (const node of graph.nodes) {
    adjacency.set(node.id, [])
  }
  for (const edge of visibleEdges) {
    adjacency.get(edge.source)?.push(edge.target)
    adjacency.get(edge.target)?.push(edge.source)
  }

  distances.set(focusId, 0)
  const queue: string[] = [focusId]
  let head = 0

  while (head < queue.length) {
    const current = queue[head]
    head += 1
    if (!current) continue
    const dist = distances.get(current) ?? 0
    if (dist >= hops) continue
    const neighbors = adjacency.get(current) ?? []
    for (const next of neighbors) {
      if (!distances.has(next)) {
        distances.set(next, dist + 1)
        queue.push(next)
      }
    }
  }

  const subNodes: GraphNode[] = []
  for (const node of graph.nodes) {
    if (distances.has(node.id)) {
      subNodes.push(node)
    }
  }

  // Induced subgraph: preserve ALL enabled edges whose both endpoints are in the focus neighborhood,
  // including cross-links between neighbors at the same or adjacent hop distance.
  const subEdges: GraphEdge[] = []
  for (const edge of visibleEdges) {
    const dSource = distances.get(edge.source)
    const dTarget = distances.get(edge.target)
    if (dSource === undefined || dTarget === undefined) continue
    subEdges.push(edge)
    if (dSource > 0 && dTarget > 0) {
      crossEdgeIds.add(edge.id)
    }
  }

  return {
    focusId,
    hops,
    nodes: subNodes,
    edges: subEdges,
    distances,
    crossEdgeIds,
  }
}

export function computeSelectionHighlight(
  graph: KnowledgeGraphPayload,
  selectedId: string | null,
  enabledEdges: EnabledEdgeKinds,
): SelectionHighlight {
  const neighborIds = new Set<string>()
  const activeNodeIds = new Set<string>()
  const activeEdgeIds = new Set<string>()

  if (!selectedId) {
    return { selectedId: null, neighborIds, activeNodeIds, activeEdgeIds }
  }

  const exists = graph.nodes.some((n) => n.id === selectedId)
  if (!exists) {
    return { selectedId: null, neighborIds, activeNodeIds, activeEdgeIds }
  }

  activeNodeIds.add(selectedId)
  const visibleEdges = filterGraphEdges(graph.edges, enabledEdges)
  for (const edge of visibleEdges) {
    if (edge.source === selectedId) {
      activeEdgeIds.add(edge.id)
      neighborIds.add(edge.target)
      activeNodeIds.add(edge.target)
    } else if (edge.target === selectedId) {
      activeEdgeIds.add(edge.id)
      neighborIds.add(edge.source)
      activeNodeIds.add(edge.source)
    }
  }

  return { selectedId, neighborIds, activeNodeIds, activeEdgeIds }
}

export function searchGraphNodes(graph: KnowledgeGraphPayload, query: string): GraphNode[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return []
  const degrees = computeNodeDegrees(graph)
  const scored: Array<{ node: GraphNode; score: number }> = []

  for (const node of graph.nodes) {
    const titleLower = node.title.toLowerCase()
    const idLower = node.id.toLowerCase()
    const metricValue = node.metric?.value.toLowerCase() ?? ''
    const metricDef = node.metric?.definition?.toLowerCase() ?? ''
    const kindLabel = NODE_KIND_LABELS[node.kind]

    let score = 0
    if (titleLower === needle) score = 100
    else if (titleLower.startsWith(needle)) score = 80
    else if (titleLower.includes(needle)) score = 60
    else if (metricValue.includes(needle)) score = 45
    else if (metricDef.includes(needle)) score = 35
    else if (idLower.includes(needle) || kindLabel.includes(needle)) score = 25

    if (score > 0) {
      scored.push({ node, score: score * 10 + (degrees.get(node.id) ?? 0) })
    }
  }

  scored.sort((a, b) => b.score - a.score || a.node.title.localeCompare(b.node.title, 'zh-CN'))
  return scored.map((item) => item.node)
}

export function buildNodeDetailModel(
  graph: KnowledgeGraphPayload,
  nodeId: string,
  enabledEdges: EnabledEdgeKinds,
): NodeDetailModel | null {
  const nodeMap = new Map<string, GraphNode>()
  for (const node of graph.nodes) {
    nodeMap.set(node.id, node)
  }
  const node = nodeMap.get(nodeId)
  if (!node) return null

  const linkedMetrics: DetailRelationItem[] = []
  const relations: DetailRelationItem[] = []
  const citationSet = new Set<string>()
  let hiddenEdgeCount = 0

  for (const cid of node.citation_ids ?? []) {
    citationSet.add(cid)
  }
  if (isSourceDocumentNode(node)) {
    for (const edge of graph.edges) {
      if (edge.kind !== 'source') continue
      if (edge.source !== nodeId && edge.target !== nodeId) continue
      const peerId = edge.source === nodeId ? edge.target : edge.source
      const peerNode = nodeMap.get(peerId)
      const exactCids = peerNode
        ? resolveNodeDocumentCitations(peerNode, node, edge)
        : (edge.citation_ids ?? []).filter((cid) => {
            const docId = extractSourceDocumentId(node)
            return !docId || parseCitationDocId(cid) === docId
          })
      for (const cid of exactCids) {
        citationSet.add(cid)
      }
    }
  }

  for (const edge of graph.edges) {
    if (edge.source !== nodeId && edge.target !== nodeId) continue
    if (!enabledEdges[edge.kind]) {
      hiddenEdgeCount += 1
      continue
    }
    const direction: 'out' | 'in' = edge.source === nodeId ? 'out' : 'in'
    const neighborId = direction === 'out' ? edge.target : edge.source
    const neighbor = nodeMap.get(neighborId)
    if (!neighbor) continue

    const item: DetailRelationItem = { edge, neighbor, direction }
    relations.push(item)
    if (neighbor.kind === 'metric' || edge.kind === 'metric') {
      linkedMetrics.push(item)
    }
  }

  return {
    node,
    linkedMetrics,
    relations,
    hiddenEdgeCount,
    citations: Array.from(citationSet),
    primaryPageId: node.page_id,
  }
}

function hashString(text: string): number {
  let h = 2166136261
  for (let i = 0; i < text.length; i += 1) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return h >>> 0
}

function createSeededRandom(seed: number): () => number {
  let state = seed >>> 0
  return () => {
    state = (state + 0x6d2b79f5) >>> 0
    let t = Math.imul(state ^ (state >>> 15), 1 | state)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function detectCommunities(graph: KnowledgeGraphPayload): Map<string, number> {
  const degrees = computeNodeDegrees(graph)
  const adjacency = new Map<string, string[]>()
  for (const node of graph.nodes) {
    adjacency.set(node.id, [])
  }
  for (const edge of graph.edges) {
    adjacency.get(edge.source)?.push(edge.target)
    adjacency.get(edge.target)?.push(edge.source)
  }

  const sortedIds = graph.nodes
    .map((n) => n.id)
    .sort((a, b) => (degrees.get(b) ?? 0) - (degrees.get(a) ?? 0) || a.localeCompare(b))

  const targetClusterCount = Math.max(1, Math.min(5, Math.ceil(Math.sqrt(Math.max(1, graph.nodes.length)) * 0.75)))
  const seeds: string[] = []

  for (const candidate of sortedIds) {
    if (seeds.length >= targetClusterCount) break
    const neighbors = new Set(adjacency.get(candidate) ?? [])
    const adjacentToSeed = seeds.some((s) => neighbors.has(s))
    if (!adjacentToSeed || seeds.length === 0) {
      seeds.push(candidate)
    }
  }
  for (const candidate of sortedIds) {
    if (seeds.length >= targetClusterCount) break
    if (!seeds.includes(candidate)) seeds.push(candidate)
  }

  const community = new Map<string, number>()
  const queue: Array<{ id: string; group: number }> = []
  for (let idx = 0; idx < seeds.length; idx += 1) {
    const seed = seeds[idx]
    if (!seed) continue
    community.set(seed, idx)
    queue.push({ id: seed, group: idx })
  }

  let head = 0
  while (head < queue.length) {
    const current = queue[head]
    head += 1
    if (!current) continue
    const neighbors = adjacency.get(current.id) ?? []
    for (const next of neighbors) {
      if (!community.has(next)) {
        community.set(next, current.group)
        queue.push({ id: next, group: current.group })
      }
    }
  }

  let nextGroup = seeds.length
  for (const node of graph.nodes) {
    if (!community.has(node.id)) {
      community.set(node.id, nextGroup % Math.max(1, targetClusterCount))
      nextGroup += 1
    }
  }

  return community
}

export function selectOverviewLabelIds(graph: KnowledgeGraphPayload, maxLabels = 14): Set<string> {
  const selected = new Set<string>()
  if (graph.nodes.length === 0) return selected
  const limit = Math.min(maxLabels, Math.max(6, Math.round(graph.nodes.length * 0.42)))
  if (graph.nodes.length <= limit) {
    for (const node of graph.nodes) selected.add(node.id)
    return selected
  }

  const degrees = computeNodeDegrees(graph)
  const communities = detectCommunities(graph)
  const scoreOf = (node: GraphNode): number =>
    (degrees.get(node.id) ?? 0) * 2.2 +
    (node.kind === 'document' ? 1.8 : node.kind === 'entity' ? 1.2 : node.kind === 'metric' ? 0.5 : 0.3)

  const byCommunity = new Map<number, GraphNode[]>()
  for (const node of graph.nodes) {
    const g = communities.get(node.id) ?? 0
    const list = byCommunity.get(g)
    if (list) list.push(node)
    else byCommunity.set(g, [node])
  }

  for (const list of byCommunity.values()) {
    list.sort((a, b) => scoreOf(b) - scoreOf(a) || a.id.localeCompare(b.id))
    const top = list[0]
    if (top && selected.size < limit) {
      selected.add(top.id)
    }
  }

  const ranked = [...graph.nodes].sort((a, b) => scoreOf(b) - scoreOf(a) || a.id.localeCompare(b.id))
  for (const node of ranked) {
    if (selected.size >= limit) break
    selected.add(node.id)
  }

  return selected
}

export function computeFullGraphLayout(
  graph: KnowledgeGraphPayload,
  width = BASE_WIDTH,
  height = BASE_HEIGHT,
): Map<string, GraphPoint> {
  const result = new Map<string, GraphPoint>()
  const count = graph.nodes.length
  if (count === 0) return result

  if (count === 1) {
    const only = graph.nodes[0]
    if (only) result.set(only.id, { x: width / 2, y: height / 2 })
    return result
  }

  const communities = detectCommunities(graph)
  const degrees = computeNodeDegrees(graph)
  const groupIds = Array.from(new Set(communities.values())).sort((a, b) => a - b)
  const groupCount = Math.max(1, groupIds.length)

  const centers = new Map<number, GraphPoint>()
  const cx = width / 2
  const cy = height / 2
  const rx = width * 0.34
  const ry = height * 0.24

  for (let i = 0; i < groupIds.length; i += 1) {
    const gId = groupIds[i]
    if (gId === undefined) continue
    if (groupCount === 1) {
      centers.set(gId, { x: cx, y: cy })
    } else {
      const angle = (Math.PI * 2 * i) / groupCount - Math.PI / 4
      centers.set(gId, {
        x: cx + Math.cos(angle) * rx,
        y: cy + Math.sin(angle) * ry,
      })
    }
  }

  const posX: number[] = []
  const posY: number[] = []
  const dispX: number[] = []
  const dispY: number[] = []
  const idToIndex = new Map<string, number>()

  for (let i = 0; i < count; i += 1) {
    const node = graph.nodes[i]
    if (!node) continue
    idToIndex.set(node.id, i)
    const rand = createSeededRandom(hashString(node.id) ^ ((i + 1) * 2654435761))
    const gId = communities.get(node.id) ?? 0
    const center = centers.get(gId) ?? { x: cx, y: cy }
    const deg = degrees.get(node.id) ?? 0
    const spread = deg >= 4 ? 46 : 118
    const angle = rand() * Math.PI * 2
    const radius = 24 + rand() * spread
    posX.push(center.x + Math.cos(angle) * radius)
    posY.push(center.y + Math.sin(angle) * radius)
    dispX.push(0)
    dispY.push(0)
  }

  const edgePairs: Array<{ s: number; t: number; sameGroup: boolean; kind: GraphEdgeKind }> = []
  for (const edge of graph.edges) {
    const s = idToIndex.get(edge.source)
    const t = idToIndex.get(edge.target)
    if (s === undefined || t === undefined) continue
    const gs = communities.get(edge.source)
    const gt = communities.get(edge.target)
    edgePairs.push({ s, t, sameGroup: gs === gt, kind: edge.kind })
  }

  const area = width * height
  const ideal = Math.sqrt(area / Math.max(1, count)) * 0.96
  const iterations = count > 180 ? 45 : count > 90 ? 75 : 120

  for (let iter = 0; iter < iterations; iter += 1) {
    for (let i = 0; i < count; i += 1) {
      dispX[i] = 0
      dispY[i] = 0
    }

    for (let i = 0; i < count; i += 1) {
      const xi = posX[i] ?? 0
      const yi = posY[i] ?? 0
      for (let j = i + 1; j < count; j += 1) {
        const xj = posX[j] ?? 0
        const yj = posY[j] ?? 0
        let dx = xi - xj
        let dy = yi - yj
        let dist = Math.hypot(dx, dy)
        if (dist < 0.01) {
          dx = ((i + j) % 2 === 0 ? 1 : -1) * 0.5
          dy = ((i - j) % 2 === 0 ? 1 : -1) * 0.5
          dist = Math.hypot(dx, dy)
        }
        const force = (ideal * ideal) / dist
        const fx = (dx / dist) * force
        const fy = (dy / dist) * force
        dispX[i] = (dispX[i] ?? 0) + fx
        dispY[i] = (dispY[i] ?? 0) + fy
        dispX[j] = (dispX[j] ?? 0) - fx
        dispY[j] = (dispY[j] ?? 0) - fy
      }
    }

    for (const pair of edgePairs) {
      const xs = posX[pair.s] ?? 0
      const ys = posY[pair.s] ?? 0
      const xt = posX[pair.t] ?? 0
      const yt = posY[pair.t] ?? 0
      const dx = xs - xt
      const dy = ys - yt
      const dist = Math.max(1, Math.hypot(dx, dy))
      const weight = pair.kind === 'metric' ? 1.15 : pair.kind === 'link' ? 0.2 : pair.sameGroup ? 0.92 : 0.42
      const force = ((dist * dist) / ideal) * weight
      const fx = (dx / dist) * force
      const fy = (dy / dist) * force
      dispX[pair.s] = (dispX[pair.s] ?? 0) - fx
      dispY[pair.s] = (dispY[pair.s] ?? 0) - fy
      dispX[pair.t] = (dispX[pair.t] ?? 0) + fx
      dispY[pair.t] = (dispY[pair.t] ?? 0) + fy
    }

    for (let i = 0; i < count; i += 1) {
      const node = graph.nodes[i]
      if (!node) continue
      const gId = communities.get(node.id) ?? 0
      const center = centers.get(gId) ?? { x: cx, y: cy }
      const xi = posX[i] ?? 0
      const yi = posY[i] ?? 0
      dispX[i] = (dispX[i] ?? 0) + (center.x - xi) * 0.14 + (cx - xi) * 0.025
      dispY[i] = (dispY[i] ?? 0) + (center.y - yi) * 0.14 + (cy - yi) * 0.025
    }

    const temp = Math.max(2.2, (1 - iter / iterations) * Math.min(width, height) * 0.12)
    for (let i = 0; i < count; i += 1) {
      const dx = dispX[i] ?? 0
      const dy = dispY[i] ?? 0
      const dist = Math.max(0.01, Math.hypot(dx, dy))
      const step = Math.min(dist, temp)
      posX[i] = (posX[i] ?? 0) + (dx / dist) * step
      posY[i] = (posY[i] ?? 0) + (dy / dist) * step
    }
  }

  // Collision avoidance pass for loose, readable spacing
  const minSpacing = 54
  const collisionPasses = count > 180 ? 4 : count > 90 ? 8 : 14
  for (let pass = 0; pass < collisionPasses; pass += 1) {
    for (let i = 0; i < count; i += 1) {
      for (let j = i + 1; j < count; j += 1) {
        const dx = (posX[j] ?? 0) - (posX[i] ?? 0)
        const dy = (posY[j] ?? 0) - (posY[i] ?? 0)
        const dist = Math.hypot(dx, dy)
        if (dist < minSpacing) {
          const safeDist = Math.max(0.1, dist)
          const push = (minSpacing - dist) * 0.5
          const ux = dx / safeDist
          const uy = dy / safeDist
          posX[i] = (posX[i] ?? 0) - ux * push
          posY[i] = (posY[i] ?? 0) - uy * push
          posX[j] = (posX[j] ?? 0) + ux * push
          posY[j] = (posY[j] ?? 0) + uy * push
        }
      }
    }
  }

  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (let i = 0; i < count; i += 1) {
    const x = posX[i] ?? 0
    const y = posY[i] ?? 0
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
  }

  const padX = 92
  const padY = 64
  const spanX = maxX - minX
  const spanY = maxY - minY
  const availW = Math.max(120, width - padX * 2)
  const availH = Math.max(120, height - padY * 2)

  for (let i = 0; i < count; i += 1) {
    const node = graph.nodes[i]
    if (!node) continue
    const nx = spanX > 1 ? padX + (((posX[i] ?? 0) - minX) / spanX) * availW : width / 2
    const ny = spanY > 1 ? padY + (((posY[i] ?? 0) - minY) / spanY) * availH : height / 2
    result.set(node.id, {
      x: Math.round(nx * 100) / 100,
      y: Math.round(ny * 100) / 100,
    })
  }

  return result
}

export function computeLocalGraphLayout(
  subgraph: LocalSubgraphResult,
  width = BASE_WIDTH,
  height = BASE_HEIGHT,
  basePositions?: ReadonlyMap<string, GraphPoint>,
): Map<string, GraphPoint> {
  const result = new Map<string, GraphPoint>()
  const count = subgraph.nodes.length
  if (count === 0) return result
  if (count === 1) {
    const only = subgraph.nodes[0]
    if (only) result.set(only.id, { x: width / 2, y: height / 2 })
    return result
  }
  if (count === 2) {
    const a = subgraph.nodes[0]
    const b = subgraph.nodes[1]
    if (a) result.set(a.id, { x: Math.round(width * 0.36 * 100) / 100, y: Math.round(height * 0.5 * 100) / 100 })
    if (b) result.set(b.id, { x: Math.round(width * 0.64 * 100) / 100, y: Math.round(height * 0.5 * 100) / 100 })
    return result
  }

  const hasAllBase = basePositions !== undefined && subgraph.nodes.every((n) => basePositions.has(n.id))
  const sourceMap = hasAllBase
    ? basePositions
    : computeFullGraphLayout({ nodes: subgraph.nodes, edges: subgraph.edges }, width, height)

  const pts: Array<{ id: string; x: number; y: number }> = []
  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (const node of subgraph.nodes) {
    const p = sourceMap.get(node.id) ?? { x: width / 2, y: height / 2 }
    pts.push({ id: node.id, x: p.x, y: p.y })
    if (p.x < minX) minX = p.x
    if (p.x > maxX) maxX = p.x
    if (p.y < minY) minY = p.y
    if (p.y > maxY) maxY = p.y
  }

  const padX = count <= 5 ? Math.round(width * 0.2) : 104
  const padY = count <= 5 ? Math.round(height * 0.2) : 74
  const availW = Math.max(160, width - padX * 2)
  const availH = Math.max(140, height - padY * 2)
  const spanX = maxX - minX
  const spanY = maxY - minY
  for (const pt of pts) {
    pt.x = spanX > 1 ? padX + ((pt.x - minX) / spanX) * availW : width / 2
    pt.y = spanY > 1 ? padY + ((pt.y - minY) / spanY) * availH : height / 2
  }

  const minSpacing = count > 20 ? 92 : count > 10 ? 82 : 74
  const passes = count > 80 ? 6 : 12
  for (let pass = 0; pass < passes; pass += 1) {
    for (let i = 0; i < pts.length; i += 1) {
      const a = pts[i]
      if (!a) continue
      for (let j = i + 1; j < pts.length; j += 1) {
        const b = pts[j]
        if (!b) continue
        const dx = b.x - a.x
        const dy = b.y - a.y
        const dist = Math.hypot(dx, dy)
        if (dist < minSpacing) {
          const safe = Math.max(0.1, dist)
          const push = (minSpacing - dist) * 0.5
          a.x -= (dx / safe) * push
          a.y -= (dy / safe) * push
          b.x += (dx / safe) * push
          b.y += (dy / safe) * push
        }
      }
    }
  }

  for (const pt of pts) {
    result.set(pt.id, { x: Math.round(pt.x * 100) / 100, y: Math.round(pt.y * 100) / 100 })
  }
  return result
}

function createEl<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag)
  if (className) el.className = className
  if (text !== undefined) el.textContent = text
  return el
}

function createSvgEl<K extends keyof SVGElementTagNameMap>(tag: K, attrs?: Record<string, string>): SVGElementTagNameMap[K] {
  const el = document.createElementNS(SVG_NS, tag)
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      el.setAttribute(key, value)
    }
  }
  return el
}

function nodeRadius(node: GraphNode, degree: number): number {
  if (node.kind === 'metric') return 9.5
  if (node.kind === 'document') return 10.5
  if (node.kind === 'page') return 9
  return Math.min(14, 9 + Math.sqrt(Math.max(0, degree)) * 1.45)
}

export interface LabelBox {
  left: number
  right: number
  top: number
  bottom: number
}

export interface LabelPlacement {
  text: string
  fullTitle: string
  x: number
  y: number
  anchor: 'middle' | 'start' | 'end'
  visible: boolean
  box: LabelBox
}

export interface CoreGraphPartition {
  visibleNodes: GraphNode[]
  visibleEdges: GraphEdge[]
  unlinkedNodes: GraphNode[]
  usedFallbackAllNodes: boolean
}

function nodeKindRank(kind: GraphNodeKind): number {
  if (kind === 'entity') return 0
  if (kind === 'document') return 1
  if (kind === 'page') return 2
  return 3
}

function hashStringUnit(input: string): number {
  let h = 2166136261
  for (let i = 0; i < input.length; i += 1) {
    h ^= input.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return ((h >>> 0) % 10000) / 10000
}

export function formatGraphLabel(title: string, maxUnits = 10): string {
  const clean = title.trim()
  if (!clean) return ''
  let units = 0
  let cut = 0
  for (const ch of clean) {
    const w = ch.charCodeAt(0) > 0x7f ? 1 : 0.58
    if (units + w > maxUnits) {
      return `${clean.slice(0, Math.max(1, cut)).trimEnd()}…`
    }
    units += w
    cut += ch.length
  }
  return clean
}

export function resolveSourcePageTitle(
  pageId: string | null | undefined,
  nodeMap: ReadonlyMap<string, GraphNode>,
): string | null {
  const pid = pageId?.trim()
  if (!pid) return null
  let best: GraphNode | null = null
  let bestScore = Infinity
  for (const node of nodeMap.values()) {
    if (node.page_id !== pid || node.kind === 'metric') continue
    const title = node.title.trim()
    if (!title || title === pid) continue
    const score = node.kind === 'page' ? 0 : node.kind === 'document' ? 1 : 2
    if (score < bestScore || (score === bestScore && best && node.id.localeCompare(best.id) < 0)) {
      best = node
      bestScore = score
    }
  }
  return best ? best.title.trim() : null
}

export function partitionVisibleCoreGraph(
  graph: KnowledgeGraphPayload,
  enabledEdges: EnabledEdgeKinds,
): CoreGraphPartition {
  const visibleEdges = filterGraphEdges(graph.edges, enabledEdges)
  const nodeIds = new Set(graph.nodes.map((n) => n.id))
  const connectedIds = new Set<string>()
  for (const edge of visibleEdges) {
    if (nodeIds.has(edge.source) && nodeIds.has(edge.target)) {
      connectedIds.add(edge.source)
      connectedIds.add(edge.target)
    }
  }
  const connectedNodes = graph.nodes.filter((n) => connectedIds.has(n.id))
  const unlinkedNodes = graph.nodes
    .filter((n) => !connectedIds.has(n.id))
    .sort((a, b) => a.title.localeCompare(b.title, 'zh-Hans-CN') || a.id.localeCompare(b.id))
  if (connectedNodes.length > 0) {
    return { visibleNodes: connectedNodes, visibleEdges, unlinkedNodes, usedFallbackAllNodes: false }
  }
  return {
    visibleNodes: [...graph.nodes],
    visibleEdges,
    unlinkedNodes,
    usedFallbackAllNodes: graph.nodes.length > 0,
  }
}

function layoutConnectedComponent(
  comp: GraphNode[],
  adj: ReadonlyMap<string, ReadonlyMap<string, number>>,
  rawDegrees: ReadonlyMap<string, number>,
): Map<string, { x: number; y: number }> {
  const result = new Map<string, { x: number; y: number }>()
  const n = comp.length
  if (n === 0) return result
  const first = comp[0]
  if (n === 1 && first) {
    result.set(first.id, { x: 0, y: 0 })
    return result
  }
  const second = comp[1]
  if (n === 2 && first && second) {
    result.set(first.id, { x: -68, y: 0 })
    result.set(second.id, { x: 68, y: 0 })
    return result
  }

  const depthMap = new Map<string, number>()
  if (first) {
    depthMap.set(first.id, 0)
    const queue: string[] = [first.id]
    for (let q = 0; q < queue.length; q += 1) {
      const cur = queue[q]
      if (!cur) continue
      const curDepth = depthMap.get(cur) ?? 0
      const nbrs = adj.get(cur)
      if (!nbrs) continue
      for (const nextId of nbrs.keys()) {
        if (!depthMap.has(nextId)) {
          depthMap.set(nextId, curDepth + 1)
          queue.push(nextId)
        }
      }
    }
  }

  const ordered = [...comp].sort((a, b) => {
    const da = depthMap.get(a.id) ?? 99
    const db = depthMap.get(b.id) ?? 99
    if (da !== db) return da - db
    const degDiff = (adj.get(b.id)?.size ?? 0) - (adj.get(a.id)?.size ?? 0)
    if (degDiff !== 0) return degDiff
    return a.id.localeCompare(b.id)
  })

  const golden = Math.PI * (3 - Math.sqrt(5))
  const idealLen = Math.max(118, Math.min(176, 102 + Math.sqrt(n) * 12))
  const minSepBase = 84
  const idxMap = new Map<string, number>()
  const pts = ordered.map((node, i) => {
    idxMap.set(node.id, i)
    const deg = adj.get(node.id)?.size ?? 0
    const r = nodeRadius(node, rawDegrees.get(node.id) ?? deg)
    const ring = i === 0 ? 18 : idealLen * 0.56 * Math.sqrt(i + 0.5)
    const theta = i * golden + hashStringUnit(node.id) * 0.25
    return {
      id: node.id,
      x: Math.cos(theta) * ring * 1.24,
      y: Math.sin(theta) * ring * 0.9,
      dx: 0,
      dy: 0,
      r,
      deg: Math.max(1, deg),
    }
  })

  const edges: Array<{ u: number; v: number; w: number }> = []
  for (let i = 0; i < pts.length; i += 1) {
    const a = pts[i]
    if (!a) continue
    const nbrs = adj.get(a.id)
    if (!nbrs) continue
    for (const [targetId, weight] of nbrs.entries()) {
      const j = idxMap.get(targetId)
      if (j !== undefined && j > i) {
        edges.push({ u: i, v: j, w: weight })
      }
    }
  }

  const iterations = n <= 60 ? 150 : 96
  for (let iter = 0; iter < iterations; iter += 1) {
    for (const p of pts) {
      p.dx = 0
      p.dy = 0
    }
    for (let i = 0; i < pts.length; i += 1) {
      const a = pts[i]
      if (!a) continue
      for (let j = i + 1; j < pts.length; j += 1) {
        const b = pts[j]
        if (!b) continue
        let vx = a.x - b.x
        let vy = a.y - b.y
        let distSq = vx * vx + vy * vy
        if (distSq < 0.01) {
          const ang = (((i * 31 + j * 17) % 360) * Math.PI) / 180
          vx = Math.cos(ang)
          vy = Math.sin(ang)
          distSq = 1
        }
        const dist = Math.sqrt(distSq)
        const ux = vx / dist
        const uy = vy / dist
        const minDist = Math.max(minSepBase, a.r + b.r + 62)
        const repel = (idealLen * idealLen * 0.72) / Math.max(distSq, 620)
        const soft = dist < minDist * 1.35 ? ((minDist * 1.35 - dist) / (minDist * 1.35)) * 18 : 0
        const f = Math.min(48, repel + soft)
        a.dx += ux * f * 1.08
        a.dy += uy * f * 0.94
        b.dx -= ux * f * 1.08
        b.dy -= uy * f * 0.94
      }
    }

    for (const e of edges) {
      const a = pts[e.u]
      const b = pts[e.v]
      if (!a || !b) continue
      const vx = b.x - a.x
      const vy = b.y - a.y
      const dist = Math.max(1, Math.sqrt(vx * vx + vy * vy))
      const ux = vx / dist
      const uy = vy / dist
      const maxDeg = Math.max(a.deg, b.deg)
      const minDeg = Math.min(a.deg, b.deg)
      const targetLen =
        minDeg === 1 ? idealLen * 0.9 : idealLen * (1 + 0.04 * Math.min(8, Math.max(0, maxDeg - 2)))
      const degFactor = 1 / Math.pow(minDeg, 0.42)
      const multFactor = 1 + Math.min(2, e.w - 1) * 0.12
      const pull = Math.max(-28, Math.min(36, (dist - targetLen) * 0.068 * degFactor * multFactor))
      a.dx += ux * pull
      a.dy += uy * pull
      b.dx -= ux * pull
      b.dy -= uy * pull
    }

    const maxStep = 2.5 + idealLen * 0.36 * Math.pow(1 - iter / iterations, 1.35)
    for (const p of pts) {
      p.dx -= p.x * 0.006
      p.dy -= p.y * 0.008
      const disp = Math.sqrt(p.dx * p.dx + p.dy * p.dy)
      if (disp > 0.001) {
        const step = Math.min(disp, maxStep)
        p.x += (p.dx / disp) * step
        p.y += (p.dy / disp) * step
      }
    }

    if (iter % 2 === 1) {
      for (let i = 0; i < pts.length; i += 1) {
        const a = pts[i]
        if (!a) continue
        for (let j = i + 1; j < pts.length; j += 1) {
          const b = pts[j]
          if (!b) continue
          const vx = a.x - b.x
          const vy = a.y - b.y
          const dist = Math.sqrt(vx * vx + vy * vy)
          const minDist = Math.max(minSepBase, a.r + b.r + 62)
          if (dist < minDist) {
            const ang = dist > 0.01 ? Math.atan2(vy, vx) : (((i * 31 + j * 17) % 360) * Math.PI) / 180
            const push = (minDist - dist) * 0.52
            a.x += Math.cos(ang) * push
            a.y += Math.sin(ang) * push
            b.x -= Math.cos(ang) * push
            b.y -= Math.sin(ang) * push
          }
        }
      }
    }
  }

  for (let pass = 0; pass < 32; pass += 1) {
    let moved = false
    for (let i = 0; i < pts.length; i += 1) {
      const a = pts[i]
      if (!a) continue
      for (let j = i + 1; j < pts.length; j += 1) {
        const b = pts[j]
        if (!b) continue
        const vx = a.x - b.x
        const vy = a.y - b.y
        const dist = Math.sqrt(vx * vx + vy * vy)
        const minDist = Math.max(minSepBase, a.r + b.r + 62)
        if (dist < minDist) {
          const ang = dist > 0.01 ? Math.atan2(vy, vx) : (((i * 31 + j * 17) % 360) * Math.PI) / 180
          const push = (minDist - dist) * 0.52 + 0.25
          a.x += Math.cos(ang) * push
          a.y += Math.sin(ang) * push
          b.x -= Math.cos(ang) * push
          b.y -= Math.sin(ang) * push
          moved = true
        }
      }
    }
    if (!moved) break
  }

  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (const p of pts) {
    if (p.x < minX) minX = p.x
    if (p.x > maxX) maxX = p.x
    if (p.y < minY) minY = p.y
    if (p.y > maxY) maxY = p.y
  }
  const cx = (minX + maxX) / 2
  const cy = (minY + maxY) / 2
  for (const p of pts) {
    result.set(p.id, { x: p.x - cx, y: p.y - cy })
  }
  return result
}

export function computeVisibleGraphLayout(
  graph: KnowledgeGraphPayload,
  width = BASE_WIDTH,
  height = BASE_HEIGHT,
): Map<string, { x: number; y: number }> {
  const out = new Map<string, { x: number; y: number }>()
  if (graph.nodes.length === 0) return out
  const solo = graph.nodes[0]
  if (graph.nodes.length === 1 && solo) {
    out.set(solo.id, { x: width / 2, y: height / 2 })
    return out
  }

  const nodeMap = new Map(graph.nodes.map((n) => [n.id, n]))
  const adj = new Map<string, Map<string, number>>()
  const rawDegrees = new Map<string, number>()
  for (const n of graph.nodes) {
    adj.set(n.id, new Map())
    rawDegrees.set(n.id, 0)
  }
  for (const e of graph.edges) {
    if (e.source === e.target || !nodeMap.has(e.source) || !nodeMap.has(e.target)) continue
    const sa = adj.get(e.source)
    const ta = adj.get(e.target)
    if (sa && ta) {
      sa.set(e.target, (sa.get(e.target) ?? 0) + 1)
      ta.set(e.source, (ta.get(e.source) ?? 0) + 1)
      rawDegrees.set(e.source, (rawDegrees.get(e.source) ?? 0) + 1)
      rawDegrees.set(e.target, (rawDegrees.get(e.target) ?? 0) + 1)
    }
  }

  const sortedSeeds = [...graph.nodes].sort((a, b) => {
    const degDiff = (adj.get(b.id)?.size ?? 0) - (adj.get(a.id)?.size ?? 0)
    if (degDiff !== 0) return degDiff
    const kindDiff = nodeKindRank(a.kind) - nodeKindRank(b.kind)
    if (kindDiff !== 0) return kindDiff
    return a.id.localeCompare(b.id)
  })

  const visited = new Set<string>()
  const multiComponents: GraphNode[][] = []
  const singletons: GraphNode[] = []
  for (const seed of sortedSeeds) {
    if (visited.has(seed.id)) continue
    const comp: GraphNode[] = []
    const queue: GraphNode[] = [seed]
    visited.add(seed.id)
    for (let q = 0; q < queue.length; q += 1) {
      const cur = queue[q]
      if (!cur) continue
      comp.push(cur)
      const nbrs = adj.get(cur.id)
      if (!nbrs) continue
      for (const nextId of nbrs.keys()) {
        if (!visited.has(nextId)) {
          visited.add(nextId)
          const nextNode = nodeMap.get(nextId)
          if (nextNode) queue.push(nextNode)
        }
      }
    }
    if (comp.length >= 2) {
      comp.sort((a, b) => {
        const degDiff = (adj.get(b.id)?.size ?? 0) - (adj.get(a.id)?.size ?? 0)
        if (degDiff !== 0) return degDiff
        return a.id.localeCompare(b.id)
      })
      multiComponents.push(comp)
    } else if (comp[0]) {
      singletons.push(comp[0])
    }
  }

  multiComponents.sort((a, b) => b.length - a.length || (a[0]?.id ?? '').localeCompare(b[0]?.id ?? ''))
  singletons.sort(
    (a, b) => nodeKindRank(a.kind) - nodeKindRank(b.kind) || a.title.localeCompare(b.title, 'zh-Hans-CN'),
  )

  const placedBoxes: LabelBox[] = []
  const compGap = 92
  const golden = Math.PI * (3 - Math.sqrt(5))

  for (let c = 0; c < multiComponents.length; c += 1) {
    const comp = multiComponents[c]
    if (!comp) continue
    const local = layoutConnectedComponent(comp, adj, rawDegrees)
    let minX = Infinity
    let maxX = -Infinity
    let minY = Infinity
    let maxY = -Infinity
    for (const pt of local.values()) {
      if (pt.x < minX) minX = pt.x
      if (pt.x > maxX) maxX = pt.x
      if (pt.y < minY) minY = pt.y
      if (pt.y > maxY) maxY = pt.y
    }
    const hw = (maxX - minX) / 2 + compGap / 2
    const hh = (maxY - minY) / 2 + compGap / 2
    let ox = 0
    let oy = 0
    if (c > 0) {
      let found = false
      for (let rad = 140; rad <= 2600 && !found; rad += 44) {
        for (let step = 0; step < 24; step += 1) {
          const ang = (step / 24) * Math.PI * 2 + c * 0.4
          const tx = Math.cos(ang) * rad * 1.24
          const ty = Math.sin(ang) * rad * 0.9
          const cand: LabelBox = { left: tx - hw, right: tx + hw, top: ty - hh, bottom: ty + hh }
          const hit = placedBoxes.some(
            (b) => !(cand.right <= b.left || b.right <= cand.left || cand.bottom <= b.top || b.bottom <= cand.top),
          )
          if (!hit) {
            ox = tx
            oy = ty
            found = true
            break
          }
        }
      }
    }
    placedBoxes.push({ left: ox - hw, right: ox + hw, top: oy - hh, bottom: oy + hh })
    for (const [id, pt] of local.entries()) {
      out.set(id, { x: pt.x + ox, y: pt.y + oy })
    }
  }

  if (singletons.length > 0) {
    if (multiComponents.length === 0) {
      const spacing = singletons.length <= 24 ? 98 : singletons.length <= 70 ? 90 : 86
      const pts = singletons.map((node, i) => {
        const rad = spacing * 0.68 * Math.sqrt(i + 0.65)
        const theta = i * golden
        return { id: node.id, x: Math.cos(theta) * rad * 1.24, y: Math.sin(theta) * rad * 0.88 }
      })
      for (let pass = 0; pass < 16; pass += 1) {
        let moved = false
        for (let i = 0; i < pts.length; i += 1) {
          const a = pts[i]
          if (!a) continue
          for (let j = i + 1; j < pts.length; j += 1) {
            const b = pts[j]
            if (!b) continue
            const vx = a.x - b.x
            const vy = a.y - b.y
            const dist = Math.sqrt(vx * vx + vy * vy)
            if (dist < 82) {
              const ang = dist > 0.01 ? Math.atan2(vy, vx) : i * golden
              const push = (82 - dist) * 0.52 + 0.2
              a.x += Math.cos(ang) * push
              a.y += Math.sin(ang) * push
              b.x -= Math.cos(ang) * push
              b.y -= Math.sin(ang) * push
              moved = true
            }
          }
        }
        if (!moved) break
      }
      for (const p of pts) out.set(p.id, { x: p.x, y: p.y })
    } else {
      let maxRx = 160
      let maxRy = 120
      for (const pt of out.values()) {
        if (Math.abs(pt.x) > maxRx) maxRx = Math.abs(pt.x)
        if (Math.abs(pt.y) > maxRy) maxRy = Math.abs(pt.y)
      }
      let placed = 0
      let ring = 0
      while (placed < singletons.length) {
        const rx = maxRx + 104 + ring * 88
        const ry = maxRy + 92 + ring * 76
        const perim = Math.PI * (3 * (rx + ry) - Math.sqrt((3 * rx + ry) * (rx + 3 * ry)))
        const cap = Math.max(8, Math.floor(perim / 92))
        const count = Math.min(cap, singletons.length - placed)
        for (let k = 0; k < count; k += 1) {
          const node = singletons[placed + k]
          if (!node) continue
          const ang = (k / count) * Math.PI * 2 + ring * 0.37
          out.set(node.id, { x: Math.cos(ang) * rx, y: Math.sin(ang) * ry })
        }
        placed += count
        ring += 1
      }
    }
  }

  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (const pt of out.values()) {
    if (pt.x < minX) minX = pt.x
    if (pt.x > maxX) maxX = pt.x
    if (pt.y < minY) minY = pt.y
    if (pt.y > maxY) maxY = pt.y
  }
  const shiftX = width / 2 - (minX + maxX) / 2
  const shiftY = height / 2 - (minY + maxY) / 2
  for (const pt of out.values()) {
    pt.x += shiftX
    pt.y += shiftY
  }
  return out
}

function estimateLabelWidth(text: string): number {
  let w = 0
  for (const ch of text) {
    w += ch.charCodeAt(0) > 0x7f ? 13.2 : 8
  }
  return w + 10
}

function buildLabelBox(
  cx: number,
  cy: number,
  dx: number,
  dy: number,
  anchor: 'middle' | 'start' | 'end',
  width: number,
): LabelBox {
  const ax = cx + dx
  const ay = cy + dy
  const left = anchor === 'middle' ? ax - width / 2 : anchor === 'start' ? ax - 2 : ax - width - 2
  const right = anchor === 'middle' ? ax + width / 2 : anchor === 'start' ? ax + width + 2 : ax + 2
  return { left, right, top: ay - 13.5, bottom: ay + 4.5 }
}

function labelBoxesOverlap(a: LabelBox, b: LabelBox, padX = 5, padY = 4): boolean {
  return !(a.right + padX <= b.left || b.right + padX <= a.left || a.bottom + padY <= b.top || b.bottom + padY <= a.top)
}

function labelBoxHitsCircle(box: LabelBox, cx: number, cy: number, radius: number): boolean {
  const nx = Math.max(box.left, Math.min(cx, box.right))
  const ny = Math.max(box.top, Math.min(cy, box.bottom))
  const dx = cx - nx
  const dy = cy - ny
  return dx * dx + dy * dy < radius * radius
}

export function computeLabelPlacements(options: {
  nodes: GraphNode[]
  positions: ReadonlyMap<string, { x: number; y: number }>
  degrees: ReadonlyMap<string, number>
  mode: 'full' | 'local'
  selectedId: string | null
  neighborIds: ReadonlySet<string>
  localFocusId: string | null | undefined
  overviewLabelIds: ReadonlySet<string>
}): Map<string, LabelPlacement> {
  const { nodes, positions, degrees, mode, selectedId, neighborIds, localFocusId, overviewLabelIds } = options
  const result = new Map<string, LabelPlacement>()
  const circles: Array<{ x: number; y: number; r: number }> = []
  for (const node of nodes) {
    const pt = positions.get(node.id)
    if (!pt) continue
    circles.push({ x: pt.x, y: pt.y, r: nodeRadius(node, degrees.get(node.id) ?? 0) })
  }

  const hasSelection = selectedId !== null && positions.has(selectedId)
  const tierOf = (node: GraphNode): number => {
    if (node.id === selectedId || (mode === 'local' && node.id === localFocusId)) return 4
    if (neighborIds.has(node.id)) return 3
    if (overviewLabelIds.has(node.id)) return 2
    return node.kind !== 'metric' ? 1 : 0
  }

  const ordered = [...nodes].sort((a, b) => {
    const tDiff = tierOf(b) - tierOf(a)
    if (tDiff !== 0) return tDiff
    const degDiff = (degrees.get(b.id) ?? 0) - (degrees.get(a.id) ?? 0)
    if (degDiff !== 0) return degDiff
    return a.id.localeCompare(b.id)
  })

  const placedBoxes: LabelBox[] = []
  for (const node of ordered) {
    const pt = positions.get(node.id)
    if (!pt) continue
    const deg = degrees.get(node.id) ?? 0
    const r = nodeRadius(node, deg)
    const tier = tierOf(node)
    const eligible = mode === 'local' || !hasSelection || tier >= 3
    const primaryUnits = tier >= 4 ? 14 : tier === 3 ? 12 : 10
    const fallbackUnits = tier >= 4 ? 9 : tier === 3 ? 8 : 7
    const defaultText = formatGraphLabel(node.title, primaryUnits)
    const defaultBox = buildLabelBox(pt.x, pt.y, 0, r + 18, 'middle', estimateLabelWidth(defaultText))

    if (!eligible) {
      result.set(node.id, {
        text: defaultText,
        fullTitle: node.title,
        x: 0,
        y: r + 18,
        anchor: 'middle',
        visible: false,
        box: defaultBox,
      })
      continue
    }

    const candidates: Array<{ dx: number; dy: number; anchor: 'middle' | 'start' | 'end' }> = [
      { dx: 0, dy: r + 18, anchor: 'middle' },
      { dx: 0, dy: -(r + 10), anchor: 'middle' },
      { dx: r + 11, dy: 4, anchor: 'start' },
      { dx: -(r + 11), dy: 4, anchor: 'end' },
      { dx: r + 9, dy: r + 15, anchor: 'start' },
      { dx: -(r + 9), dy: r + 15, anchor: 'end' },
      { dx: r + 9, dy: -(r + 8), anchor: 'start' },
      { dx: -(r + 9), dy: -(r + 8), anchor: 'end' },
    ]
    if (tier >= 4) {
      candidates.push(
        { dx: 0, dy: r + 28, anchor: 'middle' },
        { dx: 0, dy: -(r + 22), anchor: 'middle' },
      )
    }

    let chosen: LabelPlacement | null = null
    for (const maxUnits of [primaryUnits, fallbackUnits]) {
      const text = formatGraphLabel(node.title, maxUnits)
      const w = estimateLabelWidth(text)
      for (const cand of candidates) {
        const box = buildLabelBox(pt.x, pt.y, cand.dx, cand.dy, cand.anchor, w)
        if (placedBoxes.some((b) => labelBoxesOverlap(box, b, 5, 4))) continue
        if (circles.some((c) => labelBoxHitsCircle(box, c.x, c.y, c.r + 4))) continue
        chosen = {
          text,
          fullTitle: node.title,
          x: cand.dx,
          y: cand.dy,
          anchor: cand.anchor,
          visible: true,
          box,
        }
        placedBoxes.push(box)
        break
      }
      if (chosen) break
    }

    result.set(
      node.id,
      chosen ?? {
        text: defaultText,
        fullTitle: node.title,
        x: 0,
        y: r + 18,
        anchor: 'middle',
        visible: false,
        box: defaultBox,
      },
    )
  }

  return result
}

export function createKnowledgeGraphView(options: KnowledgeGraphViewOptions): KnowledgeGraphController {
  const { container, onOpenPage, onOpenPageDialog, onOpenCitation, onStateChange } = options
  const pageTitleMap = buildPageTitleMap(options.pageLabels)
  const runId = options.runId?.trim() ?? ''
  const graph = applyPageLabelsToGraph(normalizeKnowledgeGraph(options.graph), options.pageLabels)
  const watermarkUrl = options.watermarkUrl ?? '/assets/wiki.png'
  const sourceDisplayMap = buildSourceDocumentDisplayMap(graph.nodes)
  const getNodeDisplayTitle = (node: GraphNode): string =>
    sourceDisplayMap.get(node.id)?.displayName ?? node.title
  const canOpenKnowledgePage = Boolean(onOpenPageDialog || onOpenPage)
  const openKnowledgePage = (pageId: string, anchor?: string): void => {
    // 优先通过弹窗阅读知识页，关闭弹窗后保持图谱画布不丢失
    if (onOpenPageDialog && !anchor) {
      void onOpenPageDialog(pageId)
      return
    }
    if (onOpenPage) {
      void onOpenPage(pageId, anchor)
      return
    }
    if (onOpenPageDialog) {
      void onOpenPageDialog(pageId)
    }
  }

  const initialSnapshot = options.initialSnapshot
  const graphNodeMap = new Map(graph.nodes.map((n) => [n.id, n]))
  const graphEdgeIdSet = new Set(graph.edges.map((e) => e.id))

  let state: GraphViewState
  if (initialSnapshot) {
    const snapState = initialSnapshot.state
    const validSelectedId =
      snapState.selectedId && graphNodeMap.has(snapState.selectedId) ? snapState.selectedId : null
    const validFocusId =
      snapState.focusId && graphNodeMap.has(snapState.focusId) ? snapState.focusId : null
    const validSelectedEdgeId =
      snapState.selectedEdgeId && graphEdgeIdSet.has(snapState.selectedEdgeId)
        ? snapState.selectedEdgeId
        : null
    state = {
      mode: snapState.mode === 'local' && validFocusId ? 'local' : 'full',
      hops: snapState.hops,
      selectedId: validSelectedId,
      selectedEdgeId: validSelectedEdgeId,
      focusId: validFocusId,
      searchQuery: snapState.searchQuery,
      enabledEdges: { ...snapState.enabledEdges },
    }
  } else {
    state = createInitialGraphState(options.initialState)
    const hasExplicitSelection =
      options.initialState !== undefined &&
      ('selectedId' in options.initialState || 'selectedEdgeId' in options.initialState)
    if (!hasExplicitSelection && state.mode === 'full' && !state.selectedId && !state.selectedEdgeId) {
      const defaultFocusId = selectDefaultFocalNodeId(graph, state.enabledEdges)
      if (defaultFocusId) {
        state = { ...state, selectedId: defaultFocusId }
      }
    }
  }
  const fullPositions = computeFullGraphLayout(graph, BASE_WIDTH, BASE_HEIGHT)
  const overviewLabelIds = selectOverviewLabelIds(graph)
  const citationSnippetCache = new Map<string, FormattedCitationSnippet | null>()
  let citationRequestSeq = 0
  let activeCitationAbort: AbortController | null = null
  let basePositionSnapshot = new Map<string, { x: number; y: number }>()
  let lastSnapshotSource: object | null = null

  let cachedFullLayoutKey = ''
  let cachedFullPositions = fullPositions
  let pendingFullRefit = false
  let suppressNextRefit = Boolean(initialSnapshot)
  let hasManualTransformOrRestore = Boolean(initialSnapshot)
  let currentUnlinkedIds = new Set<string>()
  let lastUnlinkedSig = ''
  let activePositions = fullPositions
  let viewTransform: GraphViewTransform = initialSnapshot
    ? { ...initialSnapshot.viewTransform }
    : { x: 0, y: 0, scale: 1 }
  let savedFullTransform: GraphViewTransform | null = initialSnapshot?.savedFullTransform
    ? { ...initialSnapshot.savedFullTransform }
    : null
  let savedFullEnabledEdges: EnabledEdgeKinds | null = initialSnapshot?.savedFullEnabledEdges
    ? { ...initialSnapshot.savedFullEnabledEdges }
    : null
  let hasTemporaryLocalFilter = initialSnapshot?.hasTemporaryLocalFilter ?? false
  let temporaryLocalNotice: string | null = initialSnapshot?.temporaryLocalNotice ?? null
  let manualStatusNotice: string | null = initialSnapshot?.manualStatusNotice ?? null
  let searchHighlightedIndex = -1
  let isPanning = false
  let panPointerId: number | null = null
  let panStart = { x: 0, y: 0, tx: 0, ty: 0 }
  let didDragPan = false

  container.innerHTML = ''
  const root = createEl('div', 'kg-root')

  // Toolbar
  const toolbar = createEl('div', 'kg-toolbar')
  const leftGroup = createEl('div', 'kg-toolbar-group')
  const modeSegment = createEl('div', 'kg-segmented')
  modeSegment.setAttribute('role', 'tablist')
  modeSegment.setAttribute('aria-label', '图谱视图切换')

  const fullModeBtn = createEl('button', 'kg-seg-btn', '全库云图')
  fullModeBtn.type = 'button'
  const localModeBtn = createEl('button', 'kg-seg-btn', '局部关系')
  localModeBtn.type = 'button'
  modeSegment.append(fullModeBtn, localModeBtn)

  const hopSegment = createEl('div', 'kg-segmented')
  hopSegment.setAttribute('aria-label', '局部关系层数')
  const hop1Btn = createEl('button', 'kg-seg-btn', '一层')
  hop1Btn.type = 'button'
  const hop2Btn = createEl('button', 'kg-seg-btn', '两层')
  hop2Btn.type = 'button'
  hopSegment.append(hop1Btn, hop2Btn)

  const focusChip = createEl('span', 'kg-focus-chip')
  const focusChipText = createEl('span', 'kg-focus-chip-text')
  focusChip.append(focusChipText)

  leftGroup.append(modeSegment, hopSegment, focusChip)

  // Search box
  const searchWrap = createEl('div', 'kg-search-wrap')
  const searchInput = createEl('input', 'kg-search-input')
  searchInput.type = 'search'
  searchInput.placeholder = '搜索实体、指标、制度或页面…'
  searchInput.setAttribute('aria-label', '搜索图谱节点')
  if (state.searchQuery) searchInput.value = state.searchQuery
  const searchClearBtn = createEl('button', 'kg-search-clear', '×')
  searchClearBtn.type = 'button'
  searchClearBtn.title = '清空搜索'
  searchClearBtn.hidden = true
  const searchDropdown = createEl('div', 'kg-search-results')
  searchDropdown.hidden = true
  searchWrap.append(searchInput, searchClearBtn, searchDropdown)

  // Relation filters
  const filtersWrap = createEl('div', 'kg-filters')
  filtersWrap.setAttribute('role', 'group')
  filtersWrap.setAttribute('aria-label', '关系类型筛选')
  const filterButtons = new Map<GraphEdgeKind, HTMLButtonElement>()
  const filterKinds: GraphEdgeKind[] = getAvailableFilterEdgeKinds(graph)
  for (const kind of filterKinds) {
    const btn = createEl('button', 'kg-filter-pill is-on')
    btn.type = 'button'
    btn.setAttribute('aria-pressed', 'true')
    const swatch = createEl('span', `kg-line-swatch kg-line-swatch--${kind}`)
    const label = createEl('span', '', EDGE_KIND_LABELS[kind])
    btn.append(swatch, label)
    btn.addEventListener('click', () => {
      state = toggleEdgeKindState(state, kind)
      if (state.mode === 'local' && state.hops === 2) { renderAll(true); return }
      renderAll(false)
    })
    filterButtons.set(kind, btn)
    filtersWrap.append(btn)
  }

  toolbar.append(leftGroup, searchWrap, filtersWrap)

  // Stage: Canvas + Right Detail Panel
  const stage = createEl('div', 'kg-stage')
  const canvasWrap = createEl('div', 'kg-canvas-wrap')
  canvasWrap.tabIndex = 0
  canvasWrap.setAttribute('aria-label', '知识图谱画布，可使用方向键平移，加减号缩放，0 适应画布')

  // Centered Watermark (cropped white border via circular overflow + scale + multiply)
  const watermarkBox = createEl('div', 'kg-watermark')
  watermarkBox.setAttribute('aria-hidden', 'true')
  const watermarkImg = createEl('img', 'kg-watermark-img')
  watermarkImg.src = watermarkUrl
  watermarkImg.alt = ''
  watermarkImg.decoding = 'async'
  watermarkImg.addEventListener('error', () => {
    watermarkBox.hidden = true
  })
  watermarkBox.append(watermarkImg)

  const statusBanner = createEl('div', 'kg-status-banner')
  statusBanner.hidden = true

  // SVG
  const svg = createSvgEl('svg', {
    class: 'kg-svg',
    role: 'img',
    'aria-label': '知识图谱网络',
  })

  const defs = createSvgEl('defs')
  const markerSpecs: Array<{ id: string; color: string }> = [
    { id: 'kg-arrow-relation', color: '#bfb8aa' },
    { id: 'kg-arrow-source', color: '#16816e' },
    { id: 'kg-arrow-metric', color: '#c89a95' },
    { id: 'kg-arrow-link', color: '#aaa499' },
    { id: 'kg-arrow-active', color: '#c65e31' },
  ]
  for (const spec of markerSpecs) {
    const marker = createSvgEl('marker', {
      id: spec.id,
      viewBox: '0 0 10 10',
      refX: '8.5',
      refY: '5',
      markerWidth: '5.5',
      markerHeight: '5.5',
      orient: 'auto-start-reverse',
    })
    const path = createSvgEl('path', {
      d: 'M 1 1.5 L 9 5 L 1 8.5 z',
      fill: spec.color,
    })
    marker.append(path)
    defs.append(marker)
  }
  svg.append(defs)

  const viewportGroup = createSvgEl('g', { class: 'kg-viewport' })
  const edgesLayer = createSvgEl('g', { class: 'kg-edges' })
  const nodesLayer = createSvgEl('g', { class: 'kg-nodes' })
  viewportGroup.append(edgesLayer, nodesLayer)
  svg.append(viewportGroup)

  // Legend
  const legend = createEl('div', 'kg-legend')
  const legendItems: Array<{ dotClass: string; label: string }> = [
    { dotClass: 'kg-dot kg-dot--entity', label: '实体' },
    { dotClass: 'kg-dot kg-dot--metric', label: '指标' },
    { dotClass: 'kg-dot kg-dot--document', label: '制度' },
  ]
  if (graph.nodes.some((n) => n.kind === 'page')) {
    legendItems.push({ dotClass: 'kg-dot kg-dot--page', label: '知识页' })
  }
  legendItems.push({ dotClass: 'kg-dot kg-dot--active', label: '选中/直连' })
  for (const item of legendItems) {
    const span = createEl('span', 'kg-legend-item')
    span.append(createEl('span', item.dotClass), createEl('span', '', item.label))
    legend.append(span)
  }

  // Canvas Zoom & Pan Controls
  const controls = createEl('div', 'kg-controls')
  const panRow = createEl('div', 'kg-ctrl-row')
  const panLeftBtn = createEl('button', 'kg-ctrl-btn', '←')
  const panUpBtn = createEl('button', 'kg-ctrl-btn', '↑')
  const panDownBtn = createEl('button', 'kg-ctrl-btn', '↓')
  const panRightBtn = createEl('button', 'kg-ctrl-btn', '→')
  panLeftBtn.type = 'button'
  panUpBtn.type = 'button'
  panDownBtn.type = 'button'
  panRightBtn.type = 'button'
  panLeftBtn.title = '向左平移'
  panUpBtn.title = '向上平移'
  panDownBtn.title = '向下平移'
  panRightBtn.title = '向右平移'
  panLeftBtn.setAttribute('aria-label', '向左平移')
  panUpBtn.setAttribute('aria-label', '向上平移')
  panDownBtn.setAttribute('aria-label', '向下平移')
  panRightBtn.setAttribute('aria-label', '向右平移')
  panRow.append(panLeftBtn, panUpBtn, panDownBtn, panRightBtn)

  const zoomRow = createEl('div', 'kg-ctrl-row')
  const zoomOutBtn = createEl('button', 'kg-ctrl-btn', '−')
  const zoomReadout = createEl('span', 'kg-zoom-readout', '100%')
  const zoomInBtn = createEl('button', 'kg-ctrl-btn', '+')
  const fitBtn = createEl('button', 'kg-ctrl-btn', '适应')
  zoomOutBtn.type = 'button'
  zoomInBtn.type = 'button'
  fitBtn.type = 'button'
  zoomOutBtn.title = '缩小'
  zoomInBtn.title = '放大'
  fitBtn.title = '适应画布'
  zoomOutBtn.setAttribute('aria-label', '缩小图谱')
  zoomInBtn.setAttribute('aria-label', '放大图谱')
  fitBtn.setAttribute('aria-label', '适应画布')
  zoomRow.append(zoomOutBtn, zoomReadout, zoomInBtn, fitBtn)
  controls.append(panRow, zoomRow)

  const emptyOverlay = createEl('div', 'kg-empty-overlay')
  emptyOverlay.hidden = true

  watermarkBox.hidden = false
  watermarkBox.classList.add('kg-watermark-visible')
  canvasWrap.classList.add('kg-canvas-stage')
  canvasWrap.append(watermarkBox, statusBanner, svg, legend, controls, emptyOverlay)

  function captureFullModeSnapshotIfNeeded(): void {
    if (state.mode === 'full') {
      savedFullTransform = { ...viewTransform }
      if (!savedFullEnabledEdges) {
        savedFullEnabledEdges = { ...state.enabledEdges }
      }
    }
  }

  const unlinkedWrap = createEl('div', 'kg-unlinked-wrap')
  const unlinkedSelect = document.createElement('select')
  unlinkedSelect.className = 'kg-unlinked-select'
  unlinkedSelect.setAttribute('aria-label', '未连线节点清单')
  unlinkedSelect.title = '选择未连线节点进入一层局部关系查看'
  unlinkedSelect.addEventListener('change', () => {
    const pickedId = unlinkedSelect.value
    if (!pickedId) return
    manualStatusNotice = null
    // 离开全库云图前记录原位置缩放与原关系筛选，返回全库时完整恢复
    captureFullModeSnapshotIfNeeded()
    if (!savedFullEnabledEdges) {
      savedFullEnabledEdges = { ...state.enabledEdges }
    }
    const baseFilters = savedFullEnabledEdges
    const { enabledEdges, hasDirectEdges, temporarilyEnabledKinds } =
      computeTemporaryUnlinkedEdgeFilter(graph, pickedId, baseFilters)
    hasTemporaryLocalFilter = true
    temporaryLocalNotice = temporarilyEnabledKinds.includes('link')
      ? '已临时展开直接关联（灰色虚线为知识页链接，返回全库恢复原筛选）'
      : !hasDirectEdges
        ? '该节点暂无直接连线，可在右侧查看详情与原文依据'
        : temporarilyEnabledKinds.length > 0
          ? '已临时展开直接关联（返回全库恢复原筛选）'
          : null
    state = enterLocalModeState(
      { ...state, enabledEdges, selectedEdgeId: null },
      graph,
      1,
      pickedId,
    )
    renderAll(true)
  })
  unlinkedWrap.append(unlinkedSelect)
  unlinkedWrap.hidden = true
  toolbar.append(unlinkedWrap)

  function syncUnlinkedSelect(unlinkedNodes: GraphNode[]): void {
    unlinkedWrap.hidden = unlinkedNodes.length === 0
    const sig = unlinkedNodes.map((n) => n.id).join('\0')
    if (sig !== lastUnlinkedSig) {
      lastUnlinkedSig = sig
      unlinkedSelect.innerHTML = ''
      const placeholder = document.createElement('option')
      placeholder.value = ''
      placeholder.textContent = `未连线节点 (${unlinkedNodes.length})`
      unlinkedSelect.append(placeholder)
      for (const node of unlinkedNodes) {
        const opt = document.createElement('option')
        opt.value = node.id
        opt.textContent = `${getNodeDisplayTitle(node)}（${NODE_KIND_LABELS[node.kind]}）`
        unlinkedSelect.append(opt)
      }
    }
    const activeUnlinkedId =
      state.selectedId && currentUnlinkedIds.has(state.selectedId)
        ? state.selectedId
        : state.mode === 'local' && state.focusId && currentUnlinkedIds.has(state.focusId)
          ? state.focusId
          : ''
    unlinkedSelect.value = activeUnlinkedId
  }

  function restoreFullViewMode(): void {
    manualStatusNotice = null
    temporaryLocalNotice = null
    if (hasTemporaryLocalFilter && savedFullEnabledEdges) {
      const restoredEdges = { ...savedFullEnabledEdges }
      const keepSelectedEdge = state.selectedEdgeId
        ? graph.edges.some(
            (e) => e.id === state.selectedEdgeId && restoredEdges[e.kind],
          )
        : false
      state = returnToFullModeState({
        ...state,
        enabledEdges: restoredEdges,
        selectedEdgeId: keepSelectedEdge ? state.selectedEdgeId : null,
      })
    } else {
      state = returnToFullModeState(state)
    }
    hasTemporaryLocalFilter = false
    savedFullEnabledEdges = null
    hasManualTransformOrRestore = true
    renderAll(false, true)
    savedFullTransform = null
  }

  // Opaque Right Detail Panel
  const detailPanel = createEl('aside', 'kg-detail')
  detailPanel.hidden = true
  detailPanel.setAttribute('aria-label', '节点详情面板')

  stage.append(canvasWrap, detailPanel)
  root.append(toolbar, stage)
  container.append(root)

  function getCanvasSize(): { width: number; height: number } {
    const rect = canvasWrap.getBoundingClientRect()
    return {
      width: rect.width > 80 ? rect.width : BASE_WIDTH,
      height: rect.height > 80 ? rect.height : BASE_HEIGHT,
    }
  }

  let focusFitIds: string[] = []

  const denseGenericEdgeLabeled = new WeakSet<object>()
  function isDenseLocal2Mode(): boolean {
    return state.mode === 'local' && state.hops === 2 && activePositions.size > 24
  }
  function allowDenseEdgeLabel(
    boxes: object,
    label: string,
    isMerged: boolean,
    isActive: boolean,
  ): boolean {
    if (!isDenseLocal2Mode()) return true
    const trimmed = label.trim()
    const isGeneric = trimmed === '页面关联' || trimmed === '关联页面' || trimmed === 'Page Link'
    if (!isGeneric || isMerged) return true
    if (!isActive || denseGenericEdgeLabeled.has(boxes)) return false
    denseGenericEdgeLabeled.add(boxes)
    return true
  }

  function applyTransform(): void {
    viewportGroup.setAttribute(
      'transform',
      `translate(${viewTransform.x.toFixed(2)}, ${viewTransform.y.toFixed(2)}) scale(${viewTransform.scale.toFixed(4)})`,
    )
    // 全库与局部统一按当前缩放自适应补偿字号，避免全库缩小时文字过小不可读
    const minScaleFloor = isDenseLocal2Mode() ? 0.3 : 0.36
    const invScale = 1 / Math.max(minScaleFloor, Math.min(1.5, viewTransform.scale))
    viewportGroup.style.setProperty('--kg-inv-scale', invScale.toFixed(4))
    zoomReadout.textContent = `${Math.round(viewTransform.scale * 100)}%`
    const denseLocal2 = isDenseLocal2Mode()
    viewportGroup.setAttribute('data-kg-dense-local', denseLocal2 ? '1' : '0')
    const wrapRect = canvasWrap.getBoundingClientRect()
    if (wrapRect.width <= 0 || wrapRect.height <= 0) {
      for (const el of Array.from(viewportGroup.querySelectorAll('.is-collided'))) {
        el.classList.remove('is-collided')
      }
      return
    }

    type Box = { left: number; top: number; right: number; bottom: number }
    const obstacleRects: Box[] = []
    for (const obsEl of [legend, controls, statusBanner]) {
      if (obsEl.hidden) continue
      const r = obsEl.getBoundingClientRect()
      if (r.width <= 0 || r.height <= 0) continue
      obstacleRects.push({
        left: r.left - 6,
        top: r.top - 6,
        right: r.right + 6,
        bottom: r.bottom + 6,
      })
    }

    const nodeShapeBoxes: Array<{ nodeId: string; box: Box }> = []
    const nodeEntries: Array<{
      nodeId: string
      label: SVGTextElement
      box: Box
      priority: number
      order: number
      hidden: boolean
    }> = []
    let order = 0
    for (const nodeEl of Array.from(canvasWrap.querySelectorAll<SVGGElement>('.kg-node'))) {
      const nodeId = nodeEl.getAttribute('data-node-id') ?? ''
      const shape = nodeEl.querySelector<Element>('.kg-node-shape')
      if (shape && !nodeEl.classList.contains('is-dimmed')) {
        const sr = shape.getBoundingClientRect()
        if (sr.width > 0 && sr.height > 0) {
          nodeShapeBoxes.push({
            nodeId,
            box: { left: sr.left - 2, top: sr.top - 2, right: sr.right + 2, bottom: sr.bottom + 2 },
          })
        }
      }
      const label = nodeEl.querySelector<SVGTextElement>('.kg-node-label')
      if (!label || label.classList.contains('is-hidden')) continue
      // 先重置碰撞态再读取真实包围盒，确保缩放或平移后可及时恢复显示
      label.classList.remove('is-collided')
      const r = label.getBoundingClientRect()
      if (r.width <= 0 || r.height <= 0) continue
      const isFocus = nodeEl.querySelector('.kg-node-focus-orbit') !== null
      const isSelected = nodeEl.classList.contains('is-selected')
      const isEdgeEndpoint = nodeEl.classList.contains('is-edge-endpoint')
      const isNeighbor = nodeEl.classList.contains('is-neighbor')
      const isDimmed = nodeEl.classList.contains('is-dimmed')
      const priority =
        isFocus || isSelected || isEdgeEndpoint
          ? 0
          : isNeighbor
            ? 2
            : isDimmed
              ? 5
              : 4
      nodeEntries.push({
        nodeId,
        label,
        box: { left: r.left, top: r.top, right: r.right, bottom: r.bottom },
        priority,
        order: order++,
        hidden: false,
      })
    }

    const edgeEntries: Array<{
      target: Element
      box: Box
      priority: number
      order: number
      hidden: boolean
    }> = []
    let edgeOrder = 0
    for (const textEl of Array.from(viewportGroup.querySelectorAll<SVGTextElement>('text:not(.kg-node-label)'))) {
      if (textEl.classList.contains('is-hidden')) continue
      if (!(textEl.textContent?.trim() ?? '')) continue
      const parent: Element | null = textEl.parentElement
      const target: Element =
        parent &&
        parent !== viewportGroup &&
        parent.tagName.toLowerCase() === 'g' &&
        !parent.classList.contains('kg-node') &&
        parent.children.length <= 2 &&
        parent.querySelector('rect') !== null &&
        parent.querySelectorAll('text').length === 1
          ? parent
          : textEl
      target.classList.remove('is-collided')
      const r = target.getBoundingClientRect()
      if (r.width <= 0 || r.height <= 0) continue
      const isSelectedEdgeLabel = textEl.classList.contains('is-selected-edge')
      const isMergedRel = textEl.getAttribute('data-merged-relation') === '1'
      const isActiveEdge = textEl.classList.contains('is-active')
      const priority = isSelectedEdgeLabel ? 0 : isMergedRel ? 1 : isActiveEdge ? 3 : 5
      edgeEntries.push({
        target,
        box: { left: r.left, top: r.top, right: r.right, bottom: r.bottom },
        priority,
        order: edgeOrder++,
        hidden: false,
      })
    }

    const intersects = (a: Box, b: Box, pad: number): boolean =>
      a.left - pad < b.right &&
      a.right + pad > b.left &&
      a.top - pad < b.bottom &&
      a.bottom + pad > b.top
    const placedBoxes: Box[] = []
    const fits = (box: Box, ownerNodeId?: string | undefined, checkShapes = true): boolean => {
      if (
        box.right <= wrapRect.left + 2 ||
        box.left >= wrapRect.right - 2 ||
        box.bottom <= wrapRect.top + 2 ||
        box.top >= wrapRect.bottom - 2
      ) {
        return false
      }
      for (const obs of obstacleRects) {
        if (intersects(box, obs, 0)) return false
      }
      for (const placed of placedBoxes) {
        if (intersects(box, placed, 3)) return false
      }
      if (checkShapes) {
        for (const ns of nodeShapeBoxes) {
          if (ownerNodeId && ns.nodeId === ownerNodeId) continue
          if (intersects(box, ns.box, 1)) return false
        }
      }
      return true
    }

    // 优先级顺序：0 焦点/选中/关系端点 -> 1 业务线双向计数 -> 2 直连邻居 -> 3 激活边标签 -> 4 常规节点 -> 5 次要标签
    type CollisionTask =
      | { kind: 'node'; entry: (typeof nodeEntries)[number] }
      | { kind: 'edge'; entry: (typeof edgeEntries)[number] }
    const tasks: CollisionTask[] = [
      ...nodeEntries.map((entry): CollisionTask => ({ kind: 'node', entry })),
      ...edgeEntries.map((entry): CollisionTask => ({ kind: 'edge', entry })),
    ]
    tasks.sort((a, b) => a.entry.priority - b.entry.priority || a.entry.order - b.entry.order)

    for (const task of tasks) {
      const checkShapes = task.entry.priority >= 2
      const ownerId = task.kind === 'node' ? task.entry.nodeId : undefined
      if (fits(task.entry.box, ownerId, checkShapes)) {
        placedBoxes.push(task.entry.box)
      } else {
        task.entry.hidden = true
      }
    }
    for (const entry of nodeEntries) {
      entry.label.classList.toggle('is-collided', entry.hidden)
    }
    for (const entry of edgeEntries) {
      entry.target.classList.toggle('is-collided', entry.hidden)
    }
  }

  function fitToView(): void {
    const useFocusFit =
      state.mode === 'full' &&
      Boolean(state.selectedId) &&
      focusFitIds.length > 1 &&
      focusFitIds[0] === state.selectedId
    const points = useFocusFit
      ? focusFitIds.map((id) => activePositions.get(id)).filter((pt): pt is NonNullable<typeof pt> => Boolean(pt))
      : Array.from(activePositions.values())
    const { width, height } = getCanvasSize()
    if (points.length === 0) {
      viewTransform = { x: 0, y: 0, scale: 1 }
      applyTransform()
      return
    }
    let minX = Infinity
    let maxX = -Infinity
    let minY = Infinity
    let maxY = -Infinity
    for (const pt of points) {
      if (pt.x < minX) minX = pt.x
      if (pt.x > maxX) maxX = pt.x
      if (pt.y < minY) minY = pt.y
      if (pt.y > maxY) maxY = pt.y
    }
    // 为底部图例与缩放控件及顶部提示留出安全边距，避免初始居中即被遮挡或裁切
    const topSafe = statusBanner.hidden ? 18 : 44
    const bottomSafe = 58
    const usableH = Math.max(140, height - topSafe - bottomSafe)
    let scale: number
    if (useFocusFit) {
      const rawW = Math.max(140, maxX - minX)
      const rawH = Math.max(120, maxY - minY)
      const targetW = Math.min(width * 0.68, Math.max(220, width - 200))
      const targetH = Math.max(160, usableH - 72)
      scale = Math.max(0.45, Math.min(1.65, Math.min(targetW / rawW, targetH / rawH)))
    } else {
      const padX = 84
      const padY = 64
      const spanX = Math.max(180, maxX - minX + padX * 2)
      const spanY = Math.max(160, maxY - minY + padY * 2)
      const baseScale = Math.max(0.32, Math.min(1.38, Math.min(width / spanX, usableH / spanY)))
      const safeW = Math.max(160, width - 120)
      const safeH = Math.max(120, usableH - 68)
      const safeScale = Math.min(safeW / Math.max(1, maxX - minX), safeH / Math.max(1, maxY - minY))
      scale = state.mode === 'local' ? Math.max(0.18, Math.min(baseScale, safeScale)) : baseScale
    }
    const cx = (minX + maxX) / 2
    const cy = (minY + maxY) / 2
    const centerY = topSafe + usableH / 2
    viewTransform = {
      scale,
      x: width / 2 - cx * scale,
      y: centerY - cy * scale,
    }
    applyTransform()
  }

  function zoomAt(factor: number, clientX?: number, clientY?: number): void {
    hasManualTransformOrRestore = true
    const { width, height } = getCanvasSize()
    const rect = canvasWrap.getBoundingClientRect()
    const anchorX = clientX !== undefined ? clientX - rect.left : width / 2
    const anchorY = clientY !== undefined ? clientY - rect.top : height / 2
    const nextScale = Math.max(0.35, Math.min(3.2, viewTransform.scale * factor))
    const ratio = nextScale / viewTransform.scale
    viewTransform = {
      scale: nextScale,
      x: anchorX - (anchorX - viewTransform.x) * ratio,
      y: anchorY - (anchorY - viewTransform.y) * ratio,
    }
    applyTransform()
  }

  function panBy(dx: number, dy: number): void {
    hasManualTransformOrRestore = true
    viewTransform = {
      ...viewTransform,
      x: viewTransform.x + dx,
      y: viewTransform.y + dy,
    }
    applyTransform()
  }

  function panNodeIntoViewIfNeeded(nodeId: string): void {
    const pt = activePositions.get(nodeId)
    if (!pt) return
    const { width, height } = getCanvasSize()
    const sx = pt.x * viewTransform.scale + viewTransform.x
    const sy = pt.y * viewTransform.scale + viewTransform.y
    const margin = 64
    if (sx < margin || sx > width - margin || sy < margin || sy > height - margin) {
      viewTransform = {
        ...viewTransform,
        x: width / 2 - pt.x * viewTransform.scale,
        y: height / 2 - pt.y * viewTransform.scale,
      }
      applyTransform()
    }
  }

  function renderSearchDropdown(): void {
    const q = state.searchQuery.trim()
    searchClearBtn.hidden = q.length === 0
    if (!q) {
      searchDropdown.hidden = true
      searchDropdown.innerHTML = ''
      searchHighlightedIndex = -1
      return
    }

    const matches = searchGraphNodes(graph, q)
    searchDropdown.innerHTML = ''
    searchDropdown.hidden = false
    if (matches.length === 0) {
      searchHighlightedIndex = -1
      searchDropdown.append(createEl('div', 'kg-search-empty', `未找到包含“${q}”的节点`))
      return
    }

    const topMatches = matches.slice(0, 12)
    if (searchHighlightedIndex >= topMatches.length) searchHighlightedIndex = 0
    topMatches.forEach((node, idx) => {
      const item = createEl('button', `kg-search-item${idx === searchHighlightedIndex ? ' is-highlighted' : ''}`)
      item.type = 'button'
      const main = createEl('span', 'kg-search-item-main')
      const displayTitle = getNodeDisplayTitle(node)
      const titleSpan = createEl('span', 'kg-search-item-title', displayTitle)
      titleSpan.title = node.title
      main.append(createEl('span', `kg-dot kg-dot--${node.kind}`), titleSpan)
      const kindTag = createEl(
        'span',
        'kg-search-item-kind',
        node.metric ? formatMetricValue(node.metric) : NODE_KIND_LABELS[node.kind],
      )
      item.append(main, kindTag)
      item.addEventListener('click', () => {
        chooseSearchMatch(node.id)
      })
      searchDropdown.append(item)
    })
  }

  function chooseSearchMatch(nodeId: string): void {
    searchDropdown.hidden = true
    searchHighlightedIndex = -1
    if (state.mode === 'local') {
      state = enterLocalModeState(state, graph, state.hops, nodeId)
      renderAll(true)
    } else {
      state = selectNodeState(state, nodeId)
      renderAll(false)
      panNodeIntoViewIfNeeded(nodeId)
    }
  }

  function renderDetailPanel(): void {
    const citationRenderSeq = ++citationRequestSeq
    activeCitationAbort?.abort()
    activeCitationAbort = null

    detailPanel.innerHTML = ''

    const syncControlsPlacement = (): void => {
      const controlsEl = root.querySelector('.kg-controls')
      root.classList.toggle(
        'kg-controls-in-stage',
        Boolean(controlsEl && detailPanel.parentElement && controlsEl.parentElement === detailPanel.parentElement),
      )
    }

    const formatEdgeMeta = (edge: GraphEdge, fallback: string): string => {
      const parts: string[] = []
      if (edge.label) parts.push(edge.label)
      if (edge.qualifier) parts.push(edge.qualifier)
      if (edge.valid_from || edge.valid_to) {
        if (edge.valid_from) parts.push(`生效：${edge.valid_from}`)
        if (edge.valid_to) parts.push(edge.valid_to.toLowerCase() === 'open' ? '未设截止' : `截止：${edge.valid_to}`)
      } else if (edge.effective) {
        parts.push(`生效：${edge.effective}`)
      }
      if (parts.length === 0) parts.push(fallback)
      else parts.push(fallback)
      return parts.join(' · ')
    }

    const renderCitationExcerptAsync = (
      containerEl: HTMLElement,
      citationId: string,
      guardMatch: () => boolean,
    ): void => {
      const renderExcerptInto = (box: HTMLElement, snippet: FormattedCitationSnippet): void => {
        box.classList.remove('is-loading')
        box.textContent = ''
        if (snippet.lineLabel) {
          const lineEl = createEl('div', 'kg-citation-line')
          lineEl.textContent = snippet.lineLabel
          box.append(lineEl)
        }
        const textEl = createEl('p', 'kg-citation-text')
        textEl.textContent = snippet.excerpt
        box.append(textEl)
      }

      if (citationSnippetCache.has(citationId)) {
        const cached = citationSnippetCache.get(citationId) ?? null
        if (cached) {
          const excerptBox = createEl('div', 'kg-citation-excerpt')
          renderExcerptInto(excerptBox, cached)
          containerEl.append(excerptBox)
        }
        return
      }
      if (!runId || typeof fetch !== 'function') return

      const excerptBox = createEl('div', 'kg-citation-excerpt is-loading')
      excerptBox.textContent = '正在读取原文依据…'
      containerEl.append(excerptBox)

      const abortCtrl = new AbortController()
      activeCitationAbort = abortCtrl

      void fetch(buildCitationSnippetUrl(runId, citationId), { signal: abortCtrl.signal })
        .then(async (resp) => {
          if (
            citationRenderSeq !== citationRequestSeq ||
            abortCtrl.signal.aborted ||
            !excerptBox.isConnected ||
            !guardMatch()
          ) {
            return
          }
          if (!resp.ok) {
            citationSnippetCache.set(citationId, null)
            excerptBox.remove()
            return
          }
          let payload: unknown = null
          try {
            payload = await resp.json()
          } catch {
            payload = null
          }
          if (
            citationRenderSeq !== citationRequestSeq ||
            abortCtrl.signal.aborted ||
            !excerptBox.isConnected ||
            !guardMatch()
          ) {
            return
          }
          const formatted = formatCitationSnippet(payload)
          citationSnippetCache.set(citationId, formatted)
          if (!formatted) {
            excerptBox.remove()
            return
          }
          renderExcerptInto(excerptBox, formatted)
        })
        .catch(() => {
          if (citationRenderSeq !== citationRequestSeq || !excerptBox.isConnected) return
          excerptBox.remove()
        })
    }

    // 关系详情视图：支持列表跳转定位及画布点选连线，展示源→关系→目标、同向多条明细及各自引证
    if (state.selectedEdgeId) {
      const relDetail = buildRelationDetailModel(graph, state.selectedEdgeId)
      if (!relDetail) {
        detailPanel.hidden = true
        root.classList.remove('has-detail')
        return
      }
      detailPanel.hidden = false
      root.classList.add('has-detail')
      syncControlsPlacement()

      const { focusEdge, sourceNode, targetNode, sameDirectionEdges, reverseDirectionEdges } = relDetail
      const sourceDisplay = getNodeDisplayTitle(sourceNode)
      const targetDisplay = getNodeDisplayTitle(targetNode)
      const header = createEl('div', 'kg-detail-header')
      const headLeft = createEl('div', 'kg-detail-head-left')
      const badge = createEl('span', 'kg-kind-badge')
      badge.append(
        createEl('span', `kg-line-swatch kg-line-swatch--${focusEdge.kind}`),
        createEl('span', '', EDGE_KIND_LABELS[focusEdge.kind]),
      )
      const titleText = `${sourceDisplay} → ${targetDisplay}`
      const title = createEl('h2', 'kg-detail-title', titleText)
      title.title = `${sourceNode.title} → ${targetNode.title}`
      headLeft.append(badge, title)
      const closeBtn = createEl('button', 'kg-close-btn', '×')
      closeBtn.type = 'button'
      closeBtn.title = '关闭关系详情'
      closeBtn.setAttribute('aria-label', '关闭当前关系详情')
      closeBtn.addEventListener('click', () => {
        state = selectEdgeState(state, null)
        renderAll(false)
      })
      header.append(headLeft, closeBtn)
      detailPanel.append(header)

      // 顶部快捷操作：查看关系知识页、继续沿端点展开链路、返回全库
      const quickActions = createEl('div', 'kg-detail-actions kg-detail-actions--quick')
      const focusEdgePageId = focusEdge.page_id?.trim() ?? ''
      if (focusEdgePageId && canOpenKnowledgePage) {
        const openPageBtn = createEl('button', 'kg-btn kg-btn--primary', '查看知识页')
        openPageBtn.type = 'button'
        openPageBtn.addEventListener('click', () => {
          openKnowledgePage(focusEdgePageId)
        })
        quickActions.append(openPageBtn)
      }
      const focusSrcBtn = createEl('button', 'kg-btn', '以源节点为中心')
      focusSrcBtn.type = 'button'
      focusSrcBtn.addEventListener('click', () => {
        captureFullModeSnapshotIfNeeded()
        state = enterLocalModeState(state, graph, state.hops, sourceNode.id)
        renderAll(true)
      })
      const focusTgtBtn = createEl('button', 'kg-btn', '以目标节点为中心')
      focusTgtBtn.type = 'button'
      focusTgtBtn.addEventListener('click', () => {
        captureFullModeSnapshotIfNeeded()
        state = enterLocalModeState(state, graph, state.hops, targetNode.id)
        renderAll(true)
      })
      quickActions.append(focusSrcBtn, focusTgtBtn)
      if (state.mode === 'local') {
        const backBtn = createEl('button', 'kg-btn', '返回全库云图')
        backBtn.type = 'button'
        backBtn.addEventListener('click', () => {
          restoreFullViewMode()
        })
        quickActions.append(backBtn)
      }
      detailPanel.append(quickActions)

      // 源 → 关系 → 目标 可点击链路卡
      const chainSec = createEl('div', 'kg-detail-section')
      chainSec.append(createEl('h3', 'kg-detail-section-title', '关系链路'))
      const chainBox = createEl('div', 'kg-relation-chain')
      const makeEndpointBtn = (epNode: GraphNode, roleLabel: string): HTMLButtonElement => {
        const epBtn = createEl('button', 'kg-chain-endpoint')
        epBtn.type = 'button'
        epBtn.title = `点击查看${roleLabel}：${epNode.title}`
        const roleEl = createEl('span', 'kg-chain-role', `${roleLabel} · ${NODE_KIND_LABELS[epNode.kind]}`)
        const nameEl = createEl('span', 'kg-chain-name', getNodeDisplayTitle(epNode))
        epBtn.append(roleEl, nameEl)
        epBtn.addEventListener('click', () => {
          state = selectNodeState(state, epNode.id)
          renderAll(false)
          panNodeIntoViewIfNeeded(epNode.id)
        })
        return epBtn
      }
      const relMid = createEl('div', 'kg-chain-arrow-row')
      relMid.append(
        createEl('span', 'kg-chain-arrow-line', '↓'),
        createEl('span', 'kg-chain-rel-pill', focusEdge.label || EDGE_KIND_LABELS[focusEdge.kind]),
        createEl('span', 'kg-chain-arrow-line', '↓'),
      )
      chainBox.append(makeEndpointBtn(sourceNode, '源节点'), relMid, makeEndpointBtn(targetNode, '目标节点'))
      chainSec.append(chainBox)
      detailPanel.append(chainSec)

      // 同向多条业务关系明细及各自引证
      const listSec = createEl('div', 'kg-detail-section')
      listSec.append(
        createEl(
          'h3',
          'kg-detail-section-title',
          focusEdge.kind === 'relation'
            ? `同向业务关系 (${sameDirectionEdges.length})`
            : '当前连线明细',
        ),
      )
      const cardsWrap = createEl('div', 'kg-relation-cards')
      const requestedEdgeId = focusEdge.id
      for (const edgeItem of sameDirectionEdges) {
        const isCurrent = edgeItem.id === focusEdge.id
        const card = createEl('div', `kg-relation-detail-card${isCurrent ? ' is-focused' : ''}`)
        card.setAttribute('data-edge-id', edgeItem.id)
        const cardTop = createEl('div', 'kg-relation-card-top')
        cardTop.append(createEl('span', 'kg-relation-card-label', edgeItem.label || EDGE_KIND_LABELS[edgeItem.kind]))
        if (isCurrent) {
          cardTop.append(createEl('span', 'kg-relation-focus-tag', '当前定位'))
        }
        card.append(cardTop)

        const metaParts: string[] = []
        if (edgeItem.qualifier) metaParts.push(edgeItem.qualifier)
        if (edgeItem.valid_from || edgeItem.valid_to) {
          if (edgeItem.valid_from) metaParts.push(`生效：${edgeItem.valid_from}`)
          if (edgeItem.valid_to) {
            metaParts.push(edgeItem.valid_to.toLowerCase() === 'open' ? '未设截止' : `截止：${edgeItem.valid_to}`)
          }
        } else if (edgeItem.effective) {
          metaParts.push(`生效：${edgeItem.effective}`)
        }
        if (metaParts.length > 0) {
          card.append(createEl('div', 'kg-relation-card-meta', metaParts.join(' · ')))
        }

        const itemCids =
          edgeItem.kind === 'source'
            ? resolveNodeDocumentCitations(
                isSourceDocumentNode(targetNode) ? sourceNode : targetNode,
                isSourceDocumentNode(targetNode) ? targetNode : sourceNode,
                edgeItem,
              )
            : (edgeItem.citation_ids ?? []).map((cid) => cid.trim()).filter((cid) => cid.length > 0)

        const firstItemCid = itemCids[0]
        if (isCurrent && firstItemCid) {
          renderCitationExcerptAsync(card, firstItemCid, () => state.selectedEdgeId === requestedEdgeId)
        }

        const cardActions = createEl('div', 'kg-rel-cites')
        const itemPageId = edgeItem.page_id?.trim() ?? ''
        if (itemPageId && canOpenKnowledgePage) {
          const pgBtn = createEl('button', 'kg-cite-chip', '查看知识页')
          pgBtn.type = 'button'
          pgBtn.addEventListener('click', () => {
            openKnowledgePage(itemPageId)
          })
          cardActions.append(pgBtn)
        }
        if (itemCids.length > 0 && onOpenCitation) {
          itemCids.forEach((cid, idx) => {
            const citeBtn = createEl(
              'button',
              'kg-cite-chip',
              itemCids.length > 1 ? `查看原文 #${idx + 1}` : '查看原文',
            )
            citeBtn.type = 'button'
            citeBtn.title = cid
            citeBtn.addEventListener('click', () => {
              void onOpenCitation(cid)
            })
            cardActions.append(citeBtn)
          })
        }
        if (cardActions.childElementCount > 0) {
          card.append(cardActions)
        } else {
          card.append(createEl('div', 'kg-relation-card-empty', '该条关系暂未登记原文引证'))
        }
        cardsWrap.append(card)
      }
      listSec.append(cardsWrap)
      detailPanel.append(listSec)

      // 反向业务关系（便于继续点击双向链路）
      if (reverseDirectionEdges.length > 0) {
        const revSec = createEl('div', 'kg-detail-section')
        revSec.append(createEl('h3', 'kg-detail-section-title', `反向业务关系 (${reverseDirectionEdges.length})`))
        const revList = createEl('div', 'kg-list')
        for (const revEdge of reverseDirectionEdges) {
          const revBtn = createEl('button', 'kg-list-btn')
          revBtn.type = 'button'
          const top = createEl('div', 'kg-list-btn-top')
          top.append(
            createEl('span', '', revEdge.label || '业务关系'),
            createEl('span', 'kg-list-btn-sub', `${targetDisplay} → ${sourceDisplay}`),
          )
          revBtn.append(top)
          revBtn.addEventListener('click', () => {
            state = selectEdgeState(state, revEdge.id)
            renderAll(false)
          })
          revList.append(revBtn)
        }
        revSec.append(revList)
        detailPanel.append(revSec)
      }
      return
    }

    if (!state.selectedId) {
      detailPanel.hidden = true
      root.classList.remove('has-detail')
      return
    }

    const detail = buildNodeDetailModel(graph, state.selectedId, state.enabledEdges)
    if (!detail) {
      detailPanel.hidden = true
      root.classList.remove('has-detail')
      return
    }
    detailPanel.hidden = false
    root.classList.add('has-detail')
    syncControlsPlacement()

    const nodeSourceInfo = sourceDisplayMap.get(detail.node.id)
    const header = createEl('div', 'kg-detail-header')
    const headLeft = createEl('div', 'kg-detail-head-left')
    const badge = createEl('span', 'kg-kind-badge')
    badge.append(createEl('span', `kg-dot kg-dot--${detail.node.kind}`), createEl('span', '', NODE_KIND_LABELS[detail.node.kind]))
    const title = createEl('h2', 'kg-detail-title', nodeSourceInfo?.displayName ?? detail.node.title)
    title.title = detail.node.title
    headLeft.append(badge, title)
    const closeBtn = createEl('button', 'kg-close-btn', '×')
    closeBtn.type = 'button'
    closeBtn.title = '取消选中'
    closeBtn.setAttribute('aria-label', '取消选中当前节点')
    closeBtn.addEventListener('click', () => {
      state = selectNodeState(state, null)
      renderAll(false)
    })
    header.append(headLeft, closeBtn)
    detailPanel.append(header)

    // 来源文档节点保留原文件名可见（去除技术前缀后仍展示原文件名与同名编号）
    if (nodeSourceInfo) {
      const fileSec = createEl('div', 'kg-detail-section')
      fileSec.append(createEl('h3', 'kg-detail-section-title', '来源文件信息'))
      const metaText =
        nodeSourceInfo.duplicateCount > 1 && nodeSourceInfo.docId
          ? `文档编号：${nodeSourceInfo.docId}（共 ${nodeSourceInfo.duplicateCount} 份同名文件）`
          : null
      if (metaText) {
        fileSec.append(createEl('p', 'kg-muted-note', metaText))
      }
      const rawLine = createEl('p', 'kg-source-doc-raw', `原文件名：${nodeSourceInfo.rawName}`)
      rawLine.title = nodeSourceInfo.rawName
      fileSec.append(rawLine)
      detailPanel.append(fileSec)
    }

    // Quick view actions
    const actions = createEl('div', 'kg-detail-actions')
    if (state.mode === 'full') {
      const local1Btn = createEl('button', 'kg-btn kg-btn--primary', '局部一层')
      local1Btn.type = 'button'
      local1Btn.addEventListener('click', () => {
        captureFullModeSnapshotIfNeeded()
        state = enterLocalModeState(state, graph, 1, detail.node.id)
        renderAll(true)
      })
      const local2Btn = createEl('button', 'kg-btn', '局部两层')
      local2Btn.type = 'button'
      local2Btn.addEventListener('click', () => {
        captureFullModeSnapshotIfNeeded()
        state = enterLocalModeState(state, graph, 2, detail.node.id)
        renderAll(true)
      })
      actions.append(local1Btn, local2Btn)
    } else {
      if (state.focusId !== detail.node.id) {
        const recenterBtn = createEl('button', 'kg-btn kg-btn--primary', '以此节点为中心')
        recenterBtn.type = 'button'
        recenterBtn.addEventListener('click', () => {
          state = enterLocalModeState(state, graph, state.hops, detail.node.id)
          renderAll(true)
        })
        actions.append(recenterBtn)
      }
      const backBtn = createEl('button', 'kg-btn', '返回全库云图')
      backBtn.type = 'button'
      backBtn.addEventListener('click', () => {
        restoreFullViewMode()
      })
      actions.append(backBtn)
    }
    detailPanel.append(actions)

    // Node's own metric block（多文档指标严格按节点与文档交集取引证）
    const isMetricNode = detail.node.kind === 'metric' || Boolean(detail.node.metric)
    const metricSources = isMetricNode ? collectMetricDocumentSources(detail.relations, detail.node) : []
    const metricAttributionItems = isMetricNode
      ? detail.relations.filter((item) => isRealMetricAttributionEdge(item.edge))
      : []
    const metricAttributionText =
      metricAttributionItems.length > 0
        ? Array.from(new Set(metricAttributionItems.map((item) => getNodeDisplayTitle(item.neighbor)))).join('、')
        : '暂未明确'
    const appendMetricSourceList = (targetContainer: HTMLElement): void => {
      targetContainer.append(createEl('h3', 'kg-detail-section-title', '文档来源'))
      const list = createEl('div', 'kg-source-docs-list')
      for (const src of metricSources) {
        const srcInfo = sourceDisplayMap.get(src.docNode.id)
        const itemEl = createEl('div', 'kg-source-doc-item')
        const docLabel = srcInfo?.displayName ?? stripTechnicalSourcePrefix(src.docNode.title)
        const docBtn = createEl('button', 'kg-source-doc-link', docLabel)
        docBtn.type = 'button'
        docBtn.title = `原文件名：${src.docNode.title}`
        const firstCid = src.citationIds[0]
        if (firstCid) {
          docBtn.addEventListener('click', () => {
            options.onOpenCitation?.(firstCid)
          })
        } else {
          docBtn.disabled = true
        }
        itemEl.append(docBtn)
        // 去技术前缀后仍保留原文件名可见，同名文档标注文档标识以区分
        if (srcInfo && (srcInfo.rawName !== srcInfo.displayName || srcInfo.duplicateCount > 1)) {
          const rawMeta =
            srcInfo.duplicateCount > 1 && srcInfo.docId
              ? `${srcInfo.docId} · 原文件：${srcInfo.rawName}`
              : `原文件：${srcInfo.rawName}`
          const rawEl = createEl('div', 'kg-source-doc-raw', rawMeta)
          rawEl.title = srcInfo.rawName
          itemEl.append(rawEl)
        }
        if (src.citationIds.length > 0) {
          const citesWrap = createEl('div', 'kg-source-doc-citations')
          for (const cid of src.citationIds) {
            const citeBtn = createEl('button', 'kg-source-citation-btn', cid)
            citeBtn.type = 'button'
            citeBtn.addEventListener('click', () => {
              options.onOpenCitation?.(cid)
            })
            citesWrap.append(citeBtn)
          }
          itemEl.append(citesWrap)
        }
        list.append(itemEl)
      }
      targetContainer.append(list)
    }
    if (isMetricNode && !detail.node.metric) {
      const attrSec = createEl('div', 'kg-detail-section')
      const attrRow = createEl('div', 'kg-metric-attribution')
      attrRow.append(
        createEl('span', 'kg-metric-attribution-label', '指标归属'),
        createEl(
          'span',
          `kg-metric-attribution-value${metricAttributionItems.length > 0 ? ' is-known' : ''}`,
          metricAttributionText,
        ),
      )
      attrSec.append(attrRow)
      detailPanel.append(attrSec)
      if (metricSources.length > 0) {
        const docsSec = createEl('div', 'kg-detail-section')
        appendMetricSourceList(docsSec)
        detailPanel.append(docsSec)
      }
    }
    if (detail.node.metric) {
      const sec = createEl('div', 'kg-detail-section kg-detail-section--metric')
      sec.append(createEl('h3', 'kg-detail-section-title', '指标定义与口径'))
      const card = createEl('div', 'kg-metric-card')
      card.append(createEl('div', 'kg-metric-value', formatMetricValue(detail.node.metric)))
      const attrRow = createEl('div', 'kg-metric-attribution')
      attrRow.append(
        createEl('span', 'kg-metric-attribution-label', '指标归属'),
        createEl(
          'span',
          `kg-metric-attribution-value${metricAttributionItems.length > 0 ? ' is-known' : ''}`,
          metricAttributionText,
        ),
      )
      card.append(attrRow)
      if (metricSources.length > 0) {
        const docsBlock = createEl('div', 'kg-source-docs-block')
        appendMetricSourceList(docsBlock)
        sec.append(docsBlock)
      }
      if (detail.node.metric.period) {
        card.append(createEl('div', 'kg-metric-meta', `适用口径 / 周期：${detail.node.metric.period}`))
      }
      if (detail.node.metric.effective) {
        card.append(createEl('div', 'kg-metric-meta', `生效时间：${detail.node.metric.effective}`))
      }
      if (detail.node.metric.definition) {
        const metricDefText = detail.node.metric.definition.trim()
        if (metricDefText) {
          card.append(createEl('p', 'kg-metric-def', /^(?:口径|定义)\s*[：:]/.test(metricDefText) ? metricDefText : `定义：${metricDefText}`))
        }
      }
      sec.append(card)
      detailPanel.append(sec)
    }

    const appendEdgeEvidenceButtons = (
      row: HTMLElement,
      edge: GraphEdge,
      neighborNode?: GraphNode,
    ): void => {
      // 来源边按节点与文档交集精确取引证，避免多文档指标混用引证
      const cids =
        edge.kind === 'source' && neighborNode
          ? resolveNodeDocumentCitations(
              isSourceDocumentNode(detail.node) ? neighborNode : detail.node,
              isSourceDocumentNode(detail.node) ? detail.node : neighborNode,
              edge,
            )
          : edge.citation_ids
      if (!cids || cids.length === 0 || !onOpenCitation) return
      const citeBox = createEl('div', 'kg-rel-cites')
      cids.forEach((cid, idx) => {
        const citeBtn = createEl('button', 'kg-cite-chip', cids.length > 1 ? `查看原文 #${idx + 1}` : '查看原文')
        citeBtn.type = 'button'
        citeBtn.title = cid
        citeBtn.addEventListener('click', () => {
          void onOpenCitation(cid)
        })
        citeBox.append(citeBtn)
      })
      row.append(citeBox)
    }

    // Linked metrics
    if (detail.linkedMetrics.length > 0 && detail.node.kind !== 'metric') {
      const sec = createEl('div', 'kg-detail-section')
      sec.append(createEl('h3', 'kg-detail-section-title', `关联指标 (${detail.linkedMetrics.length})`))
      const list = createEl('div', 'kg-list')
      for (const item of detail.linkedMetrics) {
        const row = createEl('div', 'kg-rel-row')
        const btn = createEl('button', 'kg-list-btn')
        btn.type = 'button'
        const top = createEl('div', 'kg-list-btn-top')
        const valLabel = item.neighbor.metric
          ? formatMetricValue(item.neighbor.metric)
          : NODE_KIND_LABELS[item.neighbor.kind]
        top.append(
          createEl('span', '', getNodeDisplayTitle(item.neighbor)),
          createEl('span', 'kg-list-btn-sub kg-metric-val', valLabel),
        )
        const subText = formatEdgeMeta(item.edge, item.neighbor.metric?.period ?? EDGE_KIND_LABELS[item.edge.kind])
        btn.append(top, createEl('div', 'kg-list-btn-sub', subText))
        btn.addEventListener('click', () => {
          if (isSourceDocumentNode(detail.node) || detail.node.kind === 'document') {
            const shared = resolveNodeDocumentCitations(item.neighbor, detail.node, item.edge)
            if (shared.length > 0) _coPref.set(graph, { id: item.neighbor.id, c: shared })
            else _coPref.delete(graph)
          }
          state = selectNodeState(state, item.neighbor.id)
          renderAll(false)
        })
        row.append(btn)
        appendEdgeEvidenceButtons(row, item.edge, item.neighbor)
        list.append(row)
      }
      sec.append(list)
      detailPanel.append(sec)
    } else if (detail.node.kind !== 'metric') {
      const coCitedMetrics = findCoCitedMetricNodes(graph, detail.node, 3)
      if (coCitedMetrics.length > 0) {
        const sec = createEl('div', 'kg-detail-section kg-cocited-section')
        sec.append(createEl('h3', 'kg-detail-section-title', `同一引证中的指标 (${coCitedMetrics.length})`))
        sec.append(createEl('p', 'kg-muted-note kg-cocited-hint', '图中暖灰虚线表示同一引证，不表示指标归属或业务关系'))
        const list = createEl('div', 'kg-list')
        for (const item of coCitedMetrics) {
          const row = createEl('div', 'kg-rel-row')
          const btn = createEl('button', 'kg-list-btn')
          btn.type = 'button'
          const top = createEl('div', 'kg-list-btn-top')
          const valLabel = item.metricNode.metric
            ? formatMetricValue(item.metricNode.metric)
            : NODE_KIND_LABELS[item.metricNode.kind]
          top.append(
            createEl('span', '', item.metricNode.title),
            createEl('span', 'kg-list-btn-sub kg-metric-val', valLabel),
          )
          const subText = item.metricNode.metric?.period
            ? `同引证 · ${item.metricNode.metric.period}`
            : '同引证（非归属关系）'
          btn.append(top, createEl('div', 'kg-list-btn-sub', subText))
          btn.addEventListener('click', () => {
            _coPref.set(graph, { id: item.metricNode.id, c: item.sharedCitationIds })
            const sw = _sid(state) !== item.metricNode.id
            state = selectNodeState(state, item.metricNode.id)
            renderAll(sw)
          })
          row.append(btn)
          list.append(row)
        }
        sec.append(list)
        detailPanel.append(sec)
      }
    }

    // Provenance / Source (strictly from node's own page_id & citation_ids)
    const _sn = _sid(state) ? graph.nodes.find((n) => n.id === _sid(state)) ?? null : null
    const _ce = _sn?.kind === 'metric' ? findCoCitedEntityNodes(graph, _sn, 4) : []
    const _h = '图中暖灰虚线表示同一引证，不表示指标归属或业务关系'
    if (_ce.length) {
      const ex = detailPanel.querySelector('.kg-cocited-section')
      if (!ex) {
        const sec = createEl('div', 'kg-detail-section kg-cocited-section'), ls = createEl('div', 'kg-list')
        sec.append(createEl('h3', 'kg-detail-section-title', `同一引证中的实体 (${_ce.length})`), createEl('p', 'kg-muted-note kg-cocited-hint', _h))
        for (const it of _ce) {
          const r = createEl('div', 'kg-rel-row'), b = createEl('button', 'kg-list-btn'), t = createEl('div', 'kg-list-btn-top')
          b.type = 'button'; t.append(createEl('span', '', getNodeDisplayTitle(it.entityNode)), createEl('span', 'kg-list-btn-sub', NODE_KIND_LABELS[it.entityNode.kind]))
          b.append(t, createEl('div', 'kg-list-btn-sub', '同引证（非归属关系）'))
          b.addEventListener('click', () => { _coPref.delete(graph); const sw = _sid(state) !== it.entityNode.id; state = selectNodeState(state, it.entityNode.id); renderAll(sw) })
          r.append(b); ls.append(r)
        }
        sec.append(ls); detailPanel.append(sec)
      } else if (!ex.querySelector('.kg-cocited-hint')) ex.insertBefore(createEl('p', 'kg-muted-note kg-cocited-hint', _h), ex.children[1] ?? null)
    }
    const _sp = _coPref.get(graph), _pi = _sn?.kind === 'metric' ? (_sp?.id === _sn.id && _sp.c.length ? _sp.c : (_ce[0]?.sharedCitationIds ?? [])) : []
    const _hp = _pi.length > 0 && detail.citations.some((c) => _pi.includes(_cid(c)))
    if (_hp && detail.citations.length > 1) (detail.citations as unknown[]).splice(0, detail.citations.length, ...prioritizeCoCitedCitations(detail.citations, _pi))
    const provSec = createEl('div', 'kg-detail-section')
    provSec.append(createEl('h3', 'kg-detail-section-title', '原文依据'))
    if (_hp) provSec.append(createEl('p', 'kg-muted-note kg-cocited-hint', '已优先定位本次共同引证（仅表示同处提及，不表示指标归属）'))
    const hasPage = detail.primaryPageId.length > 0
    const hasCitations = detail.citations.length > 0
    // 优先取经过交集/共引排序后的首个引证，避免忽略当前文档交集
    const primaryCitationId =
      detail.citations.map((id) => id.trim()).find((id) => id.length > 0) ??
      (detail.node.citation_ids ?? []).map((id) => id.trim()).find((id) => id.length > 0) ??
      ''

    if (hasPage || hasCitations) {
      if (hasPage) {
        const mappedTitle = pageTitleMap.get(detail.primaryPageId.trim())
        const sourceTitle = mappedTitle || resolveSourcePageTitle(detail.primaryPageId, graphNodeMap)
        provSec.append(
          createEl('p', 'kg-muted-note', sourceTitle ? `来源知识页：${sourceTitle}` : '来源知识页：已关联知识页'),
        )
      }
      if (primaryCitationId) {
        const requestedNodeId = detail.node.id
        renderCitationExcerptAsync(provSec, primaryCitationId, () => state.selectedId === requestedNodeId)
      }
      const uniqueCitations: string[] = []
      const seenCitations = new Set<string>()
      for (const rawCid of [primaryCitationId, ...detail.citations]) {
        const cid = rawCid.trim()
        if (!cid || seenCitations.has(cid)) continue
        seenCitations.add(cid)
        uniqueCitations.push(cid)
      }
      const firstCitationId = uniqueCitations[0] ?? ''
      const extraCitations = uniqueCitations.slice(1)
      const provActions = createEl('div', 'kg-detail-actions kg-detail-actions--quick')
      if (hasPage && canOpenKnowledgePage) {
        const openPageBtn = createEl('button', 'kg-btn kg-btn--primary', '查看知识页')
        openPageBtn.type = 'button'
        openPageBtn.addEventListener('click', () => {
          openKnowledgePage(detail.primaryPageId)
        })
        provActions.append(openPageBtn)
      }
      if (firstCitationId) {
        const chip = createEl('button', 'kg-btn', '查看原文')
        chip.type = 'button'
        chip.title = firstCitationId
        chip.addEventListener('click', () => {
          if (onOpenCitation) void onOpenCitation(firstCitationId)
          else if (hasPage && canOpenKnowledgePage) openKnowledgePage(detail.primaryPageId, firstCitationId)
        })
        provActions.append(chip)
      }
      if (provActions.childElementCount > 0) {
        provSec.append(provActions)
      }
      if (extraCitations.length > 0) {
        const moreDetails = createEl('details', 'kg-more-citations')
        moreDetails.append(createEl('summary', 'kg-more-citations-summary', `更多引证 (${extraCitations.length})`))
        const moreList = createEl('div', 'kg-detail-actions kg-more-citations-list')
        extraCitations.forEach((cid, idx) => {
          const chip = createEl('button', 'kg-btn kg-btn--compact', `查看原文 #${idx + 2}`)
          chip.type = 'button'
          chip.title = cid
          chip.addEventListener('click', () => {
            if (onOpenCitation) void onOpenCitation(cid)
            else if (hasPage && canOpenKnowledgePage) openKnowledgePage(detail.primaryPageId, cid)
          })
          moreList.append(chip)
        })
        moreDetails.append(moreList)
        provSec.append(moreDetails)
      }
    } else {
      provSec.append(createEl('p', 'kg-muted-note', '当前节点暂无登记出处。'))
    }
    detailPanel.append(provSec)

    // Direct relations (each row carries only its own edge evidence)
    const relSec = createEl('div', 'kg-detail-section')
    const isUnlinkedMetric =
      detail.node.kind === 'metric' && detail.relations.length === 0 && detail.hiddenEdgeCount === 0
    relSec.append(
      createEl(
        'h3',
        'kg-detail-section-title',
        isUnlinkedMetric ? '关联说明' : `直接关系 (${detail.relations.length})`,
      ),
    )
    if (detail.relations.length === 0) {
      const msg = isUnlinkedMetric
        ? hasPage || hasCitations
          ? '该指标暂无图谱连线，可在上方查看关联知识页与原文来源。'
          : '该指标暂无图谱连线。'
        : detail.hiddenEdgeCount > 0
          ? `当前筛选条件下无可见关系（另有 ${detail.hiddenEdgeCount} 条已被关系筛选隐藏）。`
          : '当前节点暂无直接关系。'
      relSec.append(createEl('p', 'kg-muted-note', msg))
    } else {
      const list = createEl('div', 'kg-list')
      for (const item of detail.relations) {
        const row = createEl('div', 'kg-rel-row')
        const btn = createEl('button', 'kg-list-btn')
        btn.type = 'button'
        const top = createEl('div', 'kg-list-btn-top')
        const neighborDisplay = getNodeDisplayTitle(item.neighbor)
        top.append(
          createEl('span', '', `${item.direction === 'out' ? '→ ' : '← '}${neighborDisplay}`),
          createEl('span', 'kg-list-btn-sub', EDGE_KIND_LABELS[item.edge.kind]),
        )
        btn.append(top, createEl('div', 'kg-list-btn-sub', formatEdgeMeta(item.edge, NODE_KIND_LABELS[item.neighbor.kind])))
        btn.addEventListener('click', () => {
          if (item.neighbor.kind === 'metric' && (isSourceDocumentNode(detail.node) || detail.node.kind === 'document')) {
            const shared = resolveNodeDocumentCitations(item.neighbor, detail.node, item.edge)
            if (shared.length > 0) _coPref.set(graph, { id: item.neighbor.id, c: shared })
            else _coPref.delete(graph)
          }
          state = selectNodeState(state, item.neighbor.id)
          renderAll(false)
        })
        row.append(btn)
        if (item.edge.kind === 'relation') {
          const relInspectRow = createEl('div', 'kg-rel-cites')
          const inspectBtn = createEl('button', 'kg-cite-chip', '查看关系详情')
          inspectBtn.type = 'button'
          inspectBtn.addEventListener('click', () => {
            state = selectEdgeState(state, item.edge.id)
            renderAll(false)
          })
          relInspectRow.append(inspectBtn)
          const edgeCids = item.edge.citation_ids ?? []
          if (edgeCids.length > 0 && onOpenCitation) {
            edgeCids.forEach((cid, idx) => {
              const citeBtn = createEl(
                'button',
                'kg-cite-chip',
                edgeCids.length > 1 ? `查看原文 #${idx + 1}` : '查看原文',
              )
              citeBtn.type = 'button'
              citeBtn.title = cid
              citeBtn.addEventListener('click', () => {
                void onOpenCitation(cid)
              })
              relInspectRow.append(citeBtn)
            })
          }
          row.append(relInspectRow)
        } else {
          appendEdgeEvidenceButtons(row, item.edge, item.neighbor)
        }
        list.append(row)
      }
      relSec.append(list)
      if (detail.hiddenEdgeCount > 0) {
        const hint = createEl('p', 'kg-muted-note', `另有 ${detail.hiddenEdgeCount} 条关系被当前筛选隐藏。`)
        hint.style.marginTop = '8px'
        relSec.append(hint)
      }
    }
    detailPanel.append(relSec)
  }

  function renderGraphSvg(refit: boolean, restoreFullView = false): void {
    edgesLayer.innerHTML = ''
    nodesLayer.innerHTML = ''

    if (graph.nodes.length === 0) {
      emptyOverlay.hidden = false
      emptyOverlay.innerHTML = ''
      emptyOverlay.append(
        createEl('p', 'kg-empty-title', '暂无知识图谱数据'),
        createEl('p', 'kg-empty-desc', '当前版本尚未生成可展示的实体、指标或制度关系节点。'),
      )
      return
    }
    emptyOverlay.hidden = true

    let visibleNodes: GraphNode[]
    let visibleEdges: GraphEdge[]
    let localFocusId: string | null = null
    let localSub: LocalSubgraphResult | null = null

    if (state.mode === 'local' && state.focusId) {
      localSub = extractLocalSubgraph(graph, state.focusId, state.hops, state.enabledEdges)
      visibleNodes = localSub.nodes
      visibleEdges = localSub.edges
      localFocusId = localSub.focusId
      activePositions = computeLocalGraphLayout(localSub, BASE_WIDTH, BASE_HEIGHT, fullPositions)
      if (isDenseLocal2Mode() && activePositions.size > 1) {
        let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity
        for (const pos of activePositions.values()) {
          if (pos.x < minX) minX = pos.x
          if (pos.x > maxX) maxX = pos.x
          if (pos.y < minY) minY = pos.y
          if (pos.y > maxY) maxY = pos.y
        }
        const spanX = maxX - minX
        const spanY = maxY - minY
        if (spanX > 1 && spanY > 1) {
          const svgRect = viewportGroup.closest('svg')?.getBoundingClientRect()
          const availW = svgRect && svgRect.width > 0 ? svgRect.width : BASE_WIDTH
          const availH = svgRect && svgRect.height > 0 ? svgRect.height : BASE_HEIGHT
          const fitScaleY = Math.max(0.16, Math.min(1.38, availH / Math.max(160, spanY + 176), Math.max(120, availH - 136) / spanY))
          const targetW = Math.max(240, availW - 240)
          const spreadX = Math.min(1.8, Math.max(1, targetW / (fitScaleY * spanX)))
          if (spreadX > 1.02) {
            const cx = (minX + maxX) / 2
            const spreadPositions = new Map(activePositions)
            for (const [id, pos] of activePositions) {
              spreadPositions.set(id, { ...pos, x: cx + (pos.x - cx) * spreadX })
            }
            activePositions = spreadPositions
          }
        }
      }
      if (manualStatusNotice) {
        statusBanner.hidden = false
        statusBanner.textContent = manualStatusNotice
      } else if (temporaryLocalNotice) {
        statusBanner.hidden = false
        statusBanner.textContent = temporaryLocalNotice
      } else if (visibleEdges.length === 0) {
        statusBanner.hidden = false
        statusBanner.textContent = '当前筛选条件下无关联边'
      } else {
        statusBanner.hidden = true
      }
    } else {
      const partition = partitionVisibleCoreGraph(graph, state.enabledEdges)
      visibleNodes = partition.visibleNodes
      visibleEdges = partition.visibleEdges
      currentUnlinkedIds = new Set(partition.unlinkedNodes.map((n) => n.id))
      syncUnlinkedSelect(partition.unlinkedNodes)
      const layoutKey = `${visibleNodes.map((n) => n.id).sort().join('\0')}||${visibleEdges.map((e) => e.id).sort().join('\0')}`
      if (layoutKey !== cachedFullLayoutKey) {
        cachedFullPositions = computeVisibleGraphLayout(
          { nodes: visibleNodes, edges: visibleEdges },
          BASE_WIDTH,
          BASE_HEIGHT,
        )
        cachedFullLayoutKey = layoutKey
        pendingFullRefit = true
      }
      const coCitedAug = augmentFullViewWithCoCited(graph, visibleNodes, visibleEdges, state.selectedId, state.enabledEdges)
      if (coCitedAug.hasCoCitedSelection) {
        visibleNodes = coCitedAug.nodes
        visibleEdges = coCitedAug.edges
      }
      activePositions = cachedFullPositions
      const selectedUnlinked =
        !coCitedAug.hasCoCitedSelection &&
        state.selectedId &&
        currentUnlinkedIds.has(state.selectedId) &&
        !partition.usedFallbackAllNodes
          ? graphNodeMap.get(state.selectedId) ?? null
          : null
      if (manualStatusNotice) {
        statusBanner.hidden = false
        statusBanner.textContent = manualStatusNotice
      } else if (visibleEdges.length === 0 && graph.edges.length > 0) {
        statusBanner.hidden = false
        statusBanner.textContent = '已隐藏全部关系类型，仅显示节点分布'
      } else if (visibleEdges.length === 0 && graph.nodes.length > 0) {
        statusBanner.hidden = false
        statusBanner.textContent = '当前图谱暂无连线关系，仅显示独立节点分布'
      } else if (selectedUnlinked) {
        statusBanner.hidden = false
        statusBanner.textContent = `当前查看未连线节点：${getNodeDisplayTitle(selectedUnlinked)}（右侧显示详情）`
      } else {
        statusBanner.hidden = true
      }
    }
    if (state.mode === 'local') {
      const localPartition = partitionVisibleCoreGraph(graph, state.enabledEdges)
      currentUnlinkedIds = new Set(localPartition.unlinkedNodes.map((n) => n.id))
      syncUnlinkedSelect(localPartition.unlinkedNodes)
    }

    const visibleGraph: KnowledgeGraphPayload = { nodes: visibleNodes, edges: visibleEdges }
    const visibleNodeMap = new Map(visibleNodes.map((n) => [n.id, n]))
    const selectedEdgeObj = state.selectedEdgeId
      ? visibleEdges.find((e) => e.id === state.selectedEdgeId) ?? null
      : null
    const selectedEdgeEndpoints = new Set<string>(
      selectedEdgeObj ? [selectedEdgeObj.source, selectedEdgeObj.target] : [],
    )
    const highlight = computeSelectionHighlight(visibleGraph, state.selectedId, state.enabledEdges)
    if (selectedEdgeObj) {
      highlight.activeNodeIds.add(selectedEdgeObj.source)
      highlight.activeNodeIds.add(selectedEdgeObj.target)
      highlight.activeEdgeIds.add(selectedEdgeObj.id)
      // 若选中业务关系边，同向合并的所有关系边也一并激活高亮
      if (selectedEdgeObj.kind === 'relation') {
        for (const e of visibleEdges) {
          if (e.kind === 'relation' && e.source === selectedEdgeObj.source && e.target === selectedEdgeObj.target) {
            highlight.activeEdgeIds.add(e.id)
          }
        }
      }
    }
    const hasSelection = highlight.selectedId !== null || selectedEdgeObj !== null
    const degrees = computeNodeDegrees(visibleGraph)
    viewportGroup.setAttribute(
      'data-kg-dense',
      visibleNodes.length > 24 && !hasSelection ? '1' : '0',
    )

    if (state.mode === 'full') {
      if (activePositions !== lastSnapshotSource) {
        lastSnapshotSource = activePositions
        basePositionSnapshot = snapshotPositions(activePositions)
      } else if (basePositionSnapshot.size > 0) {
        applyPositionsToCollection(activePositions, basePositionSnapshot)
      }
      let focusBasePositions = basePositionSnapshot
      if (visibleEdges.some(isCoCitedVirtualEdge)) {
        const isolated = snapshotPositions(basePositionSnapshot)
        const anchor = (state.selectedId ? isolated.get(state.selectedId) : undefined) ?? { x: BASE_WIDTH / 2, y: BASE_HEIGHT / 2 }
        const missing = visibleNodes.filter((n) => !isolated.has(n.id))
        missing.forEach((n, i) => {
          const a = (Math.PI * 2 * i) / Math.max(1, missing.length) - Math.PI / 4
          const rad = n.id === state.selectedId ? 0 : 148
          isolated.set(n.id, { x: anchor.x + Math.cos(a) * rad, y: anchor.y + Math.sin(a) * rad })
        })
        activePositions = isolated
        focusBasePositions = snapshotPositions(isolated)
      }
      if (hasSelection && highlight.selectedId && visibleNodeMap.has(highlight.selectedId)) {
        const focusPositions = computeFocusCenteredLayout(
          visibleGraph,
          focusBasePositions,
          highlight.selectedId,
          BASE_WIDTH,
          BASE_HEIGHT,
        )
        applyPositionsToCollection(activePositions, focusPositions)
      }
    }

    // Detect parallel edges between identical node pairs so curves separate cleanly
    const pairTotals = new Map<string, number>()
    const placedEdgeLabelBoxes: Array<{ x1: number; y1: number; x2: number; y2: number }> = []
    const pairSeen = new Map<string, number>()
    const pairLabeled = new Set<string>()
    focusFitIds = []
    if (state.mode === 'full' && hasSelection && highlight.selectedId && visibleNodeMap.has(highlight.selectedId)) {
      const ids = new Set<string>([highlight.selectedId])
      for (const edge of visibleEdges) {
        if (!highlight.activeEdgeIds.has(edge.id)) continue
        if (activePositions.has(edge.source)) ids.add(edge.source)
        if (activePositions.has(edge.target)) ids.add(edge.target)
      }
      if (ids.size > 1) focusFitIds = Array.from(ids)
      const fp = activePositions.get(highlight.selectedId)
      if (fp) {
        placedEdgeLabelBoxes.push(
          { x1: fp.x - 28, y1: fp.y - 28, x2: fp.x + 28, y2: fp.y + 28 },
          { x1: fp.x - 76, y1: fp.y + 18, x2: fp.x + 76, y2: fp.y + 56 },
        )
      }
    }
    const renderEdges = [...buildRenderableEdges(visibleEdges)].sort((a, b) => Number(b.isMergedRelation) - Number(a.isMergedRelation))
    const nodeCircles = Array.from(activePositions.entries()).map(([nodeId, pos]) => {
      const node = visibleNodeMap.get(nodeId)
      return { x: pos.x, y: pos.y, r: (node ? nodeRadius(node, degrees.get(nodeId) ?? 0) : 10) + 5 }
    })
    const directedLabeled = new Set<string>()
    const pairKey = (a: string, b: string): string => JSON.stringify(a < b ? [a, b] : [b, a])
    for (const item of renderEdges) {
      const key = pairKey(item.edge.source, item.edge.target)
      pairTotals.set(key, (pairTotals.get(key) ?? 0) + 1)
    }

    for (const renderItem of renderEdges) {
      const edge = renderItem.edge
      const p1 = activePositions.get(edge.source)
      const p2 = activePositions.get(edge.target)
      if (!p1 || !p2) continue

      const isActive =
        hasSelection && renderItem.memberEdgeIds.some((id) => highlight.activeEdgeIds.has(id))
      const isLocalSecondary = state.mode === 'local' && !isActive
      const isDimmed = state.mode === 'full' && hasSelection && !isActive

      const key = pairKey(edge.source, edge.target)
      const total = pairTotals.get(key) ?? 1
      const idx = pairSeen.get(key) ?? 0
      pairSeen.set(key, idx + 1)

      const dx = p2.x - p1.x
      const dy = p2.y - p1.y
      const dist = Math.max(1, Math.hypot(dx, dy))
      const targetNode = visibleNodeMap.get(edge.target)
      const targetPad = targetNode ? nodeRadius(targetNode, degrees.get(targetNode.id) ?? 0) + 5 : 14
      const ratio = Math.max(0.1, (dist - targetPad) / dist)
      const ex = p1.x + dx * ratio
      const ey = p1.y + dy * ratio

      const isCoCited = isCoCitedVirtualEdge(edge)
      const isSelectedEdge =
        Boolean(selectedEdgeObj) && renderItem.memberEdgeIds.includes(selectedEdgeObj?.id ?? '')
      const edgeClass = `kg-edge kg-edge--${edge.kind}${isCoCited ? ' kg-edge--cocited' : ''}${isSelectedEdge ? ' is-selected-edge' : ''}${isActive ? ' is-active' : isLocalSecondary ? ' is-local-secondary' : isDimmed ? ' is-dimmed' : ''}`
      // 知识页链接保持灰色箭头，绝不与橙色激活业务关系混淆
      const markerId = isCoCited
        ? 'kg-arrow-none'
        : edge.kind === 'source'
          ? 'kg-arrow-source'
          : edge.kind === 'link'
            ? 'kg-arrow-link'
            : isActive
              ? 'kg-arrow-active'
              : `kg-arrow-${edge.kind}`

      const labelRatio = hasSelection && highlight.selectedId === edge.source ? 0.58 : hasSelection && highlight.selectedId === edge.target ? 0.42 : 0.5
      let labelX = p1.x + (ex - p1.x) * labelRatio
      let labelY = p1.y + (ey - p1.y) * labelRatio
      const safeDist = dist > 0.001 ? dist : 1
      const edgeNx = -dy / safeDist
      const edgeNy = dx / safeDist
      const pairSign = edge.source < edge.target ? 1 : -1
      const arcNx = edgeNx * pairSign
      const arcNy = edgeNy * pairSign
      let arcOffset = 0

      let edgeVisualEl: SVGElement
      let edgeHitEl: SVGElement | null = null
      const clickEdgeId =
        selectedEdgeObj && renderItem.memberEdgeIds.includes(selectedEdgeObj.id)
          ? selectedEdgeObj.id
          : edge.id

      if (total > 1) {
        const slot = idx % 2 === 0 ? idx / 2 : total - 1 - (idx - 1) / 2
        const offset = (slot - (total - 1) / 2) * 30
        arcOffset = offset
        const cx = (p1.x + ex) / 2 + arcNx * offset
        const cy = (p1.y + ey) / 2 + arcNy * offset
        labelX = 0.25 * p1.x + 0.5 * cx + 0.25 * ex
        labelY = 0.25 * p1.y + 0.5 * cy + 0.25 * ey
        const dPath = `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${ex.toFixed(1)} ${ey.toFixed(1)}`
        edgeVisualEl = createSvgEl('path', {
          class: `${edgeClass} kg-edge-arc`,
          fill: 'none',
          d: dPath,
          'marker-end': `url(#${markerId})`,
          'data-edge-id': clickEdgeId,
        })
        if (!isCoCited) {
          edgeHitEl = createSvgEl('path', {
            class: 'kg-edge-hit',
            fill: 'none',
            d: dPath,
            'data-edge-id': clickEdgeId,
          })
        }
        edgesLayer.append(edgeVisualEl)
      } else if ((isActive || (state.mode === 'local' && !isDimmed)) && dist > 24) {
        const curveSign = edge.source < edge.target ? 1 : -1
        const curveOffset = Math.min(28, Math.max(14, dist * 0.12)) * curveSign
        const cx = (p1.x + ex) / 2 + edgeNx * curveOffset
        const cy = (p1.y + ey) / 2 + edgeNy * curveOffset
        labelX = 0.25 * p1.x + 0.5 * cx + 0.25 * ex
        labelY = 0.25 * p1.y + 0.5 * cy + 0.25 * ey
        const dPath = `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${ex.toFixed(1)} ${ey.toFixed(1)}`
        edgeVisualEl = createSvgEl('path', {
          class: `${edgeClass} kg-edge-arc`,
          fill: 'none',
          d: dPath,
          'marker-end': `url(#${markerId})`,
          'data-edge-id': clickEdgeId,
        })
        if (!isCoCited) {
          edgeHitEl = createSvgEl('path', {
            class: 'kg-edge-hit',
            fill: 'none',
            d: dPath,
            'data-edge-id': clickEdgeId,
          })
        }
        edgesLayer.append(edgeVisualEl)
      } else {
        edgeVisualEl = createSvgEl('line', {
          class: edgeClass,
          x1: p1.x.toFixed(1),
          y1: p1.y.toFixed(1),
          x2: ex.toFixed(1),
          y2: ey.toFixed(1),
          'marker-end': `url(#${markerId})`,
          'data-edge-id': clickEdgeId,
        })
        if (!isCoCited) {
          edgeHitEl = createSvgEl('line', {
            class: 'kg-edge-hit',
            x1: p1.x.toFixed(1),
            y1: p1.y.toFixed(1),
            x2: ex.toFixed(1),
            y2: ey.toFixed(1),
            'data-edge-id': clickEdgeId,
          })
        }
        edgesLayer.append(edgeVisualEl)
      }
      if (
        edge.kind !== 'relation' &&
        edge.kind !== 'source' &&
        (pairTotals.get(key) ?? 1) > 1 &&
        (pairSeen.get(key) ?? 1) > 1
      ) {
        edgeVisualEl.classList.add('is-parallel-secondary')
      }
      if (edgeHitEl) {
        edgeHitEl.addEventListener('click', (event) => {
          event.stopPropagation()
          manualStatusNotice = null
          state = selectEdgeState(state, clickEdgeId)
          renderAll(false)
        })
        edgesLayer.append(edgeHitEl)
      }

      const selectedSpecificLabel =
        isSelectedEdge && selectedEdgeObj ? selectedEdgeObj.label?.trim() ?? '' : ''
      const rawEdgeLabel =
        isSelectedEdge && renderItem.isMergedRelation && selectedSpecificLabel
          ? `${selectedSpecificLabel}（同向共 ${renderItem.mergedCount} 条业务关系）`
          : edge.label?.trim() ?? ''
      const shortEdgeLabel =
        isSelectedEdge && renderItem.isMergedRelation && selectedSpecificLabel
          ? `${formatShortEdgeLabel(selectedSpecificLabel, 7)}（共${renderItem.mergedCount}条）`
          : renderItem.isMergedRelation
            ? rawEdgeLabel
            : formatShortEdgeLabel(rawEdgeLabel, 8)
      const directedLabelKey = JSON.stringify([
        edge.source,
        edge.target,
        edge.kind,
        isCoCited ? 'cocited' : '',
      ])
      const useDirectedLabelSlot =
        renderItem.isMergedRelation ||
        edge.kind === 'relation' ||
        edge.kind === 'source' ||
        isCoCited
      const alreadyLabeled = useDirectedLabelSlot
        ? directedLabeled.has(directedLabelKey)
        : pairLabeled.has(key)
      const showEdgeLabel =
        shortEdgeLabel.length > 0 &&
        !alreadyLabeled &&
        (renderItem.isMergedRelation || placedEdgeLabelBoxes.length < 10) &&
        allowDenseEdgeLabel(placedEdgeLabelBoxes, shortEdgeLabel, Boolean(renderItem.isMergedRelation), isActive) &&
        (isActive || (state.mode === 'local' && !isDimmed))
      if (showEdgeLabel) {
        if (useDirectedLabelSlot) {
          directedLabeled.add(directedLabelKey)
        }
        pairLabeled.add(key)
        const estWidth = Math.max(30, measureEdgeLabelUnits(shortEdgeLabel) * 11 + 12)
        const estHeight = 20
        const halfW = estWidth / 2 + 4
        const halfH = estHeight / 2 + 3
        const offsets = [0, 18, -18, 34, -34]
        let chosenX: number | null = null
        let chosenY: number | null = null
        if (renderItem.isMergedRelation) {
          const hitsNodeCircle = (box: { x1: number; y1: number; x2: number; y2: number }): boolean =>
            nodeCircles.some((c) => {
              const qx = c.x < box.x1 ? box.x1 : c.x > box.x2 ? box.x2 : c.x
              const qy = c.y < box.y1 ? box.y1 : c.y > box.y2 ? box.y2 : c.y
              return (qx - c.x) ** 2 + (qy - c.y) ** 2 < c.r ** 2
            })
          const sideSign = arcOffset < 0 ? -1 : arcOffset > 0 ? 1 : pairSign
          const outNx = arcNx * sideSign
          const outNy = arcNy * sideSign
          const tanX = dx / safeDist
          const tanY = dy / safeDist
          const baseOut = Math.abs(outNx) * halfW + Math.abs(outNy) * halfH + 4
          const candidates: Array<[number, number]> = [[baseOut, 0], [baseOut, 22], [baseOut, -22], [baseOut + 16, 0], [baseOut + 16, 28], [baseOut + 16, -28], [baseOut + 32, 0], [baseOut + 32, 36], [baseOut + 32, -36], [baseOut + 48, 0], [baseOut + 64, 0], [-baseOut, 0], [-baseOut - 18, 0]]
          const tryPlace = (checkCircles: boolean): { x: number; y: number } | null => {
            for (const [outShift, tanShift] of candidates) {
              const candX = labelX + outNx * outShift + tanX * tanShift
              const candY = labelY + outNy * outShift + tanY * tanShift
              const box = { x1: candX - halfW, y1: candY - halfH, x2: candX + halfW, y2: candY + halfH }
              const hitsBox = placedEdgeLabelBoxes.some((other) => box.x1 < other.x2 && box.x2 > other.x1 && box.y1 < other.y2 && box.y2 > other.y1)
              if (hitsBox || (checkCircles && hitsNodeCircle(box))) continue
              placedEdgeLabelBoxes.push(box)
              return { x: candX, y: candY }
            }
            return null
          }
          const placed = tryPlace(true) ?? tryPlace(false)
          if (placed) {
            chosenX = placed.x
            chosenY = placed.y
          } else {
            const candX = labelX + outNx * (baseOut + 20)
            const candY = labelY + outNy * (baseOut + 20)
            placedEdgeLabelBoxes.push({ x1: candX - halfW, y1: candY - halfH, x2: candX + halfW, y2: candY + halfH })
            chosenX = candX
            chosenY = candY
          }
        }

        for (const shift of chosenX === null ? offsets : []) {
          const candX = labelX + edgeNx * shift
          const candY = labelY - 3 + edgeNy * shift
          if (Math.hypot(candX - p1.x, candY - p1.y) < 34 || Math.hypot(candX - ex, candY - ey) < 34) {
            continue
          }
          const box = {
            x1: candX - halfW,
            y1: candY - halfH,
            x2: candX + halfW,
            y2: candY + halfH,
          }
          const collides = placedEdgeLabelBoxes.some(
            (other) => box.x1 < other.x2 && box.x2 > other.x1 && box.y1 < other.y2 && box.y2 > other.y1,
          )
          if (!collides) {
            placedEdgeLabelBoxes.push(box)
            chosenX = candX
            chosenY = candY
            break
          }
        }

        if (chosenX !== null && chosenY !== null) {
          const labelEl = createSvgEl('text', {
            class: `kg-edge-label kg-edge-label--${edge.kind}${isSelectedEdge ? ' is-selected-edge' : ''}${isActive ? ' is-active' : isDimmed ? ' is-dimmed' : ''}`,
            x: chosenX.toFixed(1),
            y: chosenY.toFixed(1),
          })
          if (renderItem.isMergedRelation) {
            labelEl.setAttribute('data-merged-relation', '1')
          }
          if (isSelectedEdge && selectedEdgeObj) {
            labelEl.setAttribute('data-selected-edge-id', selectedEdgeObj.id)
          }
          labelEl.textContent = shortEdgeLabel
          if (rawEdgeLabel !== shortEdgeLabel) {
            const titleEl = createSvgEl('title', {})
            titleEl.textContent = rawEdgeLabel
            labelEl.append(titleEl)
          }
          edgesLayer.append(labelEl)
        }
      }
    }

    const labelPlacements = computeLabelPlacements({
      nodes: visibleNodes,
      positions: activePositions,
      degrees,
      mode: state.mode,
      selectedId: highlight.selectedId,
      neighborIds: highlight.neighborIds,
      localFocusId,
      overviewLabelIds,
    })

    // Draw nodes (dimmed first, active on top)
    const orderedNodes = [...visibleNodes].sort((a, b) => {
      const rank = (id: string): number =>
        id === highlight.selectedId || selectedEdgeEndpoints.has(id)
          ? 3
          : highlight.neighborIds.has(id)
            ? 2
            : overviewLabelIds.has(id)
              ? 1
              : 0
      return rank(a.id) - rank(b.id)
    })

    const nodeLabelMap = buildDisambiguatedNodeLabels(orderedNodes, highlight.selectedId)
    for (const node of orderedNodes) {
      const pt = activePositions.get(node.id)
      if (!pt) continue
      const deg = degrees.get(node.id) ?? 0
      const isSelected = highlight.selectedId === node.id
      const isEdgeEndpoint = selectedEdgeEndpoints.has(node.id)
      const isNeighbor = highlight.neighborIds.has(node.id) || isEdgeEndpoint
      const isDimmed = state.mode === 'full' && hasSelection && !isSelected && !isNeighbor
      const isLocalFocus = state.mode === 'local' && localFocusId === node.id
      const isHop2 = state.mode === 'local' && (localSub?.distances.get(node.id) ?? 0) >= 2
      const baseR = nodeRadius(node, deg)
      const r = isSelected || isLocalFocus ? 11 : isEdgeEndpoint ? 9.5 : isNeighbor ? (node.kind === 'metric' ? 6.5 : 7) : isDimmed || isHop2 ? 6 : Math.min(8.5, Math.max(6.5, Math.round(baseR * 0.84) / 2))

      const group = createSvgEl('g', {
        class: `kg-node kg-node--${node.kind}${isSelected ? ' is-selected' : isNeighbor ? ' is-neighbor' : ''}${isEdgeEndpoint ? ' is-edge-endpoint' : ''}${isHop2 ? ' is-hop2' : ''}${isDimmed ? ' is-dimmed' : ''}`,
        transform: `translate(${pt.x.toFixed(1)}, ${pt.y.toFixed(1)})`,
        tabindex: '0',
        role: 'button',
        'aria-label': `${NODE_KIND_LABELS[node.kind]}：${getNodeDisplayTitle(node)}`,
        'data-node-id': node.id,
      })

      if (isLocalFocus) {
        group.append(
          createSvgEl('circle', {
            class: 'kg-node-focus-orbit',
            r: String(r + 9),
          }),
        )
      }

      group.append(
        createSvgEl('circle', {
          class: 'kg-node-ring',
          r: String(r + 5),
        }),
      )

      if (node.kind === 'document') {
        const size = r * 1.85
        group.append(
          createSvgEl('rect', {
            class: 'kg-node-shape',
            x: (-size / 2).toFixed(1),
            y: (-size / 2).toFixed(1),
            width: size.toFixed(1),
            height: size.toFixed(1),
            rx: '3.5',
          }),
        )
      } else if (node.kind === 'page') {
        const size = r * 1.5
        group.append(
          createSvgEl('rect', {
            class: 'kg-node-shape',
            x: (-size / 2).toFixed(1),
            y: (-size / 2).toFixed(1),
            width: size.toFixed(1),
            height: size.toFixed(1),
            rx: '2.5',
            transform: 'rotate(45)',
          }),
        )
      } else {
        group.append(
          createSvgEl('circle', {
            class: 'kg-node-shape',
            r: r.toFixed(1),
          }),
        )
      }

      const placement = labelPlacements.get(node.id)
      const showLabel = (placement?.visible ?? false) || isEdgeEndpoint
      const labelAnchor = placement?.anchor ?? 'middle'
      if (!group.querySelector('title')) {
        const tooltip = document.createElementNS(SVG_NS, 'title')
        const srcInfo = sourceDisplayMap.get(node.id)
        tooltip.textContent =
          srcInfo && srcInfo.rawName !== srcInfo.displayName
            ? `${srcInfo.displayName}\n原文件：${srcInfo.rawName}`
            : node.title
        group.append(tooltip)
      }
      group.setAttribute('data-full-title', node.title)

      const label = createSvgEl('text', {
        class: `kg-node-label kg-node-label--${labelAnchor}${showLabel ? '' : ' is-hidden'}`,
        x: (placement?.x ?? 0).toFixed(1),
        y: (placement?.y ?? r + 18).toFixed(1),
        'text-anchor': labelAnchor,
      })
      group.classList.toggle('kg-node-metric-hollow', node.kind === 'metric')
      group.classList.toggle('kg-node-focus-ring', isSelected || isLocalFocus)
      label.style.textAnchor = labelAnchor
      const baseTitleForSanitize = sourceDisplayMap.get(node.id)?.cleanName ?? node.title
      label.textContent = sanitizeGraphNodeLabel(
        baseTitleForSanitize,
        nodeLabelMap.get(node.id) || formatGraphLabel(baseTitleForSanitize.trim()),
      )
      const _hit = document.createElementNS('http://www.w3.org/2000/svg', 'circle')
      _hit.setAttribute('class', 'kg-node-hit'); _hit.setAttribute('r', String(Math.max(r + 10, 18))); group.prepend(_hit); group.append(label)
      const _sel = () => {
        manualStatusNotice = null
        const sw = _sid(state) !== node.id || Boolean(state.selectedEdgeId)
        if (sw) {
          const p = _sid(state) ? graph.nodes.find((n) => n.id === _sid(state)) : null
          const sh =
            node.kind === 'metric' && p && (isSourceDocumentNode(p) || p.kind === 'document')
              ? resolveNodeDocumentCitations(node, p)
              : node.kind === 'metric' && p && isCoEnt(p.kind)
                ? (node.citation_ids ?? [])
                    .map((x) => x.trim())
                    .filter((x) => (p.citation_ids ?? []).some((y) => y.trim() === x))
                : []
          if (sh.length) _coPref.set(graph, { id: node.id, c: sh })
          else _coPref.delete(graph)
        }
        state = selectNodeState(state, node.id)
        // 局部模式下单击仅更新右侧详情，不重排跳动画布；全库模式维持原有聚焦行为
        renderAll(state.mode === 'full' ? sw : false)
      }

      group.addEventListener('click', (event) => {
        event.stopPropagation()
        _sel()
      })

      group.addEventListener('dblclick', (event) => {
        event.stopPropagation()
        manualStatusNotice = null
        captureFullModeSnapshotIfNeeded()
        state = enterLocalModeState(state, graph, state.hops, node.id)
        renderAll(true)
      })

      group.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          _sel()
        }
      })

      nodesLayer.append(group)
    }

    const shouldRefit = !suppressNextRefit && (refit || (state.mode === 'full' && pendingFullRefit))
    pendingFullRefit = false
    suppressNextRefit = false
    if (restoreFullView && savedFullTransform) {
      viewTransform = { ...savedFullTransform }
      applyTransform()
    } else if (shouldRefit) {
      fitToView()
    } else {
      applyTransform()
    }
  }

  function syncToolbar(): void {
    fullModeBtn.classList.toggle('is-active', state.mode === 'full')
    localModeBtn.classList.toggle('is-active', state.mode === 'local')
    fullModeBtn.setAttribute('aria-selected', String(state.mode === 'full'))
    localModeBtn.setAttribute('aria-selected', String(state.mode === 'local'))

    hopSegment.hidden = state.mode !== 'local'
    hop1Btn.classList.toggle('is-active', state.hops === 1)
    hop2Btn.classList.toggle('is-active', state.hops === 2)

    if (state.mode === 'local' && state.focusId) {
      const focusNode = graphNodeMap.get(state.focusId)
      focusChip.hidden = false
      focusChipText.textContent = `中心：${focusNode ? getNodeDisplayTitle(focusNode) : state.focusId}`
    } else {
      focusChip.hidden = true
    }

    for (const [kind, btn] of filterButtons.entries()) {
      const on = state.enabledEdges[kind]
      btn.classList.toggle('is-on', on)
      btn.setAttribute('aria-pressed', String(on))
    }
  }

  function wrapDetailPanelBody(): void {
    if (detailPanel.hidden) {
      detailPanel.classList.remove('has-detail-body')
      return
    }
    const header = detailPanel.querySelector(':scope > .kg-detail-header')
    if (!header) {
      detailPanel.classList.remove('has-detail-body')
      return
    }
    const quickActions = detailPanel.querySelector('.kg-detail-actions--quick')
    const body = createEl('div', 'kg-detail-body')
    let sibling = header.nextSibling
    while (sibling) {
      const next = sibling.nextSibling
      body.append(sibling)
      sibling = next
    }
    for (const child of Array.from(body.children)) {
      if (
        child instanceof HTMLElement &&
        !child.classList.contains('kg-detail-section') &&
        !child.querySelector('ul, ol') &&
        child.textContent?.includes('共引') &&
        child.textContent.length < 140
      ) {
        child.classList.add('kg-detail-metrics--compact')
      }
    }
    if (quickActions) {
      detailPanel.append(quickActions)
    }
    detailPanel.append(body)
    detailPanel.classList.add('has-detail-body')
  }

  function pruneEmptyDetailSections(): void {
    const sections = Array.from(detailPanel.querySelectorAll('.kg-detail-section'))
    for (const sec of sections) {
      const hasInteractiveOrEvidence = Boolean(
        sec.querySelector('button, a, .kg-list-btn, .kg-citation-excerpt, .kg-detail-actions'),
      )
      if (hasInteractiveOrEvidence) continue
      const contentNodes = Array.from(sec.children).filter(
        (child) => !child.classList.contains('kg-detail-section-title'),
      )
      if (contentNodes.length === 0) {
        sec.remove()
        continue
      }
      const allEmptyNotes = contentNodes.every(
        (child) =>
          child.classList.contains('kg-muted-note') &&
          /暂无|无关联|无直接|无可用|未找到|没有/.test(child.textContent ?? ''),
      )
      if (allEmptyNotes) {
        sec.remove()
      }
    }
  }

  function renderAll(refit: boolean, restoreFullView = false): void {
    syncToolbar()
    // 先更新右侧详情显隐，确保后续画布适配与屏幕碰撞检测获取准确的可用宽度
    renderDetailPanel()
    pruneEmptyDetailSections()
    wrapDetailPanelBody()
    renderGraphSvg(refit, restoreFullView)
    onStateChange?.({ ...state, enabledEdges: { ...state.enabledEdges } })
  }

  // Toolbar interactions
  fullModeBtn.addEventListener('click', () => {
    if (state.mode === 'full') return
    restoreFullViewMode()
  })

  localModeBtn.addEventListener('click', () => {
    if (state.mode === 'local') return
    captureFullModeSnapshotIfNeeded()
    state = enterLocalModeState(state, graph, state.hops)
    renderAll(true)
  })

  hop1Btn.addEventListener('click', () => {
    if (state.hops === 1) return
    state = setLocalHopsState(state, 1)
    renderAll(true)
  })

  hop2Btn.addEventListener('click', () => {
    if (state.hops === 2) return
    state = setLocalHopsState(state, 2)
    renderAll(true)
  })

  // Search interactions
  searchInput.addEventListener('input', () => {
    state = { ...state, searchQuery: searchInput.value }
    searchHighlightedIndex = 0
    renderSearchDropdown()
  })

  searchInput.addEventListener('focus', () => {
    if (state.searchQuery.trim()) renderSearchDropdown()
  })

  searchInput.addEventListener('keydown', (event) => {
    const matches = searchGraphNodes(graph, state.searchQuery).slice(0, 12)
    if (event.key === 'ArrowDown' && matches.length > 0) {
      event.preventDefault()
      searchHighlightedIndex = (searchHighlightedIndex + 1) % matches.length
      renderSearchDropdown()
    } else if (event.key === 'ArrowUp' && matches.length > 0) {
      event.preventDefault()
      searchHighlightedIndex = (searchHighlightedIndex - 1 + matches.length) % matches.length
      renderSearchDropdown()
    } else if (event.key === 'Enter' && matches.length > 0) {
      event.preventDefault()
      const chosen = matches[Math.max(0, searchHighlightedIndex)]
      if (chosen) chooseSearchMatch(chosen.id)
    } else if (event.key === 'Escape') {
      searchDropdown.hidden = true
    }
  })

  searchClearBtn.addEventListener('click', () => {
    searchInput.value = ''
    state = { ...state, searchQuery: '' }
    renderSearchDropdown()
    searchInput.focus()
  })

  const handleOutsideClick = (event: MouseEvent): void => {
    if (!searchWrap.contains(event.target as Node)) {
      searchDropdown.hidden = true
    }
  }
  document.addEventListener('click', handleOutsideClick)

  // Canvas zoom / pan / background click
  svg.addEventListener(
    'wheel',
    (event) => {
      event.preventDefault()
      const factor = event.deltaY < 0 ? 1.12 : 0.89
      zoomAt(factor, event.clientX, event.clientY)
    },
    { passive: false },
  )

  svg.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return
    if ((event.target as Element | null)?.closest('.kg-node, .kg-edge-hit')) return
    isPanning = true
    didDragPan = false
    panPointerId = event.pointerId
    panStart = { x: event.clientX, y: event.clientY, tx: viewTransform.x, ty: viewTransform.y }
    svg.classList.add('is-panning')
    svg.setPointerCapture?.(event.pointerId)
  })

  svg.addEventListener('pointermove', (event) => {
    if (!isPanning || panPointerId !== event.pointerId) return
    const dx = event.clientX - panStart.x
    const dy = event.clientY - panStart.y
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
      didDragPan = true
      hasManualTransformOrRestore = true
    }
    viewTransform = { ...viewTransform, x: panStart.tx + dx, y: panStart.ty + dy }
    applyTransform()
  })

  const stopPan = (event: PointerEvent): void => {
    if (!isPanning || panPointerId !== event.pointerId) return
    isPanning = false
    panPointerId = null
    svg.classList.remove('is-panning')
  }
  svg.addEventListener('pointerup', stopPan)
  svg.addEventListener('pointercancel', stopPan)

  svg.addEventListener('click', (event) => {
    if (didDragPan) {
      didDragPan = false
      return
    }
    if ((event.target as Element | null)?.closest('.kg-node, .kg-edge-hit')) return
    if (state.selectedId !== null || state.selectedEdgeId) {
      manualStatusNotice = null
      state = { ...state, selectedId: null, selectedEdgeId: null }
      renderAll(false)
    }
  })

  // Accessible button controls
  zoomInBtn.addEventListener('click', () => zoomAt(1.2))
  zoomOutBtn.addEventListener('click', () => zoomAt(0.83))
  fitBtn.addEventListener('click', () => fitToView())
  panLeftBtn.addEventListener('click', () => panBy(72, 0))
  panRightBtn.addEventListener('click', () => panBy(-72, 0))
  panUpBtn.addEventListener('click', () => panBy(0, 72))
  panDownBtn.addEventListener('click', () => panBy(0, -72))

  canvasWrap.addEventListener('keydown', (event) => {
    if (event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement) return
    if (event.key === '+' || event.key === '=') {
      event.preventDefault()
      zoomAt(1.16)
    } else if (event.key === '-' || event.key === '_') {
      event.preventDefault()
      zoomAt(0.86)
    } else if (event.key === '0') {
      event.preventDefault()
      fitToView()
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault()
      panBy(64, 0)
    } else if (event.key === 'ArrowRight') {
      event.preventDefault()
      panBy(-64, 0)
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      panBy(0, 64)
    } else if (event.key === 'ArrowDown') {
      event.preventDefault()
      panBy(0, -64)
    } else if (event.key === 'Escape' && (state.selectedId !== null || state.selectedEdgeId)) {
      event.preventDefault()
      manualStatusNotice = null
      state = { ...state, selectedId: null, selectedEdgeId: null }
      renderAll(false)
    }
  })

  renderAll(!initialSnapshot)
  if (!initialSnapshot && typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(() => {
      if (root.isConnected && !hasManualTransformOrRestore) fitToView()
    })
  }

  return {
    getState: () => ({ ...state, enabledEdges: { ...state.enabledEdges } }),
    getViewSnapshot: () => ({
      state: { ...state, enabledEdges: { ...state.enabledEdges } },
      viewTransform: { ...viewTransform },
      savedFullTransform: savedFullTransform ? { ...savedFullTransform } : null,
      savedFullEnabledEdges: savedFullEnabledEdges ? { ...savedFullEnabledEdges } : null,
      hasTemporaryLocalFilter,
      temporaryLocalNotice,
      manualStatusNotice,
    }),
    selectNode: (nodeId) => {
      manualStatusNotice = null
      state = selectNodeState(state, nodeId)
      renderAll(false)
      if (nodeId) panNodeIntoViewIfNeeded(nodeId)
    },
    selectEdge: (edgeId) => {
      manualStatusNotice = null
      state = selectEdgeState(state, edgeId)
      renderAll(false)
    },
    focusEntityByPageId: (pageId) => {
      const entityNode = findUniqueEntityNodeByPageId(graph, pageId)
      if (!entityNode) {
        manualStatusNotice = '未在当前图谱中定位到唯一对应实体'
        renderAll(false)
        return false
      }
      manualStatusNotice = null
      captureFullModeSnapshotIfNeeded()
      const hasVisibleDirectEdge = graph.edges.some(
        (edge) =>
          state.enabledEdges[edge.kind] &&
          (edge.source === entityNode.id || edge.target === entityNode.id),
      )
      let nextEnabledEdges: EnabledEdgeKinds = state.enabledEdges
      if (!hasVisibleDirectEdge) {
        const temp = computeTemporaryUnlinkedEdgeFilter(graph, entityNode.id, state.enabledEdges)
        if (temp.hasDirectEdges && temp.temporarilyEnabledKinds.length > 0) {
          if (!savedFullEnabledEdges) {
            savedFullEnabledEdges = { ...state.enabledEdges }
          }
          hasTemporaryLocalFilter = true
          temporaryLocalNotice = temp.temporarilyEnabledKinds.includes('link')
            ? '已临时展开直接关联（灰色虚线为知识页链接，返回全库恢复原筛选）'
            : '已临时展开直接关联（返回全库恢复原筛选）'
          nextEnabledEdges = temp.enabledEdges
        } else if (!temp.hasDirectEdges) {
          temporaryLocalNotice = '该实体暂无直接连线，可在右侧查看详情与原文依据'
        } else {
          temporaryLocalNotice = null
        }
      } else {
        temporaryLocalNotice = null
      }
      state = enterLocalModeState(
        { ...state, enabledEdges: nextEnabledEdges, selectedEdgeId: null },
        graph,
        1,
        entityNode.id,
      )
      renderAll(true)
      return true
    },
    focusRelation: (edgeId) => {
      const relEdge = findRelationEdgeById(graph, edgeId)
      if (!relEdge) {
        manualStatusNotice = '未在当前图谱中定位到对应业务关系'
        renderAll(false)
        return false
      }
      manualStatusNotice = null
      temporaryLocalNotice = null
      captureFullModeSnapshotIfNeeded()
      // 无论当前处于全库还是局部模式，若需要临时开启业务关系或全库原本关闭了业务关系，均保留原全库筛选待返回恢复
      if (!state.enabledEdges.relation || (savedFullEnabledEdges && !savedFullEnabledEdges.relation)) {
        if (!savedFullEnabledEdges) {
          savedFullEnabledEdges = { ...state.enabledEdges }
        }
        hasTemporaryLocalFilter = true
      }
      const nextEnabledEdges: EnabledEdgeKinds = state.enabledEdges.relation
        ? state.enabledEdges
        : { ...state.enabledEdges, relation: true }
      const entered = enterLocalModeState(
        { ...state, enabledEdges: nextEnabledEdges },
        graph,
        1,
        relEdge.source,
      )
      state = { ...entered, selectedId: null, selectedEdgeId: relEdge.id }
      renderAll(true)
      return true
    },
    showStatusNotice: (message) => {
      manualStatusNotice = message
      renderAll(false)
    },
    enterLocal: (hops, focusId) => {
      manualStatusNotice = null
      captureFullModeSnapshotIfNeeded()
      state = enterLocalModeState(state, graph, hops ?? state.hops, focusId)
      renderAll(true)
    },
    returnToFull: () => {
      restoreFullViewMode()
    },
    setHops: (hops) => {
      state = setLocalHopsState(state, hops)
      renderAll(state.mode === 'local')
    },
    setEdgeFilter: (kind, enabled) => {
      state = { ...state, enabledEdges: { ...state.enabledEdges, [kind]: enabled } }
      if (state.mode === 'local' && state.hops === 2) { renderAll(true); return }
      renderAll(false)
    },
    fitToView,
    destroy: () => {
      document.removeEventListener('click', handleOutsideClick)
      container.innerHTML = ''
    },
  }
}

export async function fetchRunKnowledgeGraph(runId: string, signal?: AbortSignal): Promise<KnowledgeGraphPayload> {
  const url = `/api/v1/runs/${encodeURIComponent(runId)}/graph`
  const response = await fetch(url, {
    method: 'GET',
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
    signal: signal ?? null,
  })
  if (!response.ok) {
    let detail = ''
    try {
      const body: unknown = await response.json()
      if (isRecord(body)) {
        const rawMsg = body['detail'] ?? body['message'] ?? body['error']
        if (typeof rawMsg === 'string') detail = rawMsg.trim()
      }
    } catch {
      // Ignore non-JSON error body
    }
    throw new Error(detail ? `图谱接口返回 ${response.status}：${detail}` : `图谱接口返回错误（HTTP ${response.status}）`)
  }
  const raw: unknown = await response.json()
  return normalizeKnowledgeGraph(raw)
}

export function mountKnowledgeGraphInReading(options: ReadingGraphMountOptions): void {
  const { target, wrap, content, preview, search, tabs, runId, versionLabel, openPage, openCitation } = options

  const modeBar = createEl('div', 'kg-reading-bar')
  const tabGroup = createEl('div', 'kg-reading-tabs')
  tabGroup.setAttribute('role', 'tablist')
  tabGroup.setAttribute('aria-label', '知识页面视图模式')

  const listTabBtn = createEl('button', 'kg-reading-tab is-active', '知识列表')
  listTabBtn.type = 'button'
  listTabBtn.setAttribute('role', 'tab')
  listTabBtn.setAttribute('aria-selected', 'true')

  const graphTabBtn = createEl('button', 'kg-reading-tab', '知识图谱')
  graphTabBtn.type = 'button'
  graphTabBtn.setAttribute('role', 'tab')
  graphTabBtn.setAttribute('aria-selected', 'false')

  tabGroup.append(listTabBtn, graphTabBtn)
  const metaText = createEl('span', 'kg-reading-meta', versionLabel ? `当前版本：${versionLabel}` : `Run：${runId}`)
  modeBar.append(tabGroup, metaText)

  const graphHost = createEl('section', 'kg-reading-host')
  graphHost.hidden = true
  graphHost.setAttribute('aria-label', '知识图谱视图')

  if (search.parentElement) {
    search.parentElement.insertBefore(modeBar, search)
  } else {
    wrap.prepend(modeBar)
  }

  if (content.parentElement) {
    content.parentElement.insertBefore(graphHost, content.nextSibling)
  } else {
    wrap.append(graphHost)
  }

  type PendingFocusRequest =
    | { kind: 'metric'; metricId: string; seq: number; enteredFromList: boolean }
    | { kind: 'record'; detail: WikiFocusRecordDetail; seq: number; enteredFromList: boolean }

  let activeMode: 'list' | 'graph' = 'list'
  let controller: KnowledgeGraphController | null = null
  let loadedGraph: KnowledgeGraphPayload | null = null
  let inflightAbort: AbortController | null = null
  let inflightLoad: Promise<void> | null = null
  let focusRequestSeq = 0
  let pendingFocusRequest: PendingFocusRequest | null = null
  let disposed = false

  const hideableElements = [search, tabs, content].filter(
    (el) => el !== wrap && el !== target && !el.contains(graphHost) && !el.contains(modeBar),
  )

  function invalidatePendingFocus(): void {
    focusRequestSeq += 1
    pendingFocusRequest = null
  }

  function isHostActive(): boolean {
    return !disposed && graphHost.isConnected && activeMode === 'graph'
  }

  function setReadingHidden(hidden: boolean): void {
    if (hidden) preview.hide()
    for (const el of hideableElements) {
      el.classList.toggle('kg-reading-hidden', hidden)
    }
    target.classList.toggle('kg-reading-host-active', hidden)
    wrap.classList.toggle('kg-reading-wrap-active', hidden)
  }

  function exitGraphMode(): void {
    invalidatePendingFocus()
    inflightAbort?.abort()
    activeMode = 'list'
    listTabBtn.classList.add('is-active')
    graphTabBtn.classList.remove('is-active')
    listTabBtn.setAttribute('aria-selected', 'true')
    graphTabBtn.setAttribute('aria-selected', 'false')
    graphHost.hidden = true
    setReadingHidden(false)
  }

  function renderStatusPanel(title: string, desc: string, showRetry: boolean): void {
    graphHost.innerHTML = ''
    const box = createEl('div', 'kg-root')
    const inner = createEl('div', 'kg-canvas-wrap')
    const overlay = createEl('div', 'kg-empty-overlay')
    overlay.append(createEl('p', 'kg-empty-title', title), createEl('p', 'kg-empty-desc', desc))
    const actions = createEl('div', 'kg-empty-actions')
    if (showRetry) {
      const retryBtn = createEl('button', 'kg-btn kg-btn--primary', '重试加载')
      retryBtn.type = 'button'
      retryBtn.addEventListener('click', () => {
        if (!isHostActive()) return
        // 重试时保留最新有效定位请求；若已无待定位请求则按常规图谱加载
        void loadAndMountGraph(true, !pendingFocusRequest)
      })
      actions.append(retryBtn)
    }
    const backBtn = createEl('button', 'kg-btn', '返回知识列表')
    backBtn.type = 'button'
    backBtn.addEventListener('click', () => {
      exitGraphMode()
    })
    actions.append(backBtn)
    overlay.append(actions)
    inner.append(overlay)
    box.append(inner)
    graphHost.append(box)
  }

  function loadAndMountGraph(forceReload: boolean, fitIfCached = true): Promise<void> {
    if (loadedGraph && !forceReload && controller) {
      if (fitIfCached) controller.fitToView()
      return Promise.resolve()
    }
    if (!forceReload && inflightLoad && inflightAbort && !inflightAbort.signal.aborted) {
      return inflightLoad
    }
    const rawTask = runLoadAndMountGraph(forceReload)
    const currentAbort = inflightAbort
    const task = rawTask.finally(() => {
      if (inflightLoad === task) {
        inflightLoad = null
        if (inflightAbort === currentAbort) {
          inflightAbort = null
        }
      }
    })
    inflightLoad = task
    return task
  }

  async function runLoadAndMountGraph(forceReload: boolean): Promise<void> {
    if (loadedGraph && !forceReload && controller) {
      controller.fitToView()
      return
    }

    inflightAbort?.abort()
    const abortController = new AbortController()
    inflightAbort = abortController
    renderStatusPanel('正在加载知识图谱…', `正在请求 /api/v1/runs/${runId}/graph`, false)

    try {
      const documentsPromise = fetchRunDocuments(runId, abortController.signal).catch(
        (): RunDocumentItem[] => [],
      )
      const payload = await fetchRunKnowledgeGraph(runId, abortController.signal)
      if (abortController.signal.aborted || !isHostActive()) return
      const runDocuments: RunDocumentItem[] = []
      if (abortController.signal.aborted || !isHostActive()) return
      const pageLabels = options.getPageLabels?.() ?? []
      const basePayload = applyPageLabelsToGraph(payload, pageLabels)
      const localizedPayload = enrichGraphWithSourceDocuments(
        basePayload,
        runDocuments,
      )
      loadedGraph = localizedPayload
      controller?.destroy()
      const mountAndSync = (
        viewOptions: Parameters<typeof createKnowledgeGraphView>[0],
      ): KnowledgeGraphController => {
        const mountGraph = (
          nextGraph: KnowledgeGraphPayload,
          preserveState: boolean,
        ): KnowledgeGraphController => {
          // 异步来源文档重挂时完整保留全库原筛选、平移缩放、临时局部态与选中关系
          const prevSnapshot = preserveState ? controller?.getViewSnapshot() ?? null : null
          const doc = graphHost.ownerDocument
          const prevActive = activeMode !== 'graph' ? doc?.activeElement ?? null : null
          loadedGraph = nextGraph
          if (preserveState) controller?.destroy()
          const nextController = createKnowledgeGraphView({
            ...viewOptions,
            graph: nextGraph,
            initialSnapshot: prevSnapshot ?? undefined,
          })
          controller = nextController
          if (activeMode !== 'graph' && doc) {
            const currentActive = doc.activeElement
            if (currentActive && typeof graphHost.contains === 'function' && graphHost.contains(currentActive)) {
              if ('blur' in currentActive && typeof currentActive.blur === 'function') {
                ;(currentActive as HTMLElement).blur()
              }
              if (
                prevActive &&
                prevActive.isConnected &&
                !graphHost.contains(prevActive) &&
                'focus' in prevActive &&
                typeof prevActive.focus === 'function'
              ) {
                ;(prevActive as HTMLElement).focus({ preventScroll: true })
              }
            }
          }
          return nextController
        }
        const initialController = mountGraph(localizedPayload, false)
        void documentsPromise
          .then((nextDocuments) => {
            if (
              disposed ||
              nextDocuments.length === 0 ||
              abortController.signal.aborted ||
              (inflightAbort !== null && inflightAbort !== abortController) ||
              !graphHost.isConnected ||
              loadedGraph !== localizedPayload ||
              controller !== initialController
            ) {
              return
            }
            const enrichedPayload = enrichGraphWithSourceDocuments(basePayload, nextDocuments)
            mountGraph(enrichedPayload, true)
          })
          .catch(() => undefined)
        return initialController
      }
      controller = mountAndSync({
        container: graphHost,
        graph: localizedPayload,
        runId,
        pageLabels,
        watermarkUrl: '/assets/wiki.png',
        onOpenPageDialog:
          typeof options.openPageDialog === 'function'
            ? (pageId: string) => {
                void options.openPageDialog?.(pageId)
              }
            : undefined,
        onOpenPage: (pageId, anchor) => {
          if (typeof options.openPageDialog === 'function' && !anchor) {
            void options.openPageDialog(pageId)
            return
          }
          exitGraphMode()
          void openPage(pageId, anchor)
        },
        onOpenCitation: (cid) => {
          void openCitation(cid)
        },
      })
      // 首次加载或失败重试成功后，自动消费最新有效的待定位请求
      consumePendingFocus()
    } catch (error) {
      if (abortController.signal.aborted || disposed || !graphHost.isConnected) return
      const message = error instanceof Error ? error.message : '请求失败，请检查后端图谱服务是否可用'
      renderStatusPanel('知识图谱加载失败', message, true)
    }
  }

  function activateGraphMode(): void {
    activeMode = 'graph'
    listTabBtn.classList.remove('is-active')
    graphTabBtn.classList.add('is-active')
    listTabBtn.setAttribute('aria-selected', 'false')
    graphTabBtn.setAttribute('aria-selected', 'true')
    setReadingHidden(true)
    graphHost.hidden = false
  }

  function applyMetricFocus(metricId: string, seq: number, enteredFromList: boolean): void {
    if (seq !== focusRequestSeq || !isHostActive()) return
    if (!loadedGraph || !controller) return
    const targetMetric = loadedGraph.nodes.find(
      (node) => node.id === metricId && node.kind === 'metric',
    )
    if (!targetMetric) {
      if (enteredFromList) controller.fitToView()
      return
    }
    controller.enterLocal(1, targetMetric.id)
    controller.selectNode(targetMetric.id)
  }

  function applyRecordFocus(
    detail: WikiFocusRecordDetail,
    seq: number,
    enteredFromList: boolean,
  ): void {
    if (seq !== focusRequestSeq || !isHostActive()) return
    if (!loadedGraph || !controller) return
    const ok =
      detail.kind === 'entity'
        ? controller.focusEntityByPageId(detail.pageId)
        : controller.focusRelation(detail.edgeId)
    if (!ok && enteredFromList) {
      controller.fitToView()
    }
  }

  function consumePendingFocus(): void {
    const req = pendingFocusRequest
    if (!req) return
    if (!isHostActive() || req.seq !== focusRequestSeq) {
      pendingFocusRequest = null
      return
    }
    if (!loadedGraph || !controller) return
    pendingFocusRequest = null
    if (req.kind === 'metric') {
      applyMetricFocus(req.metricId, req.seq, req.enteredFromList)
    } else {
      applyRecordFocus(req.detail, req.seq, req.enteredFromList)
    }
  }

  function focusMetricInGraph(metricId: string): void {
    if (disposed || !graphHost.isConnected) return
    const seq = ++focusRequestSeq
    const enteredFromList = activeMode !== 'graph'
    pendingFocusRequest = { kind: 'metric', metricId, seq, enteredFromList }
    if (enteredFromList) {
      activateGraphMode()
    }
    if (loadedGraph && controller) {
      consumePendingFocus()
      return
    }
    void loadAndMountGraph(false, false).then(() => {
      consumePendingFocus()
    })
  }

  function focusRecordInGraph(detail: WikiFocusRecordDetail): void {
    if (disposed || !graphHost.isConnected) return
    const seq = ++focusRequestSeq
    const enteredFromList = activeMode !== 'graph'
    pendingFocusRequest = { kind: 'record', detail, seq, enteredFromList }
    if (enteredFromList) {
      activateGraphMode()
    }
    if (loadedGraph && controller) {
      consumePendingFocus()
      return
    }
    void loadAndMountGraph(false, false).then(() => {
      consumePendingFocus()
    })
  }

  function enterGraphMode(): void {
    invalidatePendingFocus()
    activeMode = 'graph'
    listTabBtn.classList.remove('is-active')
    graphTabBtn.classList.add('is-active')
    listTabBtn.setAttribute('aria-selected', 'false')
    graphTabBtn.setAttribute('aria-selected', 'true')
    setReadingHidden(true)
    graphHost.hidden = false
    void loadAndMountGraph(false)
  }

  const focusWrap = wrap as EventTarget & {
    __kgFocusMetricListener?: EventListener
    __kgFocusRecordListener?: EventListener
    __kgDisposeReadingGraph?: () => void
  }
  // 切库或同容器重挂时主动失效旧实例的在途请求与待定位状态
  focusWrap.__kgDisposeReadingGraph?.()
  focusWrap.__kgDisposeReadingGraph = () => {
    disposed = true
    invalidatePendingFocus()
    inflightAbort?.abort()
    controller?.destroy()
    controller = null
  }
  const prevFocusListener = focusWrap.__kgFocusMetricListener
  if (prevFocusListener && typeof wrap.removeEventListener === 'function') {
    wrap.removeEventListener('wiki-focus-metric', prevFocusListener)
  }
  const onFocusMetric: EventListener = (event) => {
    const rawDetail = (event as CustomEvent<unknown>).detail
    if (typeof rawDetail !== 'string' || rawDetail.trim().length === 0) return
    focusMetricInGraph(rawDetail)
  }
  focusWrap.__kgFocusMetricListener = onFocusMetric
  wrap.addEventListener('wiki-focus-metric', onFocusMetric)

  const prevRecordListener = focusWrap.__kgFocusRecordListener
  if (prevRecordListener && typeof wrap.removeEventListener === 'function') {
    wrap.removeEventListener('wiki-focus-record', prevRecordListener)
  }
  const onFocusRecord: EventListener = (event) => {
    const parsed = parseWikiFocusRecordDetail((event as CustomEvent<unknown>).detail)
    if (!parsed) return
    focusRecordInGraph(parsed)
  }
  focusWrap.__kgFocusRecordListener = onFocusRecord
  wrap.addEventListener('wiki-focus-record', onFocusRecord)

  listTabBtn.addEventListener('click', () => {
    if (activeMode !== 'list') exitGraphMode()
  })

  graphTabBtn.addEventListener('click', () => {
    if (activeMode !== 'graph') enterGraphMode()
  })
}
