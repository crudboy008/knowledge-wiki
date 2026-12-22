import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import ts from 'typescript'

const MODULE_CACHE = new Map()
const CLIENT_STUB_URL = `data:text/javascript;base64,${Buffer.from('export class ApiError extends Error {}\n', 'utf8').toString('base64')}`

async function transpileModuleToDataUrl(fileUrl) {
  const key = fileUrl.href
  if (MODULE_CACHE.has(key)) return MODULE_CACHE.get(key)

  const source = await readFile(fileUrl, 'utf8')
  const transpiled = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.ESNext,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText

  const importRe = /(from\s+)(['"])(\.[^'"]+)\2/g
  const replacements = new Map()
  for (const match of transpiled.matchAll(importRe)) {
    const spec = match[3]
    if (!spec || replacements.has(spec)) continue
    if (spec.includes('api/client')) {
      replacements.set(spec, CLIENT_STUB_URL)
    } else {
      const targetUrl = new URL(spec.endsWith('.ts') ? spec : `${spec}.ts`, fileUrl)
      replacements.set(spec, await transpileModuleToDataUrl(targetUrl))
    }
  }

  const rewritten = transpiled.replace(importRe, (_full, prefix, quote, spec) => {
    const resolved = replacements.get(spec) ?? spec
    return `${prefix}${quote}${resolved}${quote}`
  })

  const dataUrl = `data:text/javascript;base64,${Buffer.from(rewritten, 'utf8').toString('base64')}`
  MODULE_CACHE.set(key, dataUrl)
  return dataUrl
}

async function loadBuildMaterials() {
  const entryUrl = new URL('../src/build-materials.ts', import.meta.url)
  const dataUrl = await transpileModuleToDataUrl(entryUrl)
  return import(dataUrl)
}

class FakeTextNode {
  constructor(text) {
    this.nodeType = 3
    this.textContent = String(text)
    this.parentNode = null
  }
}

class FakeElement {
  constructor(tag) {
    this.nodeType = 1
    this.tagName = String(tag).toUpperCase()
    this.className = ''
    this.type = ''
    this.value = ''
    this.placeholder = ''
    this.disabled = false
    this.hidden = false
    this.open = false
    this.title = ''
    this.id = ''
    this.name = ''
    this.dataset = {}
    this.style = {}
    this.parentNode = null
    this.childNodes = []
    this._attrs = new Map()
    this._listeners = new Map()
    this.classList = {
      add: (...names) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean))
        for (const n of names) set.add(n)
        this.className = [...set].join(' ')
      },
      remove: (...names) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean))
        for (const n of names) set.delete(n)
        this.className = [...set].join(' ')
      },
      contains: (name) => this.className.split(/\s+/).includes(name),
      toggle: (name, force) => {
        const has = this.classList.contains(name)
        const next = force === undefined ? !has : Boolean(force)
        if (next) this.classList.add(name)
        else this.classList.remove(name)
        return next
      },
    }
  }

  get children() {
    return this.childNodes.filter((child) => child.nodeType === 1)
  }

  get textContent() {
    return this.childNodes.map((child) => child.textContent).join('')
  }

  set textContent(value) {
    this.childNodes = [new FakeTextNode(value ?? '')]
  }

  get innerText() {
    return this.textContent
  }

  set innerText(value) {
    this.textContent = value
  }

  get innerHTML() {
    return this.textContent
  }

  set innerHTML(value) {
    if (value === '') {
      this.childNodes = []
      return
    }
    throw new Error(`Unexpected non-empty innerHTML assignment: ${value}`)
  }

  append(...items) {
    for (const item of items) {
      if (item === null || item === undefined) continue
      const child = typeof item === 'string' || typeof item === 'number' ? new FakeTextNode(item) : item
      child.parentNode = this
      this.childNodes.push(child)
    }
  }

  appendChild(child) {
    this.append(child)
    return child
  }

  replaceChildren(...items) {
    this.childNodes = []
    this.append(...items)
  }

  removeChild(child) {
    const idx = this.childNodes.indexOf(child)
    if (idx >= 0) {
      this.childNodes.splice(idx, 1)
      child.parentNode = null
    }
    return child
  }

  remove() {
    if (this.parentNode) this.parentNode.removeChild(this)
  }

  setAttribute(name, value) {
    const str = String(value)
    this._attrs.set(name, str)
    if (name === 'style') {
      for (const decl of str.split(';')) {
        const [prop, val] = decl.split(':')
        if (prop && val !== undefined) {
          this.style[prop.trim()] = val.trim()
        }
      }
    }
  }

  getAttribute(name) {
    return this._attrs.has(name) ? this._attrs.get(name) : null
  }

  removeAttribute(name) {
    this._attrs.delete(name)
  }

  addEventListener(event, listener) {
    const list = this._listeners.get(event) ?? []
    list.push(listener)
    this._listeners.set(event, list)
  }

  dispatchEvent(event) {
    const evt = typeof event === 'string' ? { type: event } : event
    evt.target = this
    evt.currentTarget = this
    evt.preventDefault = evt.preventDefault ?? (() => {})
    for (const listener of this._listeners.get(evt.type) ?? []) {
      listener(evt)
    }
    return true
  }

  click() {
    this.dispatchEvent({ type: 'click' })
  }
}

