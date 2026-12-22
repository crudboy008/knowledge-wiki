import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

function moduleUrl(path, replacements = {}) {
  let script = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
  for (const [from, to] of Object.entries(replacements)) script = script.replaceAll(`'${from}'`, JSON.stringify(to))
  return `data:text/javascript;base64,${Buffer.from(script).toString('base64')}`
}

const clientUrl = moduleUrl('../src/api/client.ts')
const domUrl = moduleUrl('../src/dom.ts', { './api/client': clientUrl })
const usageUrl = moduleUrl('../src/build-usage.ts', { './dom': domUrl })
const resumeUrl = moduleUrl('../src/build-resume.ts', { './build-usage': usageUrl, './dom': domUrl })
const { runOverview } = await import(resumeUrl)

class Element {
  children = []
  attributes = {}
  dataset = {}
  style = {}
  className = ''
  hidden = false

  constructor(tag) { this.tag = tag }
  get tagName() { return this.tag.toUpperCase() }
  append(...children) {
    for (const child of children) if (child instanceof Element) child.parentElement = this
    this.children.push(...children)
  }
  replaceChildren(...children) { this.children = []; this.append(...children) }
  setAttribute(name, value) { this.attributes[name] = String(value) }
  set textContent(value) { this.children = [String(value)] }
  get textContent() {
    return this.children.map(child => typeof child === 'string' ? child : child.textContent).join('')
  }
  get descendants() {
    return this.children.flatMap(child => child instanceof Element ? [child, ...child.descendants] : [])
  }
  querySelectorAll(selector) {
    return this.descendants.filter(el => selector.split(',').map(s => s.trim()).some(part => {
      if (part.startsWith('.')) return el.className.split(/\s+/).includes(part.slice(1))
      return el.tag === part
    }))
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null }
}

function setupDom(context) {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'document', {
    configurable: true,
    value: {
      createElement: tag => new Element(tag),
      createElementNS: (_, tag) => new Element(tag),
    },
  })
  context.after(() => {
    if (original) Object.defineProperty(globalThis, 'document', original)
    else delete globalThis.document
  })
}

const expectedLocal = iso => {
  const d = new Date(iso)
  const p2 = n => String(n).padStart(2, '0')
  const p4 = n => String(n).padStart(4, '0')
  return `${p4(d.getFullYear())}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`
}

const makeRun = (overrides = {}) => ({
  run_id: 'syn-run-1',
  status: 'ready',
  version_name: '合成版本',
  phase: null,
  created_at: '2026-04-01T08:00:00Z',
  finished_at: '2026-04-01T08:10:00Z',
  cancel_requested: false,
  unchecked: [],
  ...overrides,
})

const makeEvent = (seq, overrides = {}) => ({
  seq,
  run_id: 'syn-run-1',
  status: 'running',
  phase: null,
  agent: null,
  batch: null,
  doc_ids: [],
  message: '合成事件',
  tool: null,
  elapsed_ms: 100,
  at: '2026-04-01T08:05:09Z',
  ...overrides,
})

const stageText = (panel, key) => {
  const el = panel.querySelectorAll('.build-overview-stage').find(item => item.dataset.overviewStage === key)
  assert.ok(el, `missing stage ${key}`)
  return {
    el,
    tone: el.dataset.overviewTone,
    label: el.querySelector('.build-overview-stage-label').textContent,
    value: el.querySelector('.build-overview-stage-value').textContent,
  }
}

const metricList = panel => panel.querySelectorAll('.build-overview-metric').map(el => ({
  key: el.dataset.overviewMetric,
  text: el.textContent,
}))

const makeIssues = (resolved, insufficient, pending, extra = []) => [
  ...Array.from({ length: resolved }, (_, i) => `已解决 · q${i + 1} · 合成问题 ${i + 1}？ · 合成结论`),
  ...Array.from({ length: insufficient }, (_, i) => `当前材料不足 · q${resolved + i + 1} · 合成缺口 ${i + 1}？ · 缺少依据`),
  ...Array.from({ length: pending }, (_, i) => `未处理 · q${resolved + insufficient + i + 1} · 未入选问题 ${i + 1}？ · 未进入集中解疑的处理范围`),
  ...extra,
]

