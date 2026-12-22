// 自测命令：
//   node --test frontend/tests/knowledge-graph.test.mjs
//   npx --prefix frontend tsc --noEmit
//   npm --prefix frontend run build
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

test('legacy title MW/mW dedupe and hit circle css', async () => {
  const m = await loadGraphModule()
  const g = { nodes: [{ id: 'e1', title: '甲', kind: 'entity', page_id: 'p1', citation_ids: ['c1'] }, { id: 'l1', title: '18 MW', kind: 'metric', page_id: 'p1', citation_ids: ['c1'] }, { id: 'l2', title: '18 mW', kind: 'metric', page_id: 'p1', citation_ids: ['c1'] }], edges: [] }
  assert.deepEqual(m.findCoCitedMetricNodes(g, g.nodes[0], 10).map((x) => x.metricNode.id).sort(), ['l1', 'l2'])
  const css = readFileSync(new URL('../src/knowledge-graph.css', import.meta.url), 'utf8')
  const hitRule = css.match(/[^{}]*circle\.kg-node-hit[^{]*\{[^}]*\}/)?.[0] ?? ''
  assert.match(hitRule, /fill:\s*transparent\s*!important/)
  assert.match(hitRule, /stroke:\s*none\s*!important/)
  assert.match(hitRule, /opacity:\s*0\s*!important/)
  assert.match(hitRule, /pointer-events:\s*all/)
})

test('MW/mW dedupe, page filter, citation priority, label clean', async () => {
  const m = await loadGraphModule()
  const g = { nodes: [{ id: 'e1', title: '甲', kind: 'entity', page_id: 'p1', citation_ids: ['c1'] }, { id: 'd1', title: '报', kind: 'document', page_id: 'p1', citation_ids: ['c1'] }, { id: 'pg', title: '页', kind: 'page', page_id: 'p1', citation_ids: ['c1'] }, { id: 'e0', title: '空', kind: 'entity', page_id: 'p2', citation_ids: [] }, { id: 'm1', title: '容量', kind: 'metric', page_id: 'p1', citation_ids: ['c1'], metric: { value: '18', unit: 'MW' } }, { id: 'm2', title: '容量', kind: 'metric', page_id: 'p1', citation_ids: ['c1'], metric: { value: '18', unit: 'mW' } }, { id: 'v1', title: '功率', kind: 'metric', page_id: 'p1', citation_ids: ['c1'], metric: { value: '18MW' } }, { id: 'v2', title: '功率', kind: 'metric', page_id: 'p1', citation_ids: ['c1'], metric: { value: '18mW' } }], edges: [] }
  assert.deepEqual(m.findCoCitedMetricNodes(g, g.nodes[0], 10).map((x) => x.metricNode.id).sort(), ['m1', 'm2', 'v1', 'v2'])
  assert.deepEqual(m.findCoCitedEntityNodes(g, g.nodes[4], 10).map((x) => x.entityNode.id).sort(), ['d1', 'e1'])
  const run = (vn, ve, s) => m.augmentFullViewWithCoCited(g, vn, ve, s.id, { relationship: true, link: true, metric: true })
  const re = run([g.nodes[0]], [], g.nodes[0])
  assert.equal(re.edges.length, 2)
  for (const e of re.edges) { assert.equal(m.isCoCitedVirtualEdge(e), true); assert.equal(e.label, '同一引证'); assert.equal(e.source, 'e1'); assert.ok(['m1', 'm2', 'v1', 'v2'].includes(e.target)); assert.deepEqual(e.citation_ids, ['c1']) }
  const rm = run([g.nodes[4]], [], g.nodes[4])
  assert.equal(rm.hasCoCitedSelection, true)
  assert.deepEqual(rm.edges.map((e) => e.source).sort(), ['d1', 'e1'])
  for (const e of rm.edges) { assert.equal(m.isCoCitedVirtualEdge(e), true); assert.equal(e.label, '同一引证'); assert.equal(e.target, 'm1'); assert.deepEqual(e.citation_ids, ['c1']) }
  assert.equal(run([g.nodes[2]], [], g.nodes[2]).edges.length, 0)
  const r0 = run([g.nodes[3]], [], g.nodes[3])
  assert.deepEqual([r0.edges.length, r0.nodes.map((n) => n.id), g.nodes.length, g.edges.length], [0, ['e0'], 8, 0])
  assert.deepEqual(m.prioritizeCoCitedCitations(['c0', 'c1'], ['c1']), ['c1', 'c0'])
  assert.equal(m.sanitizeGraphNodeLabel('中文全名（简称）', '中文全名（简称…'), '中文全名')
  assert.equal(m.sanitizeGraphNodeLabel('中文全名（简称）', '中文全名（简称）'), '中文全名（简称）')
})

test('co-cited dedupe prioritizes exact citations, keeps distinct calibers, and augments full view safely', async () => {
  const mod = await loadGraphModule()
  const graph = {
    nodes: [
      { id: 'e1', title: '实体甲', kind: 'entity', page_id: 'p1', citation_ids: ['c1', 'c2'] },
      { id: 'e2', title: '实体乙', kind: 'entity', page_id: 'p1', citation_ids: ['c1', 'c2'] },
      { id: 'e_dir', title: '直连实体', kind: 'entity', page_id: 'p1', citation_ids: ['c1', 'c2'] },
      { id: 'm1', title: '存款余额', kind: 'metric', page_id: 'p1', citation_ids: ['c1', 'c2'], metric: { value: '100', unit: '亿', period: '2024', scope: '并表' } },
      { id: 'm2', title: '存款余额', kind: 'metric', page_id: 'p1', citation_ids: ['c1', 'c2'], metric: { value: '100', unit: '亿', period: '2024', scope: '并表' } },
      { id: 'm3', title: '存款余额', kind: 'metric', page_id: 'p1', citation_ids: ['c1', 'c2'], metric: { value: '100', unit: '亿', period: '2024', scope: '母行' } },
      { id: 'm_part', title: '部分重合指标', kind: 'metric', page_id: 'p1', citation_ids: ['c1'] },
      { id: 'm_none', title: '无交集反例', kind: 'metric', page_id: 'p1', citation_ids: ['c10'] },
    ],
    edges: [{ id: 'dir1', source: 'e_dir', target: 'm_part', kind: 'metric', label: '指标' }],
  }
  const items = mod.findCoCitedMetricNodes(graph, graph.nodes[0], 5)
  assert.deepEqual(items.map((i) => i.metricNode.id), ['m1', 'm3', 'm_part'])
  const aug = mod.augmentFullViewWithCoCited(graph, [graph.nodes[0]], graph.edges, 'e1', { metric: true })
  assert.equal(aug.hasCoCitedSelection, true)
  assert.equal(aug.edges.filter(mod.isCoCitedVirtualEdge).length, 2)
  assert.equal(graph.edges.length, 1)
  assert.equal(mod.augmentFullViewWithCoCited(graph, [graph.nodes[2]], graph.edges, 'e_dir', { metric: true }).hasCoCitedSelection, false)
  // 关闭指标归属开关时仍保留同一引证辅助提示，且该状态下无真实归属边
  const metricOff = mod.augmentFullViewWithCoCited(graph, [graph.nodes[0]], graph.edges.filter((e) => e.kind !== 'metric'), 'e1', { metric: false })
  assert.equal(metricOff.hasCoCitedSelection, true)
  assert.ok(metricOff.edges.filter(mod.isCoCitedVirtualEdge).length >= 2)
  assert.equal(metricOff.edges.filter((e) => e.kind === 'metric' && !mod.isCoCitedVirtualEdge(e)).length, 0)
  const rev = mod.augmentFullViewWithCoCited(graph, [graph.nodes[0]], graph.edges, 'm1', { metric: true })
  assert.equal(rev.hasCoCitedSelection, true)
  assert.ok(rev.nodes.some((n) => n.id === 'm1'))
  assert.equal(mod.augmentFullViewWithCoCited(graph, [], graph.edges, 'm_none', { metric: true }).hasCoCitedSelection, false)
})

test('buildDisambiguatedNodeLabels uses middle ellipsis only for collided long prefixes', async () => {
  const mod = await loadGraphModule()
  const labels = mod.buildDisambiguatedNodeLabels([
    { id: 'a', title: '某大型商业银行零售业务数字化转型指标（存款余额）', kind: 'entity', page_id: 'p1' },
    { id: 'b', title: '某大型商业银行零售业务数字化转型指标（贷款余额）', kind: 'entity', page_id: 'p1' },
    { id: 'c', title: '独立短名节点', kind: 'entity', page_id: 'p1' },
  ], null)
  assert.notEqual(labels.get('a'), labels.get('b'))
  assert.match(labels.get('a') ?? '', /….*余额/)
  assert.equal(labels.get('c'), '独立短名节点')
})

test('applyPageLabelsToGraph localizes non-metric nodes and preserves metrics and edges', async () => {
  const mod = await loadGraphModule()
  const graph = {
    nodes: [
      { id: 'n1', title: 'ent_alpha_001', kind: 'entity', page_id: 'pages/alpha.md', citation_ids: ['c1'] },
      { id: 'n2', title: 'ent_unmapped', kind: 'entity', page_id: 'pages/missing.md' },
      { id: 'm1', title: '营业收入', kind: 'metric', page_id: 'pages/alpha.md', citation_ids: ['c1'] },
    ],
    edges: [{ id: 'e1', source: 'n1', target: 'n2', kind: 'related', label: '控股股东' }],
  }
  const labels = [{ page_id: 'pages/alpha.md', title: '阿尔法集团' }]
  const localized = mod.applyPageLabelsToGraph(graph, labels)

  assert.equal(localized.nodes[0].title, '阿尔法集团')
  assert.equal(localized.nodes[1].title, 'ent_unmapped')
  assert.equal(localized.nodes[2].title, '营业收入')
  assert.deepEqual(localized.edges, graph.edges)
})

