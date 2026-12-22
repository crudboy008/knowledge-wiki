import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

const scriptUrl = script => `data:text/javascript;base64,${Buffer.from(script).toString('base64')}`
function moduleUrl(path, imports = {}) {
  let script = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
  for (const [from, to] of Object.entries(imports)) script = script.replaceAll(`'${from}'`, JSON.stringify(to))
  return scriptUrl(script)
}

const client = moduleUrl('../src/api/client.ts')
const dom = moduleUrl('../src/dom.ts', { './api/client': client })
// 复用正式页面传给 Markdown 渲染器的引用规则，浏览器用例另验 Markdown 排版和净化。
const markdown = scriptUrl(`import { button, node } from ${JSON.stringify(dom)}
export function markdown(text, references) {
  return node('div', 'markdown', ...Array.from(text.matchAll(references.pattern), ([marker]) => {
    const reference = references.resolve(marker)
    return reference ? button(reference.label, reference.open, 'inline-reference') : marker
  }))
}`)
const { api } = await import(client)
const { test: __readableTitleTest } = await import('node:test')
const { default: __readableTitleAssert } = await import('node:assert/strict')
const __registerReadableTitleTests = ({
  cleanDocumentName,
  formatKnowledgeDirectory,
  isSamePageHeading,
  loadRunDocumentNames,
  mergeKnowledgeSearchResults,
  needsDocumentNames,
  resolvePageDisplayTitle,
}) => {
  __readableTitleTest('resolvePageDisplayTitle maps generic source titles and keeps meaningful titles', () => {
    const docs = new Map([['d0001', '年度财务报告']])
    for (const [title, category, page_id] of [
      ['指标（来源 d0001）', '指标', 'metrics-d0001'],
      ['指标（来源：d0001）', '指标', 'metrics-d0001'],
      ['指标(来源: d0001)', '指标', 'metrics-d0001'],
      ['关系（来源 d0001）', '关系', 'relations-d0001'],
      ['关系(来源 d0001)', '关系', 'relations-d0001'],
    ]) {
      const got = resolvePageDisplayTitle({ page_id, title, category, description: '' }, docs)
      __readableTitleAssert.equal(got.includes('年度财务报告'), true)
      __readableTitleAssert.equal(got.includes(category), true)
      __readableTitleAssert.equal(got.includes('d0001'), false)
    }
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({ page_id: 'metrics-d0001', title: '核心营收指标（来源 d0001）', category: '指标', description: '' }, docs),
      '核心营收指标（来源 d0001）',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({ page_id: 'relations-d0001', title: '母子公司股权关系', category: '关系', description: '' }, docs),
      '母子公司股权关系',
    )
  })

  __readableTitleTest('cleanDocumentName strips date-hex doc prefix and stacked extensions', () => {
    __readableTitleAssert.equal(cleanDocumentName('20260401a1b2c3d4doc-年度财务报告.html.md'), '年度财务报告')
    __readableTitleAssert.equal(cleanDocumentName('dir\\sub\\20260401DEADBEEFDOC-风控手册.pdf.html.md'), '风控手册')
    __readableTitleAssert.equal(cleanDocumentName('系统架构v2.1.md'), '系统架构v2.1')
    __readableTitleAssert.equal(cleanDocumentName('20260401abcdDOC-.html.md'), '')
  })

  __readableTitleTest('cleanDocumentName strips secondary QA_KNOWLEDGE prefix without harming meaningful tokens', () => {
    __readableTitleAssert.equal(
      cleanDocumentName('20260401a1b2c3d4doc-20240101a1b2c-@QA_KNOWLEDGE-excel-年度财务报告0114.xlsx.md'),
      '年度财务报告0114',
    )
    __readableTitleAssert.equal(
      cleanDocumentName('20240101a1b2c-@QA_KNOWLEDGE-excel-年度财务报告0114.xlsx.md'),
      '年度财务报告0114',
    )
    __readableTitleAssert.equal(
      cleanDocumentName('20260401a1b2c3d4doc-202401-年度财务报告（v2.1）500万元.xlsx.md'),
      '202401-年度财务报告（v2.1）500万元',
    )
    __readableTitleAssert.equal(
      cleanDocumentName('20240101-财务指标v3.0（审定版）1200万.md'),
      '20240101-财务指标v3.0（审定版）1200万',
    )
  })

  __readableTitleTest('resolvePageDisplayTitle cleans generic label or doc id plus machine filename', () => {
    const expectedQuestions = resolvePageDisplayTitle(
      { page_id: 'questions-d1', title: '疑问', category: '构建疑问', description: '' },
      new Map([['d1', '年度财务报告']]),
    )
    const fromQuestions = resolvePageDisplayTitle({
      page_id: 'questions-d1',
      title: '疑问 · 20260401a1b2c3d4doc-年度财务报告.html.md',
      category: '构建疑问',
      description: '',
    })
    __readableTitleAssert.equal(fromQuestions, expectedQuestions)
    __readableTitleAssert.equal(fromQuestions.includes('20260401'), false)
    __readableTitleAssert.equal(fromQuestions.includes('.html.md'), false)

    const expectedRelations = resolvePageDisplayTitle(
      { page_id: 'relations-d1', title: '关系', category: '关联关系', description: '' },
      new Map([['d1', '年度财务报告']]),
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'relations-d1',
        title: '关系 · 20260401a1b2c3d4doc-年度财务报告.html.md',
        category: '关联关系',
        description: '',
      }),
      expectedRelations,
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'relations-d1',
        title: 'd1 · 20260401a1b2c3d4doc-年度财务报告.html.md',
        category: '关联关系',
        description: '',
      }),
      expectedRelations,
    )

    const expectedMetrics = resolvePageDisplayTitle(
      { page_id: 'metrics-d2', title: '指标', category: '指标', description: '' },
      new Map([['d2', '年度财务报告0114']]),
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'metrics-d2',
        title: '指标 · 20260401a1b2c3d4doc-20240101a1b2c-@QA_KNOWLEDGE-excel-年度财务报告0114.xlsx.md',
        category: '指标',
        description: '',
      }),
      expectedMetrics,
    )
  })

  __readableTitleTest('resolvePageDisplayTitle strips unclosed parens and keeps paired Chinese quotes or book marks', () => {
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-a',
        title: 'entity-sample-a',
        category: '实体',
        description: '中文服务（样例类，供查阅），用于说明服务范围。',
      }),
      '中文服务',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-b',
        title: 'entity-sample-b',
        category: '实体',
        description: '中文服务(样例类，供查阅)',
      }),
      '中文服务',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-c',
        title: 'entity-sample-c',
        category: '实体',
        description: '《年度财务报告》（样例类，供查阅）',
      }),
      '《年度财务报告》',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-d',
        title: 'entity-sample-d',
        category: '实体',
        description: '关于“中文服务”的规范说明。',
      }),
      '关于“中文服务”的规范说明',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-e',
        title: 'entity-sample-e',
        category: '实体',
        description: '“中文服务，供查阅”',
      }),
      '中文服务',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-f',
        title: 'entity-sample-f',
        category: '实体',
        description: '《年度财务报告，第一篇》',
      }),
      '年度财务报告',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-g',
        title: 'entity-sample-g',
        category: '实体',
        description: '「中文服务」',
      }),
      '「中文服务」',
    )
    __readableTitleAssert.equal(
      resolvePageDisplayTitle({
        page_id: 'entity-sample-h',
        title: 'entity-sample-h',
        category: '实体',
        description: '年度财务报告》',
      }),
      '年度财务报告',
    )
  })

  __readableTitleTest('loadRunDocumentNames loads once and degrades gracefully on error or missing loader', async () => {
    const loaded = await loadRunDocumentNames('r1', async () => ({
      run_id: 'r1',
      documents: [
        { doc_id: 'D0001', name: '20260401a1b2doc-营收分析.html.md' },
        { doc_id: 'd0002', name: '20260401c3d4DOC-合规规范.docx.md' },
      ],
    }))
    __readableTitleAssert.equal(loaded.get('d0001'), '营收分析')
    __readableTitleAssert.equal(loaded.get('d0002'), '合规规范')

    const failed = await loadRunDocumentNames('r1', async () => { throw new Error('network down') })
    __readableTitleAssert.equal(failed.size, 0)

    const missing = await loadRunDocumentNames('r1', undefined)
    __readableTitleAssert.equal(missing.size, 0)
  })

  __readableTitleTest('needsDocumentNames only triggers when machine/generic doc pages or doc duplicates exist', () => {
    __readableTitleAssert.equal(needsDocumentNames([
      { page_id: 'index', title: '知识索引', category: '知识索引', snippet: null },
      { page_id: 'core', title: '核心交易系统', category: '实体', snippet: null },
      { page_id: 'cfo', title: 'cfo', category: '实体', snippet: null, description: '首席财务官，负责财务规划。' },
    ]), false)

    __readableTitleAssert.equal(needsDocumentNames([
      { page_id: 'relations-d0001', title: 'relations-d0001', category: '关系', snippet: null },
    ]), true)

    __readableTitleAssert.equal(needsDocumentNames([
      { page_id: 'metrics-d0001', title: '营收指标', category: '指标', snippet: null },
      { page_id: 'metrics-d0002', title: '营收指标', category: '指标', snippet: null },
    ]), true)
  })

  __readableTitleTest('formatKnowledgeDirectory resolves relations/metrics/questions/entities and preserves protocol IDs', () => {
    const docNames = new Map([
      ['d0001', '年度经营报告'],
      ['d0002', '季度审计纪要'],
    ])
    const raw = [
      { page_id: 'index', title: '知识索引', category: '知识索引', snippet: null },
      { page_id: 'relations-d0001', title: 'relations-d0001', category: '关系', snippet: null, description: 'd0001 部门与项目汇报关系' },
      { page_id: 'metrics-d0001', title: '指标', category: '指标', snippet: null, description: 'd0001 核心营收与利润指标' },
      { page_id: 'questions-d0001', title: 'questions-d0001', category: '构建疑问', snippet: null },
      { page_id: 'd0001', title: 'd0001', category: '实体', snippet: null },
      { page_id: 'cfo', title: 'cfo', category: '实体', snippet: null, description: 'cfo：首席财务官，负责财务规划与资金风控。' },
      { page_id: 'erp-core', title: 'erp-core', category: '实体', snippet: null, description: '核心企业资源计划系统（用于财务核算），对接总账。' },
      { page_id: 'raw-en', title: 'raw-en', category: '实体', snippet: null, description: 'internal gateway only' },
      { page_id: 'relations-d0002', title: '核心业务关系', category: '关系', snippet: null },
      { page_id: 'metrics-d0003', title: '指标', category: '指标', snippet: null, description: 'd0003 渠道获客与留存转化指标，按月跟踪。' },
      { page_id: 'metrics-d0004', title: '指标', category: '指标', snippet: null, description: 'd0004 指标' },
    ]
    const formatted = formatKnowledgeDirectory(raw, docNames)
    const byId = new Map(formatted.map(item => [item.page_id, item]))

    __readableTitleAssert.equal(byId.get('index')?.title, '知识索引')
    __readableTitleAssert.equal(byId.get('relations-d0001')?.title, '年度经营报告·关系')
    __readableTitleAssert.equal(byId.get('metrics-d0001')?.title, '年度经营报告·指标')
    __readableTitleAssert.equal(byId.get('questions-d0001')?.title, '年度经营报告·疑问')
    __readableTitleAssert.equal(byId.get('d0001')?.title, '年度经营报告')
    __readableTitleAssert.equal(byId.get('cfo')?.title, '首席财务官')
    __readableTitleAssert.equal(byId.get('erp-core')?.title, '核心企业资源计划系统')
    __readableTitleAssert.equal(byId.get('raw-en')?.title, 'raw-en')
    __readableTitleAssert.equal(byId.get('relations-d0002')?.title, '核心业务关系')
    __readableTitleAssert.equal(byId.get('metrics-d0003')?.title, '渠道获客与留存转化指标')
    __readableTitleAssert.equal(byId.get('metrics-d0004')?.title, '指标')
    __readableTitleAssert.deepEqual(formatted.map(item => item.page_id), raw.map(item => item.page_id))
  })

  __readableTitleTest('formatKnowledgeDirectory disambiguates duplicate titles by source name or doc_id', () => {
    const docNames = new Map([
      ['d0001', '2025年报'],
      ['d0002', '2026年报'],
      ['d0003', '年度报告'],
      ['d0004', '年度报告'],
    ])
    const formatted = formatKnowledgeDirectory([
      { page_id: 'metrics-d0001', title: '营收指标', category: '指标', snippet: null },
      { page_id: 'metrics-d0002', title: '营收指标', category: '指标', snippet: null },
      { page_id: 'd0003', title: 'd0003', category: '实体', snippet: null },
      { page_id: 'd0004', title: 'd0004', category: '实体', snippet: null },
    ], docNames)
    __readableTitleAssert.deepEqual(formatted.map(item => item.title), [
      '营收指标（2025年报）',
      '营收指标（2026年报）',
      '年度报告（d0003）',
      '年度报告（d0004）',
    ])
  })

  __readableTitleTest('mergeKnowledgeSearchResults supports display-name matching and keeps remote snippets', () => {
    const directory = [
      { page_id: 'relations-d0001', title: '年度经营报告·关系', category: '关系', snippet: null },
      { page_id: 'cfo', title: '首席财务官', category: '实体', snippet: null },
    ]
    const byId = new Map(directory.map(item => [item.page_id, item]))
    const resolve = link => {
      const known = byId.get(link.page_id)
      return known ? { ...link, title: known.title } : link
    }
    const displayOnly = mergeKnowledgeSearchResults([], directory, '经营报告 关系', resolve)
    __readableTitleAssert.deepEqual(displayOnly.map(item => item.page_id), ['relations-d0001'])

    const remoteHit = mergeKnowledgeSearchResults([
      { page_id: 'relations-d0001', title: 'relations-d0001', category: '关系', snippet: '命中正文片段' },
    ], directory, '年度经营报告', resolve)
    __readableTitleAssert.equal(remoteHit.length, 1)
    __readableTitleAssert.equal(remoteHit[0]?.title, '年度经营报告·关系')
    __readableTitleAssert.equal(remoteHit[0]?.snippet, '命中正文片段')
  })

  __readableTitleTest('isSamePageHeading prevents dual machine/generic and display H1 headings', () => {
    const page = { page_id: 'relations-d0001', title: '关系', category: '关系', description: 'd0001 核心关系' }
    const display = resolvePageDisplayTitle(page, new Map([['d0001', '年度经营报告']]))
    __readableTitleAssert.equal(display, '年度经营报告·关系')
    __readableTitleAssert.equal(isSamePageHeading('relations-d0001', page, display), true)
    __readableTitleAssert.equal(isSamePageHeading('关系', page, display), true)
    __readableTitleAssert.equal(isSamePageHeading('d0001 关系', page, display), true)
    __readableTitleAssert.equal(isSamePageHeading('年度经营报告·关系', page, display), true)
    __readableTitleAssert.equal(isSamePageHeading('附录：术语表', { page_id: 'arch', title: '系统架构', category: '架构' }, '系统架构'), false)
  })
  return true
}
const {
  cleanDocumentName: __cleanDocumentName,
  formatKnowledgeDirectory: __formatKnowledgeDirectory,
  isSamePageHeading: __isSamePageHeading,
  loadRunDocumentNames: __loadRunDocumentNames,
  mergeKnowledgeSearchResults: __mergeKnowledgeSearchResults,
  needsDocumentNames: __needsDocumentNames,
  resolvePageDisplayTitle: __resolvePageDisplayTitle,
  computeOrderedIndices,
  enhanceKnowledgeArticle,
  extractRiskId,
  isRiskCategory,
  isRiskListItems,
  matchesRiskQuery,
  renderKnowledge,
  splitHeadingNote,
  __readableTitleTestsRegistered = __registerReadableTitleTests({
    cleanDocumentName: __cleanDocumentName,
    formatKnowledgeDirectory: __formatKnowledgeDirectory,
    isSamePageHeading: __isSamePageHeading,
    loadRunDocumentNames: __loadRunDocumentNames,
    mergeKnowledgeSearchResults: __mergeKnowledgeSearchResults,
    needsDocumentNames: __needsDocumentNames,
    resolvePageDisplayTitle: __resolvePageDisplayTitle,
  }),
} = await import(moduleUrl('../src/reading.ts', {
  './api/client': client, './dom': dom, './markdown': markdown, './pager': moduleUrl('../src/pager.ts'),
  './knowledge-reading': moduleUrl('../src/knowledge-reading.ts', { './dom': dom }), './issue-browser': moduleUrl('../src/issue-browser.ts', { './issue-browser.css': scriptUrl('export {}'), './dom': dom, './knowledge-reading': moduleUrl('../src/knowledge-reading.ts', { './dom': dom }) }),
  './knowledge-graph.css': scriptUrl('export {}'),
  './knowledge-graph': scriptUrl('export function mountKnowledgeGraphInReading() {}'),
}))