function withFakeDom(fn) {
  const prevDocument = globalThis.document
  globalThis.document = {
    createElement: (tag) => new FakeElement(tag),
    createTextNode: (text) => new FakeTextNode(text),
  }
  try {
    return fn()
  } finally {
    if (prevDocument === undefined) delete globalThis.document
    else globalThis.document = prevDocument
  }
}

function findAll(root, predicate) {
  const out = []
  const walk = (el) => {
    if (!el || el.nodeType !== 1) return
    if (predicate(el)) out.push(el)
    for (const child of el.children) walk(child)
  }
  walk(root)
  return out
}

function hasClass(el, cls) {
  return el.className.split(/\s+/).includes(cls)
}

const SAMPLE_DOCS = [
  { doc_id: 'doc_9f8e7d6c5b4a', name: '惠民消费季常见问题解答' },
  { doc_id: 'doc_subsidy_2026', name: '补贴发放实施细则' },
]

test('02/07/08 指标页来源识别、标题去尾部引用、尚缺信息缺失子句优先与行引用严格核验', async () => {
  const { default: assert } = await import('node:assert/strict')
  const { buildIssueDisplayModels, resolveVerifiedPageLineCitation } = await loadBuildMaterials()
  const docs = [{ doc_id: 'd0011', name: '消费补贴实施细则.pdf' }]
  const models = buildIssueDisplayModels(
    [
      '当前材料不足 · Q-01 · 额度300元有依据吗？见 ［［metrics-d0011］］ · ［［metrics-d0011］］ 第12行记载举例300元；但原文未载发放期限及上限。',
      '当前材料不足 · Q-02 · 申领条件是否明确？见 [[metrics-d0011]] · [[metrics-d0011]] 第5行仅列举300元；但原文未载适用人群。',
      '已解决 · Q-03 · 补贴金额是多少？ · [[metrics-d0011]] 第8行明确补贴300元；但原文未载补充说明。',
      '当前材料不足 · Q-04 · 是否支持跨店？ · 现有条款记载满300元可用，暂需复核细则。',
      '当前材料不足 · Q-05 · 某指标有依据吗？见 [[metrics-d9999]] · [[metrics-d9999]] 第2行未说明。',
    ],
    docs,
  )

  assert.equal(models.length, 5)

  assert.equal(models[0].headline, '额度300元有依据吗？')
  assert.equal(models[0].detailLabel, '尚缺信息')
  assert.equal(models[0].detailText, '原文未载发放期限及上限。')
  assert.ok(models[0].raw.includes('［［metrics-d0011］］'))
  assert.ok(models[0].raw.includes('300元'))
  assert.equal(models[0].matchedDocs.length, 1)
  assert.equal(models[0].matchedDocs[0].doc_id, 'd0011')
  assert.equal(models[0].unmatchedRefs.length, 0)
  assert.equal(models[0].sources.length, 1)
  assert.equal(models[0].sources[0].matched, true)
  assert.ok(models[0].sources[0].label.includes('消费补贴实施细则'))
  assert.ok(models[0].sources[0].label.includes('指标页第12行'))
  assert.deepEqual(models[0].sources[0].pageRef, { pageId: 'metrics-d0011', docId: 'd0011', line: 12 })
  assert.equal(models[0].sources[0].label, '《消费补贴实施细则》 · 指标页第12行')
  {
    const { formatIssueDisplayText, formatCheckDisplayText } = await loadBuildMaterials()
    const synthDocs = [
      { doc_id: 'd0011', name: '消费补贴实施细则.pdf' },
      { doc_id: 'd0012', name: '消费补贴实施细则补充通知.pdf' },
    ]
    const synthDocMap = new Map(synthDocs.map((d) => [d.doc_id, { ...d, name: d.name.replace(/\.pdf$/i, '') }]))
    const synthPageMap = new Map([
      ['entity-sub', '消费补贴项目'],
      ['metrics-kpi', '核心口径·指标'],
    ])
    const formattedIssue = formatIssueDisplayText(
      '消费补贴项目 消费补贴实施细则·指标 核心口径·指标 消费补贴实施细则补充通知 消费补贴实施细则',
      '［［entity-sub］］ [[metrics-d0011]] [[metrics-kpi]] [[d0012]] [[d0011]]',
      synthDocMap,
      synthPageMap,
    )
    assert.equal(
      formattedIssue,
      '「消费补贴项目」 「消费补贴实施细则·指标」 「核心口径·指标」 《消费补贴实施细则补充通知》 《消费补贴实施细则》',
    )
    assert.equal(
      formatIssueDisplayText(formattedIssue, '［［entity-sub］］ [[metrics-d0011]] [[d0011]]', synthDocMap, synthPageMap),
      formattedIssue,
    )
    assert.equal(
      formatCheckDisplayText('已归档文件 消费补贴实施细则、消费补贴实施细则补充通知', synthDocs, []),
      '已归档文件 《消费补贴实施细则》、《消费补贴实施细则补充通知》',
    )
  }
  assert.equal(models[0].hasVerifiableQuote, false)

  assert.equal(models[1].headline, '申领条件是否明确？')
  assert.equal(models[1].detailText, '原文未载适用人群。')
  assert.deepEqual(models[1].sources[0].pageRef, { pageId: 'metrics-d0011', docId: 'd0011', line: 5 })

  assert.equal(models[2].detailLabel, '核查结论')
  assert.ok(models[2].detailText.includes('300元'))

  assert.equal(models[3].detailLabel, '尚缺信息')
  assert.ok(models[3].detailText.includes('300元'))

  assert.equal(models[4].matchedDocs.length, 0)
  assert.deepEqual(models[4].unmatchedRefs, ['metrics-d9999'])
  assert.equal(models[4].sources[0].matched, false)
  assert.equal(models[4].sources[0].pageRef, undefined)

  const ref = { pageId: 'metrics-d0011', docId: 'd0011', line: 3 }
  const okRes = resolveVerifiedPageLineCitation(ref, {
    page: { page_id: 'metrics-d0011' },
    markdown: '# 指标\n第2行说明\n- 举例300元 [d0011-c0002]',
    citations: ['d0011-c0002'],
  })
  assert.deepEqual(okRes, { ok: true, cid: 'd0011-c0002' })

  assert.equal(
    resolveVerifiedPageLineCitation(ref, {
      page: { page_id: 'metrics-d0099' },
      markdown: 'a\nb\n- [d0011-c0002]',
      citations: ['d0011-c0002'],
    }).ok,
    false,
  )
  assert.equal(
    resolveVerifiedPageLineCitation({ ...ref, line: 99 }, {
      page: { page_id: 'metrics-d0011' },
      markdown: 'a\nb\n- [d0011-c0002]',
      citations: ['d0011-c0002'],
    }).ok,
    false,
  )
  assert.equal(
    resolveVerifiedPageLineCitation(ref, {
      page: { page_id: 'metrics-d0011' },
      markdown: 'a\nb\n- [d0011-c0002] [d0011-c0003]',
      citations: ['d0011-c0002', 'd0011-c0003'],
    }).ok,
    false,
  )
  assert.equal(
    resolveVerifiedPageLineCitation(ref, {
      page: { page_id: 'metrics-d0011' },
      markdown: 'a\nb\n- [d0099-c0002]',
      citations: ['d0099-c0002'],
    }).ok,
    false,
  )
  assert.equal(
    resolveVerifiedPageLineCitation(ref, {
      page: { page_id: 'metrics-d0011' },
      markdown: 'a\nb\n- [d0011-c0002]',
      citations: ['d0011-c0001'],
    }).ok,
    false,
  )
  assert.equal(
    resolveVerifiedPageLineCitation(ref, {
      page: { page_id: 'metrics-d0011' },
      markdown: 'a\nb\n- [[d0011-c0002]]',
      citations: ['d0011-c0002'],
    }).ok,
    false,
  )
})