test('selectDefaultFocalNodeId picks connected cited node with 3 to 6 distinct neighbors', async () => {
  const mod = await loadGraphModule()
  const graph = {
    nodes: [
      { id: 'hub', title: '大中心', kind: 'entity', page_id: 'p_hub', citation_ids: ['c0'] },
      { id: 'ideal', title: '核心主体', kind: 'entity', page_id: 'p_ideal', citation_ids: ['c1'] },
      { id: 'nocite', title: '无引文节点', kind: 'entity', page_id: 'p_nc' },
      { id: 'unlinked', title: '未连线节点', kind: 'entity', page_id: 'p_u', citation_ids: ['c2'] },
      { id: 'a1', title: '邻1', kind: 'entity', page_id: 'p1' },
      { id: 'a2', title: '邻2', kind: 'entity', page_id: 'p2' },
      { id: 'a3', title: '邻3', kind: 'entity', page_id: 'p3' },
      { id: 'a4', title: '邻4', kind: 'entity', page_id: 'p4' },
      { id: 'b1', title: '远1', kind: 'entity', page_id: 'p5' },
      { id: 'b2', title: '远2', kind: 'entity', page_id: 'p6' },
      { id: 'b3', title: '远3', kind: 'entity', page_id: 'p7' },
      { id: 'b4', title: '远4', kind: 'entity', page_id: 'p8' },
    ],
    edges: [
      { id: 'e1', source: 'ideal', target: 'a1', kind: 'owns', label: '控股' },
      { id: 'e2', source: 'ideal', target: 'a2', kind: 'owns', label: '参股' },
      { id: 'e3', source: 'ideal', target: 'a3', kind: 'owns', label: '合作' },
      { id: 'e4', source: 'ideal', target: 'a4', kind: 'owns', label: '担保' },
      { id: 'e5', source: 'hub', target: 'a1', kind: 'owns', label: '关联' },
      { id: 'e6', source: 'hub', target: 'a2', kind: 'owns', label: '关联' },
      { id: 'e7', source: 'hub', target: 'a3', kind: 'owns', label: '关联' },
      { id: 'e8', source: 'hub', target: 'a4', kind: 'owns', label: '关联' },
      { id: 'e9', source: 'hub', target: 'b1', kind: 'owns', label: '关联' },
      { id: 'e10', source: 'hub', target: 'b2', kind: 'owns', label: '关联' },
      { id: 'e11', source: 'hub', target: 'b3', kind: 'owns', label: '关联' },
      { id: 'e12', source: 'hub', target: 'b4', kind: 'owns', label: '关联' },
      { id: 'e13', source: 'nocite', target: 'b1', kind: 'owns', label: '客户' },
      { id: 'e14', source: 'nocite', target: 'b2', kind: 'owns', label: '客户' },
      { id: 'e15', source: 'nocite', target: 'b3', kind: 'owns', label: '客户' },
    ],
  }

  assert.equal(mod.selectDefaultFocalNodeId(graph), 'ideal')
  assert.equal(mod.selectDefaultFocalNodeId(graph, { owns: false }), null)
})

test('computeFocusCenteredLayout centers focus and separates neighbors from background', async () => {
  const mod = await loadGraphModule()
  const graph = {
    nodes: [
      { id: 'f', title: '焦点', kind: 'entity', page_id: 'pf' },
      { id: 'n1', title: '邻1', kind: 'entity', page_id: 'p1' },
      { id: 'n2', title: '邻2', kind: 'entity', page_id: 'p2' },
      { id: 'n3', title: '邻3', kind: 'entity', page_id: 'p3' },
      { id: 'n4', title: '邻4', kind: 'entity', page_id: 'p4' },
      { id: 'bg1', title: '远1', kind: 'entity', page_id: 'pb1' },
      { id: 'bg2', title: '远2', kind: 'entity', page_id: 'pb2' },
    ],
    edges: [
      { id: 'e1', source: 'f', target: 'n1', kind: 'related', label: '持股' },
      { id: 'e2', source: 'f', target: 'n2', kind: 'related', label: '供应' },
      { id: 'e3', source: 'f', target: 'n3', kind: 'related', label: '客户' },
      { id: 'e4', source: 'f', target: 'n4', kind: 'related', label: '担保' },
      { id: 'e5', source: 'bg1', target: 'bg2', kind: 'related', label: '关联' },
    ],
  }
  const base = new Map(graph.nodes.map((n, i) => [n.id, { x: 100 + i * 30, y: 120 + i * 20 }]))
  const laidOut = mod.computeFocusCenteredLayout(graph, base, 'f', 1000, 680)

  assert.deepEqual(laidOut.get('f'), { x: 500, y: 340 })
  const n1 = laidOut.get('n1')
  const n2 = laidOut.get('n2')
  const bg1 = laidOut.get('bg1')
  assert.ok(n1 && n2 && bg1)
  assert.ok(Math.hypot(n1.x - n2.x, n1.y - n2.y) > 120)
  assert.ok(Math.hypot(bg1.x - 500, bg1.y - 340) > Math.hypot(n1.x - 500, n1.y - 340))
})

test('formatShortEdgeLabel preserves real short labels and trims long strings without inventing text', async () => {
  const mod = await loadGraphModule()
  assert.equal(mod.formatShortEdgeLabel(undefined), '')
  assert.equal(mod.formatShortEdgeLabel('   '), '')
  assert.equal(mod.formatShortEdgeLabel('控股股东'), '控股股东')
  const shortened = mod.formatShortEdgeLabel('持有该公司超过百分之五十表决权股份')
  assert.ok(shortened.endsWith('…'))
  assert.ok(Array.from(shortened).length <= 9)
})

test('citation snippet url and formatter handle zh line range and empty payloads safely', async () => {
  const mod = await loadGraphModule()
  assert.equal(
    mod.buildCitationSnippetUrl('run 01/a', 'cit#9'),
    '/api/v1/runs/run%2001%2Fa/citations/cit%239',
  )
  const multi = mod.formatCitationSnippet({
    doc_id: 'd1',
    zh: { start: 18, end: 22, excerpt: '  报告期内公司主营业务保持稳健增长。  ' },
  })
  assert.deepEqual(multi, {
    lineLabel: '第 18-22 行',
    excerpt: '报告期内公司主营业务保持稳健增长。',
  })
  const single = mod.formatCitationSnippet({ doc_id: 'd1', zh: { start: 7, end: 7, excerpt: '单行摘录' } })
  assert.deepEqual(single, { lineLabel: '第 7 行', excerpt: '单行摘录' })
  assert.equal(mod.formatCitationSnippet({ doc_id: 'd1', zh: { start: 1, end: 2, excerpt: '   ' } }), null)
})

test('findCoCitedMetricNodes returns at most 3 exact citation-matched metrics without implying edges', async () => {
  const mod = await loadGraphModule()
  const focus = { id: 'e1', title: '主体甲', kind: 'entity', page_id: 'p1', citation_ids: ['cit_a', 'cit_b'] }
  const graph = {
    nodes: [
      focus,
      { id: 'm1', title: '指标1', kind: 'metric', page_id: 'p1', citation_ids: ['cit_a', 'cit_b'], metric: { value: '10' } },
      { id: 'm2', title: '指标2', kind: 'metric', page_id: 'p1', citation_ids: ['cit_a'], metric: { value: '20' } },
      { id: 'm3', title: '指标3', kind: 'metric', page_id: 'p1', citation_ids: ['cit_b'], metric: { value: '30' } },
      { id: 'm4', title: '指标4', kind: 'metric', page_id: 'p1', citation_ids: ['cit_a'], metric: { value: '40' } },
      { id: 'm_diff', title: '不同引证指标', kind: 'metric', page_id: 'p1', citation_ids: ['cit_x'], metric: { value: '50' } },
    ],
    edges: [],
  }
  const matches = mod.findCoCitedMetricNodes(graph, focus, 3)
  assert.equal(matches.length, 3)
  assert.equal(matches[0].metricNode.id, 'm1')
  assert.ok(matches.every((m) => m.metricNode.id !== 'm_diff'))
  assert.deepEqual(mod.findCoCitedMetricNodes(graph, graph.nodes[1], 3), [])
})