test('正常已发布全核查完整数据：展示四等分概览、本地时间与确认后的本轮解疑拆解', context => {
  setupDom(context)
  const lastAt = '2026-04-01T08:05:09Z'
  const detail = {
    run: makeRun({ finished_at: lastAt }),
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: ['b1', 'b2', 'b3'], depends_on: [] },
        { id: 's2', agent: 'resolver', task: '解疑', inputs: [], depends_on: ['s1'] },
        { id: 's3', agent: 'analyzer', task: '核查', inputs: ['b1', 'b2', 'b3'], depends_on: ['s2'] },
        { id: 's4', agent: 'organizer', task: '整理', inputs: [], depends_on: ['s3'] },
      ],
    },
    report: {
      expected: 12,
      covered: 12,
      unchecked: [],
      failures: [],
      issues: makeIssues(5, 5, 61),
      checks: [],
    },
    last_seq: 9,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded', at: '2026-04-01T08:01:00Z' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded', at: '2026-04-01T08:01:30Z' }),
      makeEvent(3, { phase: '提取', agent: 'extractor', batch: 'b3', attempt: 1, batch_state: 'succeeded', at: '2026-04-01T08:02:00Z' }),
      makeEvent(4, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 10/10 项，待查名额 0 项，未处理 61 项（全清单 71 项），未入选 61 项。', at: '2026-04-01T08:03:00Z' }),
      makeEvent(5, { phase: '核查', agent: 'analyzer', batch: 'b1', attempt: 1, batch_state: 'succeeded', at: '2026-04-01T08:03:30Z' }),
      makeEvent(6, { phase: '核查', agent: 'analyzer', batch: 'b2', attempt: 1, batch_state: 'succeeded', at: '2026-04-01T08:04:00Z' }),
      makeEvent(7, { phase: '核查', agent: 'analyzer', batch: 'b3', attempt: 1, batch_state: 'succeeded', at: '2026-04-01T08:04:30Z' }),
      makeEvent(8, { phase: '整理', agent: 'organizer', message: '全库整理完成', at: '2026-04-01T08:05:00Z' }),
      makeEvent(9, { status: 'ready', phase: null, message: '已发布', at: lastAt }),
    ],
  }

  const panel = runOverview(detail)
  assert.equal(panel.hidden, false)
  assert.equal(panel.querySelector('.build-overview-title').textContent, '执行概览')
  assert.equal(panel.querySelector('.build-overview-updated').textContent, `更新时间 ${expectedLocal(lastAt)}`)
  assert.doesNotMatch(panel.textContent, /2026-04-01T08:05:09Z/)
  assert.equal(panel.querySelectorAll('.row').length, 0)

  const extractor = stageText(panel, 'extractor')
  const resolver = stageText(panel, 'resolver')
  const analyzer = stageText(panel, 'analyzer')
  const organizer = stageText(panel, 'organizer')
  assert.deepEqual([extractor.label, extractor.value, extractor.tone], ['文档提取', '✓ 3/3 批', 'ok'])
  assert.deepEqual([resolver.label, resolver.value, resolver.tone], ['集中解疑', '✓ 10/10 项', 'ok'])
  assert.deepEqual([analyzer.label, analyzer.value, analyzer.tone], ['内容核查', '✓ 3/3 批', 'ok'])
  assert.deepEqual([organizer.label, organizer.value, organizer.tone], ['知识整理', '✓ 已完成', 'ok'])

  assert.equal(panel.querySelector('.build-overview-resolver-label').textContent, '本轮集中解疑')
  assert.deepEqual(metricList(panel), [
    { key: 'candidates', text: '候选疑问 71 项' },
    { key: 'resolved', text: '已解决 5 项' },
    { key: 'insufficient', text: '材料不足 5 项' },
    { key: 'unselected', text: '未入选 61 项' },
  ])
  assert.doesNotMatch(panel.textContent, /待查名额|未处理/)

  // plan.steps 仅有阶段步骤、inputs 为空时，仍以真实全核查匹配批次推导 3/3，不把 steps.length(4) 当批数
  const stageOnlyPlan = {
    ...detail,
    plan: {
      steps: detail.plan.steps.map(step => ({ ...step, inputs: [] })),
    },
  }
  const panelStageOnly = runOverview(stageOnlyPlan)
  assert.equal(stageText(panelStageOnly, 'extractor').value, '✓ 3/3 批')
  assert.equal(stageText(panelStageOnly, 'analyzer').value, '✓ 3/3 批')
})

