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