test('knowledge-graph css and ts preserve independent white drawer and textContent citation rendering', () => {
  const css = readFileSync(new URL('../src/knowledge-graph.css', import.meta.url), 'utf8')
  const ts = readFileSync(new URL('../src/knowledge-graph.ts', import.meta.url), 'utf8')
  assert.match(css, /\.kg-detail\s*\{[\s\S]*?flex:\s*0\s+0\s+304px/)
  assert.match(css, /\.kg-detail\s*\{[\s\S]*?background:\s*#ffffff/)
  assert.match(css, /\.kg-detail\[hidden\]\s*\{\s*display:\s*none;/)
  assert.match(ts, /getPageLabels\?:\s*\(\(\)\s*=>\s*readonly\s*\{\s*page_id:\s*string;\s*title:\s*string\s*\}\[\]\)/)
  assert.match(ts, /textEl\.textContent\s*=\s*snippet\.excerpt/)
})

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

const kg = await loadGraphModule()
const { test: kgRedesignTest } = await import('node:test')
const { default: kgAssert } = await import('node:assert/strict')

function buildSyntheticLargeGraph() {
  const nodes = []
  const edges = []
  for (let i = 0; i < 25; i += 1) {
    const kind = i % 7 === 0 ? 'document' : i % 5 === 0 ? 'page' : i >= 21 ? 'metric' : 'entity'
    const title =
      i === 0
        ? '商业银行资本充足率与拨备覆盖率综合管理核心主体（2026修订版）'
        : i === 1
          ? 'Core Tier 1 Capital Adequacy Governance Framework'
          : `核心业务节点_${String(i + 1).padStart(2, '0')}_流动性与风险管理`
    nodes.push({ id: `core_${i}`, title, kind, page_id: `pg_core_${i % 6}` })
  }
  const seen = new Set()
  const addEdge = (u, v, kind) => {
    if (u === v) return
    const key = u < v ? `${u}-${v}-${kind}` : `${v}-${u}-${kind}`
    if (seen.has(key)) return
    seen.add(key)
    edges.push({ id: `e_${edges.length}`, source: `core_${u}`, target: `core_${v}`, kind })
  }
  for (let i = 1; i < 22; i += 1) addEdge(i % 4, i, i % 3 === 0 ? 'link' : 'relation')
  for (let i = 0; i < 22 && edges.length < 56; i += 1) {
    addEdge(i, (i + 3) % 22, 'relation')
    if (edges.length < 56) addEdge(i, (i + 7) % 22, i % 4 === 0 ? 'metric' : 'relation')
  }
  addEdge(22, 23, 'relation')
  addEdge(23, 24, 'link')
  addEdge(22, 24, 'metric')
  addEdge(0, 5, 'link')
  for (let m = 0; m < 105; m += 1) {
    nodes.push({
      id: `iso_metric_${m}`,
      title: `游离财务指标_${String(m + 1).padStart(3, '0')}_年度同比增幅`,
      kind: 'metric',
      page_id: m < 80 ? `pg_core_${m % 6}` : `pg_orphan_${m}`,
    })
  }
  return { nodes, edges }
}

function testNodeRadius(node, deg) {
  if (node.kind === 'metric') return 9.5
  if (node.kind === 'document') return 10.5
  if (node.kind === 'page') return 9
  return Math.min(14, 9 + Math.sqrt(Math.max(0, deg)) * 1.45)
}

function boxesHit(a, b) {
  return !(a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)
}

function boxHitsNode(box, x, y, r) {
  const nx = Math.max(box.left, Math.min(x, box.right))
  const ny = Math.max(box.top, Math.min(y, box.bottom))
  const dx = x - nx
  const dy = y - ny
  return dx * dx + dy * dy < r * r
}

kgRedesignTest('partitionVisibleCoreGraph separates core network and handles edge cases', () => {
  const large = buildSyntheticLargeGraph()
  kgAssert.equal(large.nodes.length, 130)
  kgAssert.equal(large.edges.length, 60)

  const allOn = kg.partitionVisibleCoreGraph(large, { relation: true, metric: true, link: true })
  kgAssert.equal(allOn.visibleNodes.length, 25)
  kgAssert.equal(allOn.visibleEdges.length, 60)
  kgAssert.equal(allOn.unlinkedNodes.length, 105)
  kgAssert.equal(allOn.usedFallbackAllNodes, false)

  const allOff = kg.partitionVisibleCoreGraph(large, { relation: false, metric: false, link: false })
  kgAssert.equal(allOff.visibleEdges.length, 0)
  kgAssert.equal(allOff.visibleNodes.length, 130)
  kgAssert.equal(allOff.usedFallbackAllNodes, true)

  const empty = kg.partitionVisibleCoreGraph({ nodes: [], edges: [] }, { relation: true, metric: true, link: true })
  kgAssert.equal(empty.visibleNodes.length, 0)
  kgAssert.equal(empty.unlinkedNodes.length, 0)

  const pureIsolated = kg.partitionVisibleCoreGraph(
    { nodes: large.nodes.slice(25, 37), edges: [] },
    { relation: true, metric: true, link: true },
  )
  kgAssert.equal(pureIsolated.visibleNodes.length, 12)
  kgAssert.equal(pureIsolated.unlinkedNodes.length, 12)
  kgAssert.equal(pureIsolated.usedFallbackAllNodes, true)
})

kgRedesignTest('computeVisibleGraphLayout produces deterministic non-overlapping organic spread', () => {
  const large = buildSyntheticLargeGraph()
  const core = kg.partitionVisibleCoreGraph(large, { relation: true, metric: true, link: true })
  const coreGraph = { nodes: core.visibleNodes, edges: core.visibleEdges }
  const posA = kg.computeVisibleGraphLayout(coreGraph)
  const posB = kg.computeVisibleGraphLayout(coreGraph)
  kgAssert.equal(posA.size, 25)

  const pts = []
  for (const node of core.visibleNodes) {
    const a = posA.get(node.id)
    const b = posB.get(node.id)
    kgAssert.ok(a && b && Number.isFinite(a.x) && Number.isFinite(a.y))
    kgAssert.equal(a.x, b.x)
    kgAssert.equal(a.y, b.y)
    pts.push(a)
  }
  let minDist = Infinity
  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (let i = 0; i < pts.length; i += 1) {
    minX = Math.min(minX, pts[i].x)
    maxX = Math.max(maxX, pts[i].x)
    minY = Math.min(minY, pts[i].y)
    maxY = Math.max(maxY, pts[i].y)
    for (let j = i + 1; j < pts.length; j += 1) {
      minDist = Math.min(minDist, Math.hypot(pts[i].x - pts[j].x, pts[i].y - pts[j].y))
    }
  }
  kgAssert.ok(minDist >= 68, `expected node spacing >= 68, got ${minDist}`)
  kgAssert.ok(maxX - minX >= 340, 'core layout should spread horizontally')
  kgAssert.ok(maxY - minY >= 240, 'core layout should spread vertically')
  const xCols = new Set(pts.map((p) => Math.round(p.x / 18)))
  const yRows = new Set(pts.map((p) => Math.round(p.y / 18)))
  kgAssert.ok(xCols.size >= 7 && yRows.size >= 6, 'layout should be organic rather than a rigid grid')

  const isoPos = kg.computeVisibleGraphLayout({ nodes: large.nodes.slice(25, 49), edges: [] })
  kgAssert.equal(isoPos.size, 24)
})

kgRedesignTest('computeLabelPlacements guarantees zero label-label and label-node overlaps', () => {
  const large = buildSyntheticLargeGraph()
  const core = kg.partitionVisibleCoreGraph(large, { relation: true, metric: true, link: true })
  const positions = kg.computeVisibleGraphLayout({ nodes: core.visibleNodes, edges: core.visibleEdges })
  const degrees = new Map(core.visibleNodes.map((n) => [n.id, 0]))
  for (const e of core.visibleEdges) {
    degrees.set(e.source, (degrees.get(e.source) ?? 0) + 1)
    degrees.set(e.target, (degrees.get(e.target) ?? 0) + 1)
  }
  const placements = kg.computeLabelPlacements({
    nodes: core.visibleNodes,
    positions,
    degrees,
    mode: 'full',
    selectedId: null,
    neighborIds: new Set(),
    localFocusId: null,
    overviewLabelIds: new Set(['core_0', 'core_1', 'core_2']),
  })
  const visible = [...placements.values()].filter((p) => p.visible)
  kgAssert.ok(visible.length >= 12, `expected >= 12 visible labels, got ${visible.length}`)
  kgAssert.ok(placements.get('core_0').text.endsWith('…'))
  kgAssert.equal(placements.get('core_0').fullTitle, core.visibleNodes[0].title)

  for (let i = 0; i < visible.length; i += 1) {
    for (let j = i + 1; j < visible.length; j += 1) {
      kgAssert.equal(boxesHit(visible[i].box, visible[j].box), false, 'labels must not overlap')
    }
    for (const node of core.visibleNodes) {
      const pt = positions.get(node.id)
      const r = testNodeRadius(node, degrees.get(node.id) ?? 0)
      kgAssert.equal(boxHitsNode(visible[i].box, pt.x, pt.y, r + 2), false, 'label must not cover node')
    }
  }

  const localPlacements = kg.computeLabelPlacements({
    nodes: core.visibleNodes.slice(0, 10),
    positions,
    degrees,
    mode: 'local',
    selectedId: 'core_0',
    neighborIds: new Set(['core_1', 'core_2', 'core_3']),
    localFocusId: 'core_0',
    overviewLabelIds: new Set(['core_0']),
  })
  kgAssert.equal(localPlacements.get('core_0').visible, true)
})

kgRedesignTest('resolveSourcePageTitle hides internal page_id and resolves non-metric title', () => {
  const large = buildSyntheticLargeGraph()
  const nodeMap = new Map(large.nodes.map((n) => [n.id, n]))
  const resolved = kg.resolveSourcePageTitle('pg_core_0', nodeMap)
  kgAssert.ok(resolved && resolved !== 'pg_core_0')
  kgAssert.equal(kg.resolveSourcePageTitle('pg_orphan_90', nodeMap), null)
  kgAssert.equal(kg.resolveSourcePageTitle(null, nodeMap), null)
})

function buildFixtureGraph() {
  return kg.normalizeKnowledgeGraph({
    nodes: [
      { id: 'A', title: '个人住房贷款', kind: 'entity', page_id: 'p-1', citation_ids: ['C1'] },
      { id: 'B', title: '个人客户', kind: 'entity', page_id: 'p-1', citation_ids: ['C1'] },
      { id: 'C', title: '房产抵押', kind: 'entity', page_id: 'p-2', citation_ids: ['C2'] },
      {
        id: 'D',
        title: '贷款期限30年',
        kind: 'metric',
        page_id: 'p-1',
        metric: { value: '30', unit: '年', period: '最长授信期限', definition: '最长30年' },
      },
      { id: 'E', title: '共同借款人', kind: 'entity', page_id: 'p-2' },
      { id: 'F', title: '借款合同', kind: 'document', page_id: 'p-3', citation_ids: ['C3'] },
      { id: 'G', title: '贷后监测', kind: 'entity', page_id: 'p-4' },
      { id: 'P', title: '产品手册页', kind: 'page', page_id: 'p-1' },
    ],
    edges: [
      { id: 'e1', source: 'A', target: 'B', kind: 'relation', label: '申请主体' },
      { id: 'e2', source: 'A', target: 'C', kind: 'relation', label: '担保方式' },
      { id: 'e3', source: 'A', target: 'D', kind: 'metric', label: '期限口径', citation_ids: ['C4'], valid_from: '2025-01', valid_to: '2026-12', qualifier: '首套口径' },
      { id: 'e-cross-1', source: 'B', target: 'C', kind: 'relation', label: '交叉关联' },
      { id: 'e4', source: 'B', target: 'E', kind: 'relation', label: '共同申请' },
      { id: 'e5', source: 'C', target: 'F', kind: 'relation', label: '合同担保' },
      { id: 'e-cross-2', source: 'E', target: 'F', kind: 'relation', label: '签署主体' },
      { id: 'e6', source: 'F', target: 'G', kind: 'relation', label: '贷后流转' },
      { id: 'e-link', source: 'A', target: 'P', kind: 'link', label: '页间链接', page_id: 'p-1' },
    ],
  })
}

test('normalizeKnowledgeGraph 严格校验契约且绝不按共现补边', () => {
  const normalized = kg.normalizeKnowledgeGraph({
    nodes: [
      { id: 'n1', title: '实体甲', kind: 'entity', page_id: 'same-page', citation_ids: ['C1'] },
      { id: 'n2', title: '实体乙', kind: 'entity', page_id: 'same-page', citation_ids: ['C1'] },
      { id: 'n3', title: '指标丙', kind: 'metric', page_id: 'same-page', metric: { value: '30%', unit: '比例' } },
    ],
    edges: [
      { id: 'ok', source: 'n1', target: 'n3', kind: 'metric', label: '归属' },
      { id: 'dangling', source: 'n1', target: 'missing', kind: 'relation' },
      { id: 'self', source: 'n1', target: 'n1', kind: 'relation' },
    ],
  })

  assert.equal(normalized.nodes.length, 3)
  assert.equal(normalized.edges.length, 1)
  assert.equal(normalized.edges[0].id, 'ok')
  assert.throws(() => kg.normalizeKnowledgeGraph({ nodes: 'bad' }), /格式无效/)
})

test('extractLocalSubgraph 默认关闭页间链接，且 1/2 层保留邻居之间已有交叉线', () => {
  const graph = buildFixtureGraph()
  const defaults = kg.createDefaultEnabledEdges()
  assert.equal(defaults.link, false, '页间链接默认应关闭（opt-in）')

  const hop1 = kg.extractLocalSubgraph(graph, 'A', 1, defaults)
  assert.deepEqual(
    hop1.nodes.map((n) => n.id).sort(),
    ['A', 'B', 'C', 'D'],
  )
  const hop1EdgeIds = new Set(hop1.edges.map((e) => e.id))
  assert.ok(hop1EdgeIds.has('e-cross-1'), '1层局部视图应保留邻居 B-C 之间的交叉线')
  assert.ok(hop1.crossEdgeIds.has('e-cross-1'))
  assert.ok(!hop1EdgeIds.has('e4'))
  assert.ok(!hop1EdgeIds.has('e6'))

  const hop2 = kg.extractLocalSubgraph(graph, 'A', 2, defaults)
  assert.deepEqual(
    hop2.nodes.map((n) => n.id).sort(),
    ['A', 'B', 'C', 'D', 'E', 'F'],
  )
  const hop2EdgeIds = new Set(hop2.edges.map((e) => e.id))
  assert.ok(hop2EdgeIds.has('e-cross-1'), '2层局部视图应保留 1 层邻居交叉线')
  assert.ok(hop2EdgeIds.has('e-cross-2'), '2层局部视图应保留 2 层邻居交叉线 E-F')
  assert.ok(!hop2EdgeIds.has('e6'), '3层外节点 G 不应进入 2 层局部视图')
})

test('关系类型筛选可显式开启页间链接并影响局部可达范围', () => {
  const graph = buildFixtureGraph()
  const withLinks = { relation: true, metric: true, link: true }
  const hop1WithLink = kg.extractLocalSubgraph(graph, 'A', 1, withLinks)
  assert.ok(hop1WithLink.nodes.some((n) => n.id === 'P'), '显式开启页间链接后，节点 P 可达')

  const noLinks = kg.createDefaultEnabledEdges()
  const filteredEdges = kg.filterGraphEdges(graph.edges, noLinks)
  assert.ok(filteredEdges.every((e) => e.kind !== 'link'))
  const hop1NoLink = kg.extractLocalSubgraph(graph, 'A', 1, noLinks)
  assert.ok(!hop1NoLink.nodes.some((n) => n.id === 'P'))
  assert.ok(hop1NoLink.edges.some((e) => e.id === 'e-cross-1'))
})

test('全库点选位置不跳、返回全库保留选中状态且可重选', () => {
  const graph = buildFixtureGraph()
  const layout1 = kg.computeFullGraphLayout(graph, 1120, 700)
  const layout2 = kg.computeFullGraphLayout(graph, 1120, 700)
  for (const node of graph.nodes) {
    assert.deepEqual(layout1.get(node.id), layout2.get(node.id), '全库布局必须确定且点选前后不跳动')
  }

  let state = kg.createInitialGraphState()
  state = kg.selectNodeState(state, 'A')
  const highlight = kg.computeSelectionHighlight(graph, state.selectedId, state.enabledEdges)
  assert.ok(highlight.activeNodeIds.has('A'))
  assert.ok(highlight.activeNodeIds.has('B'))
  assert.ok(highlight.activeEdgeIds.has('e1'))
  assert.ok(!highlight.activeEdgeIds.has('e-cross-1'), '全库点选态只高亮直接关系边，不高亮非直连边')

  state = kg.enterLocalModeState(state, graph, 1)
  assert.equal(state.mode, 'local')
  assert.equal(state.focusId, 'A')
  assert.equal(state.hops, 1)

  state = kg.setLocalHopsState(state, 2)
  assert.equal(state.hops, 2)

  state = kg.selectNodeState(state, 'B')
  state = kg.returnToFullModeState(state)
  assert.equal(state.mode, 'full')
  assert.equal(state.selectedId, 'B', '返回全库后应保留当前选中状态')

  state = kg.selectNodeState(state, 'C')
  assert.equal(state.selectedId, 'C', '返回全库后可自由重选其他节点')
})

test('搜索、详情模型与空态处理正常', () => {
  const graph = buildFixtureGraph()
  const matches = kg.searchGraphNodes(graph, '30')
  assert.equal(matches[0]?.id, 'D')
  assert.deepEqual(kg.searchGraphNodes(graph, '不存在的关键词'), [])

  const detail = kg.buildNodeDetailModel(graph, 'A', kg.createDefaultEnabledEdges())
  assert.ok(detail)
  assert.equal(detail.primaryPageId, 'p-1')
  assert.equal(detail.linkedMetrics.length, 1)
  assert.equal(detail.linkedMetrics[0]?.neighbor.id, 'D')
  assert.deepEqual(detail.citations, ['C1'], '节点出处不得混入邻接边的 citation_ids')
  const e3Rel = detail.relations.find((r) => r.edge.id === 'e3')
  assert.deepEqual(e3Rel?.edge.citation_ids, ['C4'])
  assert.equal(e3Rel?.edge.valid_from, '2025-01')
  assert.equal(e3Rel?.edge.qualifier, '首套口径')
  assert.equal(kg.formatMetricValue({ value: '30%', unit: '%' }), '30%')
  assert.equal(kg.formatMetricValue({ value: '30', unit: '年' }), '30 年')

  const empty = kg.normalizeKnowledgeGraph({ nodes: [], edges: [] })
  assert.equal(kg.computeFullGraphLayout(empty).size, 0)
  const emptyLocal = kg.enterLocalModeState(kg.createInitialGraphState(), empty, 1)
  assert.equal(emptyLocal.mode, 'full')
  assert.equal(emptyLocal.focusId, null)
})

test('独立演示虚构数据与真实页面完全隔离', () => {
  const demoSource = readFileSync(new URL('../src/knowledge-graph-demo.ts', import.meta.url), 'utf8')
  const coreSource = readFileSync(new URL('../src/knowledge-graph.ts', import.meta.url), 'utf8')
  const readingSource = readFileSync(new URL('../src/reading.ts', import.meta.url), 'utf8')

  for (const required of [
    '虚构示例',
    '个人住房贷款',
    '个人客户',
    '房产抵押',
    '住房贷款管理办法',
    '贷款期限30年',
    '最低首付比例30%',
    '共同借款人',
    '借款合同',
    '贷款审批',
  ]) {
    assert.ok(demoSource.includes(required), `演示样例缺少关键虚构元素：${required}`)
  }

  assert.ok(!coreSource.includes('DEMO_KNOWLEDGE_GRAPH'), '核心渲染模块不得混入演示虚构数据')
  assert.ok(!readingSource.includes('knowledge-graph-demo'), '真实页面 reading.ts 不得引用演示虚构数据')
  assert.ok(coreSource.includes('/api/v1/runs/${encodeURIComponent(runId)}/graph'), '真实页面须对接后端图谱契约')
})

test('wiki-focus-record 契约严格按唯一 page_id 找实体、按原 edge.id 找关系且找不到不猜测', () => {
  assert.deepEqual(kg.parseWikiFocusRecordDetail({ kind: 'entity', pageId: ' p-ent-1 ' }), {
    kind: 'entity',
    pageId: 'p-ent-1',
  })
  assert.deepEqual(kg.parseWikiFocusRecordDetail({ kind: 'relation', edgeId: ' rel-1 ' }), {
    kind: 'relation',
    edgeId: 'rel-1',
  })
  assert.equal(kg.parseWikiFocusRecordDetail({ kind: 'entity', pageId: '   ' }), null)
  assert.equal(kg.parseWikiFocusRecordDetail({ kind: 'relation', edgeId: '' }), null)
  assert.equal(kg.parseWikiFocusRecordDetail({ kind: 'unknown', id: 'x' }), null)
  assert.equal(kg.parseWikiFocusRecordDetail(null), null)

  const graph = kg.normalizeKnowledgeGraph({
    nodes: [
      { id: 'ent-1', title: '借款人', kind: 'entity', page_id: 'p-unique' },
      { id: 'page-same', title: '借款人知识页', kind: 'page', page_id: 'p-unique' },
      { id: 'ent-dup-1', title: '重名实体A', kind: 'entity', page_id: 'p-dup' },
      { id: 'ent-dup-2', title: '重名实体B', kind: 'entity', page_id: 'p-dup' },
      { id: 'ent-2', title: '贷款行', kind: 'entity', page_id: 'p-bank' },
      { id: 'm-only', title: '利率上限', kind: 'metric', page_id: 'p-metric-only' },
    ],
    edges: [
      { id: 'rel-a-b-1', source: 'ent-1', target: 'ent-2', kind: 'relation', label: '申请贷款', citation_ids: ['d0001-c0001'] },
      { id: 'rel-a-b-2', source: 'ent-1', target: 'ent-2', kind: 'relation', label: '提供抵押', citation_ids: ['d0001-c0002', 'd0002-c0003'] },
      { id: 'rel-b-a-1', source: 'ent-2', target: 'ent-1', kind: 'relation', label: '发放贷款', citation_ids: ['d0001-c0004'] },
      { id: 'link-1', source: 'ent-1', target: 'page-same', kind: 'link', label: '知识页链接' },
    ],
  })

  // 实体按唯一 page_id 匹配（即使同 page_id 存在 page 节点也能唯一命中 entity）
  assert.equal(kg.findUniqueEntityNodeByPageId(graph, 'p-unique')?.id, 'ent-1')
  // 同 page_id 存在多个 entity、仅存在 metric 或缺失时，均返回 null 不猜测
  assert.equal(kg.findUniqueEntityNodeByPageId(graph, 'p-dup'), null)
  assert.equal(kg.findUniqueEntityNodeByPageId(graph, 'p-metric-only'), null)
  assert.equal(kg.findUniqueEntityNodeByPageId(graph, 'p-missing'), null)

  // 关系按原 edge.id 精确定位，不猜测非关系边或缺失 id
  assert.equal(kg.findRelationEdgeById(graph, 'rel-a-b-2')?.id, 'rel-a-b-2')
  assert.equal(kg.findRelationEdgeById(graph, 'link-1'), null)
  assert.equal(kg.findRelationEdgeById(graph, 'rel-missing'), null)

  // 关系详情展示源→关系→目标、同向多条明细和各自引证，及反向关系
  const relDetail = kg.buildRelationDetailModel(graph, 'rel-a-b-2')
  assert.ok(relDetail)
  assert.equal(relDetail.sourceNode.id, 'ent-1')
  assert.equal(relDetail.targetNode.id, 'ent-2')
  assert.equal(relDetail.focusEdge.id, 'rel-a-b-2')
  assert.deepEqual(
    relDetail.sameDirectionEdges.map((e) => e.id),
    ['rel-a-b-2', 'rel-a-b-1'],
  )
  assert.deepEqual(relDetail.sameDirectionEdges[0].citation_ids, ['d0001-c0002', 'd0002-c0003'])
  assert.deepEqual(relDetail.sameDirectionEdges[1].citation_ids, ['d0001-c0001'])
  assert.deepEqual(
    relDetail.reverseDirectionEdges.map((e) => e.id),
    ['rel-b-a-1'],
  )
})

test('未连线节点临时展开直接相关边筛选不污染原筛选对象，且支持无边节点', () => {
  const graph = buildFixtureGraph()
  const baseFilters = kg.createDefaultEnabledEdges()
  assert.equal(baseFilters.link, false)

  // 节点 P 仅通过 link 边与 A 相连，默认筛选下处于未连线清单
  const temp = kg.computeTemporaryUnlinkedEdgeFilter(graph, 'P', baseFilters)
  assert.equal(temp.hasDirectEdges, true)
  assert.deepEqual(temp.temporarilyEnabledKinds, ['link'])
  assert.equal(temp.enabledEdges.link, true)
  assert.equal(baseFilters.link, false, '不得原地修改全库原筛选状态')

  // 临时开启 link 后进入 1 层局部可看到直连节点 A 与灰色虚线知识页链接
  const localSub = kg.extractLocalSubgraph(graph, 'P', 1, temp.enabledEdges)
  assert.deepEqual(localSub.nodes.map((n) => n.id).sort(), ['A', 'P'])
  assert.deepEqual(localSub.edges.map((e) => e.id), ['e-link'])

  // 完全孤立节点返回 hasDirectEdges = false
  const isoTemp = kg.computeTemporaryUnlinkedEdgeFilter(
    { nodes: [{ id: 'solo', title: '孤立节点', kind: 'entity', page_id: 'p-solo' }], edges: [] },
    'solo',
    baseFilters,
  )
  assert.equal(isoTemp.hasDirectEdges, false)
  assert.deepEqual(isoTemp.temporarilyEnabledKinds, [])
})

test('全局与局部详情共用面板，openPageDialog 优先弹窗且保留 wiki-focus-metric 入口', () => {
  const coreSource = readFileSync(new URL('../src/knowledge-graph.ts', import.meta.url), 'utf8')
  assert.match(coreSource, /openPageDialog\?:\s*\(\(id:\s*string\)\s*=>\s*unknown\)\s*\|\s*undefined/)
  assert.match(coreSource, /wrap\.addEventListener\('wiki-focus-metric',\s*onFocusMetric\)/)
  assert.match(coreSource, /wrap\.addEventListener\('wiki-focus-record',\s*onFocusRecord\)/)
  assert.ok(
    !coreSource.includes("if (state.mode !== 'full' || !state.selectedId)"),
    '局部视图也必须允许展示右侧详情面板以查看知识页与原文',
  )
})

function withMockDom(fn) {
  class MockClassList {
    constructor(el) {
      this._el = el
      this._set = new Set()
    }
    _syncFromString(str) {
      this._set = new Set(String(str || '').split(/\s+/).filter(Boolean))
    }
    _toString() {
      return Array.from(this._set).join(' ')
    }
    add(...tokens) {
      for (const t of tokens) if (t) this._set.add(t)
      this._el._className = this._toString()
    }
    remove(...tokens) {
      for (const t of tokens) this._set.delete(t)
      this._el._className = this._toString()
    }
    contains(token) {
      return this._set.has(token)
    }
    toggle(token, force) {
      const next = force === undefined ? !this._set.has(token) : Boolean(force)
      if (next) this._set.add(token)
      else this._set.delete(token)
      this._el._className = this._toString()
      return next
    }
  }

  class MockElement {
    constructor(tagName, ownerDocument) {
      this.tagName = String(tagName).toUpperCase()
      this.ownerDocument = ownerDocument
      this.parentElement = null
      this.children = []
      this._attrs = new Map()
      this._listeners = new Map()
      this._className = ''
      this.classList = new MockClassList(this)
      this._textContent = ''
      this.hidden = false
      this.tabIndex = 0
      this.type = ''
      this.value = ''
      this.placeholder = ''
      this.title = ''
      this.disabled = false
      this.src = ''
      this.alt = ''
      this.decoding = ''
      this._rootConnected = false
      this.style = {
        _props: new Map(),
        setProperty(k, v) {
          this._props.set(k, String(v))
        },
        getPropertyValue(k) {
          return this._props.get(k) ?? ''
        },
      }
    }
    get className() {
      return this._className
    }
    set className(val) {
      this._className = String(val ?? '')
      this.classList._syncFromString(this._className)
    }
    get childNodes() {
      return this.children
    }
    get childElementCount() {
      return this.children.length
    }
    get firstElementChild() {
      return this.children[0] ?? null
    }
    get lastElementChild() {
      return this.children[this.children.length - 1] ?? null
    }
    get nextSibling() {
      if (!this.parentElement) return null
      const idx = this.parentElement.children.indexOf(this)
      return idx >= 0 ? (this.parentElement.children[idx + 1] ?? null) : null
    }
    get isConnected() {
      let cur = this
      while (cur) {
        if (cur._rootConnected) return true
        cur = cur.parentElement
      }
      return false
    }
    get textContent() {
      if (this.children.length === 0) return this._textContent
      return this._textContent + this.children.map((c) => c.textContent).join('')
    }
    set textContent(val) {
      for (const c of this.children) c.parentElement = null
      this.children = []
      this._textContent = String(val ?? '')
    }
    get innerHTML() {
      return ''
    }
    set innerHTML(val) {
      for (const c of this.children) c.parentElement = null
      this.children = []
      this._textContent = String(val ?? '')
    }
    _attach(node) {
      if (!node || typeof node !== 'object') return
      if (node.parentElement) node.remove()
      node.parentElement = this
    }
    append(...nodes) {
      for (const n of nodes) {
        if (!n) continue
        this._attach(n)
        this.children.push(n)
      }
    }
    prepend(...nodes) {
      for (let i = nodes.length - 1; i >= 0; i -= 1) {
        const n = nodes[i]
        if (!n) continue
        this._attach(n)
        this.children.unshift(n)
      }
    }
    insertBefore(node, ref) {
      this._attach(node)
      const idx = ref ? this.children.indexOf(ref) : -1
      if (idx < 0) this.children.push(node)
      else this.children.splice(idx, 0, node)
      return node
    }
    remove() {
      if (!this.parentElement) return
      const idx = this.parentElement.children.indexOf(this)
      if (idx >= 0) this.parentElement.children.splice(idx, 1)
      this.parentElement = null
    }
    contains(other) {
      let cur = other
      while (cur) {
        if (cur === this) return true
        cur = cur.parentElement
      }
      return false
    }
    setAttribute(k, v) {
      const str = String(v)
      if (k === 'class') this.className = str
      else this._attrs.set(k, str)
    }
    getAttribute(k) {
      if (k === 'class') return this._className
      return this._attrs.has(k) ? this._attrs.get(k) : null
    }
    removeAttribute(k) {
      if (k === 'class') this.className = ''
      else this._attrs.delete(k)
    }
    addEventListener(type, listener) {
      let list = this._listeners.get(type)
      if (!list) {
        list = []
        this._listeners.set(type, list)
      }
      if (!list.includes(listener)) list.push(listener)
    }
    removeEventListener(type, listener) {
      const list = this._listeners.get(type)
      if (!list) return
      const idx = list.indexOf(listener)
      if (idx >= 0) list.splice(idx, 1)
    }
    dispatchEvent(event) {
      const ev = event ?? { type: '' }
      const list = [...(this._listeners.get(ev.type) ?? [])]
      for (const listener of list) listener.call(this, ev)
      return true
    }
    click() {
      this.dispatchEvent({
        type: 'click',
        target: this,
        currentTarget: this,
        stopPropagation: () => {},
        preventDefault: () => {},
      })
    }
    focus() {
      this.ownerDocument.activeElement = this
    }
    blur() {
      if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = null
    }
    getBoundingClientRect() {
      if (this.classList.contains('kg-canvas-wrap')) {
        return { left: 0, top: 0, right: 1000, bottom: 600, width: 1000, height: 600 }
      }
      return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }
    }
    _matchesSingle(part, scopeEl) {
      const trimmed = part.trim()
      if (!trimmed) return false
      if (trimmed.startsWith(':scope >')) {
        if (this.parentElement !== scopeEl) return false
        return this._matchesSingle(trimmed.slice(':scope >'.length), scopeEl)
      }
      const notRe = /:not\(([^)]+)\)/g
      let m
      let rest = trimmed
      while ((m = notRe.exec(trimmed)) !== null) {
        if (this._matchesSingle(m[1], scopeEl)) return false
      }
      rest = rest.replace(notRe, '')
      const attrRe = /\[([^=\]]+)(?:="([^"]*)")?\]/g
      while ((m = attrRe.exec(rest)) !== null) {
        const val = this.getAttribute(m[1])
        if (val === null) return false
        if (m[2] !== undefined && val !== m[2]) return false
      }
      rest = rest.replace(attrRe, '')
      const classes = []
      rest = rest.replace(/\.([a-zA-Z0-9_-]+)/g, (_, cls) => {
        classes.push(cls)
        return ''
      })
      const tag = rest.trim().toUpperCase()
      if (tag && this.tagName !== tag) return false
      for (const cls of classes) if (!this.classList.contains(cls)) return false
      return true
    }
    matches(selector, scopeEl = null) {
      return selector.split(',').some((part) => this._matchesSingle(part, scopeEl))
    }
    closest(selector) {
      let cur = this
      while (cur) {
        if (cur.matches(selector)) return cur
        cur = cur.parentElement
      }
      return null
    }
    querySelectorAll(selector) {
      const out = []
      const walk = (el) => {
        for (const child of el.children) {
          if (child.matches(selector, this)) out.push(child)
          walk(child)
        }
      }
      walk(this)
      return out
    }
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] ?? null
    }
  }

  class MockInputElement extends MockElement {}
  class MockTextAreaElement extends MockElement {}

  const docListeners = new Map()
  const mockDoc = {
    activeElement: null,
    createElement(tag) {
      if (String(tag).toLowerCase() === 'input') return new MockInputElement(tag, mockDoc)
      if (String(tag).toLowerCase() === 'textarea') return new MockTextAreaElement(tag, mockDoc)
      return new MockElement(tag, mockDoc)
    },
    createElementNS(_ns, tag) {
      return new MockElement(tag, mockDoc)
    },
    addEventListener(type, listener) {
      let list = docListeners.get(type)
      if (!list) {
        list = []
        docListeners.set(type, list)
      }
      if (!list.includes(listener)) list.push(listener)
    },
    removeEventListener(type, listener) {
      const list = docListeners.get(type)
      if (!list) return
      const idx = list.indexOf(listener)
      if (idx >= 0) list.splice(idx, 1)
    },
  }

  const prev = {
    document: globalThis.document,
    HTMLElement: globalThis.HTMLElement,
    HTMLInputElement: globalThis.HTMLInputElement,
    HTMLTextAreaElement: globalThis.HTMLTextAreaElement,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    fetch: globalThis.fetch,
    CustomEvent: globalThis.CustomEvent,
  }
  const rafQueue = []
  globalThis.document = mockDoc
  globalThis.HTMLElement = MockElement
  globalThis.HTMLInputElement = MockInputElement
  globalThis.HTMLTextAreaElement = MockTextAreaElement
  globalThis.requestAnimationFrame = (cb) => {
    rafQueue.push(cb)
    return rafQueue.length
  }
  if (typeof globalThis.CustomEvent !== 'function') {
    globalThis.CustomEvent = class MockCustomEvent {
      constructor(type, init = {}) {
        this.type = type
        this.detail = init.detail
        this.bubbles = Boolean(init.bubbles)
      }
    }
  }

  const restore = () => {
    globalThis.document = prev.document
    globalThis.HTMLElement = prev.HTMLElement
    globalThis.HTMLInputElement = prev.HTMLInputElement
    globalThis.HTMLTextAreaElement = prev.HTMLTextAreaElement
    globalThis.requestAnimationFrame = prev.requestAnimationFrame
    globalThis.fetch = prev.fetch
    globalThis.CustomEvent = prev.CustomEvent
  }

  const env = {
    doc: mockDoc,
    flushRaf: () => {
      while (rafQueue.length > 0) {
        const cb = rafQueue.shift()
        cb?.()
      }
    },
    createConnectedRoot: () => {
      const el = mockDoc.createElement('div')
      el._rootConnected = true
      return el
    },
  }

  const result = fn(env)
  if (result && typeof result.then === 'function') {
    return result.finally(restore)
  }
  restore()
  return result
}

