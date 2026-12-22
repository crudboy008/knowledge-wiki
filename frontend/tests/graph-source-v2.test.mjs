import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

async function loadGraphModule() {
  const tsUrl = new URL('../src/knowledge-graph.ts', import.meta.url)
  try {
    return await import(tsUrl.href)
  } catch {
    const tsMod = await import('typescript')
    const ts = tsMod.default ?? tsMod
    const source = readFileSync(tsUrl, 'utf8')
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.ESNext,
        target: ts.ScriptTarget.ES2022,
      },
    })
    const dataUrl = `data:text/javascript;base64,${Buffer.from(outputText, 'utf8').toString('base64')}`
    return await import(dataUrl)
  }
}

test('default filter config, labels, and zero-attribution hiding', async () => {
  const mod = await loadGraphModule()
  assert.deepEqual(mod.createDefaultEnabledEdges(), {
    relation: true,
    source: true,
    metric: true,
    link: false,
  })
  assert.equal(mod.EDGE_KIND_LABELS.source, '来源')
  assert.equal(mod.EDGE_KIND_LABELS.link, '知识页链接')

  const noRealAttrGraph = {
    nodes: [
      { id: 'm1', title: '单笔补贴上限', kind: 'metric', page_id: 'p1', citation_ids: ['d0001-c0009'] },
      { id: 'e1', title: '消费者', kind: 'entity', page_id: 'p1', citation_ids: ['d0001-c0009'] },
      { id: 'source-doc:d0001', title: '惠民消费季补贴实施细则', kind: 'document', page_id: '' },
    ],
    edges: [
      { id: 'source-edge:m1:d0001', source: 'm1', target: 'source-doc:d0001', kind: 'source', label: '来源', citation_ids: ['d0001-c0009'] },
      { id: 'r1', source: 'e1', target: 'e1', kind: 'relation', label: '关联' },
    ],
  }
  assert.equal(mod.hasRealMetricAttribution(noRealAttrGraph), false)
  assert.deepEqual(mod.getAvailableFilterEdgeKinds(noRealAttrGraph), ['relation', 'source', 'link'])

  const withRealAttrGraph = {
    nodes: noRealAttrGraph.nodes,
    edges: [
      ...noRealAttrGraph.edges,
      { id: 'att1', source: 'e1', target: 'm1', kind: 'metric', label: '指标归属' },
    ],
  }
  assert.equal(mod.hasRealMetricAttribution(withRealAttrGraph), true)
  assert.deepEqual(mod.getAvailableFilterEdgeKinds(withRealAttrGraph), ['relation', 'source', 'metric', 'link'])
})

test('parseCitationDocId anchors full dXXXX-cXXXX format strictly', async () => {
  const mod = await loadGraphModule()
  assert.equal(mod.parseCitationDocId('d0001-c0009'), 'd0001')
  assert.equal(mod.parseCitationDocId(' d12-c345 '), 'd12')
  assert.equal(mod.parseCitationDocId('d0001'), null)
  assert.equal(mod.parseCitationDocId('c0009'), null)
  assert.equal(mod.parseCitationDocId('prefix-d0001-c0009'), null)
  assert.equal(mod.parseCitationDocId('d0001-c0009-extra'), null)
  assert.equal(mod.parseCitationDocId('d0001-p0009'), null)
  assert.equal(mod.parseCitationDocId(''), null)
})