test('risk id extraction, detection and filtering keep original order', () => {
  const summary = [
    '01 | R03 权限范围过大 | 需要收敛 | 引用 1',
    '02 | R30 接口超时 | 影响演示稳定性 | 引用 2',
    '03 ｜ r31 数据延迟 ｜ 需加监控',
  ]
  assert.equal(extractRiskId(summary[0]), 'R03')
  assert.equal(extractRiskId(summary[1]), 'R30')
  assert.equal(extractRiskId(summary[2]), 'R31')
  assert.equal(extractRiskId('R30：详细风险说明'), 'R30')
  assert.equal(extractRiskId('普通说明条目'), null)
  assert.equal(isRiskListItems(summary), true)
  assert.equal(isRiskListItems(['普通一', '普通二', '普通三']), false)
  assert.deepEqual(summary.filter(item => matchesRiskQuery(item, 'R30')), [summary[1]])
  assert.deepEqual(summary.filter(item => matchesRiskQuery(item, 'r3')), [summary[0]])
  assert.deepEqual(summary.filter(item => matchesRiskQuery(item, 'R30 演示')), [summary[1]])
  assert.deepEqual(summary.filter(item => matchesRiskQuery(item, 'R30 监控')), [])
  assert.deepEqual(summary.filter(item => matchesRiskQuery(item, '  ')), summary)
})