test('构建报告中文化覆盖知识页映射、资料名清洁、批次与检查结果并保留金额日期文号', async () => {
  const { default: assert } = await import('node:assert/strict')
  const { cleanDocName, localizeIssueText, formatCheckText, buildIssueDisplayModels } = await loadBuildMaterials()
  assert.equal(cleanDocName('20260410a1b2c3d4doc-惠民消费季常见问题解答.pdf.md'), '惠民消费季常见问题解答')
  assert.equal(cleanDocName('20260410a1b2c3d4-@bank_ops-policy_v1-实施细则.html.md'), '实施细则')
  assert.equal(cleanDocName('政策汇编.md.md'), '政策汇编')

  const docs = [
    { doc_id: 'd0001', name: '20260410a1b2c3d4doc-惠民消费季常见问题解答.pdf.md' },
  ]
  const pages = [
    { page_id: 'demo-policy', title: '惠民消费季政策总览' },
    { page_id: 'metrics-d0001', title: '指标（来源 d0001）' },
  ]
  const docById = new Map(docs.map((doc) => [doc.doc_id, doc]))
  const pageById = new Map(pages.map((page) => [page.page_id, page.title]))

  const localized = localizeIssueText(
    '［［demo-policy］］与［ ［metrics-d0001］ ］及[[demo-policy]]在batches/b0001引用d0001、d0001-c0001与[[unknown-slug]]，补贴500.00元（2026-04-01，沪商发〔2026〕12号）',
    docById,
    pageById,
  )
  assert.ok(localized.includes('惠民消费季政策总览'))
  assert.ok(localized.includes('惠民消费季常见问题解答·指标'))
  assert.ok(localized.includes('资料批次/第1批'))
  assert.ok(localized.includes('相关知识页'))
  assert.ok(localized.includes('500.00元'))
  assert.ok(localized.includes('2026-04-01'))
  assert.ok(localized.includes('沪商发〔2026〕12号'))
  assert.ok(!localized.includes('demo-policy'))
  assert.ok(!localized.includes('metrics-d0001'))
  assert.ok(!localized.includes('指标（来源 d0001）'))
  assert.ok(!localized.includes('d0001'))
  assert.ok(!localized.includes('batches'))
  assert.ok(!localized.includes('b0001'))
  assert.ok(!localized.includes('unknown-slug'))

  const checkText = formatCheckText(
    '归档校验 batches/b0001/20260410a1b2c3d4-@bank_ops-policy_v1-实施细则.html.md 与 20260410a1b2c3d4doc-补贴目录.pdf.md（金额500元，2026-04-01）',
    docs,
    pages,
  )
  assert.ok(checkText.includes('资料批次/第1批/实施细则'))
  assert.ok(checkText.includes('补贴目录'))
  assert.ok(checkText.includes('金额500元'))
  assert.ok(!checkText.includes('batches'))
  assert.ok(!checkText.includes('b0001'))
  assert.ok(!checkText.includes('.html.md'))
  assert.ok(!checkText.includes('.pdf.md'))

  const [display] = buildIssueDisplayModels(
    ['[待复核] ［［demo-policy］］与［ ［metrics-d0001］ ］在batches/b0001存在500.00元差异'],
    docs,
    pages,
  )
  const combined = `${display.headline} ${display.detailText}`
  assert.ok(combined.includes('惠民消费季政策总览'))
  assert.ok(combined.includes('惠民消费季常见问题解答·指标'))
  assert.ok(combined.includes('资料批次/第1批'))
  assert.ok(combined.includes('500.00元'))
  assert.ok(!combined.includes('demo-policy'))
  assert.ok(!combined.includes('指标（来源 d0001）'))
})

