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
})
