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
    .replace(/import\s*\(\s*(['"])([^'"]+)\1\s*\)/g, (whole, _q, spec) => (spec in deps ? `import(${JSON.stringify(deps[spec])})` : whole))
  return scriptUrl(outputText)
}

const domMock = scriptUrl(`
export class FakeElement {
  constructor(tag, className = '') {
    this.tagName = tag.toUpperCase()
    this.className = className
    this.children = []
    this.attributes = new Map()
    this.listeners = new Map()
    this.parentElement = null
    this.parentNode = null
    this.title = ''
    this.open = false
    this.hidden = false
    this.disabled = false
    this.value = ''
    this.type = ''
    this.placeholder = ''
    this.style = {}
    this.dataset = {}
    this.offsetTop = 0
    this.scrollTop = 0
    this.isConnected = true
    this.onclick = null
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)) }
  getAttribute(name) { return this.attributes.get(name) ?? null }
  removeAttribute(name) { this.attributes.delete(name) }
  get childNodes() { return this.children }
  get childElementCount() { return this.children.filter(c => c && typeof c === 'object').length }
  get firstElementChild() { return this.children.find(c => c && typeof c === 'object') ?? null }
  hasChildNodes() { return this.children.length > 0 }
  contains(target) {
    if (this === target) return true
    return this.children.some(c => c && typeof c === 'object' && typeof c.contains === 'function' && c.contains(target))
  }
  append(...items) {
    for (const item of items) {
      if (item === false || item === null || item === undefined) continue
      if (item && typeof item === 'object') {
        item.parentElement = this
        item.parentNode = this
      }
      this.children.push(item)
    }
  }
  prepend(...items) {
    const valid = []
    for (const item of items) {
      if (item === false || item === null || item === undefined) continue
      if (item && typeof item === 'object') {
        item.parentElement = this
        item.parentNode = this
      }
      valid.push(item)
    }
    this.children.unshift(...valid)
  }
  replaceChildren(...items) {
    for (const c of this.children) {
      if (c && typeof c === 'object') {
        c.parentElement = null
        c.parentNode = null
      }
    }
    this.children = []
    this.append(...items)
  }
  addEventListener(type, fn, opts) {
    const list = this.listeners.get(type) ?? []
    list.push({ fn, once: Boolean(opts && opts.once) })
    this.listeners.set(type, list)
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type)
    if (!list) return
    this.listeners.set(type, list.filter(entry => entry.fn !== fn))
  }
  dispatchEvent(event) {
    const type = event && event.type ? event.type : ''
    const list = [...(this.listeners.get(type) ?? [])]
    for (const entry of list) {
      if (entry.once) this.removeEventListener(type, entry.fn)
      entry.fn.call(this, event)
    }
    if (event && event.bubbles && this.parentElement && typeof this.parentElement.dispatchEvent === 'function') {
      this.parentElement.dispatchEvent(event)
    }
    return true
  }
  click() {
    if (this.disabled) return
    if (typeof this.onclick === 'function') this.onclick()
    this.dispatchEvent({ type: 'click', bubbles: true })
  }
  get textContent() {
    return this.children.map(child => (typeof child === 'string' ? child : child.textContent)).join('')
  }
  set textContent(value) {
    this.replaceChildren(value === '' || value == null ? undefined : String(value))
  }
  focus() {
    if (globalThis.document) globalThis.document.activeElement = this
  }
  scrollTo(x, y) {
    this.scrollTop = typeof x === 'object' && x ? Number(x.top ?? 0) : Number(y ?? 0)
  }
  scrollIntoView() {}
  getBoundingClientRect() {
    return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }
  }
  get classList() {
    const self = this
    return {
      contains: cls => String(self.className || '').split(/\\s+/).filter(Boolean).includes(cls),
      add: (...cs) => {
        const list = String(self.className || '').split(/\\s+/).filter(Boolean)
        for (const cls of cs) if (cls && !list.includes(cls)) list.push(cls)
        self.className = list.join(' ')
      },
      remove: (...cs) => {
        self.className = String(self.className || '').split(/\\s+/).filter(x => x && !cs.includes(x)).join(' ')
      },
      toggle: (cls, force) => {
        const on = force === undefined ? !self.classList.contains(cls) : Boolean(force)
        if (on) self.classList.add(cls)
        else self.classList.remove(cls)
        return on
      },
    }
  }
  matches(selector) {
    const trimmed = String(selector || '').trim()
    if (!trimmed) return false
    return trimmed.split(',').some(raw => {
      const part = raw.trim()
      if (!part) return false
      if (part === ':focus-visible') return globalThis.document?.activeElement === this
      if (part.startsWith('.')) return this.classList.contains(part.slice(1))
      const attrMatch = /^\\[([a-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\\]]*)))?\\]$/i.exec(part)
      if (attrMatch) {
        const attr = attrMatch[1]
        const expected = attrMatch[2] ?? attrMatch[3] ?? attrMatch[4]
        let actual = this.getAttribute(attr)
        if (actual === null && attr.startsWith('data-')) {
          const dk = attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())
          if (this.dataset && this.dataset[dk] !== undefined) actual = String(this.dataset[dk])
        }
        if (actual === null) return false
        return expected === undefined ? true : actual === expected
      }
      return this.tagName === part.toUpperCase()
    })
  }
  closest(selector) {
    for (let cur = this; cur; cur = cur.parentElement) {
      if (typeof cur.matches === 'function' && cur.matches(selector)) return cur
    }
    return null
  }
  querySelectorAll(selector) {
    const trimmed = String(selector || '').trim()
    if (!trimmed) return []
    return this.findAll(el => el !== this && el.matches(trimmed))
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null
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
export function problem(error, retry) {
  const el = node('div', 'problem', String(error instanceof Error ? error.message : error))
  if (retry) el.append(button('重试', retry, 'chip'))
  return el
}
export function dateTime(value) { return String(value ?? '') }
export function externalLink(label) { return node('a', '', label) }
export function pressed(el, active) {
  if (el && typeof el.setAttribute === 'function') el.setAttribute('aria-pressed', String(active))
  return el
}
export class Dialog {
  constructor() {
    this.element = node('dialog')
    this.body = node('div', 'dialog-body')
    this.element.showModal = () => { this.element.open = true }
    this.element.close = () => {
      this.element.open = false
      this.element.dispatchEvent({ type: 'close', bubbles: false })
    }
    this.lastTitle = ''
    this.showCount = 0
  }
  show(title, content) {
    this.lastTitle = title
    this.showCount += 1
    this.body.replaceChildren(...(content ? [content] : []))
    this.element.replaceChildren(node('div', 'row dialog-heading', node('h2', '', title)), this.body)
    if (!this.element.open) this.element.showModal()
    return this.body
  }
  close() { this.element.close() }
}
`)

const pageCalls = []
const clientMock = scriptUrl(`
export const api = {
  pages: async (...args) => globalThis.__v2Hooks?.pages ? globalThis.__v2Hooks.pages(...args) : [],
  page: async (runId, pageId) => {
    globalThis.__v2PageCalls.push([runId, pageId])
    if (globalThis.__v2Hooks?.page) return globalThis.__v2Hooks.page(runId, pageId)
    return { page: { page_id: pageId, title: pageId, category: '实体' }, links: [], citations: [], markdown: '' }
  },
  runDocuments: async (...args) => globalThis.__v2Hooks?.runDocuments ? globalThis.__v2Hooks.runDocuments(...args) : { run_id: args[0] ?? '', documents: [] },
  gaps: async (...args) => globalThis.__v2Hooks?.gaps ? globalThis.__v2Hooks.gaps(...args) : [],
  chats: async (...args) => globalThis.__v2Hooks?.chats ? globalThis.__v2Hooks.chats(...args) : [],
  citation: async (...args) => globalThis.__v2Hooks?.citation ? globalThis.__v2Hooks.citation(...args) : { cid: args[1] ?? '', doc_id: 'd1', zh: { start: 1, end: 1, excerpt: '摘录' }, original: null, as_of: null, basis: null },
  text: async (...args) => globalThis.__v2Hooks?.text ? globalThis.__v2Hooks.text(...args) : { doc_id: args[1] ?? '', lang: args[2] ?? 'zh', lines: ['第一行'], url: null },
}
`)
globalThis.__v2PageCalls = pageCalls
globalThis.__v2Hooks = {}
globalThis.__v2MountedGraphOptions = null

const markdownMock = scriptUrl(`
import { button, node } from ${JSON.stringify(domMock)}
export function markdown(source, references) {
  if (!references) return node('div', 'md-raw', source)
  const parts = []
  let last = 0
  for (const match of source.matchAll(references.pattern)) {
    const idx = match.index ?? 0
    if (idx > last) parts.push(source.slice(last, idx))
    const resolved = references.resolve(match[0])
    parts.push(resolved ? button(resolved.label, resolved.open, resolved.pageLink ? 'inline-reference page-reference' : 'inline-reference') : match[0])
    last = idx + match[0].length
  }
  if (last < source.length) parts.push(source.slice(last))
  return node('div', 'markdown', ...parts)
}
`)

const domMod = await import(domMock)
const realClient = moduleUrl('../src/api/client.ts')
const realDom = moduleUrl('../src/dom.ts', { './api/client': realClient })
const readingDom = scriptUrl(`export * from ${JSON.stringify(domMock)}\nexport { resolveClickableKnowledgeLink, stripKnowledgePageIdWrapper } from ${JSON.stringify(realDom)}`)
const knowledgeReadingUrl = moduleUrl('../src/knowledge-reading.ts', { './dom': realDom })
const issueBrowserUrl = moduleUrl('../src/issue-browser.ts', {
  './issue-browser.css': scriptUrl('export {}'),
  './dom': readingDom,
  './knowledge-reading': knowledgeReadingUrl,
})
const readingMod = await import(moduleUrl('../src/reading.ts', {
  './api/client': clientMock,
  './dom': readingDom,
  './markdown': markdownMock,
  './pager': moduleUrl('../src/pager.ts'),
  './knowledge-reading': knowledgeReadingUrl,
  './issue-browser': issueBrowserUrl,
  './knowledge-graph.css': scriptUrl('export {}'),
  './knowledge-graph': scriptUrl('export function mountKnowledgeGraphInReading(opts) { globalThis.__v2MountedGraphOptions = opts }'),
}))

const {
  buildEntityRows,
  buildMetricRows,
  buildRelationRows,
  classifyV2Category,
  createUniquePageIdResolver,
  extractIssueMetricLabel,
  fetchRunGraph,
  findUniqueIssueMetricLine,
  formatReadingMetricValue,
  normalizeReadingGraph,
  parseBuildIssueCard,
  renderBuildIssueCard,
  renderEntityTable,
  renderKnowledge,
  renderMetricTable,
  renderRelationTable,
  renderUnmatchedPagesSection,
  resolveMetricTitle,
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
  assert.equal(readingMod.formatValidityPeriod('未载明', 'open'), '起始日期未载明，未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('未知', 'OPEN'), '起始日期未载明，未设截止日期')
  assert.equal(readingMod.formatValidityPeriod('未载明', '2026-12-31'), '起始日期未载明，至 2026-12-31')
  assert.equal(readingMod.formatValidityPeriod('未载明', ''), '起始日期未载明')
})

test('未知起点有效期不拼“起”并保留下方截止行，前置内部文档编号在已登记中文名可用时展示可读中文名', () => {
  const docNames = new Map([
    ['d0001', '20260401abcd1234doc-示例文件.pdf'],
    ['d0002', '担保实施细则.docx'],
    ['d0003', 'english_only_doc.pdf'],
  ])

  // 1. 仅可确定是前置内部编号+空格的文档页标题展示可读中文名，不误伤正常名称中的编号
  assert.equal(readingMod.formatReadableEntityTitle('d0001 示例文件', docNames, 'doc-d0001'), '示例文件')
  assert.equal(readingMod.formatReadableEntityTitle('d0002 担保实施细则', docNames), '担保实施细则')
  assert.equal(readingMod.formatReadableEntityTitle('d0001 无关主体名称', docNames, 'ent-other'), 'd0001 无关主体名称')
  assert.equal(readingMod.formatReadableEntityTitle('D001 尊享贷款产品', docNames), 'D001 尊享贷款产品')
  assert.equal(readingMod.formatReadableEntityTitle('第1号 授信协议', docNames), '第1号 授信协议')
  assert.equal(readingMod.formatReadableEntityTitle('示例文件 d0001', docNames), '示例文件 d0001')
  assert.equal(readingMod.formatReadableEntityTitle('d0003 english_only_doc', docNames, 'doc-d0003'), 'd0003 english_only_doc')

  // 2. 实体表按钮展示可读中文名，且保持原 page.title 与 page_id 身份不变
  const entityPages = [
    { page_id: 'doc-d0001', title: 'd0001 示例文件', category: '实体', snippet: null, description: '制度文件' },
    { page_id: 'ent-normal', title: 'A001 重点客户专户', category: '实体', snippet: null, description: '正常编号名称' },
  ]
  const entityRows = buildEntityRows(entityPages, null, p => p)
  const openedPages = []
  const focused = []
  const entityTable = renderEntityTable(entityRows, {
    openPage: id => openedPages.push(id),
    openCitations: () => {},
    docNames,
    focusRecord: detail => focused.push(detail),
  })
  const entityTitleBtns = entityTable.findAll(el => el.className.includes('v2-entity-title'))
  assert.deepEqual(entityTitleBtns.map(b => b.textContent), ['示例文件', 'A001 重点客户专户'])
  assert.equal(entityPages[0].title, 'd0001 示例文件', '不得修改原始 PageLink.title')
  entityTitleBtns[0].click()
  entityTable.findAll(el => el.tagName === 'BUTTON' && el.textContent === '看图谱')[0].click()
  assert.deepEqual(openedPages, ['doc-d0001'])
  assert.deepEqual(focused, [{ kind: 'entity', pageId: 'doc-d0001' }])

  // 3. 关系表端点按钮展示可读中文名，且“未载明/open”等未知起点显示“起始日期未载明”并保留下方截止行
  const relPages = [
    { page_id: 'doc-d0001', title: 'd0001 示例文件', category: '实体', snippet: null },
    { page_id: 'doc-d0002', title: 'd0002 担保实施细则', category: '实体', snippet: null },
    { page_id: 'p-rel', title: '适用关系', category: '关系', snippet: null },
  ]
  const dirById = new Map(relPages.map(p => [p.page_id, p]))
  const relGraph = normalizeReadingGraph({
    nodes: [
      { id: 'n1', kind: 'entity', title: 'd0001 示例文件', page_id: 'doc-d0001', citation_ids: [] },
      { id: 'n2', kind: 'entity', title: 'd0002 担保实施细则', page_id: 'doc-d0002', citation_ids: [] },
    ],
    edges: [
      {
        id: 'edge-unknown-start-1',
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '引用规范',
        page_id: 'p-rel',
        citation_ids: ['d0001-c1'],
        valid_from: '未载明',
        valid_to: 'open',
      },
      {
        id: 'edge-unknown-start-2',
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '补充约定',
        page_id: 'p-rel',
        citation_ids: [],
        valid_from: '未明确',
        valid_to: '2026-12-31',
      },
    ],
  })
  assert.ok(relGraph)
  const { rows: relRows } = buildRelationRows(relPages, relGraph, p => p, dirById)
  const relOpened = []
  const relTable = renderRelationTable(relRows, {
    openPage: id => relOpened.push(id),
    openCitations: () => {},
    docNames,
  })
  const relTableRows = relTable.findAll(el => el.className === 'v2-table-row')
  const endpointBtns0 = relTableRows[0].findAll(el => el.className.includes('v2-rel-node'))
  assert.deepEqual(endpointBtns0.map(b => b.textContent), ['示例文件', '担保实施细则'])
  endpointBtns0[0].click()
  endpointBtns0[1].click()
  assert.deepEqual(relOpened, ['doc-d0001', 'doc-d0002'])
  assert.deepEqual(
    relTableRows[0].findAll(el => el.className === 'v2-rel-validity-line').map(el => el.textContent),
    ['起始日期未载明', '未设截止日期'],
  )
  assert.deepEqual(
    relTableRows[1].findAll(el => el.className === 'v2-rel-validity-line').map(el => el.textContent),
    ['起始日期未载明', '至 2026-12-31'],
  )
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
  assert.equal(parsed.title, '关于2025年跨区域消费补贴发放金额与财务对账口径存在冲突的问题，见 补贴申请口径')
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

test('entity rows only trust graph.nodes.entity_type and default to 未分类 when unregistered', () => {
  const pages = [
    { page_id: 'e-1', title: '示范管理机构', category: '实体', snippet: null, description: '负责统筹审核' },
    { page_id: 'e-2', title: '补贴申报平台', category: '实体', snippet: '类型：业务平台', description: '实体类型：服务渠道；用于线上提交材料' },
    { page_id: 'e-3', title: '星辰科技有限公司', category: '实体', snippet: null, description: '参与本次合作' },
  ]
  const graph = normalizeReadingGraph({
    nodes: [
      { id: 'gn-1', kind: 'entity', title: '示范管理机构', page_id: 'e-1', citation_ids: ['c-1'], entity_type: '机构' },
      {
        id: 'gn-3',
        kind: 'entity',
        title: '星辰科技有限公司',
        page_id: 'e-3',
        citation_ids: [],
        subtype: '企业',
        entityType: '公司',
        entity: { type: '机构', category: '单位', kind: '组织' },
      },
    ],
    edges: [],
  })
  const rows = buildEntityRows(pages, graph, p => p)
  assert.equal(rows[0].typeInfo.label, '机构')
  assert.equal(rows[0].typeInfo.confirmed, true)
  // 即使 description/snippet 含“实体类型：服务渠道”“类型：业务平台”，未在页首登记仍为未分类
  assert.equal(rows[1].typeInfo.label, '未分类')
  assert.equal(rows[1].typeInfo.confirmed, false)
  assert.equal(rows[1].typeInfo.tone, 'pending')
  // 即使 graph 节点含 subtype/entityType/entity.type/category/kind，仅认 entity_type
  assert.equal(rows[2].typeInfo.label, '未分类')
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
  assert.deepEqual(badges.map(b => b.getAttribute('data-confirmed')), ['true', 'false', 'false'])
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
  const dialogCssIdx = css.indexOf('dialog:has(.v2-page-dialog)')
  assert.ok(dialogCssIdx > mediaIdx, 'graph page dialog CSS should appear inside desktop media query')
})

test('03/04 实体与关系列表看图谱按钮遵循 wiki-focus-record 契约，关系缺失原 edge.id 不猜测', () => {
  const entityRecords = []
  const entityPages = [
    { page_id: 'e-alpha', title: '星辰科技', category: '实体', snippet: null, description: '核心合作方' },
  ]
  const entityRows = buildEntityRows(entityPages, null, p => p)
  const entityTable = renderEntityTable(entityRows, {
    openPage: () => {},
    openCitations: () => {},
    docNames: new Map(),
    focusRecord: detail => entityRecords.push(detail),
  })
  const entityGraphBtns = entityTable.findAll(el => el.tagName === 'BUTTON' && el.textContent === '看图谱')
  assert.equal(entityGraphBtns.length, 1)
  entityGraphBtns[0].click()
  assert.deepEqual(entityRecords, [{ kind: 'entity', pageId: 'e-alpha' }])
  const entityDetailBtns = entityTable.findAll(el => el.tagName === 'BUTTON' && el.textContent === '查看详情')
  assert.equal(entityDetailBtns.length, 1)

  const relRecords = []
  const pages = [
    { page_id: 'p-r1', title: '担保关系页', category: '关系', snippet: null },
    { page_id: 'p-e1', title: '甲公司', category: '实体', snippet: null },
    { page_id: 'p-e2', title: '乙公司', category: '实体', snippet: null },
  ]
  const directoryById = new Map(pages.map(p => [p.page_id, p]))
  const graph = normalizeReadingGraph({
    nodes: [
      { id: 'n1', kind: 'entity', title: '甲公司', page_id: 'p-e1', citation_ids: [] },
      { id: 'n2', kind: 'entity', title: '乙公司', page_id: 'p-e2', citation_ids: [] },
    ],
    edges: [
      {
        id: 'edge-real-01',
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '承担连带保证责任并按季度报送风险监测报告',
        page_id: 'p-r1',
        citation_ids: ['d0001-c1'],
        valid_from: '2026-01-01',
        valid_to: 'open',
      },
      {
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '无原边编号的关系',
        page_id: 'p-r1',
        citation_ids: [],
      },
    ],
  })
  assert.ok(graph)
  const { rows } = buildRelationRows(pages, graph, p => p, directoryById)
  assert.equal(rows[0].edgeId, 'edge-real-01')
  assert.equal(rows[1].edgeId, undefined)

  const relTable = renderRelationTable(rows, {
    openPage: () => {},
    openCitations: () => {},
    docNames: new Map(),
    focusRecord: detail => relRecords.push(detail),
  })
  const relGraphBtns = relTable.findAll(el => el.tagName === 'BUTTON' && el.textContent === '看图谱')
  assert.equal(relGraphBtns.length, 1)
  relGraphBtns[0].click()
  assert.deepEqual(relRecords, [{ kind: 'relation', edgeId: 'edge-real-01' }])
  const pills = relTable.findAll(el => el.className.includes('v2-rel-pill'))
  assert.equal(pills[0].textContent, '承担连带保证责任并按季度报送风险监测报告')
  assert.equal(pills[0].title, '承担连带保证责任并按季度报送风险监测报告')
})

test('15/17 桌面长关系样式允许本列换行且不溢出遮盖主体、对象、有效期和来源', () => {
  const cssPath = fileURLToPath(new URL('../src/style.css', import.meta.url))
  const css = fs.readFileSync(cssPath, 'utf8')
  const relPillMatch = /\.knowledge-reader\s+\.v2-rel-pill\s*\{([^}]*)\}/.exec(css)
  assert.ok(relPillMatch, '应存在 .v2-rel-pill 规则')
  const relPillBody = relPillMatch[1]
  assert.ok(!/white-space\s*:\s*nowrap/i.test(relPillBody), '长关系标签不得使用 white-space: nowrap')
  assert.ok(/white-space\s*:\s*normal/i.test(relPillBody), '长关系标签应允许正常换行')
  assert.ok(/overflow-wrap\s*:\s*anywhere/i.test(relPillBody), '长关系标签应允许任意位置断行')
  const relCellMatch = /\.knowledge-reader\s+\.v2-rel-cell\s*\{([^}]*)\}/.exec(css)
  assert.ok(relCellMatch, '应存在 .v2-rel-cell 规则')
  assert.ok(/min-width\s*:\s*0/i.test(relCellMatch[1]), '关系列需设置 min-width: 0')
  assert.ok(/overflow\s*:\s*hidden/i.test(relCellMatch[1]), '关系列需防止内容外溢遮盖邻列')
})

test('19-23 统一指标名、禁止非指标端点变指标汇总页名、空指标名不回退、保持金额单位与引证', () => {
  // 空指标名或仅含文件前缀时绝不回退为文档或页面标题
  assert.equal(resolveMetricTitle(''), '未命名指标')
  assert.equal(resolveMetricTitle('   '), '未命名指标')
  assert.equal(resolveMetricTitle('20261222abcd1234doc-'), '未命名指标')
  assert.equal(resolveMetricTitle('20260401a1b2c3d4doc-20240101a1b2c-@QA_KNOWLEDGE-excel-单笔补贴上限.xlsx.md'), '单笔补贴上限')
  assert.equal(formatReadingMetricValue({ value: '500', unit: '万元', currency: '人民币' }), '500 万元 人民币')
  assert.equal(formatReadingMetricValue({ value: '500万元', unit: '万元' }), '500万元')

  const pages = [
    { page_id: 'metrics-d0001', title: '年度财务报告·指标', category: '指标', snippet: null },
    { page_id: 'p-rel', title: '核心业务关系', category: '关系', snippet: null },
  ]
  const directoryById = new Map(pages.map(p => [p.page_id, p]))
  const graph = normalizeReadingGraph({
    nodes: [
      {
        id: 'm-empty',
        kind: 'metric',
        title: '   ',
        page_id: 'metrics-d0001',
        citation_ids: ['d0001-c1'],
        metric: { value: '1200', unit: '万元', currency: '人民币', period: '2025年度' },
      },
      {
        id: 'm-stale',
        kind: 'metric',
        title: '20261222abcd1234doc-单笔上限',
        page_id: 'deleted-page-id',
        citation_ids: ['d0001-c2'],
        metric: { value: '500 元', period: '2025年度' },
      },
      {
        id: 'e-prefixed',
        kind: 'entity',
        title: '20261222abcd1234doc-星辰科技',
        page_id: 'metrics-d0001',
        citation_ids: ['d0001-c1'],
      },
      {
        id: 'e-prefix-only',
        kind: 'entity',
        title: '20261222abcd1234doc-',
        page_id: 'metrics-d0001',
        citation_ids: [],
      },
    ],
    edges: [
      {
        id: 'rel-1',
        kind: 'relation',
        source: 'e-prefixed',
        target: 'e-prefix-only',
        label: '提供担保',
        page_id: 'p-rel',
        citation_ids: ['d0001-c1'],
      },
    ],
  })
  assert.ok(graph)
  const metricRes = buildMetricRows(pages, graph, p => p, directoryById)
  assert.equal(metricRes.rows.length, 2)
  assert.equal(metricRes.rows[0].title, '未命名指标')
  assert.equal(metricRes.rows[0].value, '1200 万元 人民币')
  assert.deepEqual(metricRes.rows[0].citationIds, ['d0001-c1'])
  assert.equal(metricRes.rows[1].title, '单笔上限')
  assert.equal(metricRes.rows[1].pageId, undefined, '失效的 page_id 不得继续作为可跳转目标')

  // 非指标端点带文件前缀且指向指标汇总页时，禁止变成“年度财务报告·指标”
  const relRes = buildRelationRows(pages, graph, p => p, directoryById)
  assert.equal(relRes.rows.length, 1)
  assert.equal(relRes.rows[0].sourceTitle, '星辰科技')
  assert.equal(relRes.rows[0].targetTitle, '未知对象')
  assert.ok(!relRes.rows[0].sourceTitle.includes('指标'))
  assert.ok(!relRes.rows[0].targetTitle.includes('指标'))
})

test('16/22/23 唯一页 ID 解析（全角半角与空格）、同名失效 ID 不误跳、汇总页仅可核实同行显示指标行', () => {
  const dir = [
    { page_id: 'demo-policy', title: '补贴申请口径', category: '规则', snippet: null },
    { page_id: 'metrics-d0001', title: '年度报告·指标', category: '指标', snippet: null },
    { page_id: 'dup-a', title: '同名页面', category: '实体', snippet: null },
    { page_id: 'dup-b', title: '同名页面', category: '实体', snippet: null },
  ]
  const resolveId = createUniquePageIdResolver(dir)
  assert.equal(resolveId('demo-policy')?.page_id, 'demo-policy')
  assert.equal(resolveId(' ｄｅｍｏ － ｐｏｌｉｃｙ ')?.page_id, 'demo-policy')
  assert.equal(resolveId('metrics - d0001')?.page_id, 'metrics-d0001')
  assert.equal(resolveId('page:ｍｅｔｒｉｃｓ－ｄ０００１')?.page_id, 'metrics-d0001')
  // 同名目标 ID 失效时返回 null，绝不误跳到同名页面
  assert.equal(resolveId('deleted-same-title-id'), null)

  // 存在大小写/空格规范化冲突时返回 null，精确 ID 仍唯一命中；卡片与行号定位均不得绕开歧义
  const collide = createUniquePageIdResolver([
    { page_id: 'ITEM-1', title: '甲项规则', category: '实体', snippet: null },
    { page_id: 'item-1', title: '乙项规则', category: '实体', snippet: null },
  ])
  assert.equal(collide('ITEM-1')?.title, '甲项规则')
  assert.equal(collide('item-1')?.title, '乙项规则')
  assert.equal(collide('ITEM - 1'), null)
  assert.equal(collide('ＩＴＥＭ － １'), null)

  // 反例：同版 ITEM-1 与 item-1 并存时，[[ITEM - 1]] 必须拒绝解析且不生成指向 ITEM-1 的按钮，同时不误删金额与数字
  const ambiguousIssueRaw = [
    '## 关于 [[ITEM - 1]] 满 1000 元补贴 50.5 万元的核查疑问',
    '- 已查到：[[ITEM - 1]] 与裸标 ITEM - 1 涉及 200-500 万元（年化 3.85%），另有 [[ITEM - 1|1000元补充说明]] 待确认。',
  ].join('\n')
  for (const resolver of [collide, target => collide(target)]) {
    const parsedAmbiguous = parseBuildIssueCard(ambiguousIssueRaw, resolver)
    assert.deepEqual(parsedAmbiguous.relatedLinks, [], '歧义内部页名 [[ITEM - 1]] 不得生成关联跳转')
    assert.ok(!parsedAmbiguous.title.includes('甲项规则') && !parsedAmbiguous.title.includes('乙项规则'))
    assert.ok(parsedAmbiguous.title.includes('1000 元') && parsedAmbiguous.title.includes('50.5 万元'))
    assert.ok(!parsedAmbiguous.found?.includes('甲项规则') && !parsedAmbiguous.found?.includes('乙项规则'))
    assert.ok(parsedAmbiguous.found?.includes('200-500 万元'))
    assert.ok(parsedAmbiguous.found?.includes('3.85%'))
    assert.ok(parsedAmbiguous.found?.includes('1000元补充说明'))

    const renderedCard = renderBuildIssueCard(
      ambiguousIssueRaw,
      '待确认',
      () => domMod.node('div', 'md-raw', ambiguousIssueRaw),
      resolver,
      link => domMod.button(link.title, () => {}, 'chip knowledge-related-link'),
    )
    const renderedChips = renderedCard.findAll(el => el.className.includes('knowledge-related-link'))
    assert.deepEqual(renderedChips, [], '渲染卡片中 [[ITEM - 1]] 不得生成指向 ITEM-1 的按钮')
    const renderedTitle = renderedCard.findAll(el => el.className === 'v2-issue-title')[0]
    assert.ok(renderedTitle && !renderedTitle.textContent.includes('甲项规则'))
    assert.ok(renderedTitle.textContent.includes('1000 元') && renderedTitle.textContent.includes('50.5 万元'))
  }
  const exactBoth = parseBuildIssueCard('## 核对 [[ITEM-1]] 与 [[item-1]]', collide)
  assert.deepEqual(exactBoth.relatedLinks.map(l => l.page_id), ['ITEM-1', 'item-1'])

  const collideMetric = createUniquePageIdResolver([
    { page_id: 'METRICS-D1', title: '甲指标汇总', category: '指标', snippet: null },
    { page_id: 'metrics-d1', title: '乙指标汇总', category: '指标', snippet: null },
  ])
  assert.equal(findUniqueIssueMetricLine('参见 [[METRICS - D1]] 第 3 行', 'METRICS-D1', collideMetric), null)

  // 构建疑问标题与正文中的全角/半角/带空格内部页名解析
  const rawIssue = [
    '## 关于 ［［ ｄｅｍｏ － ｐｏｌｉｃｙ ］］ 与 [ [ metrics - d0001 ] ] 的口径冲突',
    '- 已查到：在 ｄｅｍｏ － ｐｏｌｉｃｙ 与 ［［ metrics - d0001 ］］ 第 3 行 中金额存在差异，但 [[deleted-id|同名页面]] 已失效。',
    '- 仍需补充：请核对 ［［ ｍｅｔｒｉｃｓ － ｄ０００１ ］］。',
  ].join('\n')
  const parsed = parseBuildIssueCard(rawIssue, target => resolveId(target))
  assert.ok(parsed.title.includes('补贴申请口径'))
  assert.ok(parsed.title.includes('年度报告·指标'))
  assert.ok(!parsed.title.includes('demo'))
  assert.ok(!parsed.title.includes('metrics'))
  assert.ok(parsed.found?.includes('补贴申请口径'))
  assert.ok(parsed.found?.includes('年度报告·指标'))
  assert.deepEqual(parsed.relatedLinks.map(l => l.page_id), ['demo-policy', 'metrics-d0001'])

  // 汇总页行号定位与同行核实
  assert.equal(findUniqueIssueMetricLine('参见 ［［ metrics - d0001 ］］ 第 3 行', 'metrics-d0001', resolveId), 3)
  assert.equal(findUniqueIssueMetricLine('参见 [[metrics-d0001]]（无行号）', 'metrics-d0001', resolveId), null)
  assert.equal(findUniqueIssueMetricLine('参见 [[metrics-d0001]] 第 3-4 行', 'metrics-d0001', resolveId), null)
  assert.equal(findUniqueIssueMetricLine('参见 [[metrics-d0001]] 第 3 行 与 [[metrics-d0001]] 第 5 行', 'metrics-d0001', resolveId), null)

  const summaryMd = [
    '| 指标名称 | 指标值 | 单位 | 币种 | 口径 | 来源 |',
    '| --- | --- | --- | --- | --- | --- |',
    '| 20261222abcd1234doc-单笔补贴上限 | 500 | 万元 | 人民币 | 线上消费 | [d0001-c0001] [source: d0001] |',
    '| 无引证指标 | 800 | 万元 | 人民币 | 缺引证 | — |',
    '| 20261222abcd1234doc- | 300 | 万元 | 人民币 | 空指标名 | [d0001-c0002] [source: d0001] |',
    '| 跨文档伪引证 | 900 | 万元 | 人民币 | 文档不符 | [d0002-c0001] [source: d0002] |',
  ].join('\n')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 3), '单笔补贴上限 · 500 万元 人民币')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 3, ['d0001-c0001']), '单笔补贴上限 · 500 万元 人民币')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 3, ['d0001-c0009']), null, '未登记在 page.citations 中的引证不得识别为指标行')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 4), null, '无引证行不得显示为指标行')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 5), null, '空指标名行不得回退页面标题')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 6), null, '引证文档与汇总页不一致不得显示')
  assert.equal(extractIssueMetricLabel(summaryMd, 'metrics-d0001', 1), null, '表头行不得显示为指标行')

  // 反例：普通/备注表格、实体核查表、未登记引证、围栏代码块均不得被识别为真实指标行
  const nonMetricTablesAndFenceMd = [
    '| Name | Comment | Source |',
    '| --- | --- | --- |',
    '| 补贴项目 | 需人工复核 | [d0001-c0001] |',
    '',
    '| Entity | Verify | Source |',
    '| --- | --- | --- |',
    '| 星辰科技 | 已核实 | [d0001-c9999] |',
    '',
    '```markdown',
    '| 指标名称 | 指标值 | 来源 |',
    '| --- | --- | --- |',
    '| 围栏伪指标 | 500万元 | [d0001-c0001] [source: d0001] |',
    '```',
    '',
    '~~~',
    '单笔补贴上限：500；币种：人民币；单位：万元；期间：2025年。 [d0001-c0001]',
    '~~~',
    '',
    '- 说明：本页仅记录核查备注；备注：无需处理。 [d0001-c0001]',
  ].join('\n')
  assert.equal(extractIssueMetricLabel(nonMetricTablesAndFenceMd, 'metrics-d0001', 3, ['d0001-c0001']), null, 'Name/Comment/Source 非指标表不得识别')
  assert.equal(extractIssueMetricLabel(nonMetricTablesAndFenceMd, 'metrics-d0001', 7, ['d0001-c0001']), null, 'Entity/Verify 与未登记引证不得识别')
  assert.equal(extractIssueMetricLabel(nonMetricTablesAndFenceMd, 'metrics-d0001', 12, ['d0001-c0001']), null, '反引号围栏代码块内表格不得识别')
  assert.equal(extractIssueMetricLabel(nonMetricTablesAndFenceMd, 'metrics-d0001', 16, ['d0001-c0001']), null, '波浪线围栏代码块内结构化指标不得识别')
  assert.equal(extractIssueMetricLabel(nonMetricTablesAndFenceMd, 'metrics-d0001', 19, ['d0001-c0001']), null, '备注说明条目不得识别为指标行')

  // 兼容现有项目两种真实指标格式：结构化中文指标行 与 五列管道事实行
  const realFormatsMd = [
    '# 指标汇总',
    '- 单笔补贴上限：500；币种：人民币；单位：万元；期间：2025年度；口径：线上消费；性质：政策规定；主体：星辰科技。 [d0001-c0001]',
    '- 年度累计上限：2000万元；单位：万元；期间：2026年度；口径：单人累计 [d0001-c0002]。',
    '| 单笔最低门槛 | 100 元 | 线上消费 | 2025年度 | [d0001-c0003] [source: d0001] |',
  ].join('\n')
  const validCids = ['d0001-c0001', 'd0001-c0002', 'd0001-c0003']
  assert.equal(extractIssueMetricLabel(realFormatsMd, 'metrics-d0001', 2, validCids), '单笔补贴上限 · 500 万元 人民币')
  assert.equal(extractIssueMetricLabel(realFormatsMd, 'metrics-d0001', 3, validCids), '年度累计上限 · 2000万元')
  assert.equal(extractIssueMetricLabel(realFormatsMd, 'metrics-d0001', 4, validCids), '单笔最低门槛 · 100 元')
  assert.equal(extractIssueMetricLabel(realFormatsMd, 'metrics-d0001', 2, ['d0001-c9998']), null, '结构化中文指标行同样须通过 page.citations 核对')
  assert.equal(extractIssueMetricLabel(realFormatsMd, 'metrics-d0001', 4, []), null, '空 page.citations 不得通过核对')
})

