import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const require = createRequire(import.meta.url)
const ts = require('typescript')

const scriptUrl = code => `data:text/javascript;base64,${Buffer.from(code, 'utf8').toString('base64')}`

const moduleUrl = (relPath, deps = {}) => {
  const fullPath = fileURLToPath(new URL(relPath, import.meta.url))
  const source = fs.readFileSync(fullPath, 'utf8')
  let { outputText } = ts.transpileModule(source, {
    fileName: fullPath,
    compilerOptions: {
      module: ts.ModuleKind.ESNext,
      target: ts.ScriptTarget.ES2022,
    },
  })
  outputText = outputText
    .replace(/from\s+(['"])([^'"]+)\1/g, (whole, _q, spec) => (spec in deps ? `from ${JSON.stringify(deps[spec])}` : whole))
    .replace(/import\s+(['"])([^'"]+)\1/g, (whole, _q, spec) => (spec in deps ? `import ${JSON.stringify(deps[spec])}` : whole))
  return scriptUrl(outputText)
}

const domMock = scriptUrl(`
class FakeElement {
  constructor(tag, className = '') {
    this.tagName = tag.toUpperCase()
    this.className = className
    this.children = []
    this.attributes = new Map()
    this.title = ''
    this.open = false
    this.onclick = null
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)) }
  getAttribute(name) { return this.attributes.get(name) ?? null }
  append(...items) {
    for (const item of items) {
      if (item === false || item === null || item === undefined) continue
      this.children.push(item)
    }
  }
  replaceChildren(...items) {
    this.children = []
    this.append(...items)
  }
  click() { if (typeof this.onclick === 'function') this.onclick() }
  get textContent() {
    return this.children.map(child => (typeof child === 'string' ? child : child.textContent)).join('')
  }
  findAll(predicate, out = []) {
    if (predicate(this)) out.push(this)
    for (const child of this.children) {
      if (child && typeof child === 'object' && typeof child.findAll === 'function') child.findAll(predicate, out)
    }
    return out
  }
}
export function node(tag, className = '', ...children) {
  const el = new FakeElement(tag, className)
  el.append(...children)
  return el
}
export function button(label, onClick, className = '') {
  const el = new FakeElement('button', className)
  if (label) el.append(label)
  el.onclick = onClick
  return el
}
export function icon(name) { return node('span', 'icon', name) }
export function loading(text) { return node('div', 'loading', text) }
export function problem(error) { return node('div', 'problem', String(error)) }
export function dateTime(value) { return String(value ?? '') }
export function externalLink(label) { return node('a', '', label) }
export function pressed() {}
export class Dialog { show() {} }
`)

const pageCalls = []
const clientMock = scriptUrl(`
export const api = {
  pages: async () => [],
  page: async (runId, pageId) => { globalThis.__v2PageCalls.push([runId, pageId]); return { page: { page_id: pageId }, markdown: '' } },
  runDocuments: async () => [],
}
`)
globalThis.__v2PageCalls = pageCalls

const markdownMock = scriptUrl(`
import { node } from ${JSON.stringify(domMock)}
export function markdown(source) { return node('div', 'md-raw', source) }
`)

const readingMod = await import(moduleUrl('../src/reading.ts', {
  './api/client': clientMock,
  './dom': domMock,
  './markdown': markdownMock,
  './pager': moduleUrl('../src/pager.ts'),
  './knowledge-reading': moduleUrl('../src/knowledge-reading.ts', { './dom': domMock }),
  './knowledge-graph.css': scriptUrl('export {}'),
  './knowledge-graph': scriptUrl('export function mountKnowledgeGraphInReading() {}'),
}))

const {
  buildEntityRows,
  buildMetricRows,
  buildRelationRows,
  classifyV2Category,
  fetchRunGraph,
  normalizeReadingGraph,
  parseBuildIssueCard,
  renderBuildIssueCard,
  renderEntityTable,
  renderMetricTable,
  renderRelationTable,
  renderUnmatchedPagesSection,
} = readingMod

test('formatValidityPeriod localizes open end date in Chinese and keeps normal ranges unchanged', () => {
  assert.equal(readingMod.formatValidityPeriod('2025-01-01', 'open'), '2025-01-01起，未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('2025-01-01', 'OPEN'), '2025-01-01起，未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('2025-01-01', ' Open '), '2025-01-01起，未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('', 'open'), '未设截止日期')
  assert.equal(readingMod.formatValidityPeriod(undefined, 'OPEN'), '未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('未注明', 'Open'), '未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('2025-01-01', '2025-12-31'), '2025-01-01 至 2025-12-31')
  assert.equal(readingMod.formatValidityPeriod('2025-01-01', ''), '2025-01-01 起')
  assert.equal(readingMod.formatValidityPeriod('', '2025-12-31'), '至 2025-12-31')
  assert.equal(readingMod.formatValidityPeriod('', ''), '未注明')
})

test('metric rows strip doc file prefix and preserve distinct metric names on the same page', () => {
  const pages = [
    { page_id: 'p-m1', title: '补贴标准汇总', category: '指标', snippet: null, description: null },
  ]
  const directoryById = new Map(pages.map(p => [p.page_id, p]))
  const graph = normalizeReadingGraph({
    nodes: [
      {
        id: 'm-p1',
        kind: 'metric',
        title: '20261222abcd1234doc-单笔补贴上限',
        page_id: 'p-m1',
        citation_ids: ['doc-a#1'],
        metric: { value: '500 元', definition: '线上消费单笔最高补贴', period: '活动期间' },
      },
      {
        id: 'm-p2',
        kind: 'metric',
        title: '20261222abcd1234doc-年度累计上限',
        page_id: 'p-m1',
        citation_ids: ['doc-a#2'],
        metric: { value: '2000 元', definition: '单人年度最高累计补贴', period: '2026年度' },
      },
    ],
    edges: [],
  })
  assert.ok(graph)
  const { rows } = buildMetricRows(pages, graph, p => p, directoryById)
  assert.equal(rows.length, 2)
  assert.equal(rows[0].title, '单笔补贴上限')
  assert.equal(rows[1].title, '年度累计上限')
})

test('metric rows preserve multiple metrics per page, never merge duplicate titles, and keep unmatched pages reachable', () => {
  const pages = [
    { page_id: 'p-m1', title: '补贴标准汇总', category: '指标', snippet: null, description: null },
    { page_id: 'p-m2', title: '未提取指标说明页', category: '指标', snippet: null, description: '补充口径说明' },
  ]
  const directoryById = new Map(pages.map(p => [p.page_id, p]))
  const graph = normalizeReadingGraph({
    nodes: [
      {
        id: 'm-1',
        kind: 'metric',
        title: '单笔补贴上限',
        page_id: 'p-m1',
        citation_ids: ['doc-a#1', 'doc-b#2'],
        metric: { value: '500 元', definition: '线上消费单笔最高补贴', period: '第一阶段' },
      },
      {
        id: 'm-2',
        kind: 'metric',
        title: '单笔补贴上限',
        page_id: 'p-m1',
        citation_ids: ['doc-b#3'],
        metric: { value: '800 元', definition: '线下专场单笔最高补贴', period: '第二阶段' },
      },
    ],
    edges: [],
  })
  assert.ok(graph)
  const { rows, unmatchedPages } = buildMetricRows(pages, graph, p => p, directoryById)
  assert.equal(rows.length, 2)
  assert.equal(rows[0].value, '500 元')
  assert.equal(rows[1].value, '800 元')
  assert.deepEqual(unmatchedPages.map(p => p.page_id), ['p-m2'])
  assert.equal(pageCalls.length, 0)

  const openedPages = []
  const openedCites = []
  const table = renderMetricTable(rows, {
    openPage: id => openedPages.push(id),
    openCitations: ids => openedCites.push([...ids]),
    docNames: new Map([['doc-a', '补贴实施细则.pdf']]),
  })
  const headers = table.findAll(el => el.className === 'v2-col-head').map(el => el.textContent)
  assert.deepEqual(headers, ['指标名称与口径', '指标值', '适用期间', '原始文档', '查看'])

  const sourceBtns = table.findAll(el => el.className.includes('v2-source-btn'))
  assert.equal(sourceBtns[0].textContent, '2 份来源')
  sourceBtns[0].click()
  assert.deepEqual(openedCites, [['doc-a#1', 'doc-b#2']])

  const actionBtns = table.findAll(el => el.className.includes('v2-action-btn'))
  actionBtns[0].click()
  assert.deepEqual(openedPages, ['p-m1'])

  const fallbackSection = renderUnmatchedPagesSection(unmatchedPages, id => openedPages.push(id))
  const fallbackRows = fallbackSection.findAll(el => String(el.className || '').split(/\s+/).includes('page-row'))
  assert.equal(fallbackRows.length, 1)
  fallbackRows[0].click()
  assert.deepEqual(openedPages, ['p-m1', 'p-m2'])
})

test('parseBuildIssueCard maps fullwidth/spaced wikilinks, doc citations, and internal tokens while preserving business values', () => {
  const pages = new Map([
    ['demo-policy', { page_id: 'demo-policy', title: '补贴申请口径', category: '政策', snippet: '申请条件' }],
    ['metrics-d0001', { page_id: 'metrics-d0001', title: '核心指标定义', category: '指标', snippet: '统计口径' }],
  ])
  const resolveTarget = target => pages.get(target) ?? null
  const docNames = new Map([
    ['d0001', 'd0001_2025年消费补贴实施细则.pdf.md'],
  ])

  const longTitleRaw = [
    '---',
    'page_id: build-issues',
    'type: issue',
    '---',
    '## 关于2025年跨区域消费补贴发放金额与财务对账口径存在冲突的问题，见 ［［demo-policy］］',
    '- 当前材料不足：据d0001规定与在d0001-c0001中均提及单笔满1000元补贴50.5元（年化利率3.85%，财税〔2025〕18号，2025-03-15生效），但 ［ ［metrics-d0001］ ］ 与 batches 中 b0001 批次、c0001 及 sha256:9f86d081884c7d659a2feaa0c55ad015、814b2743452645d0d3a2f08389fe9df6 不一致，且 d9999 与 [[unknown-ref]] 缺失',
    '- 处置后仍待补齐：请结合 [[demo-policy]] 与 d0001-c0001 核对 Q1 口径',
  ].join('\n')

  const parsed = parseBuildIssueCard(longTitleRaw, resolveTarget, docNames)
  assert.equal(parsed.title, '关于2025年跨区域消费补贴发放金额与财务对账口径存在冲突的问题')
  assert.deepEqual(parsed.relatedLinks.map(item => item.page_id), ['demo-policy', 'metrics-d0001'])
  assert.ok(parsed.found?.includes('据2025年消费补贴实施细则规定'))
  assert.ok(parsed.found?.includes('在2025年消费补贴实施细则中'))
  assert.ok(parsed.found?.includes('核心指标定义'))
  assert.ok(parsed.found?.includes('资料批次'))
  assert.ok(parsed.found?.includes('1000元'))
  assert.ok(parsed.found?.includes('50.5元'))
  assert.ok(parsed.found?.includes('3.85%'))
  assert.ok(parsed.found?.includes('财税〔2025〕18号'))
  assert.ok(parsed.found?.includes('2025-03-15'))
  assert.ok(!parsed.found?.includes('d0001'))
  assert.ok(!parsed.found?.includes('c0001'))
  assert.ok(!parsed.found?.includes('b0001'))
  assert.ok(!parsed.found?.includes('batches'))
  assert.ok(!parsed.found?.includes('metrics-d0001'))
  assert.ok(!parsed.found?.includes('9f86d081'))
  assert.ok(!parsed.found?.includes('814b2743'))
  assert.ok(!parsed.found?.includes('d9999'))
  assert.ok(!parsed.found?.includes('unknown-ref'))
  assert.ok(!parsed.found?.includes('.pdf'))
  assert.ok(parsed.missing?.includes('补贴申请口径'))
  assert.ok(parsed.missing?.includes('2025年消费补贴实施细则'))
  assert.ok(parsed.missing?.includes('Q1'))
  assert.ok(!parsed.missing?.includes('demo-policy'))
  assert.ok(!parsed.missing?.includes('d0001'))

  const plainRaw = [
    '### 口径冲突（见 [[missing-page]]）',
    '- 来源 batches/b0001/d0001_2025年消费补贴实施细则.pdf.md 与 ［［demo-policy］］',
  ].join('\n')
  const plainParsed = parseBuildIssueCard(plainRaw, resolveTarget, { d0001: 'd0001_2025年消费补贴实施细则.pdf.md' })
  assert.equal(plainParsed.title, '口径冲突')
  assert.ok(!plainParsed.title.endsWith('见'))
  assert.deepEqual(plainParsed.relatedLinks.map(item => item.page_id), ['demo-policy'])
  assert.ok(plainParsed.found?.includes('2025年消费补贴实施细则'))
  assert.ok(plainParsed.found?.includes('补贴申请口径'))
  assert.ok(!plainParsed.found?.includes('batches'))
  assert.ok(!plainParsed.found?.includes('b0001'))
  assert.ok(!plainParsed.found?.includes('d0001'))
})

test('parseBuildIssueCard handles backend metadata, status reasons, gap priority, and wiki link resolution', () => {
  const resolveTarget = target =>
    target === 'policy-test' ? { pageId: 'p-policy', title: '补贴申请规则' } : null

  const unresolvedRaw = [
    '---',
    'page_id: build-issues',
    'type: issue',
    '---',
    '## 运费是否计入单笔消费金额？',
    '- 疑问编号：Q-001',
    '- 发现于提取：[[policy-test]]、[[unknown-slug]]',
    '- 待核事项：确认运费是否计入单笔消费金额',
    '- 发现证据：doc-1#c1 仅提及商品实付金额',
    '- 当前材料不足：[[policy-test]] 未说明运费与包装费，且 [[unknown-slug]] 不可达',
    '- 查证依据：doc-1#c2',
    '- 处置时实际回查：已回查 2 份原始文档',
    '- 处置后仍待补齐：需业务方补充运费计入规则',
  ].join('\n')

  const parsed = parseBuildIssueCard(unresolvedRaw, resolveTarget)
  assert.equal(parsed.title, '运费是否计入单笔消费金额？')
  assert.ok(parsed.found?.includes('补贴申请规则'))
  assert.ok(parsed.found?.includes('未说明运费与包装费'))
  assert.ok(!parsed.found?.includes('Q-001'))
  assert.ok(!parsed.found?.includes('policy-test'))
  assert.ok(!parsed.found?.includes('unknown-slug'))
  assert.ok(!parsed.found?.includes('doc-1#c2'))
  assert.equal(parsed.missing, '需业务方补充运费计入规则')
  assert.deepEqual(parsed.relatedLinks.map(l => l.title), ['补贴申请规则'])

  const fallbackGapRaw = [
    '## 补贴发放周期是否按自然月计算？',
    '- 疑问编号：Q-002',
    '- 发现于核查：[[policy-test]]',
    '- 待补材料：补充补贴发放时间表',
    '- 待复核：现有文档未注明结算周期',
  ].join('\n')
  const fallbackParsed = parseBuildIssueCard(fallbackGapRaw, resolveTarget)
  assert.equal(fallbackParsed.found, '现有文档未注明结算周期')
  assert.equal(fallbackParsed.missing, '补充补贴发放时间表')

  const resolvedRaw = [
    '## 同一用户每日限领次数？',
    '- 疑问编号：Q-003',
    '- 待核事项：确认每日限领次数',
    '- 已解决：补充通知已明确每日限领 1 次',
  ].join('\n')
  const resolvedParsed = parseBuildIssueCard(resolvedRaw, resolveTarget)
  assert.equal(resolvedParsed.found, '补充通知已明确每日限领 1 次')
  assert.equal(resolvedParsed.missing, undefined)
})

test('relation rows resolve real node titles, validity periods, citations, and unmatched pages', () => {
  const pages = [
    { page_id: 'p-r1', title: '适用关系页', category: '关系', snippet: null },
    { page_id: 'p-r2', title: '未映射关系页', category: '关系', snippet: null },
  ]
  const extra = [
    { page_id: 'p-e1', title: '消费券项目', category: '实体', snippet: null },
    { page_id: 'p-e2', title: '个人消费者', category: '实体', snippet: null },
  ]
  const directoryById = new Map([...pages, ...extra].map(p => [p.page_id, p]))
  const graph = normalizeReadingGraph({
    nodes: [
      { id: 'n1', kind: 'entity', title: '消费券项目', page_id: 'p-e1', citation_ids: [] },
      { id: 'n2', kind: 'entity', title: '个人消费者', page_id: 'p-e2', citation_ids: [] },
    ],
    edges: [
      {
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '适用于',
        page_id: 'p-r1',
        citation_ids: ['cit-9'],
        valid_from: '2026-01-01',
        valid_to: '2026-12-31',
      },
      {
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '适用于',
        page_id: 'p-r1',
        citation_ids: [],
      },
    ],
  })
  assert.ok(graph)
  const { rows, unmatchedPages } = buildRelationRows(pages, graph, p => p, directoryById)
  assert.equal(rows.length, 2)
  assert.equal(rows[0].sourceTitle, '消费券项目')
  assert.equal(rows[0].targetTitle, '个人消费者')
  assert.equal(rows[0].validity, '2026-01-01 至 2026-12-31')
  assert.equal(rows[1].validity, '未注明')
  assert.deepEqual(unmatchedPages.map(p => p.page_id), ['p-r2'])

  const opened = []
  const table = renderRelationTable(rows, {
    openPage: id => opened.push(id),
    openCitations: () => {},
    docNames: new Map(),
  })
  const headers = table.findAll(el => el.className === 'v2-col-head').map(el => el.textContent)
  assert.deepEqual(headers, ['主体', '关系', '对象', '有效期', '原始文档'])
  const pills = table.findAll(el => el.className.includes('v2-rel-pill'))
  pills[0].click()
  assert.deepEqual(opened, ['p-r1'])
})

test('entity rows only show confirmed type with explicit evidence and default to 待确认 otherwise', () => {
  const pages = [
    { page_id: 'e-1', title: '示范管理机构', category: '实体', snippet: null, description: '负责统筹审核' },
    { page_id: 'e-2', title: '补贴申报平台', category: '实体', snippet: null, description: '实体类型：服务渠道；用于线上提交材料' },
    { page_id: 'e-3', title: '星辰科技有限公司', category: '实体', snippet: null, description: '参与本次合作' },
  ]
  const graph = normalizeReadingGraph({
    nodes: [
      { id: 'gn-1', kind: 'entity', title: '示范管理机构', page_id: 'e-1', citation_ids: ['c-1'], entity_type: '机构' },
      { id: 'gn-3', kind: 'entity', title: '星辰科技有限公司', page_id: 'e-3', citation_ids: [] },
    ],
    edges: [],
  })
  const rows = buildEntityRows(pages, graph, p => p)
  assert.equal(rows[0].typeInfo.label, '机构')
  assert.equal(rows[0].typeInfo.confirmed, true)
  assert.equal(rows[1].typeInfo.label, '服务渠道')
  assert.equal(rows[1].typeInfo.confirmed, true)
  assert.equal(rows[2].typeInfo.label, '待确认')
  assert.equal(rows[2].typeInfo.confirmed, false)
  assert.equal(rows[2].typeInfo.tone, 'pending')

  const table = renderEntityTable(rows, {
    openPage: () => {},
    openCitations: () => {},
    docNames: new Map(),
  })
  const headers = table.findAll(el => el.className === 'v2-col-head').map(el => el.textContent)
  assert.deepEqual(headers, ['类型', '实体名称与简介', '原始文档', '操作'])
  const badges = table.findAll(el => el.className.includes('v2-type-badge'))
  assert.deepEqual(badges.map(b => b.getAttribute('data-confirmed')), ['true', 'true', 'false'])
})

test('build issue card strips internal IDs, preserves Chinese links, does not infer missing fields, and folds raw audit record', () => {
  const known = new Map([
    ['policy-1', { page_id: 'policy-1', title: '补贴申请规则', category: '规则', snippet: null }],
  ])
  const resolveTarget = (target, label) => {
    const clean = target.replace(/^page:/, '')
    if (/^javascript:/i.test(clean)) return null
    return known.get(clean) ?? (label === '补贴申请规则' ? known.get('policy-1') : null)
  }
  const rawWithBoth = [
    '### 1. [GAP-007] 20260101abcd1234doc-运费是否计入单笔消费金额？ (id: gap_007)',
    '- 已查到：现有细则列明了商品订单补贴上限，参见 [补贴申请规则](page:policy-1)。',
    '- 仍需补充：需明确运费与包装费是否计入统计口径。',
    '- 相关知识：[补贴申请规则](page:policy-1) [危险链接](javascript:alert(1))',
  ].join('\n')

  const parsed = parseBuildIssueCard(rawWithBoth, resolveTarget)
  assert.equal(parsed.title, '运费是否计入单笔消费金额？')
  assert.ok(parsed.found?.includes('商品订单补贴上限'))
  assert.ok(parsed.missing?.includes('运费与包装费'))
  assert.deepEqual(parsed.relatedLinks.map(l => l.title), ['补贴申请规则'])

  const card = renderBuildIssueCard(
    rawWithBoth,
    '待确认',
    () => ({ tagName: 'DIV', textContent: rawWithBoth, findAll: () => [] }),
    resolveTarget,
    link => ({ tagName: 'BUTTON', className: 'chip', textContent: link.title, findAll: () => [] }),
  )
  const audit = card.findAll(el => el.className === 'v2-issue-audit')[0]
  assert.ok(audit)
  assert.equal(audit.open, false)
  assert.ok(audit.textContent.includes('展开核查记录'))
  assert.ok(audit.textContent.includes('GAP-007'))

  const rawFormatted = [
    '### [GAP-008] 商品订单补贴上限在2026补贴实施细则中的口径？',
    '- 已查到：普通商户 商品订单补贴上限 单笔消费金额·指标 参考 2026补贴实施细则 与 补贴申请规则，且已有「普通商户」和《2026补贴实施细则》不重复加括号，运费与包装费补充说明不被短名误伤。',
    '- 仍需补充：需明确商品订单补贴上限在2026补贴实施细则中的适用范围。',
    '- 相关知识：[普通商户](page:entity-1) [商品订单](page:entity-2) [商品订单补贴上限](page:metric-1) [单笔消费金额·指标](page:metric-2) [补贴申请规则](page:policy-1) [费](page:entity-short)',
  ].join('\n')
  const formatTargets = new Map([
    ['entity-1', { page_id: 'entity-1', id: 'entity-1', path: 'entity-1', slug: 'entity-1', target: 'page:entity-1', title: '普通商户', category: 'entity' }],
    ['entity-2', { page_id: 'entity-2', id: 'entity-2', path: 'entity-2', slug: 'entity-2', target: 'page:entity-2', title: '商品订单', category: 'entity' }],
    ['metric-1', { page_id: 'metric-1', id: 'metric-1', path: 'metric-1', slug: 'metric-1', target: 'page:metric-1', title: '商品订单补贴上限', category: 'metric' }],
    ['metric-2', { page_id: 'metric-2', id: 'metric-2', path: 'metric-2', slug: 'metric-2', target: 'page:metric-2', title: '单笔消费金额·指标', category: 'metric' }],
    ['policy-1', { page_id: 'policy-1', id: 'policy-1', path: 'policy-1', slug: 'policy-1', target: 'page:policy-1', title: '补贴申请规则', category: 'policy' }],
    ['entity-short', { page_id: 'entity-short', id: 'entity-short', path: 'entity-short', slug: 'entity-short', target: 'page:entity-short', title: '费', category: 'entity' }],
  ])
  const formatDocNames = new Map([
    ['doc-1', '2026补贴实施细则.pdf'],
    ['doc-2', '说明.md'],
  ])
  const formattedCard = renderBuildIssueCard(
    rawFormatted,
    '待确认',
    () => ({ tagName: 'DIV', textContent: rawFormatted, findAll: () => [] }),
    target => formatTargets.get(target) ?? formatTargets.get(target.replace(/^page:/, '')) ?? null,
    link => ({ tagName: 'BUTTON', className: 'chip', textContent: link.title, findAll(predicate, out = []) { if (predicate(this)) out.push(this); return out } }),
    formatDocNames,
  )
  const formattedTitle = formattedCard.findAll(el => el.className === 'v2-issue-title')[0]
  assert.ok(formattedTitle)
  assert.ok(formattedTitle.textContent.includes('商品订单补贴上限'))
  assert.ok(!formattedTitle.textContent.includes('「'))
  assert.ok(!formattedTitle.textContent.includes('《'))
  const formattedValues = formattedCard.findAll(el => el.className === 'v2-issue-value')
  assert.equal(formattedValues.length, 2)
  assert.ok(formattedValues[0].textContent.includes('「普通商户」'))
  assert.ok(formattedValues[0].textContent.includes('「商品订单补贴上限·指标」'))
  assert.ok(!formattedValues[0].textContent.includes('「商品订单」补贴上限'))
  assert.ok(formattedValues[0].textContent.includes('「单笔消费金额·指标」'))
  assert.ok(!formattedValues[0].textContent.includes('·指标·指标'))
  assert.ok(formattedValues[0].textContent.includes('《2026补贴实施细则》'))
  assert.ok(formattedValues[0].textContent.includes('「补贴申请规则」'))
  assert.ok(!formattedValues[0].textContent.includes('「「'))
  assert.ok(!formattedValues[0].textContent.includes('《《'))
  assert.ok(formattedValues[0].textContent.includes('运费与包装费补充说明不被短名误伤'))
  assert.ok(!formattedValues[0].textContent.includes('「费」'))
  assert.ok(!formattedValues[0].textContent.includes('《说明》'))
  assert.ok(formattedValues[1].textContent.includes('「商品订单补贴上限·指标」'))
  assert.ok(formattedValues[1].textContent.includes('《2026补贴实施细则》'))
  const formattedChips = formattedCard.findAll(el => el.className === 'chip')
  assert.deepEqual(formattedChips.map(el => el.textContent), ['普通商户', '商品订单', '商品订单补贴上限', '单笔消费金额·指标', '补贴申请规则', '费'])
  const formattedAudit = formattedCard.findAll(el => el.className === 'v2-issue-audit')[0]
  assert.ok(formattedAudit)
  assert.ok(formattedAudit.textContent.includes('需明确商品订单补贴上限在2026补贴实施细则中的适用范围'))

  const rawNoMissing = '2. gap_009 退货后补贴回冲流程'
  const parsedNoMissing = parseBuildIssueCard(rawNoMissing, resolveTarget)
  assert.equal(parsedNoMissing.title, '退货后补贴回冲流程')
  assert.equal(parsedNoMissing.missing, undefined)
})

test('fetchRunGraph encodes runId, fails safely to null, and category classifier matches v2 tabs only', async () => {
  assert.equal(classifyV2Category('指标'), 'metric')
  assert.equal(classifyV2Category('关系'), 'relation')
  assert.equal(classifyV2Category('实体'), 'entity')
  assert.equal(classifyV2Category('全部'), null)

  const origFetch = globalThis.fetch
  const requestedUrls = []
  try {
    globalThis.fetch = async url => {
      requestedUrls.push(String(url))
      return { ok: false, status: 500, json: async () => ({}) }
    }
    const failed = await fetchRunGraph('run/2026 01')
    assert.equal(failed, null)
    assert.deepEqual(requestedUrls, ['/api/v1/runs/run%2F2026%2001/graph'])
  } finally {
    globalThis.fetch = origFetch
  }
})

test('new v2 CSS rules are strictly scoped to desktop media query', () => {
  const cssPath = fileURLToPath(new URL('../src/style.css', import.meta.url))
  const css = fs.readFileSync(cssPath, 'utf8')
  const mediaIdx = css.indexOf('@media (min-width: 900px)')
  const firstV2Idx = css.indexOf('.v2-table-card')
  assert.ok(mediaIdx >= 0, 'desktop media query should exist')
  assert.ok(firstV2Idx > mediaIdx, 'v2 CSS rules should appear inside desktop media query')
})