test('风险清单有序列表按类别独立筛选并保留真实序号', () => {
  assert.equal(isRiskCategory(' 风险清单 '), true)
  assert.equal(isRiskCategory('项目背景'), false)
  assert.deepEqual(computeOrderedIndices({ tagName: 'OL' }, [{ tagName: 'LI' }, { tagName: 'LI', value: 10 }, { tagName: 'LI' }]), [1, 10, 11])
  assert.equal(typeof enhanceKnowledgeArticle({ tagName: 'ARTICLE' }, { tagName: 'DIV' }, false), 'function')
  const known = new Set([1, 2, 3, 12])
  assert.equal(matchesRiskQuery('合同履约说明', '12', 12, known), true)
  assert.equal(matchesRiskQuery('2025年营收120万元', '12', 3, known), false)
  assert.equal(matchesRiskQuery('2025年营收120万元', '"12"', 3, known), true)
  assert.equal(matchesRiskQuery('2025年营收120万元', '2025', 3, known), true)
  assert.equal(matchesRiskQuery('合同履约说明', '#12 合同', 12, known), true)
  class MockHTMLElement {}

  const makeEl = tag => {
    const attrs = new Map()
    const classes = new Set()
    const ls = new Map()
    const el = {
      __proto__: MockHTMLElement.prototype, nodeType: 1, tagName: tag.toUpperCase(), _nodes: [], options: [], parentElement: null, parentNode: null, get ownerDocument() { return globalThis.document }, add(opt) { this.options.push(opt); this.append(opt); if (opt && (opt.selected || !this.value)) this.value = String(opt.value ?? '') },
      get hidden() { return attrs.has('hidden') }, set hidden(v) { if (v) attrs.set('hidden', ''); else attrs.delete('hidden') }, get disabled() { return attrs.has('disabled') }, set disabled(v) { if (v) attrs.set('disabled', ''); else attrs.delete('disabled') }, _val: '', get value() { return this.tagName === 'LI' ? (attrs.has('value') ? Number(attrs.get('value')) : 0) : this._val }, set value(v) { if (this.tagName === 'LI') attrs.set('value', String(v)); else this._val = String(v ?? '') }, get start() { return attrs.has('start') ? Number(attrs.get('start')) : 1 }, set start(v) { attrs.set('start', String(v)) }, get id() { return attrs.get('id') ?? '' }, set id(v) { attrs.set('id', String(v)) }, type: '', placeholder: '', title: '', dataset: {}, style: { setProperty(k, v) { this[k] = String(v) }, removeProperty(k) { delete this[k] } },
      get children() { return this._nodes.filter(n => n.nodeType === 1) },
      get childNodes() { return this._nodes },
      get childElementCount() { return this.children.length }, get firstElementChild() { return this.children[0] ?? null }, get lastElementChild() { return this.children[this.children.length - 1] ?? null }, get nextElementSibling() { const cs = this.parentElement?.children; if (!cs) return null; const i = cs.indexOf(this); return i >= 0 ? cs[i + 1] ?? null : null }, get previousElementSibling() { const cs = this.parentElement?.children; if (!cs) return null; const i = cs.indexOf(this); return i > 0 ? cs[i - 1] ?? null : null },
      get className() { return [...classes].join(' ') },
      set className(v) { classes.clear(); String(v ?? '').split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); attrs.set('class', [...classes].join(' ')) },
      classList: {
        add: (...cs) => { cs.forEach(c => { if (c) classes.add(c) }); attrs.set('class', [...classes].join(' ')) },
        remove: (...cs) => { cs.forEach(c => classes.delete(c)); attrs.set('class', [...classes].join(' ')) },
        contains: c => classes.has(c), toggle: (c, f) => { const on = f === undefined ? !classes.has(c) : Boolean(f); if (on) classes.add(c); else classes.delete(c); attrs.set('class', [...classes].join(' ')); return on }, replace: (a, b) => { if (!classes.has(a)) return false; classes.delete(a); if (b) classes.add(b); attrs.set('class', [...classes].join(' ')); return true },
      },
      get textContent() { return this._nodes.map(n => n.textContent ?? '').join('') },
      set textContent(v) { this._nodes.forEach(c => { if (c.nodeType === 1) c.parentElement = c.parentNode = null }); this._nodes = v === '' || v == null ? [] : [{ nodeType: 3, textContent: String(v), parentElement: this, parentNode: this }] }, get innerText() { return this.textContent }, get innerHTML() { return this.textContent }, set innerHTML(v) { this.textContent = v },
      getAttribute(k) { if (attrs.has(k)) return attrs.get(k); if (k.startsWith('data-')) { const dk = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase()); if (dk in this.dataset && this.dataset[dk] !== undefined) return String(this.dataset[dk]) } return null },
      setAttribute(k, v) { const s = String(v); attrs.set(k, s); if (k === 'class') this.className = s; else if (k === 'type' || k === 'placeholder') this[k] = s; else if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = s },
      hasAttribute(k) { return this.getAttribute(k) !== null }, removeAttribute(k) { attrs.delete(k); if (k === 'class') classes.clear(); else if (k.startsWith('data-')) delete this.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] },
      append(...ns) {
        for (const raw of ns) {
          if (raw == null) continue
          const n = typeof raw === 'object' ? raw : { nodeType: 3, textContent: String(raw) }
          if (n.parentElement) n.parentElement._nodes = n.parentElement._nodes.filter(x => x !== n)
          n.parentElement = n.parentNode = this
          this._nodes.push(n)
        }
      },
      replaceChildren(...ns) { this.children.forEach(c => { c.parentElement = c.parentNode = null }); this._nodes = []; this.append(...ns) },
      before(...ns) { const p = this.parentElement; if (!p) return; const ins = ns.filter(x => x != null).map(raw => { const x = typeof raw === 'object' ? raw : { nodeType: 3, textContent: String(raw) }; if (x.parentElement) x.parentElement._nodes = x.parentElement._nodes.filter(y => y !== x); x.parentElement = x.parentNode = p; return x }); const i = p._nodes.indexOf(this); if (i >= 0) p._nodes.splice(i, 0, ...ins) },
      after(...ns) { const p = this.parentElement; if (!p) return; const ins = ns.filter(x => x != null).map(raw => { const x = typeof raw === 'object' ? raw : { nodeType: 3, textContent: String(raw) }; if (x.parentElement) x.parentElement._nodes = x.parentElement._nodes.filter(y => y !== x); x.parentElement = x.parentNode = p; return x }); const i = p._nodes.indexOf(this); if (i >= 0) p._nodes.splice(i + 1, 0, ...ins) }, appendChild(n) { this.append(n); return n }, prepend(...ns) { const ins = ns.filter(x => x != null).map(raw => { const x = typeof raw === 'object' ? raw : { nodeType: 3, textContent: String(raw) }; if (x.parentElement) x.parentElement._nodes = x.parentElement._nodes.filter(y => y !== x); x.parentElement = x.parentNode = this; return x }); this._nodes.unshift(...ins) }, insertBefore(n, ref) { if (!ref) return this.appendChild(n); if (n.parentElement) n.parentElement._nodes = n.parentElement._nodes.filter(y => y !== n); n.parentElement = n.parentNode = this; const i = this._nodes.indexOf(ref); if (i >= 0) this._nodes.splice(i, 0, n); else this._nodes.push(n); return n }, removeChild(n) { const i = this._nodes.indexOf(n); if (i >= 0) { this._nodes.splice(i, 1); n.parentElement = n.parentNode = null } return n }, remove() { if (!this.parentElement) return; this.parentElement._nodes = this.parentElement._nodes.filter(y => y !== this); this.parentElement = this.parentNode = null }, replaceWith(...ns) { this.before(...ns); this.remove() }, contains(n) { for (let c = n; c; c = c.parentNode) if (c === this) return true; return false },
      addEventListener: (t, fn) => { const a = ls.get(t) ?? []; a.push(fn); ls.set(t, a) }, removeEventListener: (t, fn) => { const a = ls.get(t); if (a) ls.set(t, a.filter(x => x !== fn)) },
      emit(t, ev = {}) { const e = { type: t, target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...ev }; this[`on${t}`]?.(e); for (const fn of [...(ls.get(t) ?? [])]) fn.call(this, e) }, dispatchEvent(ev) { this.emit(ev?.type ?? '', ev); return true },
      click() { if (this.disabled) return; this.emit('click') }, scrollIntoView() {}, getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 } },
      focus() {},
      matches(sel, root = null) { const mp = (n, p) => { if (p === ':scope') return n === root; const cl = p.replace(/:[a-zA-Z0-9_-]+(\([^)]*\))?/g, ''); if (!cl) return true; const tm = cl.match(/^[a-zA-Z0-9-]+/); if (tm && n.tagName !== tm[0].toUpperCase()) return false; const idm = cl.match(/#([a-zA-Z0-9_-]+)/); if (idm && n.getAttribute('id') !== idm[1]) return false; for (const cm of cl.matchAll(/\.([a-zA-Z0-9_-]+)/g)) if (!n.classList.contains(cm[1])) return false; for (const am of cl.matchAll(/\[([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g)) { if (!n.hasAttribute(am[1])) return false; const ex = am[2] ?? am[3] ?? am[4]; if (ex !== undefined && n.getAttribute(am[1]) !== ex) return false } return true }; const mc = (n, ts, i) => { if (!n || !mp(n, ts[i])) return false; if (i === 0) return true; if (ts[i - 1] === '>') return mc(n.parentElement, ts, i - 2); for (let cur = n.parentElement; cur; cur = cur.parentElement) if (mc(cur, ts, i - 1)) return true; return false }; return sel.split(',').map(s => s.trim()).filter(Boolean).some(p => { const ts = p.replace(/\s*>\s*/g, ' > ').split(/\s+/); return mc(this, ts, ts.length - 1) }) }, closest(sel) { for (let c = this; c; c = c.parentElement) if (c.matches(sel, this)) return c; return null },
      querySelectorAll(sel) {
        const parts = sel.split(',').map(s => s.trim())
        const hit = node => parts.some(p => {
          const tm = p.match(/^[a-zA-Z0-9-]+/)
          if (tm && node.tagName !== tm[0].toUpperCase()) return false
          for (const cm of p.matchAll(/\.([a-zA-Z0-9_-]+)/g)) if (!node.classList.contains(cm[1])) return false
          return true
        })
        const out = []
        const walk = cur => { for (const c of cur.children) { if (c.matches(sel, this)) out.push(c); walk(c) } }
        walk(this)
        return out
      },
      querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null },
    }
    return el
  }
  const prevDoc = globalThis.document
  globalThis.document = { createElement: makeEl, createTextNode: t => ({ nodeType: 3, textContent: String(t ?? '') }) }
  try {
    const article = makeEl('article')
    const prevEl = globalThis.HTMLElement
    const prevOption = globalThis.Option
    globalThis.HTMLElement = MockHTMLElement
    globalThis.Option = function MockOption(text = '', value = '', defaultSelected = false, selected = false) {
      const opt = makeEl('option')
      opt.textContent = String(text)
      opt.text = String(text)
      opt.value = String(value)
      opt.defaultSelected = Boolean(defaultSelected)
      opt.selected = Boolean(selected)
      return opt
    }
    ;(() => {
      class DomEl {}
      const matchSimple = (el, t) => {
        if (!el || el.nodeType !== 1) return false
        const req = []
        const rest = t.replace(/\[([a-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/gi, (_, k, a, b, c) => { req.push([k, a ?? b ?? c]); return '' })
        for (const [k, v] of req) { const g = el.getAttribute(k); if (v !== undefined ? g !== v : g == null) return false }
        if (!rest) return req.length > 0
        const p = rest.split('.')
        if (p[0] && p[0] !== '*' && el.tagName !== p[0].toUpperCase()) return false
        return p.slice(1).every(c => el.classList.contains(c))
      }
      const matchOne = (el, sel, root) => {
        const parts = sel.trim().match(/(?:[^\s>[\]]+|\[[^\]]*\])+|\s*>\s*|\s+/g)
        if (!parts?.length) return false
        const chk = (n, i) => {
          if (!n || i < 0) return false
          if (parts[i] === ':scope' ? n !== root : !matchSimple(n, parts[i])) return false
          if (i === 0) return true
          if (parts[i - 1].trim() === '>') return chk(n.parentElement, i - 2)
          for (let p = n.parentElement; p; p = p.parentElement) if (chk(p, i - 2)) return true
          return false
        }
        return chk(el, parts.length - 1)
      }
      const matches = (el, sel, root) => sel.split(',').some(s => matchOne(el, s, root))
      const mkText = t => ({ nodeType: 3, textContent: String(t ?? ''), parentElement: null, parentNode: null })
      const mk = tag => {
        const attrs = new Map(), listeners = new Map()
        let _open = false
        const detach = n => { const p = n?.parentElement; if (p) { const idx = p._nodes.indexOf(n); if (idx >= 0) p._nodes.splice(idx, 1); n.parentElement = n.parentNode = null } }
        const toNode = raw => (raw && typeof raw === 'object' ? raw : mkText(raw))
        const el = {
          __proto__: DomEl.prototype,
          nodeType: 1, tagName: tag.toUpperCase(), _nodes: [], parentElement: null, parentNode: null, className: '', hidden: false, value: '', type: '', placeholder: '', disabled: false, title: '', style: {}, dataset: {},
          get ownerDocument() { return globalThis.document },
          get childNodes() { return this._nodes },
          get children() { return this._nodes.filter(n => n.nodeType === 1) },
          get childElementCount() { return this.children.length },
          get firstElementChild() { return this.children[0] ?? null },
          get options() { return this._nodes.filter(n => n.nodeType === 1 && n.tagName === 'OPTION') },
          get open() { return _open },
          set open(v) { const next = Boolean(v); const ch = next !== _open; _open = next; if (ch && this.tagName === 'DETAILS') this.dispatchEvent({ type: 'toggle', target: this }) },
          get textContent() { return this._nodes.map(n => n.textContent ?? '').join('') },
          set textContent(v) { const s = v == null ? '' : String(v); if (s) this.replaceChildren(mkText(s)); else this.replaceChildren() },
          setAttribute(k, v) { const s = String(v); attrs.set(k, s); if (k === 'class') this.className = s; else if (k === 'open') this.open = true; else if (k === 'hidden') this.hidden = true },
          getAttribute(k) { return k === 'class' ? (this.className || (attrs.has(k) ? attrs.get(k) : null)) : (attrs.has(k) ? attrs.get(k) : null) },
          removeAttribute(k) { attrs.delete(k); if (k === 'class') this.className = ''; else if (k === 'open') this.open = false; else if (k === 'hidden') this.hidden = false },
          hasAttribute(k) { return k === 'class' ? Boolean(this.className || attrs.has(k)) : attrs.has(k) },
          classList: { contains: c => String(el.className || '').split(/\s+/).filter(Boolean).includes(c), add: (...cs) => { for (const c of cs) if (c && !el.classList.contains(c)) el.className = el.className ? `${el.className} ${c}` : c }, remove: (...cs) => { el.className = String(el.className || '').split(/\s+/).filter(x => x && !cs.includes(x)).join(' ') }, toggle: (c, f) => { const on = f === undefined ? !el.classList.contains(c) : Boolean(f); if (on) el.classList.add(c); else el.classList.remove(c); return on } },
          append(...ns) { for (const raw of ns) { const n = toNode(raw); detach(n); n.parentElement = n.parentNode = this; this._nodes.push(n) } },
          prepend(...ns) { let i = 0; for (const raw of ns) { const n = toNode(raw); detach(n); n.parentElement = n.parentNode = this; this._nodes.splice(i++, 0, n) } },
          replaceChildren(...ns) { for (const c of this._nodes.slice()) detach(c); this.append(...ns) },
          before(...ns) { const p = this.parentElement; if (!p) return; for (const raw of ns) { const n = toNode(raw); if (n === this) continue; detach(n); const i = p._nodes.indexOf(this); if (i < 0) return; n.parentElement = n.parentNode = p; p._nodes.splice(i, 0, n) } },
          after(...ns) { const p = this.parentElement; if (!p) return; let ref = this; for (const raw of ns) { const n = toNode(raw); if (n === this) continue; detach(n); const i = p._nodes.indexOf(ref); if (i < 0) return; n.parentElement = n.parentNode = p; p._nodes.splice(i + 1, 0, n); ref = n } },
          remove() { detach(this) },
          contains(node) { for (let c = node; c; c = c.parentNode ?? c.parentElement) if (c === this) return true; return false },
          focus() {},
          scrollIntoView() {},
          add(opt) { this.append(opt); if (opt && (opt.selected || !this.value)) this.value = String(opt.value ?? '') },
          addEventListener(t, fn) { listeners.set(t, [...(listeners.get(t) ?? []), fn]) },
          removeEventListener(t, fn) { listeners.set(t, (listeners.get(t) ?? []).filter(x => x !== fn)) },
          dispatchEvent(ev) { for (const fn of listeners.get(ev.type) ?? []) fn(ev); return true },
          matches(sel) { return matches(this, sel, this) },
          closest(sel) { for (let c = this; c; c = c.parentElement) if (matches(c, sel, this)) return c; return null },
          querySelectorAll(sel) { const out = []; const walk = n => { for (const c of n._nodes) if (c.nodeType === 1) { if (matches(c, sel, this)) out.push(c); walk(c) } }; walk(this); return out },
          querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null },
        }
        return el
      }
      const savedDoc = globalThis.document, savedEl = globalThis.HTMLElement, savedOpt = globalThis.Option
      globalThis.document = { createElement: mk, createTextNode: mkText }
      globalThis.HTMLElement = DomEl
      globalThis.Option = function MockOpt(text = '', value = '', d = false, s = false) { const o = mk('option'); o.textContent = String(text); o.value = String(value); o.defaultSelected = Boolean(d); o.selected = Boolean(s); return o }
      const fireInput = (inp, val) => { inp.value = val; if (typeof inp.oninput === 'function') inp.oninput({ target: inp }); inp.dispatchEvent({ type: 'input', target: inp }) }
      try {
        const a1 = mk('article'), b1 = mk('div'), p1 = mk('p'), plain = mk('p')
        p1.id = 'metric-p1'
        const mBtns = []
        let clicks = 0
        for (let i = 1; i <= 12; i++) {
          const b = mk('button'); b.textContent = '引证'; b.setAttribute('data-fact', `m${i}`); b.addEventListener('click', () => { clicks++ }); mBtns.push(b)
          p1.append(`${i > 1 ? '\n' : ''}指标${i} | ${i * 10}亿元 | 合并口径${i} | 2024Q${i} | `, b, ` [source: d0001]`)
        }
        plain.textContent = '普通说明段落不拆行'
        b1.append(p1, plain); a1.append(b1)
        const locM = enhanceKnowledgeArticle(a1, b1, false, '指标')
        assert.equal(b1.querySelectorAll('.reading-fact-row').length, 5)
        assert.equal(b1.querySelectorAll('p').some(x => x === plain), true)
        const movedBtn = b1.querySelector('[data-fact="m1"]')
        assert.equal(movedBtn, mBtns[0])
        movedBtn.dispatchEvent({ type: 'click' }); assert.equal(clicks, 1)
        const mInput = b1.querySelector('.reading-filter-input')
        assert.equal(mInput.placeholder.includes('风险'), false)
        fireInput(mInput, '合并口径6'); assert.equal(b1.querySelectorAll('.reading-fact-row').length, 1)
        assert.equal(locM('m6'), mBtns[5])
        assert.equal(mInput.value, '')
        const mRows = b1.querySelectorAll('.reading-fact-row')
        assert.equal(mRows.length, 5); assert.equal(mRows[0].querySelector('[data-fact="m6"]'), mBtns[5]); assert.equal(mRows[4].querySelector('[data-fact="m10"]'), mBtns[9])
        assert.equal(b1.querySelector('.reading-metric-list')?.id, 'metric-p1'); assert.equal(b1.querySelector('.reading-scroll-box'), null)
        enhanceKnowledgeArticle(a1, b1, false, '指标')
        assert.equal(b1.querySelectorAll('.reading-metric-list').length, 1)

        const a2 = mk('article'), b2 = mk('div'), p2 = mk('p'), rSpans = [], rBtns = []
        for (let i = 1; i <= 6; i++) {
          const s1 = mk('span'); s1.textContent = `甲${i}`; const s2 = mk('span'); s2.textContent = `乙${i}`
          const b = mk('button'); b.textContent = '引证'; b.setAttribute('data-fact', `r${i}`)
          rSpans.push(s1); rBtns.push(b)
          p2.append(`${i > 1 ? '\n' : ''}`, s1, ` | 控股${i} | `, s2, ` | valid_from=2024-01-0${i} | valid_to=open | `, b, ` [source: d0001]`)
        }
        b2.append(p2); a2.append(b2)
        const locR = enhanceKnowledgeArticle(a2, b2, false, '关系')
        assert.equal(b2.querySelectorAll('.reading-fact-row').length, 5)
        assert.equal(b2.querySelector('.reading-fact-entity').children[0], rSpans[0])
        assert.equal(b2.textContent.includes('open') && b2.textContent.includes('生效') && b2.textContent.includes('截止'), true)
        assert.equal(b2.querySelector('.reading-filter-input').placeholder.includes('风险'), false)
        assert.equal(locR('r6'), rBtns[5])

        const a3 = mk('article'), b3 = mk('div'), qSecs = [], qBtns = []
        let toggleLabel = '全部收起'
        const syncToggle = () => { toggleLabel = qSecs.some(s => s.open) ? '全部收起' : '全部展开' }
        for (let i = 1; i <= 7; i++) {
          const d = mk('details'); d.className = 'knowledge-section'; d.open = true
          const sum = mk('summary'); sum.textContent = `疑问标题${i}`
          const bp = mk('p'); const qb = mk('button'); qb.setAttribute('data-fact', `q${i}`); qb.textContent = '定位'
          bp.append(`正文详情关键词_${i} `, qb); d.append(sum, bp); d.addEventListener('toggle', syncToggle)
          qSecs.push(d); qBtns.push(qb); b3.append(d)
        }
        a3.append(b3)
        const locQ = enhanceKnowledgeArticle(a3, b3, false, '构建疑问')
        assert.equal(qSecs.every(s => !s.open), true)
        assert.equal(toggleLabel, '全部展开')
        assert.equal(b3.querySelectorAll('details.knowledge-section').length, 5)
        const qInput = b3.querySelector('.reading-filter-input')
        assert.equal(qInput.placeholder.includes('风险'), false)
        fireInput(qInput, '正文详情关键词_7')
        assert.equal(b3.querySelectorAll('details.knowledge-section').length, 1)
        assert.equal(locQ('q7'), qBtns[6])
        assert.equal(qSecs[6].open, true)
        assert.equal(toggleLabel, '全部收起')

        const a4 = mk('article'), b4 = mk('div'), nSecs = []
        for (let i = 1; i <= 6; i++) { const d = mk('details'); d.className = 'knowledge-section'; d.open = true; nSecs.push(d); b4.append(d) }
        a4.append(b4)
        enhanceKnowledgeArticle(a4, b4, false, '文档摘要')
        assert.equal(nSecs.every(s => s.open), true)
        assert.equal(b4.querySelector('.reading-question-list'), null)
        const a5 = mk('article'), b5 = mk('div'), qMix = [], mid = mk('p')
        mid.textContent = '中间说明'
        for (let i = 1; i <= 6; i++) { const d = mk('details'); d.className = 'knowledge-section'; d.open = true; qMix.push(d); b5.append(d); if (i === 3) b5.append(mid) }
        a5.append(b5); enhanceKnowledgeArticle(a5, b5, false, '构建疑问')
        assert.equal(qMix.every(s => !s.open), true)
        assert.equal(b5.querySelector('.reading-question-list'), null)
        const exp = [qMix[0], qMix[1], qMix[2], mid, qMix[3], qMix[4], qMix[5]]
        assert.equal(b5.children.length, 7)
        exp.forEach((el, i) => assert.equal(b5.children[i], el))
      } finally {
        globalThis.document = savedDoc
        globalThis.HTMLElement = savedEl
        globalThis.Option = savedOpt
      }
    })()
    try {
    const meta = makeEl('span'); meta.textContent = '风险清单'
    const body = makeEl('div')
    const ol1 = makeEl('ol')
    for (let i = 1; i <= 12; i++) {
      const li = makeEl('li')
      li.textContent = i === 3 ? '2025年营收120万元' : i === 12 ? '第十二项合同风险' : `风险摘要第${i}条`
      ol1.append(li)
    }
    const ol2 = makeEl('ol'); ol2.setAttribute('start', '5')
    for (let i = 0; i < 6; i++) {
      const li = makeEl('li')
      if (i === 1) li.setAttribute('value', '10')
      li.textContent = `完整条目${i}`
      ol2.append(li)
    }
    body.append(ol1, ol2)
    article.append(meta, body)
    enhanceKnowledgeArticle(article, body, false)

    const filters = body.querySelectorAll('.reading-filter')
    assert.equal(filters.length, 2)
    assert.deepEqual(ol1.children.map(li => li.getAttribute('value')), ['1', '2', '3', '4', '5'])
    assert.deepEqual(ol2.children.map(li => li.getAttribute('value')), ['5', '10', '11', '12', '13'])
    const bars = body.querySelectorAll('.reading-pager-bar')
    const nextBtn = bars[0].querySelectorAll('button').find(b => /下|next|›|>|^2$/i.test(b.textContent.trim()) && !b.disabled)
    assert.ok(nextBtn)
    nextBtn.click()
    assert.equal(ol1.getAttribute('start'), '6')
    assert.deepEqual(ol1.children.map(li => li.getAttribute('value')), ['6', '7', '8', '9', '10'])

    const input1 = filters[0].querySelector('input')
    const clear1 = filters[0].querySelector('button')
    input1.value = '12'; input1.emit('input')
    assert.deepEqual(ol1.children.map(li => li.getAttribute('value')), ['12'])
    assert.equal(ol2.children.length, 5)
    input1.value = '"12"'; input1.emit('input')
    assert.deepEqual(ol1.children.map(li => li.getAttribute('value')), ['3'])
    input1.value = '无此关键词'; input1.emit('input')
    assert.equal(ol1.children.length, 0)
    clear1.click()
    assert.equal(ol1.getAttribute('start'), '1')
    assert.deepEqual(ol1.children.map(li => li.getAttribute('value')), ['1', '2', '3', '4', '5'])

    const normal = makeEl('article'); normal.setAttribute('data-category', '项目背景')
    const nBody = makeEl('div'); const nOl = makeEl('ol')
    for (let i = 1; i <= 7; i++) { const li = makeEl('li'); li.textContent = `说明${i}`; nOl.append(li) }
    nBody.append(nOl); normal.append(nBody)
    enhanceKnowledgeArticle(normal, nBody, false)
    assert.equal(nBody.querySelectorAll('.reading-filter').length, 0)
    const nNext = nBody.querySelector('.reading-pager-bar').querySelectorAll('button').find(b => /下|next|›|>|^2$/i.test(b.textContent.trim()) && !b.disabled)
    assert.ok(nNext)
    nNext.click()
    assert.equal(nOl.getAttribute('start'), '6')
    assert.deepEqual(nOl.children.map(li => li.getAttribute('value')), ['6', '7'])
    } finally {
      if (prevEl === undefined) delete globalThis.HTMLElement; else globalThis.HTMLElement = prevEl
      if (prevOption === undefined) delete globalThis.Option; else globalThis.Option = prevOption
    }
  } finally {
    globalThis.document = prevDoc
  }
})