test('03/04/08/16 renderKnowledge 集成：事件派发、图谱知识页弹窗异步过期防护与构建疑问检索', async () => {
  const settle = async () => {
    for (let i = 0; i < 6; i += 1) await new Promise(resolve => setImmediate(resolve))
  }
  const origWindow = globalThis.window
  const origDoc = globalThis.document
  const origMO = globalThis.MutationObserver
  const origFetch = globalThis.fetch
  const origCustomEvent = globalThis.CustomEvent
  const origEvent = globalThis.Event
  const origHTMLElement = globalThis.HTMLElement
  const origElement = globalThis.Element
  const origRAF = globalThis.requestAnimationFrame
  const origCAF = globalThis.cancelAnimationFrame
  const origHooks = globalThis.__v2Hooks
  const restoreGlobal = (key, orig) => {
    if (orig === undefined) delete globalThis[key]
    else globalThis[key] = orig
  }
  try {
    const fakeRAF = cb => setTimeout(() => cb(Date.now()), 0)
    const fakeCAF = id => clearTimeout(id)
    globalThis.HTMLElement = domMod.FakeElement
    globalThis.Element = domMod.FakeElement
    globalThis.requestAnimationFrame = fakeRAF
    globalThis.cancelAnimationFrame = fakeCAF
    globalThis.window = {
      clearTimeout,
      setTimeout,
      requestAnimationFrame: fakeRAF,
      cancelAnimationFrame: fakeCAF,
      innerWidth: 1280,
      innerHeight: 800,
    }
    globalThis.document = {
      activeElement: null,
      createElement: (...args) => domMod.node(...args),
      createTextNode: text => String(text),
    }
    globalThis.MutationObserver = class { observe() {} disconnect() {} }
    globalThis.Event = class FakeEvent {
      constructor(type, init = {}) {
        this.type = type
        this.bubbles = Boolean(init.bubbles)
      }
      stopPropagation() {}
    }
    globalThis.CustomEvent = class FakeCustomEvent extends globalThis.Event {
      constructor(type, init = {}) {
        super(type, init)
        this.detail = init.detail
      }
    }

    const dirPages = [
      { page_id: 'e-1', title: '星辰科技', category: '实体', snippet: null, description: '核心合作方' },
      { page_id: 'e-2', title: '示范平台', category: '实体', snippet: null, description: '服务载体' },
      { page_id: 'ITEM-1', title: '甲项规则', category: '规则', snippet: null },
      { page_id: 'item-1', title: '乙项规则', category: '规则', snippet: null },
      { page_id: 'r-1', title: '合作关系', category: '关系', snippet: null },
      { page_id: 'metrics-d0001', title: '年度报告·指标', category: '指标', snippet: null },
      { page_id: 'questions-d0001', title: '年度报告·疑问', category: '构建疑问', snippet: null },
    ]
    let resolveSlowPage
    const slowPagePromise = new Promise(resolve => { resolveSlowPage = resolve })
    const pageData = {
      'e-1': {
        page: dirPages[0],
        links: [dirPages[1]],
        citations: ['d0001-c0001'],
        markdown: '# 星辰科技\n正文内容，参见 [[e-2]] 与 [1]。',
      },
      'e-2': {
        page: dirPages[1],
        links: [],
        citations: [],
        markdown: '# 示范平台\n快速返回的新页面正文。',
      },
      'metrics-d0001': {
        page: dirPages[5],
        links: [],
        citations: ['d0001-c0001'],
        markdown: [
          '# 指标汇总',
          '- 单笔补贴上限：500；币种：人民币；单位：万元；期间：2025年度；口径：线上消费；性质：政策规定；主体：星辰科技。 [d0001-c0001]',
          '| Entity | Verify | Source |',
          '| --- | --- | --- |',
          '| 星辰科技 | 已核实 | [d0001-c9999] |',
        ].join('\n'),
      },
      'questions-d0001': {
        page: dirPages[6],
        links: [dirPages[0], dirPages[5]],
        citations: [],
        markdown: [
          '## 关于 ［［ ｅ － １ ］］ 的口径疑问',
          '- 当前材料不足：在 ［［ ｅ － １ ］］ 与 [[metrics-d0001]] 第 2 行 中描述不一致。',
          '## 另一条失效引用事项',
          '- 当前材料不足：原记录指向 [[deleted-id|星辰科技]] 但目标编号已失效，另见 [[metrics-d0001]] 第 5 行。',
          '## 歧义目标 [[ITEM - 1]] 满 1000 元补贴 50.5 万元核查',
          '- 当前材料不足：[[ITEM - 1]] 无法唯一对应，金额 1000 元与 50.5 万元应原样保留。',
        ].join('\n'),
      },
    }
    const sourceLines = ['第一行标题', '第二行补贴依据', '第三行补贴依据', '第四行附则']
    globalThis.__v2Hooks = {
      pages: async () => dirPages,
      page: async (_runId, pageId) => {
        if (pageId === 'slow-page') return slowPagePromise
        return pageData[pageId] ?? { page: { page_id: pageId, title: pageId, category: '实体' }, links: [], citations: [], markdown: '' }
      },
      runDocuments: async runId => ({ run_id: runId, documents: [{ doc_id: 'd0001', name: '年度报告.pdf', has_original: false }] }),
      citation: async (_runId, cid) => ({
        cid,
        doc_id: 'd0001',
        zh: { start: 2, end: 3, excerpt: '第二行补贴依据\n第三行补贴依据' },
        original: null,
        as_of: null,
        basis: null,
      }),
      text: async (_runId, docId, lang) => ({ doc_id: docId, lang, lines: sourceLines, url: null }),
      gaps: async () => [],
      chats: async () => [],
    }
    let issuesFetchCount = 0
    const issuesPayload = {
      run_id: 'run-v3',
      rounds: [{
        run_id: 'run-v3',
        label: '测试库 V3',
        candidate_count: 3,
        selected_count: 2,
        checked_count: 2,
        items: [
          {
            issue_id: 'iss-1',
            doc_id: 'd0001',
            question: '关于 ［［ ｅ － １ ］］ 的口径疑问',
            status: 'unresolvable',
            selected: true,
            reason: '在 ［［ ｅ － １ ］］ 与 [[metrics-d0001]] 第 2 行 中描述不一致。',
            needed: '补充统一口径说明',
            page_id: 'e-1',
            anchor: null,
            citations: ['d0001-c0001'],
          },
          {
            issue_id: 'iss-2',
            doc_id: 'd0001',
            question: '另一条失效引用事项',
            status: 'unresolvable',
            selected: true,
            reason: '原记录指向 [[deleted-id|星辰科技]] 但目标编号已失效，另见 [[metrics-d0001]] 第 5 行。',
            needed: null,
            page_id: 'deleted-id',
            anchor: null,
            citations: [],
          },
        ],
      }],
      items: [
        {
          issue_id: 'iss-1',
          doc_id: 'd0001',
          question: '关于 ［［ ｅ － １ ］］ 的口径疑问',
          status: 'unresolvable',
          selected: true,
          reason: '在 ［［ ｅ － １ ］］ 与 [[metrics-d0001]] 第 2 行 中描述不一致。',
          needed: '补充统一口径说明',
          page_id: 'e-1',
          anchor: null,
          citations: ['d0001-c0001'],
        },
        {
          issue_id: 'iss-2',
          doc_id: 'd0001',
          question: '另一条失效引用事项',
          status: 'unresolvable',
          selected: true,
          reason: '原记录指向 [[deleted-id|星辰科技]] 但目标编号已失效，另见 [[metrics-d0001]] 第 5 行。',
          needed: null,
          page_id: 'deleted-id',
          anchor: null,
          citations: [],
        },
        {
          issue_id: 'iss-3',
          doc_id: 'd0001',
          question: '歧义目标 [[ITEM - 1]] 满 1000 元补贴 50.5 万元核查',
          status: 'unselected',
          selected: false,
          reason: '[[ITEM - 1]] 无法唯一对应，金额 1000 元与 50.5 万元应原样保留。',
          needed: null,
          page_id: null,
          anchor: null,
          citations: [],
        },
      ],
      warnings: [],
    }
    globalThis.fetch = async url => {
      if (String(url).endsWith('/graph')) {
        return {
          ok: true,
          json: async () => ({
            nodes: [
              { id: 'n-e1', kind: 'entity', title: '星辰科技', page_id: 'e-1', citation_ids: ['d0001-c0001'] },
              { id: 'n-e2', kind: 'entity', title: '示范平台', page_id: 'e-2', citation_ids: [] },
              { id: 'm-1', kind: 'metric', title: '单笔上限', page_id: 'metrics-d0001', citation_ids: ['d0001-c0001'], metric: { value: '500', unit: '万元' } },
            ],
            edges: [
              { id: 'edge-coop-1', kind: 'relation', source: 'n-e1', target: 'n-e2', label: '接入合作', page_id: 'r-1', citation_ids: ['d0001-c0001'] },
            ],
          }),
        }
      }
      if (String(url) === '/api/v1/runs/run-v3/issues') {
        issuesFetchCount += 1
        return { ok: true, status: 200, json: async () => issuesPayload }
      }
      return { ok: false, status: 404, json: async () => ({}) }
    }

    const target = domMod.node('main')
    const dialog = new domMod.Dialog()
    const focusRecordEvents = []
    const focusMetricEvents = []
    target.addEventListener('wiki-focus-record', ev => focusRecordEvents.push(ev.detail))
    target.addEventListener('wiki-focus-metric', ev => focusMetricEvents.push(ev.detail))

    renderKnowledge(target, { runId: 'run-v3', label: '测试库 V3' }, dialog, () => {})
    await settle()

    // 确认 A/B 跨组挂载扩展传入了 openPageDialog
    const mountOpts = globalThis.__v2MountedGraphOptions
    assert.ok(mountOpts && typeof mountOpts.openPageDialog === 'function', '挂载图谱时应通过对象扩展传入 openPageDialog')

    // 实体/关系/指标列表看图谱事件派发
    const clickTab = name => {
      const btn = target.findAll(el => el.tagName === 'BUTTON' && el.textContent === name)[0]
      assert.ok(btn, `应找到标签 ${name}`)
      btn.click()
    }
    clickTab('实体')
    await settle()
    const entityGraphBtn = target.findAll(el => el.tagName === 'BUTTON' && el.textContent === '看图谱')[0]
    assert.ok(entityGraphBtn)
    entityGraphBtn.click()
    assert.deepEqual(focusRecordEvents, [{ kind: 'entity', pageId: 'e-1' }])

    clickTab('关系')
    await settle()
    const relGraphBtn = target.findAll(el => el.tagName === 'BUTTON' && el.textContent === '看图谱')[0]
    assert.ok(relGraphBtn)
    relGraphBtn.click()
    assert.deepEqual(focusRecordEvents, [
      { kind: 'entity', pageId: 'e-1' },
      { kind: 'relation', edgeId: 'edge-coop-1' },
    ])

    clickTab('指标')
    await settle()
    const metricGraphBtn = target.findAll(el => el.tagName === 'BUTTON' && el.textContent === '看图谱')[0]
    assert.ok(metricGraphBtn)
    metricGraphBtn.click()
    assert.deepEqual(focusMetricEvents, ['m-1'])

    // 08 图谱知识页弹窗：不破坏底层 content，保持原文入口独立，过期请求与关闭弹窗均不回写
    const contentSnapshotBeforeDialog = target.textContent
    await mountOpts.openPageDialog('e-1')
    assert.equal(dialog.element.open, true)
    assert.equal(dialog.lastTitle, '星辰科技')
    assert.ok(dialog.body.textContent.includes('正文内容'))
    assert.equal(target.textContent, contentSnapshotBeforeDialog, '打开知识页弹窗不应改动底层视图内容')

    // 点击弹窗内引证应打开独立原文弹窗，核对同版有效文档并渲染原文正文与定位行
    const citeBtn = dialog.body.findAll(el => el.tagName === 'BUTTON' && el.textContent === '[1]')[0]
    assert.ok(citeBtn)
    citeBtn.click()
    await settle()
    assert.equal(dialog.lastTitle, '引用详情')
    assert.ok(!dialog.body.textContent.includes('无法核对该引用的资料归属'), '同版有效文档不得命中资料归属错误态')
    assert.ok(dialog.body.textContent.includes('年度报告.pdf'), '原文弹窗应展示对应文档名')
    assert.ok(dialog.body.textContent.includes('第一行标题') && dialog.body.textContent.includes('第四行附则'), '原文弹窗应加载完整正文')
    const locatedLines = dialog.body.findAll(el => el.className === 'located').map(el => el.textContent)
    assert.deepEqual(locatedLines, ['第二行补贴依据', '第三行补贴依据'], '原文弹窗应精准高亮引用定位行')

    // 异步过期请求：先发慢请求 slow-page，再发快请求 e-2；慢请求后返回不得覆盖 e-2
    const pSlow = mountOpts.openPageDialog('slow-page')
    await mountOpts.openPageDialog('e-2')
    assert.equal(dialog.lastTitle, '示范平台')
    assert.ok(dialog.body.textContent.includes('快速返回的新页面正文'))
    resolveSlowPage({ page: { page_id: 'slow-page', title: '过期页面', category: '实体' }, links: [], citations: [], markdown: '过期内容' })
    await pSlow
    assert.equal(dialog.lastTitle, '示范平台')
    assert.ok(!dialog.body.textContent.includes('过期内容'))

    // 关闭弹窗后，仍在途的请求返回不得重新打开或覆盖弹窗
    let resolveAfterClose
    globalThis.__v2Hooks.page = async () => new Promise(resolve => { resolveAfterClose = resolve })
    const pClosed = mountOpts.openPageDialog('after-close')
    dialog.close()
    assert.equal(dialog.element.open, false)
    resolveAfterClose({ page: { page_id: 'after-close', title: '关闭后到达', category: '实体' }, links: [], citations: [], markdown: '不应写入' })
    await pClosed
    assert.equal(dialog.element.open, false)
    assert.ok(!dialog.body.textContent.includes('不应写入'))

    // 16 新入口集成（已选中疑问 / 全部疑问 / 原文档疑问页）+ 保留原卡片中文化、审计、指标行与中文检索断言
    globalThis.__v2Hooks.page = async (_runId, pageId) => pageData[pageId]
    clickTab('已选中疑问')
    await settle()
    assert.equal(issuesFetchCount, 1, '进入已选中疑问应通过新模块拉取 /issues')
    const selectedItems = target.findAll(el => el.className === 'ib-issue-item')
    assert.equal(selectedItems.length, 2, '已选中疑问应走新界面展示当轮入选条目，不得回退旧卡片')
    assert.equal(target.findAll(el => el.className === 'v2-issue-card').length, 0)
    assert.ok(selectedItems[0].textContent.includes('关于 星辰科技 的口径疑问'), '全角带空格页名应中文化为星辰科技')
    assert.ok(selectedItems[0].textContent.includes('补充统一口径说明'))
    // 仅同版已登记的 e-1 生成跳转按钮；失效目标 deleted-id 不生成跳转按钮
    assert.equal(selectedItems[0].findAll(el => el.tagName === 'BUTTON' && el.textContent.includes('查看相关知识页')).length, 1)
    assert.equal(selectedItems[1].findAll(el => el.tagName === 'BUTTON' && el.textContent.includes('查看相关知识页')).length, 0)
    // 点击原文依据打开引用弹窗并核对同版定位行
    const issueCiteBtn = selectedItems[0].findAll(el => el.tagName === 'BUTTON' && el.textContent.includes('查看原文依据'))[0]
    assert.ok(issueCiteBtn)
    issueCiteBtn.click()
    await settle()
    assert.equal(dialog.lastTitle, '引用详情')
    assert.ok(dialog.body.textContent.includes('年度报告.pdf'))
    assert.deepEqual(dialog.body.findAll(el => el.className === 'located').map(el => el.textContent), ['第二行补贴依据', '第三行补贴依据'])
    dialog.close()

    // 切换全部疑问：复用同一次 /issues 请求，空会话发现彻底隐藏，展开文档查看逐条状态及原文档疑问页
    clickTab('全部疑问 3')
    await settle()
    assert.equal(issuesFetchCount, 1, '全部疑问应与已选中疑问共用同一请求源')
    assert.ok(!target.textContent.includes('会话发现'), '无历史会话缺口时应彻底隐藏会话发现')
    const docToggle = target.findAll(el => el.className === 'ib-doc-toggle')[0]
    assert.ok(docToggle && docToggle.textContent.includes('年度报告'))
    docToggle.click()
    const allItems = target.findAll(el => el.className === 'ib-issue-item')
    assert.equal(allItems.length, 3)
    assert.ok(allItems[0].textContent.includes('本轮已选中'))
    assert.ok(!allItems[2].textContent.includes('甲项规则') && !allItems[2].textContent.includes('乙项规则'))
    assert.ok(allItems[2].textContent.includes('1000 元') && allItems[2].textContent.includes('50.5 万元'))

    // 点击“查看原文档疑问页 ›”进入同版构建疑问页，校验内部页名解析、歧义/失效保护与返回（含焦点与滚动位置恢复）
    const origIssueBtn = target.findAll(el => el.tagName === 'BUTTON' && el.textContent.includes('查看原文档疑问页'))[0]
    assert.ok(origIssueBtn)
    target.scrollTop = 128
    origIssueBtn.focus()
    origIssueBtn.click()
    await settle()
    const origPageRefs = target.findAll(el => el.className.includes('page-reference')).map(el => el.textContent)
    assert.ok(origPageRefs.includes('星辰科技'), '原文档疑问页中全角带空格 [[e-1]] 应解析为星辰科技')
    assert.ok(origPageRefs.includes('年度报告·指标'))
    assert.ok(!origPageRefs.includes('甲项规则') && !origPageRefs.includes('乙项规则'))
    assert.ok(target.textContent.includes('1000 元') && target.textContent.includes('50.5 万元'))
    const backAllBtn = target.findAll(el => el.tagName === 'BUTTON' && el.textContent === '← 返回全部疑问')[0]
    assert.ok(backAllBtn)
    backAllBtn.click()
    assert.ok(target.findAll(el => el.className === 'ib-doc-toggle').length > 0)
    assert.equal(target.scrollTop, 128, '返回全部疑问后应恢复滚动位置')
    assert.equal(globalThis.document.activeElement, origIssueBtn, '返回全部疑问后应恢复触发焦点')

    // 保留原卡片解析/审计折叠/指标行核实/中文检索能力断言（单独调用原导出能力检验，避免覆盖丢失）
    const resolveIssueLink = createUniquePageIdResolver(pageData['questions-d0001'].links)
    const resolveIssueDisplay = createUniquePageIdResolver(dirPages)
    const docNamesMap = new Map([['d0001', '年度报告']])
    const rawSections = pageData['questions-d0001'].markdown.split(/(?=^## )/m).map(s => s.trim()).filter(Boolean)
    const renderedCards = rawSections.map(rawItem => renderBuildIssueCard(
      rawItem,
      '待人工核对',
      () => domMod.node('div', 'md-raw', rawItem),
      resolveIssueLink,
      link => {
        let label = link.title
        if (link.page_id === 'metrics-d0001') {
          const lineNo = findUniqueIssueMetricLine(rawItem, link.page_id, resolveIssueLink)
          const verified = lineNo !== null
            ? extractIssueMetricLabel(pageData['metrics-d0001'].markdown, link.page_id, lineNo, pageData['metrics-d0001'].citations)
            : null
          label = verified ?? '《年度报告》指标汇总页'
        }
        return domMod.button(label, () => {}, 'chip knowledge-related-link')
      },
      docNamesMap,
      resolveIssueDisplay,
    ))
    assert.equal(renderedCards.length, 3)
    assert.ok(renderedCards[0].textContent.includes('星辰科技'))
    const auditEl = renderedCards[0].findAll(el => el.className === 'v2-issue-audit')[0]
    assert.ok(auditEl)
    assert.equal(auditEl.open, false)
    assert.ok(auditEl.textContent.includes('展开核查记录'))
    // 第一条解析出有效页 e-1 且通过 page.citations 核实第 2 行真实结构化指标；第二条失效同名目标 deleted-id 不误跳，第 5 行非指标表+未登记引证保持汇总页名；第三条歧义目标 [[ITEM - 1]] 不生成关联按钮
    const linkChips0 = renderedCards[0].findAll(el => el.className.includes('knowledge-related-link'))
    assert.deepEqual(linkChips0.map(el => el.textContent), ['星辰科技', '单笔补贴上限 · 500 万元 人民币'])
    const linkChips1 = renderedCards[1].findAll(el => el.className.includes('knowledge-related-link'))
    assert.deepEqual(linkChips1.map(el => el.textContent), ['《年度报告》指标汇总页'])
    const linkChips2 = renderedCards[2].findAll(el => el.className.includes('knowledge-related-link'))
    assert.deepEqual(linkChips2, [], '同版存在 ITEM-1 与 item-1 时 [[ITEM - 1]] 不得生成关联按钮')
    assert.ok(!renderedCards[2].textContent.includes('甲项规则') && !renderedCards[2].textContent.includes('乙项规则'))
    assert.ok(renderedCards[2].textContent.includes('1000 元') && renderedCards[2].textContent.includes('50.5 万元'))

    const visibleCardText = card => card.childNodes
      .filter(child => !(child && typeof child === 'object' && child.tagName === 'DETAILS'))
      .map(child => (typeof child === 'string' ? child : child.textContent))
      .join(' ')
    const matchedByTopic = renderedCards.filter(card => visibleCardText(card).includes('口径疑问'))
    assert.equal(matchedByTopic.length, 1)
    assert.ok(matchedByTopic[0].textContent.includes('星辰科技'))
    const matchedByResolvedName = renderedCards.filter(card => visibleCardText(card).includes('星辰科技'))
    assert.ok(matchedByResolvedName.some(card => card.textContent.includes('关于 星辰科技 的口径疑问')))

    // 错误态校验：/issues 请求失败时显示可重试错误，绝不静默回退旧页面
    const errTarget = domMod.node('main')
    globalThis.fetch = async url => {
      if (String(url) === '/api/v1/runs/run-err/issues') {
        return { ok: false, status: 500, json: async () => ({ message: '疑问接口临时异常' }) }
      }
      return { ok: false, status: 404, json: async () => ({}) }
    }
    renderKnowledge(errTarget, { runId: 'run-err', label: '错误测试 V1' }, dialog, () => {})
    await settle()
    const errSelectedTab = errTarget.findAll(el => el.tagName === 'BUTTON' && el.textContent === '已选中疑问')[0]
    assert.ok(errSelectedTab)
    errSelectedTab.click()
    await settle()
    assert.ok(errTarget.textContent.includes('疑问接口临时异常'))
    assert.ok(errTarget.findAll(el => el.tagName === 'BUTTON' && el.textContent === '重试').length > 0, '失败应展示可重试按钮')
    assert.equal(errTarget.findAll(el => el.className === 'v2-issue-card').length, 0, '失败不得静默回退旧卡片页面')
  } finally {
    restoreGlobal('window', origWindow)
    restoreGlobal('document', origDoc)
    restoreGlobal('MutationObserver', origMO)
    restoreGlobal('fetch', origFetch)
    restoreGlobal('CustomEvent', origCustomEvent)
    restoreGlobal('Event', origEvent)
    restoreGlobal('HTMLElement', origHTMLElement)
    restoreGlobal('Element', origElement)
    restoreGlobal('requestAnimationFrame', origRAF)
    restoreGlobal('cancelAnimationFrame', origCAF)
    restoreGlobal('__v2Hooks', origHooks)
  }
})

test('④ 实体真实登记类型只认 graph.nodes.entity_type：保留超24字合法全称，不采纳正文与非标准字段，缺失未分类且不逐条请求详情', () => {
  const beforeCalls = pageCalls.length
  const longRegisteredType = '全国性股份制商业银行跨境贸易融资专营业务合规管理机构'
  const pages = [
    { page_id: 'p-prod', title: '安心贷', category: '实体', snippet: null, description: '零售贷款' },
    { page_id: 'p-org', title: '总行风险部', category: '实体', snippet: null, description: '审批牵头' },
    { page_id: 'p-contract', title: '最高额抵押合同', category: '实体', snippet: null, description: '担保文本' },
    { page_id: 'p-sys', title: '信贷核心系统', category: '实体', snippet: null, description: '账务系统' },
    { page_id: 'p-doc', title: '贷后管理办法', category: '实体', snippet: null, description: '内部文件' },
    { page_id: 'p-rule', title: '准入白名单规则', category: '实体', snippet: null, description: '控制条款' },
    { page_id: 'p-custom', title: '资金监管专户', category: '实体', snippet: null, description: '专户管理' },
    { page_id: 'p-long', title: '跨境贸易融资专营中心', category: '实体', snippet: null, description: '专营部门' },
    { page_id: 'p-miss', title: '某省分行营业部有限公司', category: '实体', snippet: '类别：分行机构', description: '实体类型：服务渠道；负责属地合同签署与系统对接' },
  ]
  const graph = normalizeReadingGraph({
    nodes: [
      // 同 page_id 的 page 节点在前时，不得遮蔽 entity 节点的真实 entity_type
      { id: 'pg-prod', kind: 'page', title: '安心贷页面', page_id: 'p-prod', citation_ids: [] },
      { id: 'e-prod', kind: 'entity', title: '安心贷', page_id: 'p-prod', citation_ids: ['d1-c1'], entity_type: '产品' },
      { id: 'e-org', kind: 'entity', title: '总行风险部', page_id: 'p-org', citation_ids: [], entity_type: '机构' },
      { id: 'e-contract', kind: 'entity', title: '最高额抵押合同', page_id: 'p-contract', citation_ids: [], entity_type: '合同' },
      { id: 'e-sys', kind: 'entity', title: '信贷核心系统', page_id: 'p-sys', citation_ids: [], entity_type: '系统' },
      { id: 'e-doc', kind: 'entity', title: '贷后管理办法', page_id: 'p-doc', citation_ids: [], entity_type: '文档' },
      { id: 'e-rule', kind: 'entity', title: '准入白名单规则', page_id: 'p-rule', citation_ids: [], entity_type: '规则' },
      { id: 'e-custom', kind: 'entity', title: '资金监管专户', page_id: 'p-custom', citation_ids: [], entity_type: '资金账户' },
      { id: 'e-long', kind: 'entity', title: '跨境贸易融资专营中心', page_id: 'p-long', citation_ids: [], entity_type: longRegisteredType },
      {
        id: 'e-miss',
        kind: 'entity',
        title: '某省分行营业部有限公司',
        page_id: 'p-miss',
        citation_ids: [],
        subtype: '机构',
        entityType: '公司',
        entity: { type: '企业', category: '机构', kind: '组织' },
      },
    ],
    edges: [],
  })
  assert.ok(graph)
  const rows = buildEntityRows(pages, graph, p => p)
  assert.deepEqual(
    rows.map(r => r.typeInfo.label),
    ['产品', '机构', '合同', '系统', '文档', '规则', '资金账户', longRegisteredType, '未分类'],
  )
  assert.equal(rows[7].typeInfo.confirmed, true)
  assert.equal(rows[8].typeInfo.confirmed, false)
  assert.equal(rows[8].typeInfo.tone, 'pending')
  assert.equal(pageCalls.length, beforeCalls, '构建实体表不得逐个请求页面详情')

  // 长类型徽章样式允许本列换行且不溢出
  const cssPath = fileURLToPath(new URL('../src/style.css', import.meta.url))
  const css = fs.readFileSync(cssPath, 'utf8')
  const badgeMatch = /\.knowledge-reader\s+\.v2-type-badge\s*\{([^}]*)\}/.exec(css)
  assert.ok(badgeMatch, '应存在 .v2-type-badge 规则')
  assert.ok(/white-space\s*:\s*normal/i.test(badgeMatch[1]), '长类型标签应允许换行')
  assert.ok(/overflow-wrap\s*:\s*anywhere/i.test(badgeMatch[1]), '长类型标签应允许任意位置断行')
  assert.ok(/max-width\s*:\s*100%/i.test(badgeMatch[1]), '长类型标签不得超出类型列宽度')
})

test('⑤ 关系表五列布局：看图谱置于原始文档列下方、保留右箭头去装饰线、起止两行且宽关系列防截断跨列', () => {
  const pages = [
    { page_id: 'p-r1', title: '担保关系页', category: '关系', snippet: null },
    { page_id: 'p-e1', title: '甲企业集团财务有限公司', category: '实体', snippet: null },
    { page_id: 'p-e2', title: '乙商业银行股份有限公司分行', category: '实体', snippet: null },
  ]
  const directoryById = new Map(pages.map(p => [p.page_id, p]))
  const graph = normalizeReadingGraph({
    nodes: [
      { id: 'n1', kind: 'entity', title: '甲企业集团财务有限公司', page_id: 'p-e1', citation_ids: [] },
      { id: 'n2', kind: 'entity', title: '乙商业银行股份有限公司分行', page_id: 'p-e2', citation_ids: [] },
    ],
    edges: [
      {
        id: 'edge-five-col-1',
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '提供连带责任保证并按季报送财务报表',
        page_id: 'p-r1',
        citation_ids: ['d0001-c1', 'd0002-c2'],
        valid_from: '2026-01-01',
        valid_to: '2026-12-31',
      },
      {
        id: 'edge-five-col-2',
        kind: 'relation',
        source: 'n1',
        target: 'n2',
        label: '持续履行信息披露义务',
        page_id: 'p-r1',
        citation_ids: ['d0001-c3'],
        valid_from: '2026-01-01',
        valid_to: 'open',
      },
    ],
  })
  assert.ok(graph)
  const { rows } = buildRelationRows(pages, graph, p => p, directoryById)
  const openedCites = []
  const focused = []
  const table = renderRelationTable(rows, {
    openPage: () => {},
    openCitations: ids => openedCites.push([...ids]),
    docNames: new Map([['d0001', '担保合同.pdf'], ['d0002', '补充协议.pdf']]),
    focusRecord: detail => focused.push(detail),
  })

  const headers = table.findAll(el => el.className === 'v2-col-head').map(el => el.textContent)
  assert.deepEqual(headers, ['主体', '关系', '对象', '有效期', '原始文档'])
  const tableRows = table.findAll(el => el.className === 'v2-table-row')
  assert.equal(tableRows.length, 2)
  assert.equal(tableRows[0].childElementCount, 5, '每行必须严格为 5 列，不增列')

  // 去除装饰线 .v2-rel-track，保留右箭头 .v2-rel-arrow
  assert.equal(table.findAll(el => el.className === 'v2-rel-track').length, 0)
  assert.equal(table.findAll(el => el.className === 'v2-rel-arrow').length, 2)

  // 起止日期拆为两行
  const row0ValidityLines = tableRows[0].findAll(el => el.className === 'v2-rel-validity-line').map(el => el.textContent)
  assert.deepEqual(row0ValidityLines, ['2026-01-01 起', '至 2026-12-31'])
  const row1ValidityLines = tableRows[1].findAll(el => el.className === 'v2-rel-validity-line').map(el => el.textContent)
  assert.deepEqual(row1ValidityLines, ['2026-01-01 起', '未设截止日期'])

  // 原始文档列保留来源数字与点击，且“看图谱”位于来源按钮下方
  const sourceCell0 = tableRows[0].findAll(el => el.className.includes('v2-cell-source'))[0]
  assert.ok(sourceCell0)
  const sourceBtns0 = sourceCell0.findAll(el => el.tagName === 'BUTTON')
  assert.deepEqual(sourceBtns0.map(b => b.textContent), ['2 份来源', '看图谱'])
  sourceBtns0[0].click()
  sourceBtns0[1].click()
  assert.deepEqual(openedCites, [['d0001-c1', 'd0002-c2']])
  assert.deepEqual(focused, [{ kind: 'relation', edgeId: 'edge-five-col-1' }])

  // 核实 style.css 为 5 列 minmax(0, ...) 网格，且关系列最宽、无截断
  const cssPath = fileURLToPath(new URL('../src/style.css', import.meta.url))
  const css = fs.readFileSync(cssPath, 'utf8')
  const gridMatch = /\.v2-table-relation\s+\.v2-table-row\s*\{[\s\S]*?grid-template-columns\s*:\s*([^;]+);/.exec(css)
  assert.ok(gridMatch, '应存在关系表 grid-template-columns 定义')
  const tracks = gridMatch[1].match(/minmax\(\s*0\s*,\s*[\d.]+fr\s*\)/g) ?? []
  assert.equal(tracks.length, 5, `关系表应为 5 列 minmax(0, Xfr)，实际：${gridMatch[1]}`)
  const weights = tracks.map(t => Number(/([\d.]+)fr/.exec(t)?.[1] ?? 0))
  assert.ok(weights[1] > weights[0] && weights[1] > weights[2], '关系列宽度权重应高于主体与对象列')
})