test('不同总数全由真实数据推导，杜绝写死示例数字', context => {
  setupDom(context)
  const batchIds = ['b1', 'b2', 'b3', 'b4', 'b5']
  const detail = {
    run: makeRun({ run_id: 'syn-run-diff' }),
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: batchIds, depends_on: [] },
        { id: 's2', agent: 'analyzer', task: '核查', inputs: batchIds, depends_on: ['s1'] },
      ],
    },
    report: {
      expected: 20,
      covered: 20,
      unchecked: [],
      failures: [],
      issues: makeIssues(9, 3, 28),
      checks: [],
    },
    last_seq: 13,
    events: [
      ...batchIds.map((b, i) => makeEvent(i + 1, { phase: '提取', agent: 'extractor', batch: b, attempt: 1, batch_state: 'succeeded' })),
      makeEvent(6, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 12/12 项，待查名额 0 项，未处理 28 项（全清单 40 项）。' }),
      ...batchIds.map((b, i) => makeEvent(i + 7, { phase: '核查', agent: 'analyzer', batch: b, attempt: 1, batch_state: 'succeeded' })),
      makeEvent(12, { phase: '整理', agent: 'organizer', message: '整理完成' }),
      makeEvent(13, { status: 'ready', phase: null, message: '已发布' }),
    ],
  }

  const panel = runOverview(detail)
  assert.equal(stageText(panel, 'extractor').value, '✓ 5/5 批')
  assert.equal(stageText(panel, 'resolver').value, '✓ 12/12 项')
  assert.equal(stageText(panel, 'analyzer').value, '✓ 5/5 批')
  assert.equal(stageText(panel, 'organizer').value, '✓ 已完成')
  assert.deepEqual(metricList(panel), [
    { key: 'candidates', text: '候选疑问 40 项' },
    { key: 'resolved', text: '已解决 9 项' },
    { key: 'insufficient', text: '材料不足 3 项' },
    { key: 'unselected', text: '未入选 28 项' },
  ])
})

test('处理中动态展示待查名额与未处理，取最新 seq，不伪造已完且不把已查当已解决', context => {
  setupDom(context)
  const detail = {
    run: makeRun({ status: 'running', phase: '解疑', finished_at: null }),
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: ['b1', 'b2', 'b3'], depends_on: [] },
        { id: 's2', agent: 'resolver', task: '解疑', inputs: [], depends_on: ['s1'] },
      ],
    },
    report: null,
    last_seq: 5,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      // 故意乱序验证按最大 seq 选取解疑进度
      makeEvent(5, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 4/10 项，待查名额 6 项，未处理 67 项（全清单 71 项）。' }),
      makeEvent(3, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 1/10 项，待查名额 9 项，未处理 70 项（全清单 71 项）。' }),
    ],
  }

  const panel = runOverview(detail)
  assert.equal(panel.hidden, false)
  assert.equal(stageText(panel, 'extractor').value, '已完成 2/3 批')
  assert.equal(stageText(panel, 'resolver').value, '已查 4/10 项')
  assert.equal(stageText(panel, 'resolver').tone, 'active')
  assert.equal(stageText(panel, 'analyzer').value, '待开始')
  assert.equal(stageText(panel, 'organizer').value, '待开始')
  assert.doesNotMatch(panel.textContent, /✓|已解决|材料不足/)
  assert.deepEqual(metricList(panel), [
    { key: 'candidates', text: '候选疑问 71 项' },
    { key: 'checked', text: '已查 4/10 项' },
    { key: 'quota', text: '待查名额 6 项' },
    { key: 'pending', text: '未处理 67 项' },
  ])

  // 无计划分母时只显示已完成 N 批
  const unknownDenom = runOverview({ ...detail, plan: null })
  assert.equal(stageText(unknownDenom, 'extractor').value, '已完成 2 批')
})