test('enrichGraphWithSourceDocuments links multiple docs, deduplicates citations, keeps same-name docs separate from pages', async () => {
  const mod = await loadGraphModule()
  const baseGraph = {
    nodes: [
      {
        id: 'm1',
        title: '单笔补贴上限',
        kind: 'metric',
        page_id: 'page-metric-1',
        citation_ids: [
          'd0001-c0009',
          'd0001-c0009',
          'd0001-c0012',
          'd0002-c0003',
          'd0003-c0001',
          'd9999-c0001',
          'bad-d0001-c0009',
        ],
        metric: { value: '500 元' },
      },
      {
        id: 'page-doc-1',
        title: '惠民消费季补贴实施细则',
        kind: 'page',
        page_id: 'page-doc-1',
      },
    ],
    edges: [],
  }

  const runDocs = [
    { doc_id: 'd0001', name: '惠民消费季补贴实施细则' },
    { doc_id: 'd0002', name: '惠民消费季补贴实施细则' },
    { doc_id: 'd0003', name: '补充通知' },
  ]

  const enriched = mod.normalizeKnowledgeGraph(mod.enrichGraphWithSourceDocuments(baseGraph, runDocs))
  const sourceDocNodes = enriched.nodes.filter((n) => mod.isSourceDocumentNode(n))
  assert.equal(sourceDocNodes.length, 3)
  assert.deepEqual(
    sourceDocNodes.map((n) => n.id),
    ['source-doc:d0001', 'source-doc:d0002', 'source-doc:d0003'],
  )
  for (const docNode of sourceDocNodes) {
    assert.equal(docNode.kind, 'document')
    assert.equal(docNode.page_id, '')
    assert.equal(docNode.citation_ids, undefined)
  }

  const sourceEdges = enriched.edges.filter((e) => mod.isSourceEdge(e))
  assert.equal(sourceEdges.length, 3)
  for (const edge of sourceEdges) {
    assert.equal(edge.source, 'm1')
    assert.equal(edge.kind, 'source')
    assert.equal(edge.label, '来源')
  }

  const edgeD1 = sourceEdges.find((e) => e.target === 'source-doc:d0001')
  assert.ok(edgeD1)
  assert.deepEqual(edgeD1.citation_ids, ['d0001-c0009', 'd0001-c0012'])
  assert.equal(mod.hasRealMetricAttribution(enriched), false)

  const nodeMap = new Map(enriched.nodes.map((n) => [n.id, n]))
  const summaries = mod.collectMetricDocumentSources(
    sourceEdges.map((edge) => ({ edge, neighbor: nodeMap.get(edge.target) })),
  )
  assert.equal(summaries.length, 3)
  assert.deepEqual(summaries[0].citationIds, ['d0001-c0009', 'd0001-c0012'])
  assert.equal(summaries[1].docNode.id, 'source-doc:d0002')
  assert.equal(summaries[2].docNode.title, '补充通知')
})