function parseViewportTransform(transformStr) {
  const m = /translate\(([-0-9.]+),\s*([-0-9.]+)\)\s*scale\(([-0-9.]+)\)/.exec(transformStr ?? '')
  assert.ok(m, `无效 viewport transform：${transformStr}`)
  return { x: Number(m[1]), y: Number(m[2]), scale: Number(m[3]) }
}

test('06 异步来源文档重挂时保留全库原筛选和平移缩放，返回全库完整恢复', async () => {
  await withMockDom(async ({ doc, createConnectedRoot, flushRaf }) => {
    const graphPayload = {
      nodes: [
        { id: 'A', title: '核心主体', kind: 'entity', page_id: 'p-a' },
        { id: 'B', title: '关联主体', kind: 'entity', page_id: 'p-b' },
        { id: 'M1', title: '指标甲', kind: 'metric', page_id: 'p-m', citation_ids: ['d0001-c0001'], metric: { value: '10%' } },
        { id: 'P', title: '仅页间链接节点', kind: 'page', page_id: 'p-link' },
      ],
      edges: [
        { id: 'rel-1', source: 'A', target: 'B', kind: 'relation', label: '控股' },
        { id: 'link-1', source: 'A', target: 'P', kind: 'link', label: '页间链接' },
      ],
    }

    let resolveDocs
    const docsDeferred = new Promise((resolve) => {
      resolveDocs = resolve
    })

    globalThis.fetch = async (url) => {
      const u = String(url)
      if (u.endsWith('/graph')) {
        return { ok: true, status: 200, json: async () => graphPayload }
      }
      if (u.endsWith('/documents')) {
        return await docsDeferred
      }
      return { ok: false, status: 404, json: async () => ({}) }
    }

    const target = createConnectedRoot()
    const wrap = doc.createElement('div')
    const search = doc.createElement('input')
    const tabs = doc.createElement('nav')
    const content = doc.createElement('div')
    wrap.append(search, tabs, content)
    target.append(wrap)

    kg.mountKnowledgeGraphInReading({
      target,
      wrap,
      content,
      preview: { hide: () => {} },
      search,
      tabs,
      runId: 'run-async-remount',
      openPage: () => {},
      openCitation: () => {},
    })

    const graphTabBtn = wrap.querySelectorAll('.kg-reading-tab').find((b) => b.textContent === '知识图谱')
    assert.ok(graphTabBtn)
    graphTabBtn.click()
    await new Promise((r) => setTimeout(r, 0))
    flushRaf()

    const findFilterBtn = (label) =>
      wrap.querySelectorAll('.kg-filter-pill').find((b) => b.textContent.includes(label))
    const getViewport = () => wrap.querySelector('.kg-viewport')

    // 全库初始 link=false，手动放大并平移，记录原位置与缩放
    assert.equal(findFilterBtn('知识页链接')?.getAttribute('aria-pressed'), 'false')
    const zoomInBtn = wrap.querySelectorAll('.kg-ctrl-btn').find((b) => b.textContent === '+')
    const panRightBtn = wrap.querySelectorAll('.kg-ctrl-btn').find((b) => b.textContent === '→')
    assert.ok(zoomInBtn && panRightBtn)
    zoomInBtn.click()
    zoomInBtn.click()
    zoomInBtn.click()
    panRightBtn.click()
    const beforeLocal = parseViewportTransform(getViewport()?.getAttribute('transform'))
    assert.ok(beforeLocal.scale > 1.3, `期望放大后 scale > 1.3，实际 ${beforeLocal.scale}`)

    // 从未连线下拉选择 P 进入 1 层局部，临时开启知识页链接
    const unlinkedSelect = wrap.querySelector('.kg-unlinked-select')
    assert.ok(unlinkedSelect)
    unlinkedSelect.value = 'P'
    unlinkedSelect.dispatchEvent({ type: 'change', target: unlinkedSelect })
    assert.equal(findFilterBtn('知识页链接')?.getAttribute('aria-pressed'), 'true')

    // 延迟的 /documents 返回并触发异步重挂
    resolveDocs({
      ok: true,
      status: 200,
      json: async () => ({
        run_id: 'run-async-remount',
        documents: [{ doc_id: 'd0001', name: '实施细则.pdf' }],
      }),
    })
    await new Promise((r) => setTimeout(r, 0))
    flushRaf()

    // 重挂后仍在局部且临时开启的知识页链接保持有效
    assert.equal(findFilterBtn('知识页链接')?.getAttribute('aria-pressed'), 'true')

    // 返回全库云图：必须恢复 link=false 与原平移缩放
    const fullBtn = wrap.querySelectorAll('.kg-seg-btn').find((b) => b.textContent === '全库云图')
    assert.ok(fullBtn)
    fullBtn.click()
    flushRaf()

    assert.equal(findFilterBtn('知识页链接')?.getAttribute('aria-pressed'), 'false', '返回全库后 link 筛选须恢复为 false')
    const afterFull = parseViewportTransform(getViewport()?.getAttribute('transform'))
    assert.equal(afterFull.scale, beforeLocal.scale, '返回全库后缩放须精确恢复')
    assert.equal(afterFull.x, beforeLocal.x, '返回全库后 x 平移须精确恢复')
    assert.equal(afterFull.y, beforeLocal.y, '返回全库后 y 平移须精确恢复')
  })
})

