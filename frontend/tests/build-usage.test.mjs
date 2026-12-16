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
const { api } = await import(clientUrl)
const { isBuildUsage, summarizeBuildUsage, budgetRatio, modelUsagePanel } = await import(usageUrl)
const { Builds } = await import(moduleUrl('../src/builds.ts', {
  './api/client': clientUrl,
  './api/stream': moduleUrl('../src/api/stream.ts', { './client': clientUrl }),
  './build-progress': moduleUrl('../src/build-progress.ts', { './dom': domUrl }),
  './build-usage': usageUrl,
  './dom': domUrl,
  './model-route': moduleUrl('../src/model-route.ts'),
  './unchecked': moduleUrl('../src/unchecked.ts', { './dom': domUrl }),
}))

const samples = JSON.parse(readFileSync(new URL('../../docs/04-契约样例.json', import.meta.url), 'utf8'))
const partial = samples.build_usage_partial.payload.usage
const complete = samples.build_usage_complete.payload
const cumulative = {
  ...partial,
  request_limit: null,
  token_limit: null,
  cost_limit_micro_cny: 20_000_000,
  cost_used_micro_cny: 1_234_567,
  cost_reserved_micro_cny: 2_000_001,
}

test('只接收五个各不重复的角色及有效预算，允许缺报和真实零值', () => {
  assert.equal(isBuildUsage(structuredClone(partial)), true)
  assert.equal(isBuildUsage({ ...partial, roles: [...partial.roles].reverse() }), true)
  assert.equal(isBuildUsage({ ...partial, roles: [partial.roles[1], ...partial.roles.slice(1)] }), false)
  assert.equal(isBuildUsage({ ...partial, roles: partial.roles.slice(1) }), false)
  for (const patch of [{ agent: 'query' }, { reported_requests: 2 }, { requests: 0.5 },
    { estimated_tokens: -1 }, { output_tokens: null }, { reasoning_tokens: '7' }]) {
    assert.equal(isBuildUsage({ ...partial, roles: [{ ...partial.roles[0], ...patch }, ...partial.roles.slice(1)] }), false)
  }
  for (const patch of [{ request_limit: 0 }, { time_limit_ms: NaN }, { token_limit: '320000' }, { elapsed_ms: -1 }]) {
    assert.equal(isBuildUsage({ ...partial, ...patch }), false)
  }
  assert.equal(isBuildUsage(null), false)
  const zero = { ...partial.roles[0], input_tokens: 0, output_tokens: 0, reasoning_tokens: 0 }
  assert.equal(isBuildUsage({ ...partial, roles: [zero, ...partial.roles.slice(1)] }), true)
})

test('接受取消次数和词元上限的新快照，累计预算字段一起校验', () => {
  assert.equal(isBuildUsage(cumulative), true)
  assert.equal(isBuildUsage({ ...cumulative, cost_used_micro_cny: 0, cost_reserved_micro_cny: 0 }), true)
  assert.equal(isBuildUsage({ ...partial, cost_limit_micro_cny: null,
    cost_used_micro_cny: null, cost_reserved_micro_cny: null }), true)
  for (const patch of [
    { time_limit_ms: null }, { token_limit: 0 }, { request_limit: undefined },
    { cost_limit_micro_cny: 0 }, { cost_used_micro_cny: -1 }, { cost_reserved_micro_cny: 1.5 },
    { cost_limit_micro_cny: '20000000' }, { cost_used_micro_cny: Number.MAX_SAFE_INTEGER + 1 },
    { cost_limit_micro_cny: null }, { cost_used_micro_cny: undefined },
  ]) {
    assert.equal(isBuildUsage({ ...cumulative, ...patch }), false)
  }
})