test('splitHeadingNote separates long parenthetical notes without losing text', () => {
  const cn = splitHeadingNote('高优先级风险摘要（按严重度与优先级排序，共42条）')
  assert.deepEqual(cn, { main: '高优先级风险摘要', note: '（按严重度与优先级排序，共42条）' })
  const nested = splitHeadingNote('风险明细（含一类（高）与二类（中）风险说明）')
  assert.deepEqual(nested, { main: '风险明细', note: '（含一类（高）与二类（中）风险说明）' })
  const en = splitHeadingNote('Risk Details (All 42 items with source links)')
  assert.deepEqual(en, { main: 'Risk Details', note: '(All 42 items with source links)' })
  assert.equal(splitHeadingNote('风险 (3)'), null)
})

class Element extends EventTarget {
  children = []
  dataset = {}
  offsetTop = 0
  value = ''

  constructor(tag) { super(); this.tag = tag }
  append(...children) { this.children.push(...children) }
  prepend(...children) { this.children.unshift(...children) }
  replaceChildren(...children) { this.children = children }
  hasChildNodes() { return this.children.length > 0 }
  setAttribute() {}
  get childNodes() { return this.children }
  get firstElementChild() { return this.children.find(child => child instanceof Element) }
  get tagName() { return this.tag.toUpperCase() }
  get scrollTop() { return this.scroll ?? 0 }
  set scrollTop(value) { this.scroll = value }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join('') }
  get descendants() { return this.children.flatMap(child => child instanceof Element ? [child, ...child.descendants] : []) }
  querySelector(selector) {
    assert.equal(selector, '[data-locator]')
    return this.descendants.find(child => child.dataset.locator)
  }
}