test('sanitizeIssueText 覆盖真实协议编号与双括号空格并保留业务金额日期', async () => {
  const { sanitizeIssueText } = await loadBuildMaterials()
  const mappedDocs = new Map([
    ['d0001', { doc_id: 'd0001', name: '惠民消费季常见问题解答' }],
  ])
  const rawProtocolText =
    '2026-12-22 起满200元减50元，3000元上限按15.5%结算，依据 d0001-c0009 与 d0001（b0001、f0001），参考 [[policy-test]] 与 [[ policy-test ]] 及 [[d0001-c0009]]'

  const withMapping = sanitizeIssueText(rawProtocolText, mappedDocs)
  assert.match(withMapping, /2026-12-22/)
  assert.match(withMapping, /200元/)
  assert.match(withMapping, /50元/)
  assert.match(withMapping, /3000元/)
  assert.match(withMapping, /15\.5%/)
  assert.match(withMapping, /惠民消费季常见问题解答/)
  assert.match(withMapping, /关联来源（待核）/)
  assert.doesNotMatch(withMapping, /d0001-c0009|d0001|c0009|b0001|f0001|policy-test|\[\[|\]\]/)
  assert.doesNotMatch(withMapping, /（、）/)

  const withoutMapping = sanitizeIssueText(rawProtocolText, new Map())
  assert.match(withoutMapping, /2026-12-22/)
  assert.match(withoutMapping, /200元/)
  assert.match(withoutMapping, /50元/)
  assert.match(withoutMapping, /3000元/)
  assert.match(withoutMapping, /15\.5%/)
  assert.match(withoutMapping, /关联来源（待核）/)
  assert.doesNotMatch(withoutMapping, /d0001-c0009|d0001|c0009|b0001|f0001|policy-test|\[\[|\]\]/)
  assert.doesNotMatch(withoutMapping, /（、）/)
})