test('分别汇总网关回执和本地预算，推理不重复计入且缺报时不合计推理', () => {
  assert.deepEqual(summarizeBuildUsage(partial), {
    roleTotal: { requests: 2, reported_requests: 1, input_tokens: 301, output_tokens: 19,
      reasoning_tokens: null, estimated_tokens: 4096, elapsed_ms: 11250 },
    reported: 320, budgetTokens: 4416,
  })
  assert.deepEqual(summarizeBuildUsage(complete), {
    roleTotal: { requests: 26, reported_requests: 26, input_tokens: 134200, output_tokens: 31800,
      reasoning_tokens: 18800, estimated_tokens: 0, elapsed_ms: 133400 },
    reported: 166000, budgetTokens: 166000,
  })
  const zeroReceipt = { ...partial.roles[0], input_tokens: 0, output_tokens: 0, reasoning_tokens: 0 }
  const known = { ...partial, roles: [zeroReceipt, ...partial.roles.slice(1).map(role => ({
    ...partial.roles[2], agent: role.agent,
  }))] }
  assert.equal(summarizeBuildUsage(known).reported, 0)
  assert.equal(summarizeBuildUsage(known).roleTotal.reasoning_tokens, 0)
  const noReceipt = { ...known, roles: known.roles.map(role => ({
    ...role, reported_requests: 0, input_tokens: null, output_tokens: null, reasoning_tokens: null,
  })) }
  assert.equal(summarizeBuildUsage(noReceipt).reported, null)
  assert.equal(summarizeBuildUsage(noReceipt).roleTotal.reasoning_tokens, null)
})

test('预算只限制条宽，超额数值显示实际比例', () => {
  assert.deepEqual(budgetRatio(0, 48), { text: '0%', bar: 0, exceeded: false })
  assert.deepEqual(budgetRatio(12, 48), { text: '25%', bar: 25, exceeded: false })
  assert.deepEqual(budgetRatio(48, 48), { text: '100%', bar: 100, exceeded: false })
  assert.deepEqual(budgetRatio(60, 48), { text: '125%', bar: 100, exceeded: true })
  assert.match(budgetRatio(320001, 320000).text, /^100\.0003.*%$/)
})

class Element {
  children = []
  attributes = {}
  callbacks = {}
  dataset = {}
  style = {}

  constructor(tag) { this.tag = tag }
  append(...children) { this.children.push(...children) }
  prepend(...children) { this.children.unshift(...children) }
  replaceChildren(...children) { this.children = children }
  setAttribute(name, value) { this.attributes[name] = value }
  addEventListener(name, callback) { this.callbacks[name] = callback }
  focus() { globalThis.document.activeElement = this }
  get textContent() { return this.children.map(child => typeof child === 'string' ? child : child.textContent).join('') }
  get descendants() {
    return this.children.flatMap(child => child instanceof Element ? [child, ...child.descendants] : [])
  }
  querySelectorAll(selector) {
    return this.descendants.filter(element => selector.split(', ').some(part => {
      if (part.startsWith('.')) {
        const [className, mode] = part.slice(1).split(':')
        return element.className?.split(' ').includes(className) && (!mode || document.activeElement === element)
      }
      const [tag, scope] = part.split('[scope=')
      return element.tag === tag && (!scope || element.scope === scope.slice(1, -2))
    }))
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null }
}