test('已在局部模式时列表定位关系，异步重挂保留选中关系且返回全库恢复原关系筛选', () => {
  withMockDom(({ doc, createConnectedRoot }) => {
    const graph = buildFixtureGraph()
    const container = createConnectedRoot()
    const ctrl = kg.createKnowledgeGraphView({ container, graph })

    // 全库关闭业务关系并调整缩放
    ctrl.setEdgeFilter('relation', false)
    const zoomInBtn = container.querySelectorAll('.kg-ctrl-btn').find((b) => b.textContent === '+')
    zoomInBtn?.click()
    zoomInBtn?.click()
    const preLocalTransform = parseViewportTransform(container.querySelector('.kg-viewport')?.getAttribute('transform'))

    // 先进入局部模式，再触发列表定位业务关系 e1
    ctrl.enterLocal(1, 'A')
    assert.equal(ctrl.getState().mode, 'local')
    assert.equal(ctrl.getState().enabledEdges.relation, false)
    assert.equal(ctrl.focusRelation('e1'), true)
    assert.equal(ctrl.getState().selectedEdgeId, 'e1')
    assert.equal(ctrl.getState().enabledEdges.relation, true)

    // 模拟异步重挂传递快照，再验证返回全库恢复 relation=false 与原缩放
    const snapshot = ctrl.getViewSnapshot()
    assert.equal(snapshot.state.selectedEdgeId, 'e1')
    assert.equal(snapshot.hasTemporaryLocalFilter, true)
    assert.equal(snapshot.savedFullEnabledEdges?.relation, false)
    ctrl.destroy()

    const remounted = kg.createKnowledgeGraphView({ container, graph, initialSnapshot: snapshot })
    assert.equal(remounted.getState().selectedEdgeId, 'e1')
    assert.equal(remounted.getState().mode, 'local')

    remounted.returnToFull()
    assert.equal(remounted.getState().mode, 'full')
    assert.equal(remounted.getState().enabledEdges.relation, false, '返回全库后须恢复原先关闭的业务关系筛选')
    assert.equal(remounted.getState().selectedEdgeId, null)
    const restoredTransform = parseViewportTransform(container.querySelector('.kg-viewport')?.getAttribute('transform'))
    assert.equal(restoredTransform.scale, preLocalTransform.scale)
    assert.equal(restoredTransform.x, preLocalTransform.x)
    assert.equal(restoredTransform.y, preLocalTransform.y)
    remounted.destroy()
  })
})