test('旧版缺失、未核查与失败不误报 N/N 或已完成；全无有效概览证据保持隐藏', context => {
  setupDom(context)

  // 1. 完全空事件与无复用：保持隐藏
  const emptyPanel = runOverview({
    run: makeRun({ status: 'ready', unchecked: undefined }),
    documents: [],
    plan: null,
    report: null,
    last_seq: 0,
    events: [],
  })
  assert.equal(emptyPanel.hidden, true)
  assert.equal(emptyPanel.attributes.hidden, '')

  // 2. 旧版事件无 batch_state，仅有 report.issues：不拿 report.issues.length 冒充概览，保持隐藏
  const legacyPanel = runOverview({
    run: makeRun({ status: 'ready', unchecked: undefined }),
    documents: [],
    plan: null,
    report: { expected: 3, covered: 3, failures: [], issues: makeIssues(2, 1, 0), checks: [] },
    last_seq: 2,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', batch_state: undefined }),
      makeEvent(2, { status: 'ready', phase: null, message: '旧版发布' }),
    ],
  })
  assert.equal(legacyPanel.hidden, true)

  // 3. 已发布但含未核查片段：禁止误报 ✓ N/N 批
  const uncheckedPanel = runOverview({
    run: makeRun({
      status: 'ready',
      unchecked: [{ doc_id: 'd1', name: '资料.txt', batch_id: 'b3', fragment_id: 'f3', start: 1, end: 5 }],
    }),
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: ['b1', 'b2', 'b3'], depends_on: [] },
        { id: 's2', agent: 'analyzer', task: '核查', inputs: ['b1', 'b2', 'b3'], depends_on: ['s1'] },
      ],
    },
    report: { expected: 9, covered: 6, failures: [], issues: [], checks: [] },
    last_seq: 6,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(3, { phase: '提取', agent: 'extractor', batch: 'b3', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(4, { phase: '核查', agent: 'analyzer', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(5, { phase: '核查', agent: 'analyzer', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(6, { phase: '整理', agent: 'organizer', message: '部分核查发布' }),
    ],
  })
  assert.equal(stageText(uncheckedPanel, 'extractor').value, '已完成 3 批')
  assert.equal(stageText(uncheckedPanel, 'analyzer').value, '已完成 2/3 批')
  assert.equal(stageText(uncheckedPanel, 'analyzer').tone, 'warn')
  assert.doesNotMatch(stageText(uncheckedPanel, 'analyzer').value, /✓|2\/2/)

  // 4. 失败任务含整理事件：知识整理显示未完成，文档提取不显示 ✓ 2/2 批
  const failedPanel = runOverview({
    run: makeRun({ status: 'failed' }),
    documents: [],
    plan: null,
    report: null,
    last_seq: 3,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(3, { phase: '整理', agent: 'organizer', status: 'failed', message: '整理失败' }),
    ],
  })
  assert.equal(stageText(failedPanel, 'extractor').value, '已完成 2 批')
  assert.equal(stageText(failedPanel, 'organizer').value, '未完成')
  assert.doesNotMatch(failedPanel.textContent, /✓|2\/2/)

  // 5. 已发布但缺报告且无整理事件：不伪造 3/3 或知识整理已完成
  const missingReportPanel = runOverview({
    run: makeRun({ status: 'ready' }),
    documents: [],
    plan: null,
    report: null,
    last_seq: 2,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
    ],
  })
  assert.equal(stageText(missingReportPanel, 'extractor').value, '已完成 2 批')
  assert.equal(stageText(missingReportPanel, 'organizer').value, '未记录')
  assert.doesNotMatch(missingReportPanel.textContent, /✓|2\/2/)
})