function browser(context, desktop = true) {
  const connections = []
  const timers = new Map()
  let nextTimer = 0
  class EventSource {
    static CLOSED = 2
    readyState = 1

    constructor(url) { this.url = url; connections.push(this) }
    close() { this.readyState = EventSource.CLOSED }
    emit(event) { this.onmessage({ lastEventId: String(event.seq), data: JSON.stringify(event) }) }
  }
  const globals = {
    EventSource, navigator: { onLine: true },
    document: { createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag) },
    window: {
      matchMedia: () => ({ matches: desktop }),
      setTimeout: callback => { timers.set(++nextTimer, callback); return nextTimer },
      clearTimeout: id => { timers.delete(id) },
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
  return { connections, async timer() {
    const [id, callback] = timers.entries().next().value
    timers.delete(id)
    callback()
    await settled()
  } }
}

const find = (root, filter) => root.descendants.find(filter)
const settled = () => new Promise(resolve => setImmediate(resolve))
const run = (id, status) => ({ ...samples.build_accepted.payload, run_id: id, status })
const legacyEvent = (run_id, seq, patch = {}) => ({
  ...samples.build_usage_partial.payload, run_id, seq, agent: null, batch: null,
  attempt: undefined, batch_state: undefined, ...patch,
})
const eventSnapshot = (id, last, status) => Array.from({ length: last }, (_, index) =>
  legacyEvent(id, index + 1, index + 1 === last && status !== 'running' ? { status, phase: null } : {}))

test('构建记录仅提示部分核查的已发布版本，构建详情可显示报告中的实际范围', async context => {
  browser(context)
  const unchecked = [
    { doc_id: 'd1', name: '合成公告.txt', batch_id: 'b2', fragment_id: 'f2', start: 14, end: 18 },
    { doc_id: 'd2', name: '合成公告.txt', batch_id: 'b3', fragment_id: 'f3', start: 24, end: 24 },
  ]
  const runs = [
    { ...run('partial', 'ready'), unchecked },
    { ...run('full', 'ready'), unchecked: [] },
    run('old', 'ready'),
    run('report-only', 'ready'),
    run('failed', 'failed'),
    run('failed-after-audit', 'failed'),
  ]
  const target = new Element('main')
  const dialog = { show: context.mock.fn() }
  const view = new Builds({ runs: () => runs, refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, dialog)
  context.mock.method(api, 'run', async id => ({
    run: runs.find(item => item.run_id === id), documents: [], plan: null,
    report: { covered: 1, expected: 3, checks: [], issues: [], failures: [],
      unchecked: ['full', 'report-only', 'failed-after-audit'].includes(id) ? unchecked : undefined },
    last_seq: 0, events: [],
  }))
  const label = '部分资料未核查'

  view.mount(target, null)
  const rows = target.querySelectorAll('.line')
  assert.ok(rows[0].textContent.includes('已发布'))
  assert.deepEqual(rows.map(row => row.textContent.includes(label)), [true, false, false, false, false, false])

  view.mount(target, 'partial')
  await settled()
  const notice = target.querySelector('.unchecked-notice')
  assert.ok(notice.textContent.includes(label))
  assert.ok(target.textContent.includes('查看新版本'))
  const action = notice.querySelector('button')
  assert.equal(action.textContent, '查看未核查片段')
  assert.equal(action.attributes['aria-haspopup'], 'dialog')
  action.callbacks.click()
  const [title, body] = dialog.show.mock.calls[0].arguments
  assert.equal(title, label)
  assert.deepEqual(body.querySelector('.unchecked-list').children.map(item => item.textContent), [
    '合成公告.txt批次 b2 · 片段 f2 · 中文第 14–18 行 · 资料编号 d1',
    '合成公告.txt批次 b3 · 片段 f3 · 中文第 24 行 · 资料编号 d2',
  ])

  for (const [id, visible, canOpenVersion] of [
    ['report-only', true, true], ['full', false, true], ['failed-after-audit', true, false],
    ['old', false, true], ['failed', false, false],
  ]) {
    view.mount(target, id)
    await settled()
    assert.equal(Boolean(target.querySelector('.unchecked-notice')), visible)
    assert.equal(target.textContent.includes('查看新版本'), canOpenVersion)
  }
})

test('构建外发提示采用页面配置，缺少密钥时选材仍可读且提交被拦截', async context => {
  browser(context)
  const sample = { sample_id: 'trial', name: '合成案例', documents: [{ name: '合成公告' }] }
  context.mock.method(api, 'samples', async () => [sample])
  const builds = context.mock.method(api, 'build', async () => run('new', 'queued'))
  const host = { runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }
  let form
  const dialog = { show: (_, content) => { form = content; form.isConnected = true }, close() {} }

  const destination = 'DeepSeek 官方 API · DeepSeek V4.1 Flash'
  const magpieUnavailable = 'Magpie 或 OpenCode Go 暂不可用。已有知识可阅读。'
  for (const [route, ready, unavailable, wording] of [
    [destination, 'true', undefined, destination],
    [destination, 'false', undefined, '填写本机 .env 后重启服务。已有知识可阅读。'],
    ['Magpie → OpenCode Go', 'false', magpieUnavailable, magpieUnavailable],
    [undefined, undefined, undefined, '当前配置的模型服务'],
  ]) {
    const metadata = {
      'meta[name="wiki-model-route"]': route,
      'meta[name="wiki-model-ready"]': ready,
      'meta[name="wiki-model-unavailable"]': unavailable,
    }
    document.querySelector = selector => {
      const content = metadata[selector]
      return content ? { content } : null
    }
    new Builds(host, dialog).choose()
    await settled()
    assert.ok(form.textContent.includes(wording))
    const selection = form.querySelector('select')
    selection.value = sample.sample_id
    selection.callbacks.change()
    assert.ok(form.textContent.includes('合成公告'))
    const confirm = find(form, element => element.type === 'checkbox')
    const submit = find(form, element => element.type === 'submit')
    assert.equal(Boolean(confirm.disabled), ready === 'false')
    assert.equal(submit.disabled, true)
    confirm.checked = true
    confirm.callbacks.change()
    assert.equal(submit.disabled, ready === 'false')
    const count = builds.mock.callCount()
    await form.callbacks.submit({ preventDefault() {} })
    assert.equal(builds.mock.callCount(), count + (ready === 'false' ? 0 : 1))
  }
})

test('构建面板提示未开始、历史无记录和损坏数据，部分回执及真实零值保留原义', context => {
  browser(context)
  assert.match(modelUsagePanel(run('a', 'queued'), undefined, false, () => {}).textContent, /正在排队/)
  assert.match(modelUsagePanel(run('a', 'ready'), null, true, () => {}).textContent, /没有可展示的模型用量记录/)
  assert.match(modelUsagePanel(run('a', 'failed'), {}, true, () => {}).textContent, /用量记录暂不可用/)
  const panel = modelUsagePanel(run('a', 'running'), partial, true, () => {})
  assert.equal(panel.querySelector('.usage-cost'), null)
  assert.match(panel.textContent, /网关已报 Token（词元）320估算及预留词元4,096完整回执 \/ 总请求1 \/ 2部分回执不完整/)
  assert.match(panel.textContent, /估算和预留只用于控制预算，实际扣费以账单为准/)
  const budget = find(panel, item => item.dataset.usageBudget === 'tokens')
  assert.equal(budget.querySelector('.usage-budget-amount').textContent, '4,416 / 320,000')
  const rowFor = key => find(panel, item => item.dataset.usageRole === key)
  const value = (row, index) => rowFor(row).children[index].querySelector('.usage-cell-value').textContent
  assert.equal(value('builder', 4), '7')
  assert.equal(value('builder', 6), '0')
  assert.equal(value('extractor', 3), '—')
  assert.equal(value('extractor', 5), '200')
  assert.equal(value('total', 4), '—')
  assert.equal(value('total', 7), '11.25 秒')
  assert.match(rowFor('resolver').children[0].textContent, /未调用/)
})

test('累计费用与本次用量分开，取消上限的指标只显示累计数', context => {
  browser(context, false)
  const panel = modelUsagePanel(run('a', 'running'), cumulative, false, () => {})
  const cost = panel.querySelector('.usage-cost')
  assert.match(cost.textContent, /累计构建费用总预算20\.00 元累计预估费用1\.234567 元累计预留2\.000001 元可用余量16\.765432 元/)
  assert.match(cost.textContent, /跨构建累计.*高峰价.*输入按缓存未命中计价.*官方账单.*在途和缺失回执/)
  assert.match(panel.textContent, /本次构建用量/)
  const line = id => find(panel, item => item.dataset.usageBudget === id)
  for (const [id, text] of [['requests', '累计模型请求2'], ['tokens', '累计词元4,416']]) {
    assert.equal(line(id).textContent, text)
    assert.equal(line(id).querySelector('.usage-budget-percent'), null)
    assert.equal(line(id).querySelector('.usage-budget-track'), null)
  }
  assert.ok(line('time').querySelector('.usage-budget-percent'))
  const emptyCost = modelUsagePanel(run('b', 'ready'), { ...partial,
    cost_limit_micro_cny: null, cost_used_micro_cny: null, cost_reserved_micro_cny: null }, false, () => {})
  assert.equal(emptyCost.querySelector('.usage-cost'), null)
  assert.match(emptyCost.textContent, /4,416 \/ 320,000/)
  const invalidCost = modelUsagePanel(run('c', 'ready'), { ...cumulative,
    cost_reserved_micro_cny: null }, false, () => {})
  assert.match(invalidCost.textContent, /用量记录暂不可用/)
})

test('费用超额时余量归零，安全整数范围内的微元值精确显示', context => {
  browser(context)
  const panel = modelUsagePanel(run('a', 'failed'), { ...cumulative,
    cost_used_micro_cny: Number.MAX_SAFE_INTEGER, cost_reserved_micro_cny: Number.MAX_SAFE_INTEGER }, false, () => {})
  assert.match(panel.querySelector('.usage-cost').textContent,
    /累计预估费用9,007,199,254\.740991 元累计预留9,007,199,254\.740991 元可用余量0\.00 元/)
  const balance = modelUsagePanel(run('b', 'running'), { ...cumulative,
    cost_used_micro_cny: 19_999_998, cost_reserved_micro_cny: 1 }, false, () => {})
  assert.match(balance.querySelector('.usage-cost').textContent, /可用余量0\.000001 元/)
})

test('累计费用随较新的构建快照替换，重复事件和不完整金额不会覆盖显示', async context => {
  const { connections } = browser(context)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  context.mock.method(api, 'run', async () => ({
    run: run('a', 'running'), documents: [], plan: null, report: null,
    last_seq: 1, usage: cumulative, events: eventSnapshot('a', 1, 'running'),
  }))
  const emit = (seq, usage) => connections[0].emit({
    ...legacyEvent('a', seq), usage,
  })
  const cost = () => target.querySelector('.usage-cost').textContent
  view.mount(target, 'a')
  await settled()
  assert.match(cost(), /可用余量16\.765432 元/)

  const next = { ...cumulative, cost_used_micro_cny: 2_500_000, cost_reserved_micro_cny: 0 }
  emit(2, next)
  assert.match(cost(), /累计预估费用2\.50 元累计预留0\.00 元可用余量17\.50 元/)
  emit(2, cumulative)
  emit(3, { ...next, cost_reserved_micro_cny: null })
  assert.match(cost(), /可用余量17\.50 元/)
})

test('构建详情按序替换用量，重连、终态与任务切换采用各自快照', async context => {
  const { connections, timer } = browser(context)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const detail = (id, status, seq, usage) => ({
    run: run(id, status), documents: [], plan: null, report: null, last_seq: seq, usage, events: eventSnapshot(id, seq, status),
  })
  const event = (seq, changes = {}) => ({
    ...legacyEvent('a', seq), ...changes,
  })
  const replies = new Map([['a', detail('a', 'running', 1, partial)], ['b', detail('b', 'ready', 3, complete)]])
  context.mock.method(api, 'run', async id => structuredClone(replies.get(id)))
  const toggle = () => target.querySelector('.usage-role-toggle')
  const budget = () => find(target, element => element.dataset.usageBudget === 'tokens')
    ?.querySelector('.usage-budget-amount').textContent

  view.mount(target, 'a')
  await settled()
  assert.equal(toggle().attributes['aria-expanded'], 'true')
  toggle().focus()
  toggle().callbacks.click()
  connections[0].emit(event(2, { usage: null }))
  connections[0].emit(event(3, { usage: undefined }))
  connections[0].emit(event(3, { usage: complete }))
  connections[0].emit(event(4, { run_id: 'b', usage: complete }))
  connections[0].emit(event(4, { usage: { ...partial, roles: [] } }))
  assert.equal(budget(), '4,416 / 320,000')
  assert.equal(toggle().attributes['aria-expanded'], 'false')
  assert.equal(document.activeElement, toggle())

  view.mount(target, 'b')
  await settled()
  assert.equal(toggle().attributes['aria-expanded'], 'true')
  assert.equal(budget(), '166,000 / 320,000')
  connections[0].emit(event(5, { usage: complete }))
  assert.equal(toggle().dataset.runId, 'b')
  view.mount(target, 'a')
  assert.equal(toggle().attributes['aria-expanded'], 'false')
  assert.equal(budget(), '166,000 / 320,000')

  replies.set('a', detail('a', 'running', 2, partial))
  connections[0].onerror()
  await settled()
  assert.equal(budget(), '166,000 / 320,000')
  assert.match(target.textContent, /构建状态待核实/)

  replies.set('a', detail('a', 'running', 6, partial))
  await timer()
  assert.equal(budget(), '4,416 / 320,000')
  await timer()
  assert.match(connections[1].url, /after=6$/)

  connections[1].readyState = 2
  replies.set('a', detail('a', 'running', 4, partial))
  connections[1].onerror()
  await settled()
  await timer()
  assert.match(connections[2].url, /after=4$/)

  replies.set('a', detail('a', 'failed', 5, complete))
  connections[2].emit(event(5, { status: 'failed', usage: partial }))
  await settled()
  assert.equal(connections[2].readyState, 2)
  assert.equal(toggle().attributes['aria-expanded'], 'false')
  assert.equal(budget(), '166,000 / 320,000')
  assert.match(target.textContent, /构建失败.*构建计划.*运行记录.*构建报告/)
})

test('取消后的旧详情在途时收到终态，随后只补读一次最终用量与报告', async context => {
  const { connections } = browser(context)
  const target = new Element('main')
  let dialogBody
  const dialog = { show: (_, body) => { dialogBody = body }, close() {} }
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, dialog)
  const oldDetail = Promise.withResolvers()
  const terminalDetail = Promise.withResolvers()
  const reads = []
  const detail = (id, status, seq, usage, report = null) => ({
    run: run(id, status), documents: [], plan: null, report, last_seq: seq, usage, events: eventSnapshot(id, seq, status),
  })
  context.mock.method(api, 'run', async id => {
    reads.push(id)
    if (id === 'b') return detail('b', 'ready', 3, complete)
    if (reads.length === 1) return detail('a', 'running', 1, partial)
    if (reads.length === 2) return oldDetail.promise
    return terminalDetail.promise
  })
  const cancel = context.mock.method(api, 'cancel', async id => ({ ...run(id, 'running'), cancel_requested: true }))
  const matchingButton = (root, title) => find(root, item => item.tag === 'button' && item.textContent === title)

  view.mount(target, 'a')
  await settled()
  matchingButton(target, '取消构建').callbacks.click()
  const cancelling = matchingButton(dialogBody, '确认取消').callbacks.click()
  await settled()
  assert.deepEqual(reads, ['a', 'a'])

  connections[0].emit(legacyEvent('a', 2, { status: 'cancelled', phase: null, usage: undefined }))
  assert.equal(connections[0].readyState, 2)
  assert.match(target.textContent, /已取消.*4,416 \/ 320,000/)
  view.mount(target, 'b')
  await settled()
  const otherScreen = target.textContent

  oldDetail.resolve(detail('a', 'running', 1, partial))
  await settled()
  assert.deepEqual(reads, ['a', 'a', 'b', 'a'])
  assert.equal(target.textContent, otherScreen)
  terminalDetail.resolve(detail('a', 'cancelled', 2, complete, {
    expected: 2, covered: 1, failures: [], issues: [], checks: ['终态报告已恢复'],
  }))
  await cancelling
  assert.deepEqual(reads, ['a', 'a', 'b', 'a'])
  assert.equal(cancel.mock.callCount(), 1)
  assert.equal(connections.length, 1)
  assert.equal(target.textContent, otherScreen)

  view.mount(target, 'a')
  assert.match(target.textContent, /已取消.*166,000 \/ 320,000.*已覆盖 1 \/ 2 个片段.*终态报告已恢复/)
  await settled()
})

test('并行批次独立更新，重连保留补跑和报告，非法终态启动不会进入时间线', async context => {
  const { connections, timer } = browser(context, false)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const batch = (seq, batch, batch_state, attempt, extra = {}) => ({
    ...samples.build_usage_partial.payload, run_id: 'a', seq, batch, batch_state, attempt,
    doc_ids: [], usage: undefined, ...extra,
  })
  const events = [
    batch(1, 'b1', 'started', 1),
    batch(2, 'b2', 'started', 1),
    batch(3, 'b3', 'started', 1),
    batch(4, 'b4', 'started', 1),
    batch(5, 'b2', 'succeeded', 1),
    batch(6, 'b1', 'failed', 1),
    batch(7, 'b4', 'succeeded', 1),
    batch(8, 'b1', 'started', 2),
    batch(9, 'b1', undefined, 2, { tool: 'read_lines', message: '读取修订公告' }),
    batch(10, 'b3', 'interrupted', 1),
    batch(11, 'b1', 'succeeded', 2),
    legacyEvent('a', 12, { status: 'incomplete', phase: null }),
  ]
  const snapshot = (last, status = 'running') => ({
    run: { ...run('a', status), phase: status === 'running' ? '提取' : null },
    documents: [], events: events.slice(0, last), last_seq: last,
    plan: { steps: [{ agent: 'extractor', task: '阅读公告', inputs: ['b1', 'b2', 'b3', 'b4'], depends_on: [] }] },
    report: status === 'incomplete' ? {
      expected: 5, covered: 3, failures: ['提取 · b3 · 已中断'], issues: [],
      checks: ['成功提取 3 个批次', '整理未执行'],
    } : null,
  })
  let latest = snapshot(1)
  context.mock.method(api, 'run', async () => structuredClone(latest))
  const fold = key => find(target, element => element.dataset.eventGroup === key)
  const [b1, b2, b3, b4] = ['b1', 'b2', 'b3', 'b4'].map(id => JSON.stringify(['提取', id]))
  view.mount(target, 'a')
  await settled()
  assert.equal(fold(b1).open, false)
  fold(b1).open = true
  for (const event of events.slice(1, 5)) connections[0].emit(event)
  assert.match(fold(b1).textContent, /批次 b1 · 执行中/)
  assert.match(fold(b2).textContent, /批次 b2 · 已完成/)
  assert.match(fold(b3).textContent, /批次 b3 · 执行中/)
  assert.match(fold(b4).textContent, /批次 b4 · 执行中/)
  assert.equal(fold(b1).open, true)

  latest = snapshot(9)
  connections[0].emit(events[8])
  await settled()
  assert.match(fold(b1).textContent, /第 1 次尝试 · 本次失败.*第 2 次尝试 · 执行中.*读取修订公告/)
  assert.match(fold(b4).textContent, /批次 b4 · 已完成/)
  await timer()
  assert.match(connections[1].url, /after=9$/)
  latest = snapshot(12, 'incomplete')
  connections[1].emit(batch(10, 'b5', 'started', 1, {
    status: 'ready', phase: null, message: '不能出现的启动', tool: null,
  }))
  await settled()
  assert.equal(connections[1].readyState, 2)
  assert.equal(fold(JSON.stringify(['提取', 'b5'])), undefined)
  assert.match(fold(b1).textContent, /第 1 次尝试 · 本次失败.*第 2 次尝试 · 已完成/)
  assert.match(fold(b3).textContent, /第 1 次尝试 · 已中断/)
  assert.match(target.textContent, /已覆盖 3 \/ 5 个片段.*提取 · b3 · 已中断.*成功提取 3 个批次.*整理未执行/)
  assert.doesNotMatch(target.textContent, /不能出现的启动/)
  assert.equal(fold(b1).open, true)
  assert.equal(connections.length, 2)
})

test('历史事件即使登记批次，仍按原序只展示已知轨迹', async context => {
  const { connections } = browser(context)
  const target = new Element('main')
  const events = [
    legacyEvent('old', 1, { batch: 'b1', agent: 'extractor', message: '读取首个资料' }),
    legacyEvent('old', 2, { batch: 'b2', agent: 'extractor', message: '读取另一份资料' }),
    legacyEvent('old', 3, { status: 'ready', phase: null, message: '旧版本已发布' }),
  ]
  context.mock.method(api, 'run', async () => ({
    run: run('old', 'ready'), events, last_seq: events.length, documents: [], plan: null, report: null,
  }))
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  view.mount(target, 'old')
  await settled()
  const history = target.querySelector('.timeline')
  assert.match(history.textContent, /#1.*读取首个资料.*b1.*#2.*读取另一份资料.*b2.*#3.*旧版本已发布/)
  assert.equal(target.querySelector('.build-event-group'), null)
  assert.equal(connections.length, 0)
})