test('03/04 加载失败后点重试加载保留最新有效定位，切出列表与切库重挂后自动失效', async () => {
  await withMockDom(async ({ doc, createConnectedRoot }) => {
    const graphPayload = buildFixtureGraph()

    // 场景1：首次失败后收到更新定位再点重试加载，只执行最新有效定位
    let graphCalls = 0
    globalThis.fetch = async (url) => {
      const u = String(url)
      if (u.endsWith('/graph')) {
        graphCalls += 1
        if (graphCalls <= 2) {
          return { ok: false, status: 500, json: async () => ({ detail: '服务繁忙' }) }
        }
        return { ok: true, status: 200, json: async () => graphPayload }
      }
      return { ok: true, status: 200, json: async () => ({ run_id: 'run-retry', documents: [] }) }
    }

    const target = createConnectedRoot()
    const wrap = doc.createElement('div')
    const search = doc.createElement('input')
    const tabs = doc.createElement('nav')
    const content = doc.createElement('div')
    wrap.append(search, tabs, content)
    target.append(wrap)

    kg.mountKnowledgeGraphInReading({
      target,
      wrap,
      content,
      preview: { hide: () => {} },
      search,
      tabs,
      runId: 'run-retry',
      openPage: () => {},
      openCitation: () => {},
    })

    // 第一次派发实体定位（失败），再派发更新的关系定位（也失败），最后派发无效载体（不覆盖）
    wrap.dispatchEvent(new CustomEvent('wiki-focus-record', { detail: { kind: 'entity', pageId: 'p-1' }, bubbles: true }))
    await new Promise((r) => setTimeout(r, 0))
    wrap.dispatchEvent(new CustomEvent('wiki-focus-record', { detail: { kind: 'relation', edgeId: 'e1' }, bubbles: true }))
    await new Promise((r) => setTimeout(r, 0))
    wrap.dispatchEvent(new CustomEvent('wiki-focus-record', { detail: { kind: 'entity', pageId: '   ' }, bubbles: true }))

    const retryBtn = wrap.querySelectorAll('.kg-btn').find((b) => b.textContent === '重试加载')
    assert.ok(retryBtn, '加载失败后应呈现重试加载按钮')
    retryBtn.click()
    await new Promise((r) => setTimeout(r, 0))

    // 重试成功后应准确落到最新的 e1 关系详情卡片
    const focusedCard = wrap.querySelector('.kg-relation-detail-card[data-edge-id="e1"]')
    assert.ok(focusedCard, '重试加载成功后应保留并应用最新有效关系定位 e1')

    // 场景2：失败后切出回列表再重新点“知识图谱”标签，旧待定位请求必须失效
    let failOnce = true
    globalThis.fetch = async (url) => {
      const u = String(url)
      if (u.endsWith('/graph')) {
        if (failOnce) {
          failOnce = false
          return { ok: false, status: 500, json: async () => ({ detail: '暂时失败' }) }
        }
        return { ok: true, status: 200, json: async () => graphPayload }
      }
      return { ok: true, status: 200, json: async () => ({ run_id: 'run-exit', documents: [] }) }
    }

    const target2 = createConnectedRoot()
    const wrap2 = doc.createElement('div')
    const search2 = doc.createElement('input')
    const tabs2 = doc.createElement('nav')
    const content2 = doc.createElement('div')
    wrap2.append(search2, tabs2, content2)
    target2.append(wrap2)

    kg.mountKnowledgeGraphInReading({
      target: target2,
      wrap: wrap2,
      content: content2,
      preview: { hide: () => {} },
      search: search2,
      tabs: tabs2,
      runId: 'run-exit',
      openPage: () => {},
      openCitation: () => {},
    })

    wrap2.dispatchEvent(new CustomEvent('wiki-focus-record', { detail: { kind: 'relation', edgeId: 'e1' }, bubbles: true }))
    await new Promise((r) => setTimeout(r, 0))
    const backToListBtn = wrap2.querySelectorAll('.kg-btn').find((b) => b.textContent === '返回知识列表')
    assert.ok(backToListBtn)
    backToListBtn.click()

    const graphTab2 = wrap2.querySelectorAll('.kg-reading-tab').find((b) => b.textContent === '知识图谱')
    assert.ok(graphTab2)
    graphTab2.click()
    await new Promise((r) => setTimeout(r, 0))

    assert.equal(
      wrap2.querySelector('.kg-relation-detail-card[data-edge-id="e1"]'),
      null,
      '切出到知识列表后再进入图谱，旧的失败定位请求必须已失效',
    )

    // 场景3：切库（在途请求未返回时重挂新 runId），旧 run 的响应与定位必须失效
    let resolveRunOld
    const oldRunDeferred = new Promise((resolve) => {
      resolveRunOld = resolve
    })
    globalThis.fetch = async (url) => {
      const u = String(url)
      if (u.includes('/run-old/graph')) return await oldRunDeferred
      if (u.includes('/run-new/graph')) return { ok: true, status: 200, json: async () => graphPayload }
      return { ok: true, status: 200, json: async () => ({ run_id: 'run-new', documents: [] }) }
    }

    const target3 = createConnectedRoot()
    const wrap3 = doc.createElement('div')
    const search3 = doc.createElement('input')
    const tabs3 = doc.createElement('nav')
    const content3 = doc.createElement('div')
    wrap3.append(search3, tabs3, content3)
    target3.append(wrap3)

    kg.mountKnowledgeGraphInReading({
      target: target3,
      wrap: wrap3,
      content: content3,
      preview: { hide: () => {} },
      search: search3,
      tabs: tabs3,
      runId: 'run-old',
      openPage: () => {},
      openCitation: () => {},
    })
    wrap3.dispatchEvent(new CustomEvent('wiki-focus-record', { detail: { kind: 'relation', edgeId: 'e1' }, bubbles: true }))

    // 切换知识库：重新挂载新版本
    kg.mountKnowledgeGraphInReading({
      target: target3,
      wrap: wrap3,
      content: content3,
      preview: { hide: () => {} },
      search: search3,
      tabs: tabs3,
      runId: 'run-new',
      openPage: () => {},
      openCitation: () => {},
    })
    resolveRunOld({ ok: true, status: 200, json: async () => graphPayload })
    await new Promise((r) => setTimeout(r, 0))

    assert.equal(
      wrap3.querySelector('.kg-relation-detail-card[data-edge-id="e1"]'),
      null,
      '切库后旧 run 的在途定位不得生效',
    )
  })
})