test('续接复用保留复用语义，不误报 N/N，不与本段混算，也不混入继承 report.issues', context => {
  setupDom(context)
  const resumedFromResolver = runOverview({
    run: makeRun({ status: 'ready' }),
    resume_run_id: 'origin-1',
    resume_stage: 'resolver',
    reused_batches: 4,
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: ['b1', 'b2', 'b3', 'b4'], depends_on: [] },
        { id: 's2', agent: 'analyzer', task: '核查', inputs: ['b1', 'b2', 'b3', 'b4'], depends_on: ['s1'] },
      ],
    },
    report: {
      expected: 16,
      covered: 16,
      unchecked: [],
      failures: [],
      issues: makeIssues(5, 3, 12),
      checks: [],
    },
    last_seq: 6,
    events: [
      makeEvent(1, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 8/8 项，待查名额 0 项，未处理 12 项（全清单 20 项）。' }),
      makeEvent(2, { phase: '核查', agent: 'analyzer', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(3, { phase: '核查', agent: 'analyzer', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(4, { phase: '核查', agent: 'analyzer', batch: 'b3', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(5, { phase: '核查', agent: 'analyzer', batch: 'b4', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(6, { phase: '整理', agent: 'organizer', message: '整理完成' }),
    ],
  })
  assert.equal(stageText(resumedFromResolver, 'extractor').value, '复用 4 批')
  assert.equal(stageText(resumedFromResolver, 'extractor').tone, 'reused')
  assert.equal(stageText(resumedFromResolver, 'analyzer').value, '已完成 4 批')
  assert.equal(stageText(resumedFromResolver, 'organizer').value, '✓ 已完成')
  assert.doesNotMatch(resumedFromResolver.textContent, /4\/4/)
  assert.deepEqual(metricList(resumedFromResolver), [
    { key: 'candidates', text: '候选疑问 20 项' },
    { key: 'checked', text: '已查 8/8 项' },
    { key: 'unselected', text: '未入选 12 项' },
  ])

  // 续接数组复用与本段提取部分重叠时去重，且不被核查批次误删复用提取批
  const partialReuse = runOverview({
    run: makeRun({ status: 'running', phase: '核查', finished_at: null }),
    resume_run_id: 'origin-2',
    resume_stage: 'extractor',
    reused_batches: ['b1', 'b2'],
    documents: [],
    plan: null,
    report: null,
    last_seq: 4,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b3', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(3, { phase: '核查', agent: 'analyzer', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(4, { phase: '核查', agent: 'analyzer', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
    ],
  })
  assert.equal(stageText(partialReuse, 'extractor').value, '本段 2 批 · 复用 1 批')
  assert.match(partialReuse.textContent, /复用批次与本段已完成批次分开统计/)
})

test('防重复统计：同批次多次成功与失败/启动事件严格去重，plan.steps 不作批数', context => {
  setupDom(context)
  const panel = runOverview({
    run: makeRun({ status: 'incomplete' }),
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: [], depends_on: [] },
        { id: 's2', agent: 'resolver', task: '解疑', inputs: [], depends_on: ['s1'] },
        { id: 's3', agent: 'analyzer', task: '核查', inputs: [], depends_on: ['s2'] },
        { id: 's4', agent: 'organizer', task: '整理', inputs: [], depends_on: ['s3'] },
      ],
    },
    report: null,
    last_seq: 7,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'started' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'failed' }),
      makeEvent(3, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 2, batch_state: 'succeeded' }),
      makeEvent(4, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 2, batch_state: 'succeeded' }),
      makeEvent(5, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(6, { phase: '提取', agent: 'extractor', batch: 'b3', attempt: 1, batch_state: 'interrupted' }),
      makeEvent(7, { phase: '提取', agent: 'extractor', batch: 'b4', attempt: 1, batch_state: undefined }),
    ],
  })
  assert.equal(stageText(panel, 'extractor').value, '已完成 2 批')
  assert.equal(stageText(panel, 'extractor').tone, 'warn')
  assert.doesNotMatch(stageText(panel, 'extractor').value, /2\/4|2\/2|✓/)
})