test('未知来源与未知标识不误映射到已有文档并隐藏技术前缀', async () => {
  const { sanitizeIssueText } = await loadBuildMaterials()
  const mappedDocs = new Map([
    ['d0001', { doc_id: 'd0001', name: '惠民消费季常见问题解答' }],
  ])

  const unknownSourceText =
    '退货说明参考 sources/d0001-z9999.md 与 [[sources/d0001-z9999.md]] 及 [[d0001-z9999]]，满200元减50元'
  const unknownSourceSanitized = sanitizeIssueText(unknownSourceText, mappedDocs)
  assert.match(unknownSourceSanitized, /关联来源（待核）/)
  assert.match(unknownSourceSanitized, /200元/)
  assert.match(unknownSourceSanitized, /50元/)
  assert.doesNotMatch(unknownSourceSanitized, /惠民消费季常见问题解答/)
  assert.doesNotMatch(unknownSourceSanitized, /sources\/|d0001|z9999|\.md|\[\[|\]\]/)

  const unknownIdText =
    '2026-12-22 核对（doc_id=d0001.alt），补充 d0001.alt、d0001-z9999 与 source_id=d0001.alt，按15.5%结算'
  const unknownIdSanitized = sanitizeIssueText(unknownIdText, mappedDocs)
  assert.match(unknownIdSanitized, /2026-12-22/)
  assert.match(unknownIdSanitized, /15\.5%/)
  assert.doesNotMatch(unknownIdSanitized, /惠民消费季常见问题解答/)
  assert.doesNotMatch(unknownIdSanitized, /doc_id=|source_id=|d0001|\.alt|z9999/)

  const validRefText =
    '依据 sources/d0001.md 与 [[d0001-c0009]] 及 d0001-c0009，保留第36行'
  const validRefSanitized = sanitizeIssueText(validRefText, mappedDocs)
  assert.match(validRefSanitized, /惠民消费季常见问题解答/)
  assert.match(validRefSanitized, /第36行/)
  assert.doesNotMatch(validRefSanitized, /sources\/|d0001|c0009|\[\[|\]\]/)

  assert.strictEqual(sanitizeIssueText('费用明细 item=200元', mappedDocs), '费用明细 item=200元')
  const fieldAmountText =
    '费用明细 item=200元，折扣 item=15.5%，上限 claim=3000USD，日期 record=2026-12-22，另见 item=d0001.alt、doc_id=d0001.alt、source_id=d0001.alt 与 sources/d0001-z9999.md'
  const fieldAmountSanitized = sanitizeIssueText(fieldAmountText, mappedDocs)
  assert.match(fieldAmountSanitized, /费用明细 item=200元/)
  assert.match(fieldAmountSanitized, /item=15\.5%/)
  assert.match(fieldAmountSanitized, /claim=3000USD/)
  assert.match(fieldAmountSanitized, /record=2026-12-22/)
  assert.match(fieldAmountSanitized, /关联来源（待核）/)
  assert.doesNotMatch(fieldAmountSanitized, /惠民消费季常见问题解答/)
  assert.doesNotMatch(fieldAmountSanitized, /doc_id=|source_id=|item=d0001|d0001|\.alt|z9999|sources\//)
})

test('sanitizeIssueText 与 classifyUnmatchedRef 隐藏内部技术标记并保留业务数字', async () => {
  const { sanitizeIssueText, classifyUnmatchedRef } = await loadBuildMaterials()
  const docById = new Map(SAMPLE_DOCS.map((doc) => [doc.doc_id, doc]))

  const cleaned = sanitizeIssueText(
    '问题 8：2026-12-22 起满200元减50元，7天内退货按15.5%或3000元上限处理，参见 [[doc_9f8e7d6c5b4a]] 与 [[pages/concepts/refund.md]]（编号 Q-08，追踪 550e8400-e29b-41d4-a716-446655440000，run_id=run_a1b2c3d4，hash: 320d0dd93f470c835ff2da110a8720d33e4d570473c598412a70d696d7d768fc，专线400-800-1234）',
    docById,
  )

  assert.match(cleaned, /问题 8/)
  assert.match(cleaned, /2026-12-22/)
  assert.match(cleaned, /200元/)
  assert.match(cleaned, /50元/)
  assert.match(cleaned, /7天/)
  assert.match(cleaned, /15\.5%/)
  assert.match(cleaned, /3000元/)
  assert.match(cleaned, /400-800-1234/)
  assert.match(cleaned, /惠民消费季常见问题解答/)
  assert.match(cleaned, /关联知识页（标题待核）/)

  assert.doesNotMatch(cleaned, /\[\[|\]\]/)
  assert.doesNotMatch(cleaned, /pages\/concepts/)
  assert.doesNotMatch(cleaned, /doc_9f8e7d6c5b4a/)
  assert.doesNotMatch(cleaned, /Q-08/)
  assert.doesNotMatch(cleaned, /550e8400-e29b-41d4-a716-446655440000/)
  assert.doesNotMatch(cleaned, /run_a1b2c3d4/)
  assert.doesNotMatch(cleaned, /320d0dd93f470c83/)

  assert.equal(classifyUnmatchedRef('pages/refund-policy.md'), '关联知识页（标题待核）')
  assert.equal(classifyUnmatchedRef('entities/wang_wu'), '关联知识页（标题待核）')
  assert.equal(classifyUnmatchedRef('sources/doc_missing_99'), '关联来源（待核）')
  assert.equal(classifyUnmatchedRef('9f8e7d6c5b4a3210'), '关联来源（待核）')
})

test('buildIssueDisplayModels 输出第二版中文展示模型并禁止编造引证与人名', async () => {
  const { buildIssueDisplayModels } = await loadBuildMaterials()
  const models = buildIssueDisplayModels(
    [
      '当前材料不足 · Q-01 · 退货后，已使用的消费券能否再次领取？ · 现有资料只说明退货后补贴会被收回，未说明是否恢复领券资格。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '已解决 · ISSUE-02 · 补贴何时发放？ · 按第 36 行规则在次月15日前发放。 · 目标 [[sources/doc_subsidy_2026.md]]',
      '当前材料不足 · Q-03 · 跨区使用是否受限？ · 参考 [[entities/wang_wu]] 与 [[pages/region-rules.md]] 未见说明。',
      '待核查自由文本，无分栏且无来源引用',
    ],
    SAMPLE_DOCS,
  )

  assert.equal(models.length, 4)

  assert.equal(models[0].detailLabel, '尚缺信息')
  assert.equal(models[0].headline, '退货后，已使用的消费券能否再次领取？')
  assert.equal(models[0].detailText, '现有资料只说明退货后补贴会被收回，未说明是否恢复领券资格。')
  assert.deepEqual(models[0].sources, [{ label: '惠民消费季常见问题解答', matched: true }])
  assert.equal(models[0].hasVerifiableQuote, false)
  assert.match(models[0].evidenceNote, /未附带可核验的原文摘录/)

  assert.equal(models[1].detailLabel, '核查结论')
  assert.match(models[1].detailText, /第 36 行/)
  assert.match(models[1].detailText, /15日/)
  assert.deepEqual(models[1].sources, [{ label: '补贴发放实施细则', matched: true }])

  assert.doesNotMatch(models[2].detailText, /wang_wu/)
  assert.doesNotMatch(models[2].detailText, /region-rules/)
  assert.deepEqual(models[2].sources, [{ label: '关联知识页（标题待核）', matched: false }])

  assert.deepEqual(models[3].sources, [{ label: '来源待核', matched: false }])
  assert.match(models[3].detailText, /未按标准格式分栏/)
})

test('issuePanel 渲染第二版白底卡片、折叠核查细节、深层原文及纯文本安全', async () => {
  const { issuePanel } = await loadBuildMaterials()

  withFakeDom(() => {
    const items = [
      '当前材料不足 · Q-01 · 退货后，已使用的消费券能否再次领取？ · 现有资料只说明退货后补贴会被收回，未说明是否恢复领券资格。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '已解决 · Q-02 · <script>alert(1)</script> 消费券能否叠加？ · <img src=x onerror=alert(1)> 可与满100减20叠加。 · 目标 [[pages/overlap.md]]',
    ]
    const panel = issuePanel(items, SAMPLE_DOCS)
    const cards = findAll(panel, (el) => hasClass(el, 'issue-card'))
    assert.equal(cards.length, 2)

    const firstCard = cards[0]
    assert.match(firstCard.getAttribute('style') ?? '', /background:#fffefa/)

    const header = findAll(firstCard, (el) => hasClass(el, 'issue-header'))[0]
    const bodyRow = findAll(firstCard, (el) => hasClass(el, 'issue-resolution'))[0]
    const footer = findAll(firstCard, (el) => hasClass(el, 'issue-footer'))[0]
    assert.ok(header && bodyRow && footer)
    assert.match(header.getAttribute('style') ?? '', /flex-wrap:nowrap/)

    const defaultVisibleText = `${header.textContent} ${bodyRow.textContent} ${footer.textContent}`
    assert.match(defaultVisibleText, /当前材料不足/)
    assert.match(defaultVisibleText, /退货后，已使用的消费券能否再次领取？/)
    assert.match(defaultVisibleText, /尚缺信息/)
    assert.match(defaultVisibleText, /惠民消费季常见问题解答/)
    assert.match(defaultVisibleText, /展开原始记录/)
    assert.doesNotMatch(defaultVisibleText, /Q-01/)
    assert.doesNotMatch(defaultVisibleText, /doc_9f8e7d6c5b4a/)
    assert.doesNotMatch(defaultVisibleText, /\[\[|\]\]/)
    assert.equal(findAll(firstCard, (el) => el.tagName === 'A').length, 0)

    const inspectPanel = findAll(firstCard, (el) => hasClass(el, 'issue-inspect-panel'))[0]
    const toggleBtn = findAll(firstCard, (el) => hasClass(el, 'issue-inspect-toggle'))[0]
    const rawDetails = findAll(firstCard, (el) => hasClass(el, 'issue-raw-details'))[0]
    assert.ok(inspectPanel && toggleBtn && rawDetails)
    assert.equal(inspectPanel.hidden, true)
    assert.equal(toggleBtn.getAttribute('aria-expanded'), 'false')
    assert.equal(rawDetails.open, false)

    toggleBtn.click()
    assert.equal(inspectPanel.hidden, false)
    assert.equal(inspectPanel.style.display, 'block')
    assert.equal(toggleBtn.textContent, '收起原始记录')
    assert.equal(toggleBtn.getAttribute('aria-expanded'), 'true')
    assert.match(inspectPanel.textContent, /核查细节（无可靠原文摘录）/)
    assert.match(inspectPanel.textContent, /技术编号：Q-01/)
    assert.match(inspectPanel.textContent, /doc_9f8e7d6c5b4a/)
    assert.match(rawDetails.textContent, /查看原始记录全文/)
    assert.match(rawDetails.textContent, /目标 \[\[doc_9f8e7d6c5b4a\]\]/)

    toggleBtn.click()
    assert.equal(inspectPanel.hidden, true)
    assert.equal(inspectPanel.style.display, 'none')
    assert.equal(toggleBtn.textContent, '展开原始记录')

    assert.equal(findAll(panel, (el) => el.tagName === 'SCRIPT' || el.tagName === 'IMG').length, 0)
    const secondCard = cards[1]
    assert.match(secondCard.textContent, /<script>alert\(1\)<\/script>/)
    assert.match(secondCard.textContent, /关联知识页（标题待核）/)
  })
})

test('issuePanel 保持状态筛选、检索与每页 5 条分页能力', async () => {
  const { issuePanel } = await loadBuildMaterials()

  withFakeDom(() => {
    const items = [
      '当前材料不足 · Q-01 · 问题1？ · 说明1。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '当前材料不足 · Q-02 · 问题2？ · 说明2。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '当前材料不足 · Q-03 · 问题3？ · 说明3。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '当前材料不足 · Q-04 · 问题4？ · 说明4。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '当前材料不足 · Q-05 · 问题5？ · 说明5。 · 目标 [[doc_9f8e7d6c5b4a]]',
      '已解决 · Q-06 · 补贴到账周期？ · 次月15日前发放。 · 目标 [[doc_subsidy_2026]]',
    ]
    const panel = issuePanel(items, SAMPLE_DOCS)
    assert.equal(findAll(panel, (el) => hasClass(el, 'issue-card')).length, 5)

    const solvedBtn = findAll(panel, (el) => el.tagName === 'BUTTON' && el.textContent.includes('已解决'))[0]
    assert.ok(solvedBtn)
    solvedBtn.click()
    const solvedCards = findAll(panel, (el) => hasClass(el, 'issue-card'))
    assert.equal(solvedCards.length, 1)
    assert.match(solvedCards[0].textContent, /补贴到账周期？/)

    const allBtn = findAll(panel, (el) => el.tagName === 'BUTTON' && el.textContent.includes('全部'))[0]
    assert.ok(allBtn)
    allBtn.click()

    const searchInput = findAll(panel, (el) => el.tagName === 'INPUT')[0]
    assert.ok(searchInput)
    searchInput.value = '补贴发放实施细则'
    searchInput.dispatchEvent({ type: 'input' })
    const searchedCards = findAll(panel, (el) => hasClass(el, 'issue-card'))
    assert.equal(searchedCards.length, 1)
    assert.match(searchedCards[0].textContent, /补贴发放实施细则/)
  })
})