const settle = () => new Promise(resolve => setImmediate(resolve))
function click(root, label, className) {
  const control = root.descendants.find(child => child.tag === 'button' && child.textContent === label
    && (!className || child.className.includes(className)))
  assert.ok(control, `找不到可点击的 ${label}`)
  control.dispatchEvent(new Event('click'))
}

async function markdownFixture(context) {
  const { markdown: render } = await import(moduleUrl('../src/markdown.ts', {
    'dompurify': scriptUrl('export default { sanitize: html => html }'),
    'marked': import.meta.resolve('marked'),
    './dom': dom,
  }))
  // 模拟单块内容的净化结果，Markdown 分词及引用按钮由正式代码执行。
  const rendered = []
  const globals = {
    NodeFilter: { SHOW_TEXT: 4 },
    document: {
      createElement: tag => new Element(tag),
      createDocumentFragment: () => new Element('fragment'),
      createTreeWalker(block) {
        const html = block.children[0].trim()
        rendered.push(html)
        const data = (/<li>([^\n]*)<\/li>/.exec(html)?.[1] ?? html.replace(/^<(?:p|h[1-6])>|<\/(?:p|h[1-6])>$/g, ''))
          .replaceAll(/<\/?strong>/g, '')
          .replaceAll('&#91;', '[').replaceAll('&#93;', ']').replaceAll('&lt;', '<')
          .replaceAll('&gt;', '>').replaceAll('&quot;', '"').replaceAll('&amp;', '&')
        const entry = { data, replaceWith: parts => block.replaceChildren(...parts.children) }
        const nodes = [entry]
        block.replaceChildren(data)
        return { nextNode: () => nodes.shift() }
      },
    },
  }
  for (const [name, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    context.after(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  return { render, rendered }
}

test('引证按钮只能来自字面标记，实体和转义解码后的相同文字保持纯文本', async context => {
  const { render } = await markdownFixture(context)
  const opened = []
  const block = render(String.raw`实体&#91;1&#93;，转义\[1\]，正文引证[1]。`, {
    pattern: /\[\d+\]/g,
    resolve: label => ({ label, title: label, open: () => opened.push(label) }),
  })
  assert.equal(block.textContent, '实体[1]，转义[1]，正文引证[1]。')
  assert.equal(block.children[0], '实体[1]，转义[1]，正文引证')
  assert.deepEqual(block.descendants.map(element => element.textContent), ['[1]'])
  click(block, '[1]', 'inline-reference')
  assert.deepEqual(opened, ['[1]'])
})

test('知识页事实按原文显示字面字符和网址，只允许原始引证和登记的页面链接', async context => {
  const { render, rendered } = await markdownFixture(context)
  const opened = []
  const labels = new Map([['[1]', '[1]'], ['[related]', '[related]'], ['[[related]]', '关联页']])
  const references = {
    pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
    resolve: marker => labels.has(marker)
      ? { label: labels.get(marker), title: marker, open: () => opened.push(marker) } : null,
  }
  const fact = '金额<100万元 [注：不含上限] `编号` ' + String.raw`说明\*`
  const url = 'https://example.invalid/a?[1]'
  const literalMarkers = String.raw`\[1] \[\[related\]\] \[[related]] &#91;1&#93; [[未登记]]`
  const unsafeMarkup = '<img src="https://example.invalid/a.png">'
  const source = '[来源：合成材料 | 截至：2024-05]'
  const block = render(`- **既有排版** ${fact} **${url}** ${literalMarkers} ${unsafeMarkup} [1] [[related]] ${source}`,
    references, true)
  assert.equal(block.textContent, `既有排版 ${fact} ${url} ${literalMarkers} ${unsafeMarkup} [1] 关联页 ${source}`)
  assert.match(rendered[0], /^<ul>\n<li>/)
  assert.match(rendered[0], /<strong>既有排版<\/strong>/)
  assert.equal(rendered[0].match(/<strong>/g).length, 2)
  assert.doesNotMatch(rendered[0], /<(?:a|img|code)\b/)
  assert.deepEqual(block.descendants.map(element => element.textContent), ['[1]', '关联页'])
  click(block, '[1]', 'inline-reference')
  click(block, '关联页', 'inline-reference')
  assert.deepEqual(opened, ['[1]', '[[related]]'])

  render('- **既有排版** [1]', references, true)
  render('- `问答排版` [1]', references)
  assert.match(rendered[1], /<strong>既有排版<\/strong>/)
  assert.match(rendered[2], /<code>问答排版<\/code>/)
})

test('知识页标题和无引证导航保留字面文字、正常排版和已登记入口', async context => {
  const { render, rendered } = await markdownFixture(context)
  const opened = []
  const references = {
    pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
    resolve: marker => marker === '[[target]]'
      ? { label: '查看目录', title: '查看目录', open: () => opened.push(marker) } : null,
  }
  const literal = '`编号` ' + String.raw`路径\* \[[target]]`
  const url = 'https://example.invalid/a?`[[target]]'

  const heading = render(`## **主题** ${literal} ${url}`, references, true)
  assert.equal(heading.textContent, `主题 ${literal} ${url}`)
  assert.match(rendered[0], /^<h2><strong>主题<\/strong> /)
  assert.deepEqual(heading.descendants, [])

  const navigation = render(`- **入口** ${literal} ${url} [[target]]`, references, true)
  assert.equal(navigation.textContent, `入口 ${literal} ${url} 查看目录`)
  assert.match(rendered[1], /^<ul>\n<li><strong>入口<\/strong> /)
  assert.doesNotMatch(rendered.join('\n'), /<(?:a|code)\b/)
  assert.deepEqual(navigation.descendants.map(element => element.textContent), ['查看目录'])
  click(navigation, '查看目录', 'inline-reference')
  assert.deepEqual(opened, ['[[target]]'])
})

test('知识页网址后的中文句读将正文入口与网址内的伪标记分开', async context => {
  const { render, rendered } = await markdownFixture(context)
  const citation = '[d0001-c0001]'
  const link = '[[related]]'
  const opened = []
  const references = {
    pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
    resolve: marker => marker === citation || marker === link
      ? { label: marker, title: marker, open: () => opened.push(marker) } : null,
  }
  const url = 'https://example.invalid/资料'
  const parameter = `${url}?cite=样例。${citation}&page=${link}`
  const fragment = `${url}#样例。${link}`
  const path = `${url}/${citation}`
  const escaped = String.raw`\[d0001-c0001]`
  for (const raw of [`\\${parameter}`, `\\[[${citation}`]) {
    const literal = render(`- 地址 ${raw}`, references, true)
    assert.equal(literal.textContent, `地址 ${raw}`)
    assert.equal(literal.descendants.length, 0)
  }
  const old = render(`---\nurl_markers: legacy\n---\n- 网址 ${url}。${citation}。${link} 事实 ${citation}`, references, true)
  assert.ok(old.textContent.includes(`${url}。${citation}。${link}`))
  assert.deepEqual(old.descendants.map(element => element.textContent), [citation])
  for (const punctuation of '。！？；，、') {
    const text = `地址 ${path}、${parameter}。 ${fragment} ${url}。${escaped}。${url}${punctuation}${citation}。`
    const fact = render(`- ${text}`, references, true)
    assert.equal(fact.textContent, text)
    assert.deepEqual(fact.descendants.map(element => element.textContent), [citation], punctuation)
  }

  const fact = render(`- 地址 ${parameter}。 ${citation}`, references, true)
  assert.equal(fact.textContent, `地址 ${parameter}。 ${citation}`)
  assert.deepEqual(fact.descendants.map(element => element.textContent), [citation])
  click(fact, citation, 'inline-reference')

  const heading = render(`## 导航 ${url}。${link}`, references, true)
  assert.equal(heading.textContent, `导航 ${url}。${link}`)
  assert.deepEqual(heading.descendants.map(element => element.textContent), [link])
  click(heading, link, 'inline-reference')
  assert.deepEqual(opened, [citation, link])
  assert.doesNotMatch(rendered.join('\n'), /<a\b/)
})

function readingDom(context) {
  const globals = {
    document: { createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag) },
    window: { clearTimeout }, HTMLElement: Element, MutationObserver: class {},
  }
  for (const [name, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    context.after(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
}

test('同版知识页按各自证据编号定位同一资料的不同中英文行段，兼容旧版直接引用', async context => {
  readingDom(context)
  const version = 'selected-version'
  const doc = { doc_id: 'document', name: '合成条款资料', has_original: true }
  const main = { page_id: 'main', title: '条款事实', category: '交易条款' }
  const related = { ...main, page_id: 'related%25', title: '原始条款' }
  const directoryOnly = { ...main, page_id: 'directory-only', title: '其它条款' }
  const source = {
    page: main, links: [related], citations: ['earlier', 'amended'],
    markdown: '## 原条款\n旧条款生效。[1]\n## 修订条款\n修订内容生效。[2] 见 [[related%2525]]。另有 [[directory-only]]。',
  }
  const history = { page: related, links: [], citations: ['earlier'], markdown: '旧条款生效。[earlier]' }
  const route = context.mock.method(api, 'page', async (run, page) => {
    assert.equal(run, version)
    assert.ok(page === main.page_id || page === related.page_id)
    return page === main.page_id ? source : history
  })
  context.mock.method(api, 'pages', async () => [main, related, directoryOnly])
  const runDetail = context.mock.method(api, 'run', async () => {
    throw new Error('unexpected api.run call')
  })
  const runDocuments = context.mock.method(api, 'runDocuments', async id => {
    assert.equal(id, version)
    return { run_id: version, documents: [doc] }
  })
  const texts = {
    zh: ['旧条款生效。', '合同日期。', '修订内容生效。', '交割条件已更新。'],
    en: ['Deal terms.', 'Earlier agreement.', 'Effective date.', 'Amended terms.', 'Applies to the new deal.'],
  }
  const text = context.mock.method(api, 'text', async (_version, doc_id, lang) => ({ doc_id, lang, lines: texts[lang] }))
  const citations = {
    earlier: { doc_id: doc.doc_id, zh: { start: 1, end: 1, excerpt: texts.zh[0] },
      original: { start: 2, end: 2, excerpt: texts.en[1] } },
    amended: { doc_id: doc.doc_id, zh: { start: 3, end: 4, excerpt: texts.zh.slice(2).join('\n') },
      original: { start: 4, end: 5, excerpt: texts.en.slice(3).join('\n') } },
  }
  const citation = context.mock.method(api, 'citation', async (_version, cid) => ({ cid, ...citations[cid] }))
  const target = new Element('main')
  let reader
  renderKnowledge(target, { runId: version, label: '合成知识库 V2' }, { show: (_title, body) => { reader = body } }, () => {})
  await settle()
  click(target, '条款事实交易条款›')
  await settle()
  assert.match(target.textContent, /\[\[directory-only\]\]/)
  const highlighted = () => reader.descendants.filter(child => child.className === 'located').map(child => child.textContent)
  for (const [marker, cid] of [['[1]', 'earlier'], ['[2]', 'amended']]) {
    click(target, marker)
    await settle()
    assert.deepEqual(citation.mock.calls.at(-1).arguments, [version, cid])
    assert.deepEqual(runDocuments.mock.calls.at(-1).arguments, [version])
    assert.equal(runDetail.mock.calls.length, 0)
    assert.deepEqual(text.mock.calls.at(-1).arguments, [version, doc.doc_id, 'zh'])
    const { zh, original } = citations[cid]
    assert.match(reader.textContent, new RegExp(zh.start === zh.end ? `第 ?${zh.start} ?行` : `第 ${zh.start}–${zh.end} 行`))
    assert.deepEqual(highlighted(), texts.zh.slice(zh.start - 1, zh.end))
    click(reader, '查看英文正文')
    await settle()
    assert.deepEqual(text.mock.calls.at(-1).arguments, [version, doc.doc_id, 'en'])
    assert.match(reader.textContent, new RegExp(original.start === original.end ? `第 ?${original.start} ?行` : `第 ${original.start}–${original.end} 行`))
    assert.deepEqual(highlighted(), texts.en.slice(original.start - 1, original.end))
  }
  click(target, '原始条款', 'inline-reference')
  await settle()
  assert.deepEqual(route.mock.calls.map(call => call.arguments), [[version, main.page_id], [version, related.page_id]])
  click(target, '[earlier]')
  await settle()
  assert.deepEqual(citation.mock.calls.at(-1).arguments, [version, 'earlier'])
  assert.deepEqual(highlighted(), [texts.zh[0]])
})

test('构建疑问使用同版登记页定位历史事实，兼容两种相对路径格式', async context => {
  readingDom(context)
  const version = 'selected-version'
  const issues = { page_id: 'questions-d0001', title: '制度疑问', category: '构建疑问' }
  const rule = { page_id: 'rule', title: '现行条款', category: '实体' }
  const earlier = { ...rule, page_id: 'earlier', title: '历史条款' }
  const unregistered = { ...rule, page_id: 'unregistered', title: '目录条款' }
  const anchor = 'fact-01234567012345670123456701234567'
  const missing = 'fact-11234567012345670123456701234567'
  const markdown = [
    '## 已查清例外',
    '- 已解决：已有依据。',
    `- 处置依据定位：[[rule]] [定位事实](../entities/rule.md#${anchor})`,
    `- 处置依据定位：[[earlier]] [定位事实](../wiki/entities/earlier.md#${missing})`,
    `- 未登记目标：[[unregistered]] [定位事实](../entities/unregistered.md#${anchor})`,
    `- 未知目录：[[rule]] [定位事实](../documents/rule.md#${anchor})`,
    `- 越级路径：[[rule]] [定位事实](../../entities/rule.md#${anchor})`,
    `- 外部地址：[[rule]] [定位事实](https://example.invalid/entities/rule.md#${anchor})`,
    '- 非法锚点：[[rule]] [定位事实](../entities/rule.md#fact-1234)',
    `- 缺少双括号： [定位事实](../entities/rule.md#${anchor})`,
  ].join('\n')
  context.mock.method(api, 'pages', async () => [issues, rule, earlier, unregistered])
  context.mock.method(api, 'runDocuments', async () => ({ run_id: version, documents: [{ doc_id: 'd0001', name: '合成制度原文', has_original: false }] }))
  context.mock.method(api, 'gaps', async () => [])
  let issueFetchCount = 0
  const prevFetch = globalThis.fetch
  globalThis.fetch = async url => {
    assert.equal(String(url), `/api/v1/runs/${version}/issues`)
    issueFetchCount += 1
    return {
      ok: true,
      status: 200,
      json: async () => ({
        run_id: version,
        rounds: [{
          run_id: version,
          label: '本轮',
          candidate_count: 2,
          selected_count: 1,
          checked_count: 1,
          items: [{ issue_id: 'iss-1', doc_id: 'd0001', question: '已查清例外', status: 'resolved', selected: true, reason: '已有依据。', needed: null, page_id: rule.page_id, anchor, citations: [] }],
        }],
        items: [
          { issue_id: 'iss-1', doc_id: 'd0001', question: '已查清例外', status: 'resolved', selected: true, reason: '已有依据。', needed: null, page_id: rule.page_id, anchor, citations: [] },
          { issue_id: 'iss-2', doc_id: 'd0001', question: '未入选补充问题', status: 'unselected', selected: false, reason: null, needed: null, page_id: null, anchor: null, citations: [] },
        ],
        warnings: [],
      }),
    }
  }
  context.after(() => { globalThis.fetch = prevFetch })
  context.mock.method(api, 'chats', async () => [])
  const route = context.mock.method(api, 'page', async (run, page) => {
    assert.equal(run, version)
    if (page === issues.page_id) return { page: issues, links: [rule, earlier], citations: [], markdown }
    assert.ok(page === rule.page_id || page === earlier.page_id)
    return { page: page === rule.page_id ? rule : earlier, links: [], citations: [], markdown: '' }
  })
  const located = []
  const findFact = context.mock.method(Element.prototype, 'querySelector', selector => selector === `[data-fact="${anchor}"]`
    ? { closest: () => null, classList: { add: name => located.push(name) }, scrollIntoView() {} }
    : null)
  const target = new Element('main')
  renderKnowledge(target, { runId: version, label: '合成知识库 V2' }, {}, () => {})
  await settle()
  click(target, '已选中疑问')
  await settle()
  await settle()
  await settle()
  assert.equal(issueFetchCount, 1)
  assert.ok(target.textContent.includes('合成制度原文'))
  click(target, '查看答案所在知识页 ›')
  await settle()
  assert.deepEqual(findFact.mock.calls.at(-1).arguments, [`[data-fact="${anchor}"]`])
  assert.deepEqual(located, ['fact-located'])
  click(target, '← 返回已选中疑问')
  click(target, '全部疑问 2')
  await settle()
  assert.equal(issueFetchCount, 1)
  assert.ok(!target.textContent.includes('会话发现'))
  click(target, '合成制度原文')
  click(target, '查看原文档疑问页 ›')
  // 展开文档后进入原文档疑问页继续校验事实定位
  // 等待原文档疑问页加载完成
  await settle()

  const labels = target.descendants.filter(child => child.className === 'inline-reference').map(child => child.textContent)
  assert.deepEqual(labels.filter(label => label.includes('定位事实')), ['现行条款 · 定位事实', '历史条款 · 定位事实'])
  assert.ok(!labels.includes('目录条款'))
  click(target, '现行条款 · 定位事实', 'inline-reference')
  await settle()
  assert.deepEqual(findFact.mock.calls.at(-1).arguments, [`[data-fact="${anchor}"]`])
  assert.deepEqual(located, ['fact-located', 'fact-located'])
  click(target, '返回上一页')
  click(target, '历史条款 · 定位事实', 'inline-reference')
  await settle()
  assert.deepEqual(findFact.mock.calls.at(-1).arguments, [`[data-fact="${missing}"]`])
  assert.match(target.textContent, /当前知识页没有登记的事实位置。/)
  click(target, '← 返回全部疑问')
  assert.ok(target.textContent.includes('合成制度原文'))
  assert.deepEqual(route.mock.calls.map(call => call.arguments), [[version, rule.page_id], [version, issues.page_id], [version, rule.page_id], [version, earlier.page_id]])
})