test('report.issues 口径冲突、含核查新增/额外未处理、追加继承或缺依据时退回已查汇总且禁补零', context => {
  setupDom(context)
  const baseDetail = (issues, runPatch = {}, reportPatch = {}) => ({
    run: makeRun({ status: 'ready', ...runPatch }),
    documents: [],
    plan: { steps: [{ id: 's1', agent: 'extractor', task: '提取', inputs: ['b1'], depends_on: [] }] },
    report: {
      expected: 4,
      covered: 4,
      unchecked: [],
      failures: [],
      issues,
      checks: [],
      ...reportPatch,
    },
    last_seq: 3,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 10/10 项，待查名额 0 项，未处理 61 项（全清单 71 项）。' }),
      makeEvent(3, { phase: '整理', agent: 'organizer', message: '整理完成' }),
    ],
  })

  const cases = [
    ['含核查新增行', baseDetail(makeIssues(5, 5, 61, ['核查新增 · q72 · 核查发现的新问题？ · 待确认']))],
    ['含额外未处理行导致总数超出', baseDetail(makeIssues(5, 5, 63))],
    ['已解决与材料不足合计不等于已查数', baseDetail(makeIssues(4, 5, 61))],
    ['report.issues 为空不补零', baseDetail([])],
    ['追加继承操作不混入', baseDetail(makeIssues(5, 5, 61), { operation: 'append' })],
  ]

  for (const [label, detail] of cases) {
    const panel = runOverview(detail)
    assert.deepEqual(
      metricList(panel),
      [
        { key: 'candidates', text: '候选疑问 71 项' },
        { key: 'checked', text: '已查 10/10 项' },
        { key: 'unselected', text: '未入选 61 项' },
      ],
      label,
    )
    assert.doesNotMatch(panel.textContent, /已解决|材料不足/, label)
  }
})

test('时间格式化按本机本地时间显示，按最大 seq 取值，非法时间不展示也不漏 ISO 原文', context => {
  setupDom(context)
  const earlier = '2026-04-01T08:00:00Z'
  const later = '2026-04-01T09:15:26.987Z'
  const panelOrdered = runOverview({
    run: makeRun({ finished_at: earlier }),
    documents: [],
    plan: null,
    report: null,
    last_seq: 3,
    events: [
      makeEvent(3, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded', at: later }),
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded', at: earlier }),
    ],
  })
  assert.equal(panelOrdered.querySelector('.build-overview-updated').textContent, `更新时间 ${expectedLocal(later)}`)
  assert.doesNotMatch(panelOrdered.textContent, /T09:15|Z/)

  // 非法时间与空 finished_at：不展示更新时间，也不回显非法原文
  for (const badAt of ['not-a-date', '2026-02-30T10:00:00Z', '2026-13-01T00:00:00Z', '12345']) {
    const badPanel = runOverview({
      run: makeRun({ finished_at: 'also-invalid' }),
      documents: [],
      plan: null,
      report: null,
      last_seq: 1,
      events: [
        makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded', at: badAt }),
      ],
    })
    assert.equal(badPanel.querySelector('.build-overview-updated'), null, badAt)
    assert.doesNotMatch(badPanel.textContent, /更新时间|not-a-date|also-invalid|2026-02-30|2026-13-01/, badAt)
  }

  // 事件时间为空时回退至合法 finished_at
  const fallbackAt = '2026-04-01T10:20:30+08:00'
  const fallbackPanel = runOverview({
    run: makeRun({ finished_at: fallbackAt }),
    documents: [],
    plan: null,
    report: null,
    last_seq: 1,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded', at: '' }),
    ],
  })
  assert.equal(fallbackPanel.querySelector('.build-overview-updated').textContent, `更新时间 ${expectedLocal(fallbackAt)}`)
  assert.doesNotMatch(fallbackPanel.textContent, /\+08:00|T10:20/)
})