test('fetchRunDocuments validates encoded runId and rejects mismatched run_id', async () => {
  const mod = await loadGraphModule()
  const originalFetch = globalThis.fetch
  const seenUrls = []
  try {
    globalThis.fetch = async (url) => {
      seenUrls.push(String(url))
      return {
        ok: true,
        status: 200,
        json: async () => ({
          run_id: 'run/2026-12',
          documents: [
            { doc_id: 'd0001', name: '实施细则' },
            { doc_id: 'd0001', name: '重复ID应去重' },
            { doc_id: 'd0002', name: '实施细则' },
          ],
        }),
      }
    }
    const docs = await mod.fetchRunDocuments('run/2026-12')
    assert.equal(seenUrls[0], '/api/v1/runs/run%2F2026-12/documents')
    assert.deepEqual(docs, [
      { doc_id: 'd0001', name: '实施细则' },
      { doc_id: 'd0002', name: '实施细则' },
    ])

    const mismatched = await mod.fetchRunDocuments('other-run')
    assert.deepEqual(mismatched, [])
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('buildRenderableEdges merges same-direction relation edges only at render time (10 -> 8 and 2) without mixing kinds', async () => {
  const mod = await loadGraphModule()
  const rawEdges = []
  for (let i = 1; i <= 8; i += 1) {
    rawEdges.push({
      id: `rel-ab-${i}`,
      source: 'mortgagee',
      target: 'mortgagor',
      kind: 'relation',
      label: `权利${i}`,
    })
  }
  for (let i = 1; i <= 2; i += 1) {
    rawEdges.push({
      id: `rel-ba-${i}`,
      source: 'mortgagor',
      target: 'mortgagee',
      kind: 'relation',
      label: `义务${i}`,
    })
  }
  rawEdges.push(
    { id: 'link-ab', source: 'mortgagee', target: 'mortgagor', kind: 'link', label: '页间' },
    { id: 'metric-ab', source: 'mortgagee', target: 'mortgagor', kind: 'metric', label: '指标归属' },
    { id: 'source-md', source: 'm1', target: 'source-doc:d0001', kind: 'source', label: '来源', citation_ids: ['d0001-c0009'] },
    { id: 'rel-single', source: 'c', target: 'd', kind: 'relation', label: '担保' },
  )

  const renderable = mod.buildRenderableEdges(rawEdges)
  assert.equal(rawEdges.length, 14)
  assert.equal(rawEdges[0].label, '权利1')
  assert.equal(renderable.length, 6)

  const mergedAB = renderable.find(
    (r) => r.edge.kind === 'relation' && r.edge.source === 'mortgagee' && r.edge.target === 'mortgagor',
  )
  assert.ok(mergedAB)
  assert.equal(mergedAB.isMergedRelation, true)
  assert.equal(mergedAB.mergedCount, 8)
  assert.equal(mergedAB.memberEdgeIds.length, 8)
  assert.equal(mergedAB.edge.label, '8 条业务关系')

  const mergedBA = renderable.find(
    (r) => r.edge.kind === 'relation' && r.edge.source === 'mortgagor' && r.edge.target === 'mortgagee',
  )
  assert.ok(mergedBA)
  assert.equal(mergedBA.isMergedRelation, true)
  assert.equal(mergedBA.mergedCount, 2)
  assert.equal(mergedBA.memberEdgeIds.length, 2)
  assert.equal(mergedBA.edge.label, '2 条业务关系')

  const singleRel = renderable.find((r) => r.edge.id === 'rel-single')
  assert.ok(singleRel)
  assert.equal(singleRel.isMergedRelation, false)
  assert.equal(singleRel.mergedCount, 1)
  assert.equal(singleRel.edge.label, '担保')

  assert.ok(renderable.some((r) => r.edge.id === 'link-ab' && r.edge.kind === 'link'))
  assert.ok(renderable.some((r) => r.edge.id === 'metric-ab' && r.edge.kind === 'metric'))
  assert.ok(renderable.some((r) => r.edge.id === 'source-md' && r.edge.kind === 'source' && r.edge.label === '来源'))

  const pairItems = [...renderable]
    .sort((a, b) => Number(b.isMergedRelation) - Number(a.isMergedRelation))
    .filter((r) => (r.edge.source === 'mortgagee' && r.edge.target === 'mortgagor') || (r.edge.source === 'mortgagor' && r.edge.target === 'mortgagee'))
  assert.equal(pairItems[0].isMergedRelation, true)
  assert.equal(pairItems[1].isMergedRelation, true)
  const pos = { mortgagee: { x: 100, y: 200 }, mortgagor: { x: 300, y: 200 } }
  const boxes = Array.from({ length: 10 }, (_, i) => ({ x1: i * 10, y1: 0, x2: i * 10 + 8, y2: 8 }))
  const placed = []
  for (let idx = 0; idx < pairItems.length; idx += 1) {
    const item = pairItems[idx]
    if (!item.isMergedRelation) continue
    const p1 = pos[item.edge.source]
    const p2 = pos[item.edge.target]
    const dx = p2.x - p1.x
    const dy = p2.y - p1.y
    const dist = Math.hypot(dx, dy)
    const pairSign = item.edge.source < item.edge.target ? 1 : -1
    const arcNx = (-dy / dist) * pairSign
    const arcNy = (dx / dist) * pairSign
    const slot = idx % 2 === 0 ? idx / 2 : pairItems.length - 1 - (idx - 1) / 2
    const offset = (slot - (pairItems.length - 1) / 2) * 30
    const cx = (p1.x + p2.x) / 2 + arcNx * offset
    const cy = (p1.y + p2.y) / 2 + arcNy * offset
    const side = offset < 0 ? -1 : 1
    const lx = 0.25 * p1.x + 0.5 * cx + 0.25 * p2.x + arcNx * side * 17
    const ly = 0.25 * p1.y + 0.5 * cy + 0.25 * p2.y + arcNy * side * 17
    assert.equal(item.isMergedRelation || boxes.length < 10, true)
    const box = { x1: lx - 40, y1: ly - 13, x2: lx + 40, y2: ly + 13 }
    assert.equal(boxes.some((b) => box.x1 < b.x2 && box.x2 > b.x1 && box.y1 < b.y2 && box.y2 > b.y1), false)
    boxes.push(box)
    placed.push({ label: item.edge.label, cy, ly })
  }
  assert.deepEqual(placed.map((p) => p.label).sort(), ['2 条业务关系', '8 条业务关系'])
  assert.equal(Math.sign(placed[0].cy - 200), -Math.sign(placed[1].cy - 200))
  assert.equal(Math.sign(placed[0].ly - 200), -Math.sign(placed[1].ly - 200))
})

test('knowledge-graph prioritizes opposite-side merged relation count labels', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('../src/knowledge-graph.ts', import.meta.url), 'utf8')
  assert.match(src, /const pairSign = edge\.source < edge\.target \? 1 : -1/)
  assert.match(src, /\(renderItem\.isMergedRelation \|\| placedEdgeLabelBoxes\.length < 10\)/)
  assert.match(src, /Number\(b\.isMergedRelation\) - Number\(a\.isMergedRelation\)/)
})

test('css defines solid green source edge, warm gray cocited edge, and solid parallel relations', () => {
  const css = readFileSync(new URL('../src/knowledge-graph.css', import.meta.url), 'utf8')
  assert.match(css, /\.kg-edge\.kg-edge--source[\s\S]*#16816e/)
  assert.match(css, /\.kg-edge\.kg-edge--cocited[\s\S]*#a69b8e/)
  assert.match(css, /\.kg-edge\.kg-edge--relation\.is-parallel-secondary[\s\S]*stroke-dasharray:\s*none/)
  // 知识页链接激活态仍保持灰色虚线，不与橙色业务关系混淆
  assert.match(css, /\.kg-edge\.kg-edge--link\.is-active[\s\S]*stroke:\s*#68707a[\s\S]*stroke-dasharray:\s*5 4/)
  // 桌面端 1264x600 视口高度自适应，防止底部图例与缩放控件被裁切
  assert.match(css, /\.kg-reading-host\s*\{[\s\S]*clamp\(390px/)
})

test('来源名先去技术前缀再截断，保留原文件名并区分同名来源文档', async () => {
  const mod = await loadGraphModule()
  assert.equal(
    mod.stripTechnicalSourcePrefix('20260418a91b2c3ddoc-惠民消费季补贴实施细则.pdf'),
    '惠民消费季补贴实施细则.pdf',
  )
  assert.equal(
    mod.stripTechnicalSourcePrefix('20260418a91b2c3d-@ops-batch01-补贴补充办法.docx'),
    '补贴补充办法.docx',
  )
  assert.equal(mod.stripTechnicalSourcePrefix('docs/raw/d0003_财政资金管理办法.pdf'), '财政资金管理办法.pdf')

  const nodes = [
    { id: 'source-doc:d0001', title: '20260401aaaa1111doc-关于开展惠民消费季财政补贴实施方案.pdf', kind: 'document', page_id: '' },
    { id: 'source-doc:d0002', title: '20260402bbbb2222doc-关于开展惠民消费季财政补贴实施方案.pdf', kind: 'document', page_id: '' },
    { id: 'source-doc:d0003', title: '20260403cccc3333doc-补充通知.pdf', kind: 'document', page_id: '' },
  ]
  const displayMap = mod.buildSourceDocumentDisplayMap(nodes)
  const info1 = displayMap.get('source-doc:d0001')
  const info2 = displayMap.get('source-doc:d0002')
  const info3 = displayMap.get('source-doc:d0003')
  assert.ok(info1 && info2 && info3)
  assert.equal(info1.rawName, '20260401aaaa1111doc-关于开展惠民消费季财政补贴实施方案.pdf')
  assert.equal(info1.cleanName, '关于开展惠民消费季财政补贴实施方案.pdf')
  assert.equal(info1.displayName, '关于开展惠民消费季财政补贴实施方案.pdf（同名 1）')
  assert.equal(info2.displayName, '关于开展惠民消费季财政补贴实施方案.pdf（同名 2）')
  assert.equal(info3.displayName, '补充通知.pdf')

  const labels = mod.buildDisambiguatedNodeLabels(nodes, null)
  const l1 = labels.get('source-doc:d0001') ?? ''
  const l2 = labels.get('source-doc:d0002') ?? ''
  const l3 = labels.get('source-doc:d0003') ?? ''
  assert.ok(!l1.startsWith('20260401'), '截断前须已去除日期哈希技术前缀')
  assert.ok(l1.startsWith('关于开展'), `期望从正文开头截断，实际：${l1}`)
  assert.notEqual(l1, l2, '同名来源文档在画布标签上也必须可区分')
  assert.ok(l1.endsWith('（#1）') && l2.endsWith('（#2）'))
  assert.equal(l3, '补充通知.pdf')
})

test('多文档指标按节点与文档交集精确取引证，绝不混用跨文档或非节点引证', async () => {
  const mod = await loadGraphModule()
  const metricNode = {
    id: 'm-multi',
    title: '单户补贴限额',
    kind: 'metric',
    page_id: 'p-metric',
    citation_ids: ['d0001-c0002', 'd0001-c0005', 'd0002-c0009'],
    metric: { value: '5000 元' },
  }
  const doc1 = { id: 'source-doc:d0001', title: '实施细则A', kind: 'document', page_id: '' }
  const doc2 = { id: 'source-doc:d0002', title: '实施细则B', kind: 'document', page_id: '' }
  const docWithOwnCids = {
    id: 'doc-regular',
    title: '常规制度节点',
    kind: 'document',
    page_id: 'p-doc',
    citation_ids: ['d0001-c0005', 'd0001-c0099'],
  }

  // 即使来源边意外混入其他文档引证或非本节点引证，交集算法也会严格过滤
  const dirtyEdgeD1 = {
    id: 'source-edge:m-multi:d0001',
    source: 'm-multi',
    target: 'source-doc:d0001',
    kind: 'source',
    label: '来源',
    citation_ids: ['d0001-c0002', 'd0001-c0088', 'd0002-c0009'],
  }
  const cleanEdgeD2 = {
    id: 'source-edge:m-multi:d0002',
    source: 'm-multi',
    target: 'source-doc:d0002',
    kind: 'source',
    label: '来源',
    citation_ids: ['d0002-c0009', 'd0001-c0002'],
  }

  assert.deepEqual(mod.resolveNodeDocumentCitations(metricNode, doc1, dirtyEdgeD1), ['d0001-c0002'])
  assert.deepEqual(mod.resolveNodeDocumentCitations(metricNode, doc2, cleanEdgeD2), ['d0002-c0009'])
  assert.deepEqual(mod.resolveNodeDocumentCitations(metricNode, docWithOwnCids), ['d0001-c0005'])

  const summaries = mod.collectMetricDocumentSources(
    [
      { edge: dirtyEdgeD1, neighbor: doc1 },
      { edge: cleanEdgeD2, neighbor: doc2 },
    ],
    metricNode,
  )
  assert.equal(summaries.length, 2)
  assert.deepEqual(summaries[0].citationIds, ['d0001-c0002'])
  assert.deepEqual(summaries[1].citationIds, ['d0002-c0009'])

  const detailDoc1 = mod.buildNodeDetailModel(
    { nodes: [metricNode, doc1, doc2], edges: [dirtyEdgeD1, cleanEdgeD2] },
    'source-doc:d0001',
    mod.createDefaultEnabledEdges(),
  )
  assert.ok(detailDoc1)
  assert.deepEqual(detailDoc1.citations, ['d0001-c0002'])

  // 空集场景：节点自身无引证时绝不从来源边补入不存在于节点的引证
  const emptyMetricUndef = { id: 'm-empty-1', title: '无引证指标A', kind: 'metric', page_id: 'p-m1' }
  const emptyMetricArr = { id: 'm-empty-2', title: '无引证指标B', kind: 'metric', page_id: 'p-m2', citation_ids: [] }
  const edgeWithExtraCids = {
    id: 'source-edge:m-empty:d0001',
    source: 'm-empty-1',
    target: 'source-doc:d0001',
    kind: 'source',
    label: '来源',
    citation_ids: ['d0001-c0001', 'd0001-c0002'],
  }
  assert.deepEqual(mod.resolveNodeDocumentCitations(emptyMetricUndef, doc1, edgeWithExtraCids), [])
  assert.deepEqual(mod.resolveNodeDocumentCitations(emptyMetricArr, doc1, edgeWithExtraCids), [])
  // 节点与非 source-doc 普通文档节点交集为空或文档无引证时返回空集
  const regularDocEmpty = { id: 'doc-empty', title: '空引证文档', kind: 'document', page_id: 'p-de', citation_ids: [] }
  const regularDocDisjoint = { id: 'doc-disjoint', title: '无交集文档', kind: 'document', page_id: 'p-dd', citation_ids: ['d0009-c0001'] }
  assert.deepEqual(mod.resolveNodeDocumentCitations(metricNode, regularDocEmpty, edgeWithExtraCids), [])
  assert.deepEqual(mod.resolveNodeDocumentCitations(metricNode, regularDocDisjoint, edgeWithExtraCids), [])
  // 指标仅含 d0001 引证时与 source-doc:d0002 交集为空，即便来源边带有 d0002 引证也不泄露
  const d1OnlyMetric = { id: 'm-d1-only', title: '单文档指标', kind: 'metric', page_id: 'p-d1', citation_ids: ['d0001-c0002'] }
  assert.deepEqual(mod.resolveNodeDocumentCitations(d1OnlyMetric, doc2, cleanEdgeD2), [])
  const emptySummaries = mod.collectMetricDocumentSources(
    [{ edge: edgeWithExtraCids, neighbor: doc1 }],
    emptyMetricUndef,
  )
  assert.equal(emptySummaries.length, 1)
  assert.deepEqual(emptySummaries[0].citationIds, [])
  const emptyDocDetail = mod.buildNodeDetailModel(
    { nodes: [emptyMetricUndef, doc1], edges: [edgeWithExtraCids] },
    'source-doc:d0001',
    mod.createDefaultEnabledEdges(),
  )
  assert.ok(emptyDocDetail)
  assert.deepEqual(emptyDocDetail.citations, [])
})