test('⑥ 实体按同版 page_id 定位局部图：区分同名实体、展示直接邻居并支持无边实体', () => {
  withMockDom(({ createConnectedRoot }) => {
    const graph = kg.normalizeKnowledgeGraph({
      nodes: [
        { id: 'ent-hd-1', title: '华东分行', kind: 'entity', page_id: 'p-hd-1', citation_ids: ['d1-c1'] },
        { id: 'ent-hd-2', title: '华东分行', kind: 'entity', page_id: 'p-hd-2', citation_ids: ['d1-c2'] },
        { id: 'ent-nbr', title: '授信客户甲', kind: 'entity', page_id: 'p-nbr' },
        { id: 'ent-solo', title: '独立无边实体', kind: 'entity', page_id: 'p-solo', citation_ids: ['d1-c3'] },
        { id: 'page-lnk', title: '制度说明页', kind: 'page', page_id: 'p-doc' },
      ],
      edges: [
        { id: 'rel-hd2', source: 'ent-hd-2', target: 'ent-nbr', kind: 'relation', label: '发放贷款' },
        { id: 'lnk-hd1', source: 'ent-hd-1', target: 'page-lnk', kind: 'link', label: '知识页链接' },
      ],
    })
    const container = createConnectedRoot()
    const ctrl = kg.createKnowledgeGraphView({ container, graph })

    // 同名实体按各自 page_id 精准定位到 ent-hd-2 并显示直接邻居 ent-nbr
    assert.equal(ctrl.focusEntityByPageId('p-hd-2'), true)
    assert.equal(ctrl.getState().mode, 'local')
    assert.equal(ctrl.getState().focusId, 'ent-hd-2')
    assert.equal(ctrl.getState().selectedId, 'ent-hd-2')
    const hd2NodeIds = container.querySelectorAll('.kg-node').map((el) => el.getAttribute('data-node-id')).sort()
    assert.deepEqual(hd2NodeIds, ['ent-hd-2', 'ent-nbr'])

    // 无边实体进入局部视图后仍显示中心节点、右侧详情与明确提示
    assert.equal(ctrl.focusEntityByPageId('p-solo'), true)
    assert.equal(ctrl.getState().mode, 'local')
    assert.equal(ctrl.getState().focusId, 'ent-solo')
    const soloNodeIds = container.querySelectorAll('.kg-node').map((el) => el.getAttribute('data-node-id'))
    assert.deepEqual(soloNodeIds, ['ent-solo'])
    assert.ok(container.querySelector('.kg-detail-title')?.textContent.includes('独立无边实体'))
    assert.ok(container.querySelector('.kg-status-banner')?.textContent.includes('暂无直接连线'))

    // 返回全库后，仅靠默认关闭的 link 相连的同名实体 p-hd-1 定位时临时展开直接邻居，返回全库恢复 link=false
    ctrl.returnToFull()
    assert.equal(ctrl.getState().enabledEdges.link, false)
    assert.equal(ctrl.focusEntityByPageId('p-hd-1'), true)
    assert.equal(ctrl.getState().focusId, 'ent-hd-1')
    assert.equal(ctrl.getState().enabledEdges.link, true)
    const hd1NodeIds = container.querySelectorAll('.kg-node').map((el) => el.getAttribute('data-node-id')).sort()
    assert.deepEqual(hd1NodeIds, ['ent-hd-1', 'page-lnk'])
    ctrl.returnToFull()
    assert.equal(ctrl.getState().enabledEdges.link, false)
    ctrl.destroy()
  })
})