test('report.checks 权威解疑摘要优先解析：含核查新增与 resolver 续接均展示已解决/材料不足，全复用提取不产生重复歧义', context => {
  setupDom(context)
  const mixedIssues = makeIssues(2, 1, 6, [
    '核查新增 · q10 · 核查阶段新增疑问甲？ · 待确认',
    '核查新增 · q11 · 核查阶段新增疑问乙？ · 待确认',
  ])
  const authChecks = [
    '成功核查 3 个批次',
    '集中解疑完成时已解决 2 项、材料不足 1 项、未处理 4 项',
  ]
  const baseEvents = [
    makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
    makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
    makeEvent(3, { phase: '提取', agent: 'extractor', batch: 'b3', attempt: 1, batch_state: 'succeeded' }),
    makeEvent(4, { phase: '解疑', agent: 'resolver', message: '解疑进度：已查 3/3 项，待查名额 0 项，未处理 4 项（全清单 7 项），未入选 4 项。' }),
    makeEvent(5, { phase: '核查', agent: 'analyzer', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
    makeEvent(6, { phase: '核查', agent: 'analyzer', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
    makeEvent(7, { phase: '核查', agent: 'analyzer', batch: 'b3', attempt: 1, batch_state: 'succeeded' }),
    makeEvent(8, { phase: '整理', agent: 'organizer', message: '整理完成' }),
    makeEvent(9, { status: 'ready', phase: null, message: '已发布' }),
  ]

  // 1. 非续接：report.issues 含核查新增及额外未处理行，仍以权威 checks 行展示真实拆解
  const normalPanel = runOverview({
    run: makeRun({ status: 'ready' }),
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: ['b1', 'b2', 'b3'], depends_on: [] },
        { id: 's2', agent: 'analyzer', task: '核查', inputs: ['b1', 'b2', 'b3'], depends_on: ['s1'] },
      ],
    },
    report: {
      expected: 9,
      covered: 9,
      unchecked: [],
      failures: [],
      issues: mixedIssues,
      checks: authChecks,
    },
    last_seq: baseEvents.length,
    events: baseEvents,
  })
  assert.deepEqual(metricList(normalPanel), [
    { key: 'candidates', text: '候选疑问 7 项' },
    { key: 'resolved', text: '已解决 2 项' },
    { key: 'insufficient', text: '材料不足 1 项' },
    { key: 'unselected', text: '未入选 4 项' },
  ])

  // 2. resume_stage === 'resolver' 且全复用提取批再次产生提取成功事件：
  //    展示已解决/材料不足，文档提取直接显示“复用 3 批”且不显示分开统计提示行
  const resumedPanel = runOverview({
    run: makeRun({ status: 'ready' }),
    resume_run_id: 'origin-resolver',
    resume_stage: 'resolver',
    reused_batches: 3,
    documents: [],
    plan: {
      steps: [
        { id: 's1', agent: 'extractor', task: '提取', inputs: ['b1', 'b2', 'b3'], depends_on: [] },
        { id: 's2', agent: 'analyzer', task: '核查', inputs: ['b1', 'b2', 'b3'], depends_on: ['s1'] },
      ],
    },
    report: {
      expected: 9,
      covered: 9,
      unchecked: [],
      failures: [],
      issues: mixedIssues,
      checks: authChecks,
    },
    last_seq: baseEvents.length,
    events: baseEvents,
  })
  assert.equal(stageText(resumedPanel, 'extractor').value, '复用 3 批')
  assert.equal(stageText(resumedPanel, 'extractor').tone, 'reused')
  assert.doesNotMatch(resumedPanel.textContent, /本段\s*3\s*批|复用批次与本段已完成批次分开统计/)
  assert.equal(resumedPanel.querySelector('.build-overview-note'), null)
  assert.deepEqual(metricList(resumedPanel), [
    { key: 'candidates', text: '候选疑问 7 项' },
    { key: 'resolved', text: '已解决 2 项' },
    { key: 'insufficient', text: '材料不足 1 项' },
    { key: 'unselected', text: '未入选 4 项' },
  ])

  // 3. 其他复用场景（extractor 续接或复用数与本段提取去重数不等）仍保留分开统计语义
  const extractorResumePanel = runOverview({
    run: makeRun({ status: 'ready' }),
    resume_run_id: 'origin-extractor',
    resume_stage: 'extractor',
    reused_batches: 2,
    documents: [],
    plan: null,
    report: null,
    last_seq: 2,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b3', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b4', attempt: 1, batch_state: 'succeeded' }),
    ],
  })
  assert.equal(stageText(extractorResumePanel, 'extractor').value, '本段 2 批 · 复用 2 批')
  assert.match(extractorResumePanel.textContent, /复用批次与本段已完成批次分开统计/)

  const resolverPartialCountMismatch = runOverview({
    run: makeRun({ status: 'ready' }),
    resume_run_id: 'origin-resolver-diff',
    resume_stage: 'resolver',
    reused_batches: 3,
    documents: [],
    plan: null,
    report: null,
    last_seq: 2,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '提取', agent: 'extractor', batch: 'b2', attempt: 1, batch_state: 'succeeded' }),
    ],
  })
  assert.equal(stageText(resolverPartialCountMismatch, 'extractor').value, '本段 2 批 · 复用 3 批')
  assert.match(resolverPartialCountMismatch.textContent, /复用批次与本段已完成批次分开统计/)
})