test('⑦ 关系按原始有向 edgeId 定位：同向多条合并时突出具体所选边与两端，保留内容引证与详情', () => {
  withMockDom(({ createConnectedRoot }) => {
    const graph = kg.normalizeKnowledgeGraph({
      nodes: [
        { id: 'ent-a', title: '借款人甲', kind: 'entity', page_id: 'p-a' },
        { id: 'ent-b', title: '商业银行乙', kind: 'entity', page_id: 'p-b' },
        { id: 'ent-c', title: '保证人丙', kind: 'entity', page_id: 'p-c' },
      ],
      edges: [
        { id: 'rel-ab-1', source: 'ent-a', target: 'ent-b', kind: 'relation', label: '申请贷款', page_id: 'p-r1', citation_ids: ['d1-c1'] },
        { id: 'rel-ab-2', source: 'ent-a', target: 'ent-b', kind: 'relation', label: '提供房产抵押', page_id: 'p-r2', citation_ids: ['d1-c2', 'd2-c3'], valid_from: '2026-01-01', valid_to: '2028-12-31' },
        { id: 'rel-ba-1', source: 'ent-b', target: 'ent-a', kind: 'relation', label: '发放贷款', citation_ids: ['d1-c4'] },
        { id: 'rel-ac-1', source: 'ent-a', target: 'ent-c', kind: 'relation', label: '委托担保' },
      ],
    })
    const openedCites = []
    const openedPages = []
    const container = createConnectedRoot()
    const ctrl = kg.createKnowledgeGraphView({
      container,
      graph,
      onOpenCitation: (cid) => openedCites.push(cid),
      onOpenPageDialog: (pid) => openedPages.push(pid),
    })

    assert.equal(ctrl.focusRelation('rel-ab-2'), true)
    assert.equal(ctrl.getState().mode, 'local')
    assert.equal(ctrl.getState().selectedEdgeId, 'rel-ab-2')

    // 画布突出具体所选边（合并线上呈现具体所选关系名与条数）与两端节点
    const selectedEdgeEl = container.querySelector('.kg-edge.is-selected-edge[data-edge-id="rel-ab-2"]')
    assert.ok(selectedEdgeEl, '画布上合并边应标记 is-selected-edge 且指向具体 rel-ab-2')
    const selectedEdgeLabel = container.querySelector('.kg-edge-label.is-selected-edge[data-selected-edge-id="rel-ab-2"]')
    assert.ok(selectedEdgeLabel, '合并边标签应突出展示所选具体关系')
    assert.ok(selectedEdgeLabel.textContent.includes('提供房产抵押'))
    assert.ok(selectedEdgeLabel.textContent.includes('共2条'))
    const endpoints = container.querySelectorAll('.kg-node.is-edge-endpoint').map((el) => el.getAttribute('data-node-id')).sort()
    assert.deepEqual(endpoints, ['ent-a', 'ent-b'], '所选关系两端节点均应高亮')

    // 右侧关系详情保留具体关系内容、起止元信息、知识页与各自原文引证
    assert.equal(container.querySelector('.kg-chain-rel-pill')?.textContent, '提供房产抵押')
    const focusedCard = container.querySelector('.kg-relation-detail-card.is-focused[data-edge-id="rel-ab-2"]')
    assert.ok(focusedCard, '同向多条关系中具体所选边应处于当前定位高亮态')
    assert.ok(focusedCard.textContent.includes('2026-01-01'))
    const citeChips = focusedCard.querySelectorAll('.kg-cite-chip')
    const pageChip = citeChips.find((b) => b.textContent === '查看知识页')
    const citeChip1 = citeChips.find((b) => b.textContent === '查看原文 #1')
    const citeChip2 = citeChips.find((b) => b.textContent === '查看原文 #2')
    assert.ok(pageChip && citeChip1 && citeChip2)
    pageChip.click()
    citeChip1.click()
    citeChip2.click()
    assert.deepEqual(openedPages, ['p-r2'])
    assert.deepEqual(openedCites, ['d1-c2', 'd2-c3'])
    ctrl.destroy()
  })
})