test('report.checks 出现多行矛盾或与解疑进度冲突时不臆测，退回已查汇总', context => {
  setupDom(context)
  const makeCase = (checks, progressMsg = '解疑进度：已查 3/3 项，待查名额 0 项，未处理 4 项（全清单 7 项），未入选 4 项。') => ({
    run: makeRun({ status: 'ready' }),
    documents: [],
    plan: { steps: [{ id: 's1', agent: 'extractor', task: '提取', inputs: ['b1'], depends_on: [] }] },
    report: {
      expected: 3,
      covered: 3,
      unchecked: [],
      failures: [],
      issues: makeIssues(2, 1, 4),
      checks,
    },
    last_seq: 3,
    events: [
      makeEvent(1, { phase: '提取', agent: 'extractor', batch: 'b1', attempt: 1, batch_state: 'succeeded' }),
      makeEvent(2, { phase: '解疑', agent: 'resolver', message: progressMsg }),
      makeEvent(3, { phase: '整理', agent: 'organizer', message: '整理完成' }),
    ],
  })

  const conflictCases = [
    ['多条 checks 数值矛盾', makeCase([
      '集中解疑完成时已解决 2 项、材料不足 1 项、未处理 4 项',
      '集中解疑完成时已解决 1 项、材料不足 2 项、未处理 4 项',
    ])],
    ['已解决+材料不足 不等于已查数', makeCase([
      '集中解疑完成时已解决 2 项、材料不足 2 项、未处理 4 项',
    ])],
    ['未处理数不等于 progress.pending', makeCase([
      '集中解疑完成时已解决 2 项、材料不足 1 项、未处理 5 项',
    ])],
    ['未处理数与事件未入选不一致', makeCase(
      ['集中解疑完成时已解决 2 项、材料不足 1 项、未处理 4 项'],
      '解疑进度：已查 3/3 项，待查名额 0 项，未处理 4 项（全清单 7 项），未入选 3 项。',
    )],
    ['合计不等于候选总数', makeCase(
      ['集中解疑完成时已解决 2 项、材料不足 1 项、未处理 4 项'],
      '解疑进度：已查 3/3 项，待查名额 0 项，未处理 4 项（全清单 9 项）。',
    )],
  ]

  for (const [label, detail] of conflictCases) {
    const panel = runOverview(detail)
    assert.doesNotMatch(panel.textContent, /已解决|材料不足/, label)
    assert.match(panel.textContent, /已查 3\/3 项/, label)
  }
})

test('样式局部限定且未给 build-resume.ts 新增运行时导入依赖', () => {
  const css = readFileSync(new URL('../src/build-progress.css', import.meta.url), 'utf8')
  assert.match(css, /\.build-overview-stages\s*\{[^}]*grid-template-columns:\s*repeat\(4,\s*minmax\(0,\s*1fr\)\)/)
  assert.match(css, /\.build-overview-metrics\s*\{[^}]*display:\s*flex/)
  const metricsRule = css.match(/\.build-overview-metrics\s*\{[^}]*\}/)?.[0] ?? ''
  assert.doesNotMatch(metricsRule, /justify-content:\s*space-between/)

  const tsSource = readFileSync(new URL('../src/build-resume.ts', import.meta.url), 'utf8')
  const runtimeImports = tsSource
    .split(/\r?\n/)
    .filter(line => /^\s*import\s+(?!type\b)/.test(line))
  assert.deepEqual(runtimeImports, [
    "import { durationText } from './build-usage'",
    "import { button, node } from './dom'",
  ])
})
