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
const pagerUrl = moduleUrl('../src/pager.ts')
const moduleCode = script => 'data:text/javascript;base64,' + Buffer.from(script).toString('base64')
const motionUrl = moduleCode(`
  export function setOrb(element, state, startedAt) {
    element.dataset.motion = state
    element.dataset.motionAnimated = String(Boolean(startedAt))
  }
  export function orb(state) {
    const element = document.createElement('span')
    element.className = 'orb'
    setOrb(element, state)
    return element
  }
`)
const { api, ApiError } = await import(clientUrl)
const { isBuildUsage, summarizeBuildUsage, budgetRatio, durationText, modelUsagePanel } = await import(usageUrl)
const { Builds } = await import(moduleUrl('../src/builds.ts', {
  './api/client': clientUrl,
  './api/stream': moduleUrl('../src/api/stream.ts', { './client': clientUrl }),
  './build-progress': moduleUrl('../src/build-progress.ts', { './dom': domUrl, './motion': motionUrl }),
  './build-progress.css': moduleCode(''),
  './build-resume': moduleUrl('../src/build-resume.ts', { './build-usage': usageUrl, './dom': domUrl }),
  './build-trace': moduleCode('export class BuildTrace { update() {} dispose() {} }'),
  './source-append': moduleUrl('../src/source-append.ts', {
    './api/client': clientUrl, './dom': domUrl,
  }),
  './source-withdrawal': moduleUrl('../src/source-withdrawal.ts', { './api/client': clientUrl, './dom': domUrl }),
  './build-upload': moduleUrl('../src/build-upload.ts', {
    './api/client': clientUrl, './dom': domUrl,
    './model-route': moduleUrl('../src/model-route.ts'), './build-upload.css': moduleCode(''),
  }),
  './build-materials': moduleUrl('../src/build-materials.ts', { './dom': domUrl, './pager': pagerUrl }),
  './build-usage': usageUrl,
  './dom': domUrl,
  './model-route': moduleUrl('../src/model-route.ts'),
  './pager': pagerUrl,
  './reading': moduleCode('export const documentReader = ({ document: doc }) => doc.name'),
  './unchecked': moduleUrl('../src/unchecked.ts', { './dom': domUrl }),
}))

const samples = JSON.parse(readFileSync(new URL('../../contracts/examples/接口契约样例.json', import.meta.url), 'utf8'))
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
  get tagName() { return this.tag.toUpperCase() }
  get classList() {
    return { add: name => { this.className += ` ${name}` } }
  }
  get childElementCount() { return this.children.filter(child => child instanceof Element).length }
  append(...children) {
    for (const child of children) if (child instanceof Element) child.parentElement = this
    this.children.push(...children)
  }
  add(option) { this.append(option) }
  scrollIntoView() {}
  prepend(...children) { this.children.unshift(...children) }
  replaceChildren(...children) { this.children = []; this.append(...children) }
  setAttribute(name, value) { this.attributes[name] = value }
  addEventListener(name, callback) { this.callbacks[name] = callback }
  focus() { globalThis.document.activeElement = this }
  dispatchEvent(event) {
    const type = typeof event === 'string' ? event : event?.type
    const handler = this.callbacks[type]
    if (typeof handler === 'function') handler.call(this, event)
    if (type === 'click' && typeof this.onclick === 'function') this.onclick.call(this, event)
    return true
  }
  click() { return this.dispatchEvent(new Event('click')) }
  set textContent(value) { this.children = [value] }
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
  const motionListeners = new Set()
  const quiet = {
    matches: false,
    addEventListener: (_, listener) => motionListeners.add(listener),
    removeEventListener: (_, listener) => motionListeners.delete(listener),
  }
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
    Option: function (label, value) {
      const option = new Element('option')
      option.textContent = label
      option.value = value
      return option
    },
    document: { createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag) },
    window: {
      matchMedia: query => query.includes('prefers-reduced-motion') ? quiet : { matches: query.includes('min-width') && desktop },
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
  return { connections, timers, motionListeners, reduceMotion(value) {
    quiet.matches = value
    for (const listener of motionListeners) listener({ matches: value })
  }, async timer() {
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
  const host = uploadHost(() => [])
  let form
  const dialog = { show: (_, content) => { form = content; form.isConnected = true }, close() {} }

  const destination = 'DeepSeek 官方 API · DeepSeek V4.1 Flash'
  for (const [route, ready, wording] of [
    [destination, 'true', destination],
    [destination, 'false', '模型服务未配置，请在服务端配置模型与密钥后重启服务。已有知识可阅读。'],
    ['千问 · qwen-plus', 'true', '千问 · qwen-plus'],
    ['千问 · qwen-plus', 'false', '模型服务未配置，请在服务端配置模型与密钥后重启服务。已有知识可阅读。'],
    ['自定义模型服务 · custom-model', 'true', '自定义模型服务 · custom-model'],
    ['自定义模型服务 · custom-model', 'false', '模型服务未配置，请在服务端配置模型与密钥后重启服务。已有知识可阅读。'],
    [undefined, 'false', '模型服务未配置，请在服务端配置模型与密钥后重启服务。已有知识可阅读。'],
    [undefined, undefined, '当前配置的模型服务'],
  ]) {
    document.querySelector = selector => {
      const content = selector.includes('wiki-model-route') ? route : ready
      return content ? { content } : null
    }
    new Builds(host, dialog).choose()
    clickUpload(form, '添加示例资料')
    await settled()
    assert.ok(form.textContent.includes(wording))
    if (route !== destination) assert.ok(!form.textContent.includes('DeepSeek'))
    const selection = form.querySelectorAll('select').at(-1)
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
  assert.match(panel.textContent, /网关已报 Token（词元）320估算及预留词元4\.1K完整回执 \/ 总请求1 \/ 2部分回执不完整/)
  assert.match(panel.textContent, /估算和预留只用于控制预算，实际扣费以账单为准/)
  const budget = find(panel, item => item.dataset.usageBudget === 'tokens')
  assert.equal(budget.querySelector('.usage-budget-amount').textContent, '4.42K / 320K')
  const rowFor = key => find(panel, item => item.dataset.usageRole === key)
  const value = (row, index) => rowFor(row).children[index].querySelector('.usage-cell-value').textContent
  assert.equal(value('builder', 4), '7')
  assert.equal(value('builder', 6), '0')
  assert.equal(value('extractor', 3), '—')
  assert.equal(value('extractor', 5), '200')
  assert.equal(value('total', 4), '—')
  assert.equal(value('total', 7), '11.25 秒')
  {
    const triggerClick = el => {
      if (typeof el.click === 'function') el.click()
      else if (typeof el.dispatchEvent === 'function') el.dispatchEvent(new Event('click'))
      else if (typeof el.onclick === 'function') el.onclick()
    }
    const budgetTrigger = budget.querySelector('.usage-raw-trigger')
    const budgetTip = budget.querySelector('.usage-raw-tip')
    assert.equal(budgetTrigger.title, '原始值：4,416 / 320,000 词元')
    assert.equal(budgetTrigger.dataset.rawValue, '4,416 / 320,000')
    assert.equal(budgetTrigger.attributes['aria-pressed'], 'false')
    assert.equal(budgetTip.textContent, '')
    if (typeof budgetTrigger.dispatchEvent === 'function') {
      budgetTrigger.dispatchEvent(new Event('mouseenter'))
      assert.equal(budgetTip.hidden, false)
      assert.equal(budgetTip.textContent, '原始值：4,416 / 320,000 词元')
      budgetTrigger.dispatchEvent(new Event('mouseleave'))
      assert.equal(budgetTip.hidden, true)
      assert.equal(budgetTip.textContent, '')
      budgetTrigger.dispatchEvent(new Event('focus'))
      assert.equal(budgetTip.hidden, false)
      assert.equal(budgetTip.textContent, '原始值：4,416 / 320,000 词元')
      budgetTrigger.dispatchEvent(new Event('blur'))
      assert.equal(budgetTip.hidden, true)
      assert.equal(budgetTip.textContent, '')
    }
    triggerClick(budgetTrigger)
    assert.equal(budget.querySelector('.usage-budget-amount').textContent, '4,416 / 320,000')
    assert.equal(budgetTrigger.attributes['aria-pressed'], 'true')
    if (typeof budgetTrigger.dispatchEvent === 'function') {
      budgetTrigger.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Escape' }))
      assert.equal(budget.querySelector('.usage-budget-amount').textContent, '4.42K / 320K')
      assert.equal(budgetTrigger.attributes['aria-pressed'], 'false')
    } else {
      triggerClick(budgetTrigger)
      assert.equal(budget.querySelector('.usage-budget-amount').textContent, '4.42K / 320K')
      assert.equal(budgetTrigger.attributes['aria-pressed'], 'false')
    }
    const totalTimeTrigger = rowFor('total').children[7].querySelector('.usage-raw-trigger')
    assert.equal(totalTimeTrigger.dataset.rawValue, '11,250 毫秒')
    assert.equal(find(panel, item => item.dataset.usageBudget === 'requests').querySelector('.usage-raw-trigger'), null)
  }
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
  for (const [id, text] of [['requests', '累计模型请求2'], ['tokens', '累计词元4.42K']]) {
    assert.equal(line(id).textContent, text)
    assert.equal(line(id).querySelector('.usage-budget-percent'), null)
    assert.equal(line(id).querySelector('.usage-budget-track'), null)
  }
  assert.ok(line('time').querySelector('.usage-budget-percent'))
  const emptyCost = modelUsagePanel(run('b', 'ready'), { ...partial,
    cost_limit_micro_cny: null, cost_used_micro_cny: null, cost_reserved_micro_cny: null }, false, () => {})
  assert.equal(emptyCost.querySelector('.usage-cost'), null)
  assert.match(emptyCost.textContent, /4\.42K \/ 320K/)
  {
    assert.equal(durationText(0), '0 秒')
    assert.equal(durationText(1), '1 毫秒')
    assert.equal(durationText(999), '999 毫秒')
    assert.equal(durationText(1000), '1 秒')
    assert.equal(durationText(11250), '11.25 秒')
    assert.equal(durationText(59999), '59.999 秒')
    assert.equal(durationText(60000), '1 分')
    assert.equal(durationText(60499), '1 分')
    assert.equal(durationText(60500), '1 分 1 秒')
    assert.equal(durationText(125400), '2 分 5 秒')
    assert.equal(durationText(3599499), '59 分 59 秒')
    assert.equal(durationText(3600000), '1 小时')
    assert.equal(durationText(3605000), '1 小时 0 分 5 秒')
    assert.equal(durationText(3660000), '1 小时 1 分')
    assert.equal(durationText(3665000), '1 小时 1 分 5 秒')

    const sampleRole = partial.roles[0] ?? {}
    const boundaryPanel = modelUsagePanel(run('d', 'ready'), {
      ...partial,
      request_limit: 12000,
      token_limit: 1_000_000_000,
      elapsed_ms: 3_665_000,
      time_limit_ms: 7_200_000,
      cost_limit_micro_cny: null,
      cost_used_micro_cny: null,
      cost_reserved_micro_cny: null,
      roles: [
        { ...sampleRole, agent: 'builder', requests: 1200, reported_requests: 1200, input_tokens: 999, output_tokens: 1000, reasoning_tokens: 1005, estimated_tokens: 999_995, elapsed_ms: 59_999 },
        { ...sampleRole, agent: 'extractor', requests: 5, reported_requests: 5, input_tokens: 1_000_000, output_tokens: 1_200_000, reasoning_tokens: 999_995_000, estimated_tokens: 1_500_000_000, elapsed_ms: 60_500 },
        ...partial.roles.filter(role => role.agent !== 'builder' && role.agent !== 'extractor'),
      ],
    }, true, () => {})
    const bLine = id => find(boundaryPanel, item => item.dataset.usageBudget === id)
    const bRow = key => find(boundaryPanel, item => item.dataset.usageRole === key)
    const bVal = (row, index) => bRow(row).children[index].querySelector('.usage-cell-value').textContent
    const triggerClick = el => {
      if (typeof el.click === 'function') el.click()
      else if (typeof el.dispatchEvent === 'function') el.dispatchEvent(new Event('click'))
      else if (typeof el.onclick === 'function') el.onclick()
    }
    assert.match(bLine('requests').querySelector('.usage-budget-amount').textContent, /\/ 12,000$/)
    assert.equal(bLine('requests').querySelector('.usage-raw-trigger'), null)
    assert.match(bLine('tokens').querySelector('.usage-budget-amount').textContent, /\/ 1B$/)
    assert.match(bLine('tokens').querySelector('.usage-raw-trigger').dataset.rawValue, /\/ 1,000,000,000$/)
    assert.equal(bLine('time').querySelector('.usage-budget-amount').textContent, '1 小时 1 分 5 秒 / 2 小时')
    assert.equal(bLine('time').querySelector('.usage-raw-trigger').dataset.rawValue, '3,665,000 毫秒 / 7,200,000 毫秒')
    assert.equal(bVal('builder', 1), '1,200')
    assert.equal(bVal('builder', 2), '999')
    assert.equal(bVal('builder', 3), '1K')
    assert.equal(bVal('builder', 4), '1.01K')
    assert.equal(bVal('builder', 5), '2K')
    assert.equal(bVal('builder', 6), '999.99K')
    assert.equal(bVal('builder', 7), '59.999 秒')
    assert.equal(bVal('extractor', 1), '5')
    assert.equal(bVal('extractor', 2), '1M')
    assert.equal(bVal('extractor', 3), '1.2M')
    assert.equal(bVal('extractor', 4), '999.99M')
    assert.equal(bVal('extractor', 5), '2.2M')
    assert.equal(bVal('extractor', 6), '1.5B')
    assert.equal(bVal('extractor', 7), '1 分 1 秒')
    for (const [row, col, compact, raw] of [
      ['builder', 6, '999.99K', '999,995'],
      ['extractor', 4, '999.99M', '999,995,000'],
      ['extractor', 6, '1.5B', '1,500,000,000'],
      ['extractor', 7, '1 分 1 秒', '60,500 毫秒'],
    ]) {
      const trigger = bRow(row).children[col].querySelector('.usage-raw-trigger')
      assert.equal(trigger.dataset.rawValue, raw)
      triggerClick(trigger)
      assert.equal(bVal(row, col), raw)
      triggerClick(trigger)
      assert.equal(bVal(row, col), compact)
    }
  }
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
  assert.equal(budget(), '4.42K / 320K')
  assert.equal(toggle().attributes['aria-expanded'], 'false')
  assert.equal(document.activeElement, toggle())

  view.mount(target, 'b')
  await settled()
  assert.equal(toggle().attributes['aria-expanded'], 'true')
  assert.equal(budget(), '166K / 320K')
  connections[0].emit(event(5, { usage: complete }))
  assert.equal(toggle().dataset.runId, 'b')
  view.mount(target, 'a')
  assert.equal(toggle().attributes['aria-expanded'], 'false')
  assert.equal(budget(), '166K / 320K')

  replies.set('a', detail('a', 'running', 2, partial))
  connections[0].onerror()
  await settled()
  assert.equal(budget(), '166K / 320K')
  assert.match(target.textContent, /构建状态待核实/)

  replies.set('a', detail('a', 'running', 6, partial))
  await timer()
  assert.equal(budget(), '4.42K / 320K')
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
  assert.equal(budget(), '166K / 320K')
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
  assert.match(target.textContent, /已取消.*4\.42K \/ 320K/)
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
  assert.match(target.textContent, /已取消.*166K \/ 320K.*已覆盖 1 \/ 2 个片段.*终态报告已恢复/)
  await settled()
})

test('并行批次独立更新，重连保留补跑和报告，非法终态启动不会进入时间线', async context => {
  const { connections, timer, reduceMotion } = browser(context, false)
  const scrollCalls = []
  context.mock.method(Element.prototype, 'scrollIntoView', function (...args) {
    scrollCalls.push({ target: this, args })
  })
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
  const rail = target.querySelector('.build-stage-path')
  const progress = target.querySelector('.build-process-status')
  assert.equal(rail.dataset.spinning, 'true')
  assert.match(progress.textContent, /已完成 0 \/ 4 批/)
  fold(b1).open = true
  for (const event of events.slice(1, 5)) connections[0].emit(event)
  assert.match(progress.textContent, /已完成 1 \/ 4 批/)
  assert.equal(target.querySelector('.build-stage-orb').style.left, '24%')
  assert.match(fold(b1).textContent, /批次 b1 · 执行中/)
  assert.match(fold(b2).textContent, /批次 b2 · 已完成/)
  assert.match(fold(b3).textContent, /批次 b3 · 执行中/)
  assert.match(fold(b4).textContent, /批次 b4 · 执行中/)
  assert.equal(fold(b1).open, true)

  latest = snapshot(9)
  connections[0].emit(events[8])
  await settled()
  assert.match(progress.textContent, /已完成 2 \/ 4 批/)
  assert.equal(target.querySelector('.build-live-event').textContent, '读取修订公告')
  assert.match(fold(b1).textContent, /第 1 次尝试 · 本次失败.*第 2 次尝试 · 执行中.*读取修订公告/)
  assert.match(fold(b4).textContent, /批次 b4 · 已完成/)
  const batchCards = target.querySelectorAll('.build-batch-card')
  assert.equal(batchCards.length, 4)
  for (const card of batchCards) {
    assert.equal(find(card, el => el.tag === 'button' && el.textContent === '筛选记录'), undefined)
  }
  assert.match(fold(b1).textContent, /第 1 次尝试 · 本次失败 · 2 条.*异常 \d+/)
  assert.match(fold(b1).textContent, /第 2 次尝试 · 执行中 · 2 条.*读取修订公告/)
  assert.equal(scrollCalls.length, 0)

  const logPanel = () => target.querySelector('.build-log-panel')
  const batchSelect = () => find(logPanel(), el => el.tag === 'select' && el.attributes['aria-label'] === '按批次筛选')
  const attemptSelect = () => find(logPanel(), el => el.tag === 'select' && el.attributes['aria-label'] === '按尝试筛选')
  const anomalyBtn = () => find(logPanel(), el => el.tag === 'button' && /^仅看异常（\d+）$/.test(el.textContent))
  assert.ok(batchSelect())
  assert.ok(attemptSelect())
  assert.ok(anomalyBtn())
  attemptSelect().value = '2'
  attemptSelect().callbacks.change()
  assert.equal(attemptSelect().value, '2')
  assert.equal(scrollCalls.length, 0)

  const b1Action = fold(b1).querySelector('.build-batch-action')
  assert.equal(b1Action.textContent, '查看本批记录（4）')
  b1Action.callbacks.click()
  assert.equal(batchSelect().value, 'b1')
  assert.equal(attemptSelect().value, '')
  assert.ok(anomalyBtn())
  assert.ok(find(logPanel(), el => el.tag === 'button' && el.textContent === '重置筛选'))
  assert.equal(scrollCalls.length, 1)
  assert.equal(scrollCalls[0].target, logPanel())
  assert.notEqual(scrollCalls[0].target, target.querySelector('.build-log-viewport'))
  assert.ok(scrollCalls[0].target.querySelector('.build-log-head'))
  assert.ok(scrollCalls[0].target.querySelector('.build-log-filters'))
  assert.equal(scrollCalls[0].target.style.scrollMarginTop, '68px')
  assert.deepEqual(scrollCalls[0].args, [{ behavior: 'smooth', block: 'start', inline: 'nearest' }])

  b1Action.callbacks.click()
  assert.equal(batchSelect().value, 'b1')
  assert.equal(attemptSelect().value, '')
  assert.equal(scrollCalls.length, 2)
  assert.equal(scrollCalls[1].target, logPanel())
  await timer()
  assert.match(connections[1].url, /after=9$/)
  latest = snapshot(12, 'incomplete')
  connections[1].emit(batch(10, 'b5', 'started', 1, {
    status: 'ready', phase: null, message: '不能出现的启动', tool: null,
  }))
  await settled()
  assert.equal(connections[1].readyState, 2)
  assert.equal(rail.dataset.spinning, 'false')
  assert.equal(fold(JSON.stringify(['提取', 'b5'])), undefined)
  assert.match(fold(b1).textContent, /第 1 次尝试 · 本次失败.*第 2 次尝试 · 已完成/)
  assert.match(fold(b3).textContent, /第 1 次尝试 · 已中断/)
  assert.match(target.textContent, /已覆盖 3 \/ 5 个片段.*提取 · b3 · 已中断.*成功提取 3 个批次.*整理未执行/)
  assert.doesNotMatch(target.textContent, /不能出现的启动/)
  assert.equal(fold(b1).open, true)
  assert.equal(connections.length, 2)
  assert.equal(scrollCalls.length, 2)
  for (const card of target.querySelectorAll('.build-batch-card')) {
    assert.equal(find(card, el => el.tag === 'button' && el.textContent === '筛选记录'), undefined)
  }
  const existingToc = target.querySelector('.build-run-toc')
  const toc = existingToc ?? Object.assign(new Element('nav'), { className: 'build-run-toc' })
  if (!existingToc) target.prepend(toc)
  toc.getBoundingClientRect = () => ({ height: 84 })
  reduceMotion(true)
  assert.equal(scrollCalls.length, 2)
  const b1FinalAction = fold(b1).querySelector('.build-batch-action')
  assert.equal(b1FinalAction.textContent, '查看本批记录（5）')
  b1FinalAction.callbacks.click()
  assert.equal(batchSelect().value, 'b1')
  assert.equal(attemptSelect().value, '')
  assert.equal(scrollCalls.length, 3)
  assert.equal(scrollCalls[2].target, logPanel())
  assert.equal(scrollCalls[2].target.style.scrollMarginTop, '100px')
  assert.deepEqual(scrollCalls[2].args, [{ behavior: 'auto', block: 'start', inline: 'nearest' }])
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
  const history = target.querySelector('.build-history').querySelector('.build-event-group')
  history.open = true
  history.callbacks.toggle()
  assert.match(history.querySelector('.timeline').textContent, /#1.*读取首个资料.*b1.*#2.*读取另一份资料.*b2.*#3.*旧版本已发布/)
  assert.equal(target.querySelector('.build-batches'), null)
  assert.equal(connections.length, 0)
})

test('构建加工按事件移动，按资料筛查批次，并将解疑和整理保留为全库范围', async context => {
  const { connections, timer } = browser(context)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const documents = Array.from({ length: 6 }, (_, i) => ({
    doc_id: 'd' + (i + 1), name: '示例文档 ' + (i + 1), date: null,
    synthetic: true, has_original: false, sha256: '',
  }))
  const first = legacyEvent('scope', 1, { phase: '规划', message: '计划已校验' })
  const batch = (seq, id, ids) => legacyEvent('scope', seq, {
    phase: '提取', agent: 'extractor', batch: id, tool: null,
    attempt: 1, batch_state: 'started', doc_ids: ids, message: '实际批次启动',
  })
  context.mock.method(api, 'run', async () => ({
    run: { ...run('scope', 'running'), phase: '规划' }, documents, plan: { steps: [] }, report: null,
    events: [first], last_seq: 1,
  }))
  const path = () => target.querySelector('.build-stage-path')
  const orb = () => path().querySelector('.orb')
  const clickPin = index => path().querySelectorAll('.build-stage-pin')[index].callbacks.click()
  const pane = () => target.querySelector('.build-phase-panel')
  const choose = id => {
    const select = target.querySelector('.build-process-source')
    select.value = id
    select.callbacks.change()
  }

  view.mount(target, 'scope')
  await settled()
  const liveOrb = orb()
  assert.equal(orb().style.left, '0%')
  assert.equal(target.querySelector('.build-replay-toggle').hidden, true)
  connections[0].emit(batch(2, 'b1', ['d1', 'd2']))
  connections[0].emit(batch(3, 'b2', ['d3']))
  assert.equal(orb(), liveOrb)
  assert.equal(orb().style.left, '20%')
  assert.equal(orb().dataset.motion, 'idle')
  await timer()
  assert.equal(orb().dataset.motion, 'success')
  assert.equal(orb().dataset.motionAnimated, 'true')
  assert.match(pane().textContent, /批次 b1 · 执行中.*批次 b2 · 执行中/)
  choose('d1')
  assert.match(pane().textContent, /适用于整个批次.*批次 b1 · 执行中/)
  assert.doesNotMatch(pane().textContent, /批次 b2/)
  choose('d6')
  assert.match(pane().textContent, /这份资料暂无可关联的阶段记录/)

  connections[0].emit(legacyEvent('scope', 4, {
    phase: '解疑', agent: 'resolver', doc_ids: [], message: '真正的全库解疑记录',
  }))
  assert.match(pane().textContent, /全库共享.*真正的全库解疑记录/)
  const current = orb().style.left
  clickPin(1)
  assert.match(pane().textContent, /示例文档 6.*这份资料暂无可关联的阶段记录/)
  assert.equal(orb().style.left, current)

  const material = target.querySelector('.build-materials')
  const materialRows = () => material.querySelector('.build-material-list').querySelectorAll('li')
  assert.equal(materialRows().length, 5)
  find(material, el => el.attributes['aria-label'] === '下一页').onclick()
  assert.equal(materialRows().length, 1)
  assert.match(material.textContent, /示例文档 6/)
  materialRows()[0].querySelector('button').callbacks.click()
  assert.equal(target.querySelector('.build-process-source').value, 'd6')
  assert.equal(document.activeElement, target.querySelector('.build-process-source'))
  view.unmount()
  view.mount(target, 'scope')
  assert.match(target.querySelector('.build-materials').textContent, /示例文档 6/)
  assert.doesNotMatch(target.querySelector('.build-materials').textContent, /示例文档 1/)
})

test('长回放按阶段、拖动和序号定位，暂停后从目标继续，退出恢复终态', async context => {
  const { connections, timer, timers } = browser(context)
  let now = 100
  context.mock.method(performance, 'now', () => now)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const id = 'long-replay'
  const events = Array.from({ length: 5541 }, (_, i) => legacyEvent(id, i + 1, {
    phase: i === 0 ? '规划' : i < 2099 ? '提取' : i < 5297 ? '核查' : i < 5540 ? '整理' : null,
    status: i === 5540 ? 'ready' : 'running', message: `公开事件 ${i + 1}`,
  }))
  context.mock.method(api, 'run', async () => ({ run: { ...run(id, 'ready'), phase: null },
    documents: [], plan: null, report: null, events, last_seq: events.length }))
  view.mount(target, id)
  await settled()
  const panel = target.querySelector('.build-progress')
  const click = label => find(panel, el => el.tag === 'button' && el.textContent === label).callbacks.click()
  const slider = panel.querySelector('.build-replay-slider')
  const number = panel.querySelector('.build-replay-number')
  const pins = panel.querySelectorAll('.build-stage-pin')
  click('回放过程')
  assert.equal(slider.max, '5541')
  assert.equal(pins[2].disabled, true)
  pins[4].callbacks.click()
  assert.equal(number.value, '5298')
  assert.equal(panel.querySelector('.orb').style.left, '80%')
  assert.equal(timers.size, 0)
  slider.value = '2100'
  slider.callbacks.input()
  assert.match(panel.querySelector('.build-replay-event').textContent, /公开事件 2100$/)
  slider.callbacks.change()
  assert.equal(panel.querySelector('.orb').style.left, '60%')
  click('继续')
  now += 1500
  await timer()
  assert.equal(number.value, '3699')
  assert.equal(panel.querySelector('.orb').style.left, '70%')
  assert.equal(panel.querySelector('.build-stage-path').dataset.spinning, 'true')
  number.reportValidity = () => Number(number.value) <= events.length
  number.value = '5542'
  click('跳转')
  assert.equal(slider.value, '3699')
  number.value = '5540'
  click('跳转')
  const beforePublish = parseFloat(panel.querySelector('.orb').style.left)
  assert.ok(beforePublish > 80 && beforePublish < 95)
  assert.equal(panel.querySelector('.build-finish').dataset.stageState, 'pending')
  number.value = '5541'
  number.callbacks.keydown({ key: 'Enter', preventDefault() {} })
  assert.equal(slider.value, '5541')
  assert.equal(timers.size, 0)
  click('上一步')
  assert.equal(number.value, '5540')
  click('结束回放')
  assert.equal(pins[2].disabled, false)
  assert.equal(panel.querySelector('.build-replay-actions').hidden, true)
  click('回放过程')
  now += 12000
  await timer()
  assert.equal(number.value, '5541')
  assert.equal(panel.querySelector('.build-stage-path').dataset.spinning, 'false')
  assert.equal(connections.length, 0)
})

test('历史回放只消费已保存事件，失败到终项才动、取消全程不警示', async context => {
  const { connections } = browser(context)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const history = (id, terminal) => [
    legacyEvent(id, 1, { phase: '规划', message: '起始记录' }),
    legacyEvent(id, 2, { phase: '核查', message: '实际核查，没有提取记录' }),
    legacyEvent(id, 3, { status: terminal, phase: null, message: '终态回执' }),
  ]
  context.mock.method(api, 'run', async id => {
    const status = id === 'failed-run' ? 'failed' : 'cancelled'
    return { run: { ...run(id, status), phase: null }, documents: [], plan: null, report: null,
      events: history(id, status), last_seq: 3 }
  })
  const process = () => target.querySelector('.build-progress')
  const orb = () => process().querySelector('.orb')
  const click = label => find(process(), el => el.tag === 'button' && el.textContent === label).callbacks.click()
  const records = () => process().querySelector('.build-history').textContent

  view.mount(target, 'failed-run')
  await settled()
  assert.equal(orb().dataset.motion, 'failed')
  assert.equal(orb().dataset.motionAnimated, 'false')
  click('回放过程')
  assert.equal(orb().dataset.motion, 'idle')
  assert.equal(orb().style.left, '0%')
  assert.match(records(), /1 条/)
  click('下一步')
  assert.equal(orb().style.left, '60%')
  assert.match(records(), /2 条/)
  assert.equal(process().querySelectorAll('.build-stage-pin')[1].dataset.stageState, 'pending')
  click('下一步')
  assert.match(records(), /3 条/)
  assert.equal(orb().dataset.motion, 'failed')
  assert.equal(orb().dataset.motionAnimated, 'true')

  view.mount(target, 'cancelled-run')
  await settled()
  assert.equal(orb().dataset.motion, 'stopped')
  click('回放过程')
  click('下一步')
  click('下一步')
  assert.equal(orb().dataset.motion, 'stopped')
  assert.equal(orb().dataset.motionAnimated, 'false')
  assert.equal(connections.length, 0)
})

test('终态补读失败保留已知构建详情，重试鲜活快照后恢复报告', async context => {
  const { connections } = browser(context)
  const target = new Element('main')
  const observed = []
  const view = new Builds({ runs: () => [], refresh: async () => {}, update: item => observed.push(item.status),
    showRun() {}, showVersion() {} }, {})
  const id = 'terminal-retry'
  const live = { run: { ...run(id, 'running'), phase: '整理' }, documents: [], plan: null, report: null,
    last_seq: 1, events: [legacyEvent(id, 1, { phase: '整理', message: '实际整理记录' })] }
  const terminalEvent = legacyEvent(id, 2, { status: 'ready', phase: null, message: '已确认发布' })
  const terminal = {
    ...live, run: { ...run(id, 'ready'), phase: null }, last_seq: 2, events: [...live.events, terminalEvent],
    report: { expected: 3, covered: 3, failures: [], issues: [], checks: ['重试取回最终构建报告'] },
  }
  let reads = 0
  context.mock.method(api, 'run', async () => {
    reads += 1
    if (reads === 2) throw new Error('终态详情暂时不可读')
    return structuredClone(reads < 4 ? live : terminal)
  })
  const retry = () => find(target, el => el.tag === 'button' && el.textContent === '重试').callbacks.click()

  view.mount(target, id)
  await settled()
  const process = target.querySelector('.build-progress')
  connections[0].emit(terminalEvent)
  await settled()
  assert.match(target.textContent, /已发布.*终态详情暂时不可读/)
  assert.equal(target.querySelector('.build-progress'), process)
  assert.deepEqual(observed, ['running', 'ready'])

  retry()
  await settled()
  assert.match(target.textContent, /读取的终态详情较旧/)
  assert.equal(target.querySelector('.build-progress'), process)
  retry()
  await settled()
  assert.match(target.textContent, /重试取回最终构建报告/)
  assert.doesNotMatch(target.textContent, /终态详情暂时不可读|读取的终态详情较旧/)
  assert.equal(target.querySelector('.build-progress'), process)
  assert.equal(connections.length, 1)
})

test('手动读取取得终态后关闭旧连接并忽略在途恢复快照', async context => {
  const { connections } = browser(context)
  const target = new Element('main')
  let dialogBody
  const dialog = { show: (_, body) => { dialogBody = body }, close() {} }
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, dialog)
  const id = 'snapshot-terminal'
  const recovering = Promise.withResolvers()
  const live = { run: { ...run(id, 'running'), phase: '核查' }, documents: [], plan: null, report: null,
    last_seq: 1, events: [legacyEvent(id, 1, { phase: '核查', message: '核查中' })] }
  const terminal = { ...live, last_seq: 2, run: { ...run(id, 'cancelled'), cancel_requested: true, phase: null },
    events: [...live.events, legacyEvent(id, 2, { status: 'cancelled', phase: null, message: '已取消' })],
    report: { expected: 2, covered: 1, failures: [], issues: [], checks: ['保留终态详情'] } }
  let reads = 0
  context.mock.method(api, 'run', async () => {
    reads += 1
    if (reads === 2) return recovering.promise
    return structuredClone(reads === 1 ? live : terminal)
  })
  context.mock.method(api, 'cancel', async () => ({ ...live.run, cancel_requested: true }))

  view.mount(target, id)
  await settled()
  const connection = connections[0]
  connection.onerror()
  await settled()
  assert.match(target.textContent, /正在恢复构建连接/)

  find(target, el => el.tag === 'button' && el.textContent === '取消构建').callbacks.click()
  await find(dialogBody, el => el.tag === 'button' && el.textContent === '确认取消').callbacks.click()
  assert.match(target.textContent, /已取消.*保留终态详情/)
  assert.doesNotMatch(target.textContent, /正在恢复构建连接/)

  recovering.resolve(structuredClone(live))
  await settled()
  assert.match(target.textContent, /已取消.*保留终态详情/)
  assert.doesNotMatch(target.textContent, /正在恢复构建连接|构建状态待核实/)
  assert.equal(connection.readyState, 2)
  assert.equal(connections.length, 1)
})

test('解疑、整理与发布检查时橙线跟随球心，久等或失败都不占终点', async context => {
  const { connections, timer, timers } = browser(context)
  let now = 0
  context.mock.method(performance, 'now', () => now)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const id = 'shared-phases'
  const events = [legacyEvent(id, 1, { phase: '解疑', status: 'running' })]
  context.mock.method(api, 'run', async () => ({
    run: { ...run(id, events.at(-1).status), phase: events.at(-1).phase },
    documents: [], plan: null, report: null, events: structuredClone(events), last_seq: events.length,
  }))
  view.mount(target, id)
  await settled()
  const emit = (phase, status = 'running') => {
    events.push(legacyEvent(id, events.length + 1, { phase, status }))
    connections[0].emit(events.at(-1))
  }
  const orb = target.querySelector('.build-stage-orb')
  const fill = target.querySelector('.build-stage-fill')
  const path = target.querySelector('.build-stage-path')
  assert.equal(target.querySelector('.build-stage-beam').parentElement, fill)
  assert.equal(path.dataset.flowing, 'true')
  const position = () => parseFloat(orb.style.left)
  const start = position()
  now += 15 * 60 * 1000
  await timer()
  assert.ok(start < position() && position() < 60)
  assert.equal(fill.style.width, orb.style.left)
  emit('整理')
  await timer()
  await timer()
  const entering = position()
  now += 90 * 60 * 1000
  await timer()
  assert.ok(80 <= entering && entering < position() && position() < 100)
  assert.equal(fill.style.width, orb.style.left)
  emit('发布检查')
  await timer()
  assert.ok(position() > 80 && position() < 100)
  assert.equal(fill.style.width, orb.style.left)
  assert.equal(target.querySelector('.build-finish').dataset.stageState, 'pending')
  emit(null, 'failed')
  await settled()
  assert.equal(orb.dataset.motion, 'failed')
  assert.equal(fill.style.width, '80%')
  assert.equal(fill.style.width, orb.style.left)
  assert.equal(target.querySelector('.build-finish').dataset.stageState, 'pending')
  assert.equal(path.dataset.flowing, 'false')
  assert.equal(timers.size, 0)
  view.unmount()
})

for (const status of ['ready', 'failed', 'cancelled']) {
  test('整理槽位在途时按终态处理到达光效 · ' + status, async context => {
    const { connections, timer } = browser(context)
    const target = new Element('main')
    const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
    const id = 'during-arrival'
    const events = [
      legacyEvent(id, 1, { phase: '核查', message: '已进入核查' }),
      legacyEvent(id, 2, { phase: '整理', message: '已进入整理' }),
      legacyEvent(id, 3, { status, phase: null, message: '终态回执' }),
    ]
    const snapshot = (terminal = false) => ({
      run: { ...run(id, terminal ? status : 'running'), phase: terminal ? null : '核查' },
      documents: [], plan: null, report: null, events: events.slice(0, terminal ? 3 : 1), last_seq: terminal ? 3 : 1,
    })
    let terminal = false
    context.mock.method(api, 'run', async () => structuredClone(snapshot(terminal)))

    view.mount(target, id)
    await settled()
    const orb = target.querySelector('.build-stage-orb')
    const stagePath = target.querySelector('.build-stage-path')
    connections[0].emit(events[1])
    assert.equal(stagePath.dataset.rolling, 'true')
    assert.equal(orb.style.left, '80%')
    assert.equal(orb.dataset.motion, 'idle')
    assert.equal(stagePath.dataset.flowing, 'true')

    terminal = true
    connections[0].emit(events[2])
    await settled()
    assert.equal(stagePath.dataset.flowing, 'false')
    if (status === 'ready') {
      assert.equal(stagePath.dataset.rolling, 'true')
      assert.equal(orb.dataset.motion, 'idle')
      await timer()
      assert.equal(orb.dataset.motion, 'success')
      assert.equal(orb.dataset.motionAnimated, 'true')
      await timer()
      assert.equal(orb.style.left, '100%')
      assert.equal(target.querySelector('.build-finish').dataset.stageState, 'current')
    } else {
      assert.equal(orb.style.left, '80%')
      assert.equal(stagePath.dataset.rolling, 'false')
      assert.equal(orb.dataset.motion, status === 'failed' ? 'failed' : 'stopped')
      assert.equal(orb.dataset.motionAnimated, String(status === 'failed'))
    }
  })
}

for (const mode of ['逐条订阅', '终态恢复快照']) {
  test('连续真实阶段按序到达并各反光一次，跳过没有事件的槽位 · ' + mode, async context => {
    const { connections, timers, timer } = browser(context)
    const target = new Element('main')
    const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
    const id = 'burst-stages'
    const events = ['规划', '提取', '解疑', '整理'].map((phase, index) => legacyEvent(id, index + 1, {
      status: 'running', phase, message: phase + '真实事件',
    }))
    const terminal = legacyEvent(id, 5, { status: 'ready', phase: null, message: '已发布' })
    let ready = false
    context.mock.method(api, 'run', async () => ({
      run: { ...run(id, ready ? 'ready' : 'running'), phase: ready ? null : '规划' },
      documents: [], plan: null, report: null, events: ready ? [...events, terminal] : [events[0]], last_seq: ready ? 5 : 1,
    }))
    view.mount(target, id)
    await settled()
    const orb = target.querySelector('.build-stage-orb')
    assert.equal(orb.style.left, '0%')
    assert.equal(timers.size, 0)
    ready = true
    if (mode === '逐条订阅') {
      events.slice(1).forEach(event => connections[0].emit(event))
      connections[0].emit(terminal)
    } else connections[0].onerror()
    await settled()

    assert.equal(orb.style.left, '20%')
    assert.equal(orb.dataset.motion, 'idle')
    assert.equal(target.querySelector('.build-process-status').textContent, '构建已发布')
    for (const [index, position] of ['20%', '40%', '80%', '100%'].entries()) {
      await timer()
      assert.equal(orb.style.left, position)
      assert.equal(orb.dataset.motion, 'success')
      assert.equal(orb.dataset.motionAnimated, 'true')
      await timer()
      if (index < 3) assert.equal(orb.dataset.motion, 'idle')
    }
    assert.equal(target.querySelectorAll('.build-stage-pin')[3].dataset.stageState, 'pending')
    assert.equal(timers.size, 0)
  })
}

test('减少动效与销毁会清理待播放轨迹，偏好恢复时从当前阶段继续', async context => {
  const { connections, timers, motionListeners, reduceMotion } = browser(context)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const id = 'reduce-motion'
  const event = (seq, phase) => legacyEvent(id, seq, { phase, message: phase + '事件' })
  const starting = event(1, '规划')
  context.mock.method(api, 'run', async () => ({
    run: { ...run(id, 'running'), phase: '规划' }, documents: [], plan: null, report: null, events: [starting], last_seq: 1,
  }))
  view.mount(target, id)
  await settled()
  const orb = target.querySelector('.build-stage-orb')
  const path = target.querySelector('.build-stage-path')
  connections[0].emit(event(2, '提取'))
  connections[0].emit(event(3, '解疑'))
  assert.equal(timers.size, 1)
  reduceMotion(true)
  assert.equal(path.dataset.flowing, 'false')
  assert.equal(timers.size, 0)
  assert.equal(orb.style.left, '40%')
  assert.equal(orb.dataset.motion, 'idle')
  connections[0].emit(event(4, '核查'))
  assert.equal(orb.style.left, '60%')
  assert.equal(orb.dataset.motionAnimated, 'false')
  reduceMotion(false)
  assert.equal(path.dataset.flowing, 'true')
  assert.equal(timers.size, 0)
  connections[0].emit(event(5, '整理'))
  assert.equal(timers.size, 1)
  view.unmount()
  assert.equal(path.dataset.flowing, 'false')
  assert.equal(timers.size, 0)
  assert.equal(motionListeners.size, 0)
  assert.equal(orb.dataset.motion, 'idle')
})

test('历史逐条进退和阶段跳转即时定位，退出清理播放并恢复静止快照', async context => {
  const { timers } = browser(context)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const id = 'replay-switch'
  const events = ['规划', '提取', '解疑', '整理'].map((phase, index) => legacyEvent(id, index + 1, {
    status: 'running', phase, message: phase + '真实事件',
  }))
  events.push(legacyEvent(id, 5, { status: 'ready', phase: null, message: '已发布' }))
  context.mock.method(api, 'run', async () => ({
    run: { ...run(id, 'ready'), phase: null }, documents: [], plan: null, report: null, events, last_seq: events.length,
  }))
  view.mount(target, id)
  await settled()
  const orb = target.querySelector('.build-stage-orb')
  const path = target.querySelector('.build-stage-path')
  const click = label => find(target, el => el.tag === 'button' && el.textContent === label).callbacks.click()
  assert.equal(orb.style.left, '100%')
  assert.equal(path.dataset.flowing, 'false')
  assert.equal(timers.size, 0)
  click('回放过程')
  assert.equal(orb.style.left, '0%')
  assert.equal(path.dataset.flowing, 'true')
  click('下一步')
  click('下一步')
  assert.equal(timers.size, 0)
  assert.equal(orb.style.left, '40%')
  assert.equal(path.dataset.flowing, 'false')
  click('上一步')
  assert.equal(timers.size, 0)
  assert.equal(orb.style.left, '20%')
  path.querySelectorAll('.build-stage-pin')[2].callbacks.click()
  assert.equal(orb.style.left, '40%')
  click('继续')
  assert.equal(timers.size, 1)
  assert.equal(path.dataset.flowing, 'true')
  click('结束回放')
  assert.equal(timers.size, 0)
  assert.equal(orb.style.left, '100%')
  assert.equal(orb.dataset.motion, 'idle')
  assert.equal(path.dataset.flowing, 'false')
})

test('解疑和整理回放按真实等待与工具权重推进，发布回执前保留距离', async context => {
  const { timer, timers } = browser(context)
  let now = 10
  context.mock.method(performance, 'now', () => now)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const id = 'timed-replay'
  const anchor = Date.UTC(2026, 11, 18)
  const events = [
    ['解疑', 0, null], ['解疑', 0, 'read_lines'], ['解疑', 0, 'edit_page'],
    ['解疑', 0, 'write_page'], ['解疑', 0, 'finish'], ['解疑', 800_000, 'resolve_issue'],
    ['整理', 1_000_000, null], ['整理', 1_000_000, 'edit_page'],
    ['整理', 1_000_000, 'write_page'], ['发布检查', 1_800_000, null], [null, 2_000_000, null],
  ].map(([phase, offset, tool], index) => legacyEvent(id, index + 1, {
    status: phase === null ? 'ready' : 'running', phase, tool, at: new Date(anchor + offset).toISOString(),
  }))
  context.mock.method(api, 'run', async () => ({
    run: { ...run(id, 'ready'), phase: null }, documents: [], plan: null, report: null, events, last_seq: events.length,
  }))
  view.mount(target, id)
  await settled()
  const panel = target.querySelector('.build-progress')
  const path = panel.querySelector('.build-stage-path')
  const fill = panel.querySelector('.build-stage-fill')
  const orb = panel.querySelector('.build-stage-orb')
  const slider = panel.querySelector('.build-replay-slider')
  const position = () => parseFloat(orb.style.left)
  const click = label => find(panel, el => el.tag === 'button' && el.textContent === label).callbacks.click()
  const seek = seq => {
    slider.value = String(seq)
    slider.callbacks.change()
  }

  click('回放过程')
  seek(3)
  assert.equal(position(), 40)
  click('下一步')
  const afterTool = position()
  assert.ok(afterTool > 40 && afterTool < 41)
  seek(4)
  assert.equal(position(), afterTool)
  click('下一步')
  assert.equal(position(), afterTool)
  click('继续')
  now += 750
  await timer()
  assert.equal(slider.value, '5')
  const afterWait = position()
  assert.ok(afterWait > afterTool && afterWait < 55)
  now += 750
  await timer()
  assert.equal(slider.value, '5')
  assert.ok(position() > afterWait && position() < 55)
  const stopped = position()
  click('暂停')
  assert.equal(path.dataset.flowing, 'false')
  assert.equal(position(), stopped)
  assert.equal(timers.size, 0)

  seek(8)
  assert.equal(position(), 80)
  click('下一步')
  assert.ok(position() > 80 && position() < 81)
  seek(10)
  assert.ok(Math.abs(position() - 94.8) < 0.000001)
  assert.equal(fill.style.width, orb.style.left)
  assert.equal(panel.querySelector('.build-finish').dataset.stageState, 'pending')
  click('继续')
  now += 610
  await timer()
  assert.equal(slider.value, '11')
  assert.equal(position(), 100)
  assert.equal(path.dataset.flowing, 'false')
  assert.equal(panel.querySelector('.build-finish').dataset.stageState, 'current')
  view.unmount()
  assert.equal(timers.size, 0)
})

test('历史提取和核查按计划内的成功回执去重，失败、未知批次和工具记录不推进批次', async context => {
  const { timer } = browser(context)
  let now = 0
  context.mock.method(performance, 'now', () => now)
  const target = new Element('main')
  const view = new Builds({ runs: () => [], refresh: async () => {}, update() {}, showRun() {}, showVersion() {} }, {})
  const id = 'batch-replay'
  const anchor = Date.UTC(2026, 11, 18)
  const events = [
    ['提取', 'extractor', 'b1', 'started', 0],
    ['提取', 'extractor', 'b1', 'failed', 10],
    ['提取', 'extractor', 'b1', 'succeeded', 20],
    ['提取', 'extractor', 'b1', 'succeeded', 30],
    ['提取', 'extractor', 'unknown', 'succeeded', 40],
    ['核查', 'analyzer', 'b2', 'started', 100],
    ['核查', 'analyzer', 'b2', undefined, 110],
    ['核查', 'analyzer', 'b2', 'succeeded', 120],
    ['整理', null, null, undefined, 200],
    [null, null, null, undefined, 250],
  ].map(([phase, agent, batch, batch_state, offset], index) => legacyEvent(id, index + 1, {
    phase, agent, batch, batch_state, attempt: batch ? index + 1 : undefined,
    tool: index === 6 ? 'read_lines' : null, status: phase === null ? 'ready' : 'running',
    at: new Date(anchor + offset * 1000).toISOString(),
  }))
  const plan = {
    steps: ['extractor', 'analyzer'].map(agent => ({ agent, task: '批次处理', inputs: ['b1', 'b2', 'b3'], depends_on: [] })),
  }
  context.mock.method(api, 'run', async () => ({
    run: { ...run(id, 'ready'), phase: null }, documents: [], plan, report: null, events, last_seq: events.length,
  }))
  view.mount(target, id)
  await settled()
  const panel = target.querySelector('.build-progress')
  const orb = panel.querySelector('.build-stage-orb')
  const slider = panel.querySelector('.build-replay-slider')
  const summary = panel.querySelector('.build-process-status')
  const click = label => find(panel, el => el.tag === 'button' && el.textContent === label).callbacks.click()
  click('回放过程')
  assert.equal(orb.style.left, '20%')
  now += 450
  await timer()
  assert.equal(slider.value, '2')
  assert.equal(orb.style.left, '20%')
  now += 900
  await timer()
  assert.equal(slider.value, '5')
  assert.equal(orb.style.left, '25%')
  assert.match(summary.textContent, /已完成 1 \/ 3 批/)
  now += 2000
  await timer()
  assert.equal(slider.value, '7')
  assert.equal(orb.style.left, '60%')
  now += 600
  await timer()
  assert.equal(slider.value, '8')
  assert.equal(orb.style.left, '65%')
  assert.match(summary.textContent, /已完成 1 \/ 3 批/)
  view.unmount()
})

test('专用网页只提交原任务编号续接，普通页面不显示入口', async context => {
  browser(context)
  const prior = run('original', 'cancelled')
  const dialog = uploadDialog()
  const host = uploadHost(() => [prior])
  const builds = context.mock.method(api, 'build', async () => run('next', 'queued'))
  const previews = context.mock.method(api, 'resumePreview', async () => resumePreview({
    mode: 'extractor', preview_digest: null,
  }))
  context.mock.method(api, 'run', async () => ({
    run: prior, documents: [], plan: null, last_seq: 0, events: [], report: null,
  }))
  for (const enabled of [false, true]) {
    document.querySelector = selector => enabled && selector.includes('wiki-resume-extraction') ? { content: 'true' } : null
    const target = new Element('main')
    const view = new Builds(host, dialog)
    view.mount(target, prior.run_id)
    await settled()
    assert.equal(target.textContent.includes('继续提取'), enabled)
    if (enabled) {
      clickUpload(target, '继续提取')
      await settled()
      assert.equal(builds.mock.callCount(), 0)
      await clickUpload(dialog.form, '确认外发并继续提取')
      assert.equal(builds.mock.callCount(), 1)
      const [form, key, library] = builds.mock.calls[0].arguments
      assert.deepEqual(form, { confirmed: true, resume_run_id: 'original' })
      assert.ok(key)
      assert.equal(library, 'book')
      assert.deepEqual(previews.mock.calls.map(call => call.arguments), [['original', 'book'], ['original', 'book']])
    } else assert.equal(previews.mock.callCount(), 0)
  }
})

function resumePreview(overrides = {}) {
  return { eligible: true, reasons: [], mode: 'resolver', resume_run_id: 'original', resume_stage: 'resolver',
    preview_digest: 'digest-one', successor_run_id: null, source_documents: 3, reused_batches: 4, frozen_issues: 6,
    isolated_changes: 0, derived_views: null, pending_checks: 4, ...overrides }
}

function resolverWorkspace(context) {
  browser(context)
  document.querySelector = selector => selector.includes('wiki-resume-extraction') ? { content: 'true' } : null
  const original = run('original', 'failed')
  const runs = [original]
  const shown = []
  const dialog = uploadDialog()
  const host = { ...uploadHost(() => runs), update: item => {
    if (!runs.some(run => run.run_id === item.run_id)) runs.push(item)
  }, showRun: id => shown.push(id) }
  const target = new Element('main')
  const view = new Builds(host, dialog)
  const snapshots = context.mock.method(api, 'run', async id => ({
    run: runs.find(run => run.run_id === id), documents: [], plan: null, last_seq: 0, events: [], report: null,
  }))
  return { original, runs, shown, dialog, host, target, view, snapshots }
}

test('续接预览携带同库请求头，集中解疑确认只序列化要求的四个字段', async context => {
  const preview = resumePreview()
  const fetches = context.mock.method(globalThis, 'fetch', async (_url, init) => init.method === 'POST'
    ? Response.json(run('next', 'queued'), { status: 202 }) : Response.json(preview))
  assert.deepEqual(await api.resumePreview('original', 'book'), preview)
  await api.build({ confirmed: true, resume_run_id: 'original', resume_stage: 'resolver', preview_digest: 'digest-one' },
    'confirmed-action', 'book')
  const [[path, read], [buildPath, write]] = fetches.mock.calls.map(call => call.arguments)
  assert.equal(path, '/api/v1/runs/original/resume-preview')
  assert.equal(read.method ?? 'GET', 'GET')
  assert.equal(new Headers(read.headers).get('X-Library-Id'), 'book')
  assert.equal(buildPath, '/api/v1/runs')
  assert.equal(write.method, 'POST')
  assert.equal(new Headers(write.headers).get('X-Library-Id'), 'book')
  assert.equal(new Headers(write.headers).get('Idempotency-Key'), 'confirmed-action')
  assert.deepEqual(Object.fromEntries(write.body), {
    confirmed: 'true', resume_run_id: 'original', resume_stage: 'resolver', preview_digest: 'digest-one',
  })
})

test('续接额外授权须显式勾选，多值按副本提交，重预览清空且防双击', async context => {
  const { original, shown, dialog, target, view } = resolverWorkspace(context)
  const rounds = ['round-alpha', 'round-beta']
  let preview = resumePreview({ preview_digest: 'digest-one', extra_rounds: rounds })
  context.mock.method(api, 'resumePreview', async () => preview)
  const receipt = Promise.withResolvers()
  const builds = context.mock.method(api, 'build', async () => {
    if (preview.preview_digest === 'digest-one') throw new ApiError(409, null)
    return receipt.promise
  })
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从集中解疑续接')
  await settled()
  assert.match(dialog.form.textContent, /我同意为这 2 个未完成请求各额外发送一次，可能重复计费/)
  assert.doesNotMatch(dialog.form.textContent, /round-alpha|round-beta/)
  const check = dialog.form.querySelector('.extra-rounds-consent')
  const confirm = dialog.form.querySelector('.primary')
  assert.ok(check)
  assert.ok(confirm)
  assert.equal(check.checked, false)
  assert.equal(confirm.disabled, true)
  const label = '确认外发并从集中解疑续接'
  await clickUpload(dialog.form, label)
  assert.equal(builds.mock.callCount(), 0)
  confirm.disabled = false
  await clickUpload(dialog.form, label)
  assert.equal(builds.mock.callCount(), 0)
  assert.equal(confirm.disabled, true)
  check.checked = true
  check.onchange()
  assert.equal(confirm.disabled, false)
  check.checked = false
  check.onchange()
  assert.equal(confirm.disabled, true)
  check.checked = true
  check.onchange()
  assert.equal(confirm.disabled, false)
  await clickUpload(dialog.form, label)
  assert.equal(builds.mock.callCount(), 1)
  assert.match(dialog.form.textContent, /续接状态已变化/)
  const nextRounds = ['round-gamma', 'round-delta', 'round-epsilon']
  preview = resumePreview({ preview_digest: 'digest-two', extra_rounds: nextRounds })
  await clickUpload(dialog.form, '重新预览')
  assert.match(dialog.form.textContent, /我同意为这 3 个未完成请求各额外发送一次，可能重复计费/)
  assert.doesNotMatch(dialog.form.textContent, /round-gamma|round-delta|round-epsilon/)
  const nextCheck = dialog.form.querySelector('.extra-rounds-consent')
  const nextConfirm = dialog.form.querySelector('.primary')
  assert.ok(nextCheck)
  assert.ok(nextConfirm)
  assert.equal(nextCheck.checked, false)
  assert.equal(nextConfirm.disabled, true)
  await clickUpload(dialog.form, label)
  assert.equal(builds.mock.callCount(), 1)
  nextCheck.checked = true
  nextCheck.onchange()
  assert.equal(nextConfirm.disabled, false)
  const pending = clickUpload(dialog.form, label)
  await clickUpload(dialog.form, label)
  assert.equal(builds.mock.callCount(), 2)
  receipt.resolve(run('next', 'queued'))
  await pending
  assert.deepEqual(shown, ['next'])
  assert.deepEqual(builds.mock.calls.map(call => call.arguments[0]), [
    { confirmed: true, resume_run_id: 'original', resume_stage: 'resolver', preview_digest: 'digest-one', extra_rounds: ['round-alpha', 'round-beta'] },
    { confirmed: true, resume_run_id: 'original', resume_stage: 'resolver', preview_digest: 'digest-two', extra_rounds: ['round-gamma', 'round-delta', 'round-epsilon'] },
  ])
  assert.notEqual(builds.mock.calls[0].arguments[0].extra_rounds, rounds)
  assert.notEqual(builds.mock.calls[1].arguments[0].extra_rounds, nextRounds)
  assert.notEqual(builds.mock.calls[0].arguments[1], builds.mock.calls[1].arguments[1])
})

test('提取预览阶段为resolver且带额外授权时零提交且不可勾选', async context => {
  const { original, dialog, target, view } = resolverWorkspace(context)
  const initial = resumePreview({
    mode: 'resolver',
    resume_stage: 'resolver',
    eligible: true,
    successor_run_id: null,
    extra_rounds: [],
  })
  const mismatched = resumePreview({
    mode: 'extractor',
    resume_stage: 'resolver',
    planning_required: false,
    delivery_status: 'confirmed',
    preview_digest: 'digest-mismatch',
    extra_rounds: ['round-mismatch'],
  })
  let calls = 0
  const previews = context.mock.method(api, 'resumePreview', async () => (++calls === 1 ? initial : mismatched))
  const builds = context.mock.method(api, 'build', async () => run('unexpected', 'queued'))
  view.mount(target, original.run_id)
  await settled()
  assert.equal(previews.mock.callCount(), 1)
  clickUpload(target, '从集中解疑续接')
  await settled()
  assert.equal(previews.mock.callCount(), 2)
  assert.match(dialog.form.textContent, /无法核实当前任务的续接预览/)
  assert.equal(dialog.form.querySelector('.extra-rounds-consent'), null)
  const primary = dialog.form.querySelector('.primary')
  if (primary) {
    assert.match(String(primary.textContent ?? ''), /重新读取|重新核对|重试|再次读取/)
    assert.doesNotMatch(String(primary.textContent ?? ''), /确认|继续|开始|提交/)
  }
  const buttons = typeof dialog.form.querySelectorAll === 'function'
    ? [...dialog.form.querySelectorAll('button')]
    : (primary ? [primary] : [])
  for (const btn of buttons) {
    assert.doesNotMatch(String(btn.textContent ?? ''), /确认|继续提取|从规划续接|从集中解疑续接|重跑|开始|提交/)
  }
  assert.doesNotMatch(dialog.form.textContent, /我同意为这|round-mismatch|确认后将向|仅在本机处理/)
  assert.equal(builds.mock.callCount(), 0)
})

test('预览通过后再改原对象字段，提交仍沿用已核验阶段与摘要', async context => {
  const { original, shown, dialog, target, view } = resolverWorkspace(context)
  const rounds = ['round-keep']
  const preview = resumePreview({
    mode: 'resolver',
    resume_stage: 'resolver',
    preview_digest: 'digest-original',
    extra_rounds: rounds,
  })
  context.mock.method(api, 'resumePreview', async () => preview)
  const builds = context.mock.method(api, 'build', async () => run('next-fixed', 'queued'))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从集中解疑续接')
  await settled()
  const check = dialog.form.querySelector('.extra-rounds-consent')
  const confirm = dialog.form.querySelector('.primary')
  assert.ok(check)
  assert.ok(confirm)
  assert.equal(check.checked, false)
  assert.equal(confirm.disabled, true)
  preview.mode = 'unavailable'
  preview.resume_stage = 'extractor'
  preview.preview_digest = 'digest-mutated'
  rounds.push('round-mutated')
  check.checked = true
  check.onchange()
  assert.equal(confirm.disabled, false)
  await clickUpload(dialog.form, '确认外发并从集中解疑续接')
  assert.equal(builds.mock.callCount(), 1)
  assert.deepEqual(shown, ['next-fixed'])
  assert.deepEqual(builds.mock.calls[0].arguments[0], {
    confirmed: true,
    resume_run_id: 'original',
    resume_stage: 'resolver',
    preview_digest: 'digest-original',
    extra_rounds: ['round-keep'],
  })
  assert.notEqual(builds.mock.calls[0].arguments[0].extra_rounds, rounds)
})

test('续接额外授权字段非法时拒绝提交且不展示勾选框', async context => {
  const { original, dialog, target, view } = resolverWorkspace(context)
  const cases = [
    resumePreview({ extra_rounds: 'not-array' }),
    resumePreview({ extra_rounds: ['round-a', 'round-a'] }),
    resumePreview({ extra_rounds: ['round-a', ''] }),
    resumePreview({ mode: 'extractor', preview_digest: null, planning_required: undefined, extra_rounds: ['round-a'] }),
    resumePreview({ extra_rounds: ['round-a'], local_publish: true }),
  ]
  let index = 0
  context.mock.method(api, 'resumePreview', async () => cases[index])
  const builds = context.mock.method(api, 'build', async () => run('unexpected', 'queued'))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从集中解疑续接')
  await settled()
  for (let i = 0; i < cases.length; i += 1) {
    if (i > 0) {
      index = i
      await clickUpload(dialog.form, '重新预览')
    }
    assert.match(dialog.form.textContent, /当前无法确认续接。/)
    assert.ok(!dialog.form.querySelector('.extra-rounds-consent'))
    assert.ok(!dialog.form.querySelector('.primary'))
  }
  assert.equal(builds.mock.callCount(), 0)
})

test('集中解疑续接先预览，取消零提交，过期后只读刷新，重复确认只提交一次', async context => {
  const { original, shown, dialog, target, view } = resolverWorkspace(context)
  let preview = resumePreview({ reasons: ['旧档拒绝参数未采集'] })
  context.mock.method(api, 'resumePreview', async () => preview)
  const receipt = Promise.withResolvers()
  const builds = context.mock.method(api, 'build', async () => {
    if (preview.preview_digest === 'digest-one') throw new ApiError(409, null)
    return receipt.promise
  })
  view.mount(target, original.run_id)
  await settled()
  assert.doesNotMatch(target.textContent, /继续提取/)
  clickUpload(target, '从集中解疑续接')
  await settled()
  assert.match(dialog.form.textContent, /原件数 3.*复用提取批数 4.*冻结疑问数 6.*隔离改动数 0.*重建派生视图数 未知/)
  assert.match(dialog.form.textContent, /旧档拒绝参数未采集/)
  clickUpload(dialog.form, '取消')
  assert.equal(builds.mock.callCount(), 0)
  clickUpload(target, '从集中解疑续接')
  await settled()
  const label = '确认外发并从集中解疑续接'
  await clickUpload(dialog.form, label)
  assert.match(dialog.form.textContent, /续接状态已变化/)
  preview = resumePreview({ preview_digest: 'digest-two' })
  await clickUpload(dialog.form, '重新预览')
  assert.equal(builds.mock.callCount(), 1)
  const pending = clickUpload(dialog.form, label)
  await clickUpload(dialog.form, label)
  assert.equal(builds.mock.callCount(), 2)
  receipt.resolve(run('next', 'queued'))
  await pending
  assert.deepEqual(shown, ['next'])
  assert.deepEqual(builds.mock.calls.map(call => call.arguments[0]), [
    { confirmed: true, resume_run_id: 'original', resume_stage: 'resolver', preview_digest: 'digest-one' },
    { confirmed: true, resume_run_id: 'original', resume_stage: 'resolver', preview_digest: 'digest-two' },
  ])
  assert.notEqual(builds.mock.calls[0].arguments[1], builds.mock.calls[1].arguments[1])
})

test('解疑续接丢回执后按原任务查回，切库期间不会抢走页面', async context => {
  const { original, runs, shown, dialog, host, target, view } = resolverWorkspace(context)
  const originalLibrary = host.library
  let other = false
  host.library = () => other ? { library_id: 'other', run_ids: [], archived: false } : originalLibrary()
  const successor = run('next', 'ready')
  let preview = resumePreview()
  context.mock.method(api, 'resumePreview', async () => preview)
  const receipt = Promise.withResolvers()
  const builds = context.mock.method(api, 'build', () => receipt.promise)
  host.refresh = async () => { if (!runs.includes(successor)) runs.push(successor) }
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从集中解疑续接')
  await settled()
  const pending = clickUpload(dialog.form, '确认外发并从集中解疑续接')
  other = true
  view.unmount()
  dialog.close()
  preview = resumePreview({ eligible: false, mode: 'unavailable', successor_run_id: 'next', preview_digest: null })
  receipt.reject(new ApiError(0, null))
  await pending
  assert.deepEqual(shown, [])
  other = false
  view.mount(target, original.run_id)
  clickUpload(target, '查回受理结果')
  await settled()
  assert.match(dialog.form.textContent, /原任务已有登记的最新后继 #next/)
  assert.deepEqual(shown, [])
  await clickUpload(dialog.form, '查看最新后继任务 #next')
  assert.deepEqual(shown, ['next'])
  assert.equal(builds.mock.callCount(), 1)
})

test('拒绝续接只展示依据，发前失败后可重新预览，同库历史区分未知和实耗为零', async context => {
  const { original, runs, shown, dialog, target, view, snapshots } = resolverWorkspace(context)
  const successor = run('next', 'failed')
  runs.push(successor)
  let preview = resumePreview({
    eligible: false, mode: 'unavailable', reasons: ['已发现生效处置'], successor_run_id: 'next', preview_digest: null,
  })
  context.mock.method(api, 'resumePreview', async () => preview)
  const builds = context.mock.method(api, 'build', async () => run('third', 'queued'))
  snapshots.mock.mockImplementation(async id => ({ run: runs.find(run => run.run_id === id),
    documents: [], plan: null, last_seq: 0, events: [], report: null,
    ...(id === 'next' ? { resume_stage: 'resolver', resume_run_id: 'original', pending_checks: 4,
      history: { elapsed_ms: 9500, active_ms: 9000, gap_ms: 500, model_ms: null, gaps: ['缺历史请求起止'],
        segments: [
          { run_id: 'original', status: 'failed', elapsed_ms: 8000, requests: null, input_tokens: null, output_tokens: null },
          { run_id: 'next', status: 'failed', elapsed_ms: 1000, requests: 0, input_tokens: 0, output_tokens: 0 },
        ] } } : {}),
  }))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '查看续接条件')
  await settled()
  assert.match(dialog.form.textContent, /已发现生效处置/)
  assert.doesNotMatch(dialog.form.textContent, /确认外发/)
  preview = resumePreview({ successor_run_id: 'next', preview_digest: 'digest-reopen' })
  await clickUpload(dialog.form, '重新预览')
  assert.equal(builds.mock.callCount(), 0)
  assert.match(dialog.form.textContent, /查看已受理的后继任务 #next/)
  await clickUpload(dialog.form, '确认外发并从集中解疑续接')
  assert.deepEqual(shown, ['third'])
  assert.equal(builds.mock.calls[0].arguments[0].preview_digest, 'digest-reopen')
  view.mount(target, 'next')
  await settled()
  assert.match(target.textContent, /本地核对.*待核查批数 4.*本次模型执行/)
  assert.match(target.textContent, /整条续接链.*模型请求时间（实际请求区间并集）未知/)
  assert.match(target.textContent, /实发请求 未知.*实发请求 0.*缺历史请求起止/)
  await clickUpload(target, '查看原任务 #original')
  assert.deepEqual(shown, ['third', 'original'])
})

function restartPreview(overrides = {}) {
  return resumePreview({
    mode: 'resolver_restart', successor_run_id: 'next',
    executed_stages: ['resolver', 'analyzer'], restart_stages: ['resolver', 'analyzer', 'organizer'],
    delivery_status: 'confirmed', ...overrides,
  })
}

test('原汇合点预览区分已执行和重新执行的阶段，未明送达时只允许重新预览', async context => {
  const { original, runs, dialog, target, view } = resolverWorkspace(context)
  runs.push(run('next', 'failed'))
  let preview = restartPreview({ eligible: false, preview_digest: null, delivery_status: 'uncertain',
    reasons: ['核查请求送达终态未明'] })
  context.mock.method(api, 'resumePreview', async () => preview)
  const builds = context.mock.method(api, 'build', async () => run('third', 'queued'))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '查看续接条件')
  await settled()
  assert.match(dialog.form.textContent, /原提取汇合任务 #original/)
  assert.match(dialog.form.textContent, /复用提取批数 4/)
  assert.match(dialog.form.textContent, /最近后继已进入.*解疑.*核查/)
  assert.match(dialog.form.textContent, /本次将重新执行.*解疑.*核查.*整理/)
  assert.match(dialog.form.textContent, /消耗模型额度/)
  assert.match(dialog.form.textContent, /送达终态未明/)
  assert.doesNotMatch(dialog.form.textContent, /确认外发/)
  assert.equal(builds.mock.callCount(), 0)

  preview = restartPreview()
  await clickUpload(dialog.form, '重新预览')
  assert.match(dialog.form.textContent, /从原提取汇合点重新开始/)
  const label = '确认外发并从原提取汇合点重新开始'
  const pending = clickUpload(dialog.form, label)
  await clickUpload(dialog.form, label)
  await pending
  assert.equal(builds.mock.callCount(), 1)
  const [form, key, library] = builds.mock.calls[0].arguments
  assert.deepEqual(form, { confirmed: true, resume_run_id: 'original', resume_stage: 'resolver',
    preview_digest: 'digest-one' })
  assert.ok(key)
  assert.equal(library, 'book')
})

test('已核实的后继只补缺批，预览不能仍提示重跑全部解疑', async context => {
  const { original, runs, dialog, target, view } = resolverWorkspace(context)
  runs.push(run('next', 'failed'))
  context.mock.method(api, 'resumePreview', async () => restartPreview({
    pending_checks: 2, restart_stages: ['analyzer', 'organizer'],
  }))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从待核查批次续接')
  await settled()
  assert.match(dialog.form.textContent, /待核查批数 2/)
  assert.match(dialog.form.textContent, /只补核待查批次/)
  assert.doesNotMatch(dialog.form.textContent, /全批核查|重新解疑|重新集中解疑|覆盖全部批次/)
})

test('缺少有效计划必须明示规划请求，确认携带规划与提取的预览摘要', async context => {
  const { original, dialog, target, view } = resolverWorkspace(context)
  const preview = resumePreview({ mode: 'extractor', resume_stage: 'extractor', planning_required: true,
    delivery_status: 'confirmed', reused_batches: 0 })
  context.mock.method(api, 'resumePreview', async () => preview)
  const builds = context.mock.method(api, 'build', async () => run('next', 'queued'))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从规划续接')
  await settled()
  assert.match(dialog.form.textContent, /先请求生成计划/)
  assert.equal(builds.mock.callCount(), 0)
  await clickUpload(dialog.form, '确认外发并从规划续接')
  assert.deepEqual(builds.mock.calls[0].arguments[0], { confirmed: true, resume_run_id: 'original',
    resume_stage: 'extractor', preview_digest: preview.preview_digest })
})

test('已交付整理在本机复验并登记，不能再提示外发或产生新用量', async context => {
  const { original, runs, dialog, target, view } = resolverWorkspace(context)
  runs.push(run('next', 'failed'))
  context.mock.method(api, 'resumePreview', async () => restartPreview({
    pending_checks: 0, restart_stages: [], local_publish: true,
    executed_stages: ['resolver', 'analyzer', 'organizer'], reasons: [],
  }))
  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '本机复核并登记')
  await settled()
  assert.match(dialog.form.textContent, /确认本机复核并登记/)
  assert.match(dialog.form.textContent, /不发出模型请求/)
  assert.doesNotMatch(dialog.form.textContent, /确认外发|产生新的用量|消耗模型额度/)
})

test('后继任务只允许返回同库原提取汇合任务确认，不从后继提交', async context => {
  const { runs, shown, dialog, target, view } = resolverWorkspace(context)
  runs.push(run('next', 'failed'))
  context.mock.method(api, 'resumePreview', async () => resumePreview({
    eligible: false, mode: 'unavailable', preview_digest: null, successor_run_id: null,
    reasons: ['请到原提取汇合任务预览'],
  }))
  const builds = context.mock.method(api, 'build', async () => run('third', 'queued'))
  view.mount(target, 'next')
  await settled()
  clickUpload(target, '查看续接条件')
  await settled()
  assert.match(dialog.form.textContent, /请到原提取汇合任务预览/)
  assert.doesNotMatch(dialog.form.textContent, /确认外发/)
  await clickUpload(dialog.form, '查看原提取汇合任务 #original')
  assert.deepEqual(shown, ['original'])
  assert.equal(builds.mock.callCount(), 0)
})

test('原汇合点的新确认丢回执后，已有后继不算新受理，查回时不重新提交', async context => {
  const { original, runs, shown, dialog, host, target, view } = resolverWorkspace(context)
  runs.push(run('next', 'failed'))
  let preview = restartPreview()
  context.mock.method(api, 'resumePreview', async () => preview)
  const latest = run('third', 'queued')
  host.refresh = async () => { if (!runs.includes(latest)) runs.push(latest) }
  const builds = context.mock.method(api, 'build', async () => { throw new ApiError(0, null) })

  view.mount(target, original.run_id)
  await settled()
  clickUpload(target, '从原提取汇合点重新开始')
  await settled()
  await clickUpload(dialog.form, '确认外发并从原提取汇合点重新开始')
  await settled()
  assert.match(dialog.form.textContent, /受理结果仍待核实/)
  assert.doesNotMatch(dialog.form.textContent, /确认外发|查看最新后继任务 #next/)

  preview = resumePreview({ eligible: false, mode: 'unavailable', preview_digest: null, successor_run_id: 'third' })
  await clickUpload(dialog.form, '查回受理结果')
  await clickUpload(dialog.form, '查看最新后继任务 #third')
  assert.deepEqual(shown, ['third'])
  assert.equal(builds.mock.callCount(), 1)
})

function uploadHost(runs, current = null) {
  return { runs, allRuns: runs, library: () => ({ library_id: 'book', name: '合成知识库', archived: false,
    current_run_id: current, run_ids: runs().map(item => item.run_id) }), refresh: async () => {},
  update() {}, showRun() {}, showVersion() {} }
}

function clickUpload(form, label) {
  return find(form, element => element.tag === 'button' && element.textContent === label).callbacks.click()
}

function uploadDialog() {
  return {
    clicks: 0,
    show(title, form) {
      this.close()
      this.title = title
      this.form = form
      form.isConnected = true
      const file = find(form, element => element.type === 'file')
      if (file) file.click = () => { this.clicks++ }
    },
    close() { if (this.form) this.form.isConnected = false },
    files(...files) {
      const picker = find(this.form, element => element.type === 'file')
      picker.files = files
      picker.callbacks.change()
      assert.equal(picker.value, '')
    },
    confirm() {
      const confirm = find(this.form.querySelector('.outbound'), element => element.type === 'checkbox')
      assert.equal(Boolean(confirm.checked), false)
      confirm.checked = true
      confirm.callbacks.change()
    },
    send() { return this.form.callbacks.submit({ preventDefault() {} }) },
  }
}

test('读取原版资料返回不匹配版本号时阻止提交并保留待核对文件，重试匹配后正常显示', async context => {
  browser(context)
  const previous = run('base', 'ready')
  const first = Promise.withResolvers()
  const second = Promise.withResolvers()
  let calls = 0
  const lookup = context.mock.method(api, 'runDocuments', () => (++calls === 1 ? first.promise : second.promise))
  const builds = context.mock.method(api, 'build', async () => run('accepted-retry', 'queued'))
  const dialog = uploadDialog()
  const view = new Builds(uploadHost(() => [previous], previous.run_id), dialog)
  view.upload(previous.run_id)
  const { form } = dialog
  assert.deepEqual(lookup.mock.calls[0].arguments, ['base'])
  const pending = new File(['待核对正文'], '新增补录.csv')
  dialog.files(pending)
  assert.match(form.querySelector('.build-upload-list').textContent, /待核对.*新增补录\.csv/)
  first.resolve({ run_id: 'other', documents: [{ doc_id: 'w1', name: '错版资料.txt' }] })
  await settled()
  assert.match(form.textContent, /资料清单与所选发布版本不一致/)
  assert.equal(form.textContent.includes('错版资料.txt'), false)
  assert.match(form.querySelector('.build-upload-list').textContent, /待核对.*新增补录\.csv/)
  const confirm = find(form.querySelector('.outbound'), el => el.type === 'checkbox')
  assert.equal(confirm.disabled, true)
  await dialog.send()
  assert.equal(builds.mock.callCount(), 0)
  const retry = find(form, element => element.tag === 'button' && /重试|重新加载|重新读取|重新获取|再试|retry/i.test(element.textContent ?? ''))
  assert.ok(retry)
  retry.callbacks.click()
  assert.equal(lookup.mock.callCount(), 2)
  assert.deepEqual(lookup.mock.calls[1].arguments, ['base'])
  second.resolve({ run_id: previous.run_id, documents: [{ doc_id: 'd1', name: '正确资料.txt' }] })
  await settled()
  assert.equal(form.textContent.includes('资料清单与所选发布版本不一致'), false)
  assert.equal(form.textContent.includes('错版资料.txt'), false)
  assert.match(form.textContent, /正确资料\.txt/)
  assert.match(form.querySelector('.build-upload-list').textContent, /新增补录\.csv/)
  const readyConfirm = find(form.querySelector('.outbound'), el => el.type === 'checkbox')
  assert.equal(readyConfirm.disabled, false)
  assert.equal(readyConfirm.checked, false)
})

test('上传入口锁定当前库，取消文件对话框可重选，案例与上传清单各自保留', async context => {
  browser(context)
  const builds = context.mock.method(api, 'build', async () => run('accepted-upload', 'queued'))
  const cases = context.mock.method(api, 'samples', async () => [{ sample_id: 'trial', name: '合成案例',
    documents: [{ name: '案例资料.txt' }] }])
  const dialog = uploadDialog()
  const view = new Builds(uploadHost(() => []), dialog)
  view.upload()
  const { form } = dialog
  assert.equal(dialog.title, '上传文档')
  assert.equal(dialog.clicks, 0)
  assert.equal(form.querySelector('.build-upload-target').disabled, true)
  assert.match(form.querySelector('.build-upload-target').textContent, /合成知识库/)
  const input = find(form, element => element.type === 'file')
  assert.equal(input.hidden, true)
  assert.equal(input.multiple, true)
  assert.equal(input.accept, '.txt,.md,.csv')
  clickUpload(form, '选择文件')
  assert.equal(dialog.clicks, 1)

  const first = new File(['甲'], '同名公告.txt')
  const second = new File(['乙'], '同名公告.TXT')
  dialog.files(first, second)
  assert.match(form.textContent, /同名公告.TXT 已在新增清单中/)
  assert.match(form.querySelector('.outbound').textContent, /1 份新增文件/)
  assert.doesNotMatch(form.querySelector('.outbound').textContent, /同名公告/)
  clickUpload(form, '添加示例资料')
  await settled()
  assert.equal(cases.mock.callCount(), 1)
  const sample = form.querySelectorAll('select').at(-1)
  sample.value = 'trial'
  sample.callbacks.change()
  assert.match(form.querySelector('.build-upload-list').textContent, /案例资料/)
  clickUpload(form, '返回上传文档')
  assert.match(form.querySelector('.build-upload-list').textContent, /同名公告.txt/)
  await dialog.send()
  assert.equal(builds.mock.callCount(), 0)
  dialog.confirm()
  await dialog.send()
  assert.deepEqual(builds.mock.calls[0].arguments[0], { confirmed: true, files: [first] })
  assert.equal(builds.mock.calls[0].arguments[2], 'book')
})

test('当前基础版本全量保留，删后再选同名仍须确认替换，撤销后整单重新确认', async context => {
  browser(context)
  const previous = run('base', 'ready')
  const receipt = Promise.withResolvers()
  const lookup = context.mock.method(api, 'runDocuments', () => receipt.promise)
  const builds = context.mock.method(api, 'build', async () => run('accepted-append', 'queued'))
  let list = [previous]
  const shown = []
  const host = { ...uploadHost(() => list, previous.run_id), showRun: id => shown.push(id) }
  const dialog = uploadDialog()
  const view = new Builds(host, dialog)
  view.upload(previous.run_id)
  const { form } = dialog
  assert.equal(dialog.title, '添加文档')
  assert.equal(dialog.clicks, 0)
  assert.deepEqual(lookup.mock.calls[0].arguments, ['base'])
  const added = new File(['模拟'], '新增.csv')
  dialog.files(added)
  assert.match(form.querySelector('.build-upload-list').textContent, /待核对.*新增\.csv/)
  const confirm = find(form.querySelector('.outbound'), el => el.type === 'checkbox')
  assert.equal(confirm.disabled, true)
  const documents = [{ doc_id: 'd1', name: '公告甲.txt' }, { doc_id: 'd2', name: '公告乙.txt' }]
  receipt.resolve({ run_id: previous.run_id, documents })
  await settled()
  assert.equal(confirm.disabled, false)
  assert.equal(confirm.checked, false)
  const remove = name => find(form, item => item.attributes['aria-label'] === '移除 ' + name).callbacks.click()
  remove('公告甲.txt')
  assert.match(form.textContent, /移除 1/)
  const replacement = new File(['替换正文'], '公告甲.TXT')
  dialog.files(replacement)
  assert.match(form.textContent, /替换仅影响新版本/)
  assert.equal(confirm.disabled, true)
  await dialog.send()
  assert.equal(builds.mock.callCount(), 0)
  clickUpload(form, '跳过')
  assert.match(form.textContent, /移除 1/)
  dialog.files(replacement)
  clickUpload(form, '确认替换')
  dialog.confirm()
  clickUpload(form, '撤销替换')
  assert.equal(confirm.checked, false)
  assert.match(form.textContent, /保留 2/)
  dialog.files(replacement)
  clickUpload(form, '确认替换')
  dialog.confirm()
  await dialog.send()
  assert.deepEqual(builds.mock.calls[0].arguments[0], {
    confirmed: true, base_run_id: 'base', keep_ids: ['d2'], files: [added, replacement],
  })
  assert.equal(await builds.mock.calls[0].arguments[0].files[1].text(), '替换正文')
  assert.deepEqual(documents.map(doc => doc.doc_id), ['d1', 'd2'])

  list = [previous, run('current', 'running')]
  view.upload(previous.run_id)
  assert.deepEqual(shown, ['accepted-append', 'current'])
  assert.equal(dialog.clicks, 0)
})

test('不同基础版本保留独立草稿，延迟返回只加载其归属版本，关闭后丢弃', async context => {
  browser(context)
  const old = { ...run('old', 'ready'), created_at: '2026-01-01' }
  const latest = { ...run('latest', 'ready'), created_at: '2026-02-01' }
  const delayed = Promise.withResolvers()
  context.mock.method(api, 'runDocuments', async id => id === 'old' ? delayed.promise : ({ run_id: latest.run_id,
    documents: [{ doc_id: 'd1', name: '最新资料.txt' }] }))
  const dialog = uploadDialog()
  const view = new Builds(uploadHost(() => [old, latest], latest.run_id), dialog)
  view.upload()
  await settled()
  const { form } = dialog
  const base = form.querySelectorAll('select')[1]
  const switchTo = id => { base.value = id; base.callbacks.change() }
  dialog.files(new File(['仅新版'], '新版追加.txt'))
  dialog.confirm()
  switchTo('old')
  assert.match(form.textContent, /之后版本的资料变更不会自动带入/)
  dialog.files(new File(['仅历史版'], '历史版追加.txt'))
  switchTo('latest')
  delayed.resolve({ run_id: old.run_id, documents: [{ doc_id: 'd2', name: '历史资料.txt' }] })
  await settled()
  assert.match(form.querySelector('.build-upload-list').textContent, /新版追加.txt/)
  assert.doesNotMatch(form.querySelector('.build-upload-list').textContent, /历史/)
  assert.equal(find(form.querySelector('.outbound'), el => el.type === 'checkbox').checked, false)
  switchTo('old')
  assert.match(form.querySelector('.build-upload-list').textContent, /历史版追加.txt.*历史资料.txt/)
  assert.doesNotMatch(form.querySelector('.build-upload-list').textContent, /新版追加.txt/)
  dialog.close()
  view.upload()
  await settled()
  assert.doesNotMatch(dialog.form.querySelector('.build-upload-list').textContent, /追加.txt/)
})

test('上传清单保留每页4条，支持输入页码回车与跳转按钮、防越界非整数及误提交，筛选后页码正确且保留已选', async context => {
  browser(context)
  const previous = run('base-pages', 'ready')
  const documents = [
    { doc_id: 'd1', name: '资料01.txt' },
    { doc_id: 'd2', name: '资料02.txt' },
    { doc_id: 'd3', name: '重点03.txt' },
    { doc_id: 'd4', name: '资料04.txt' },
    { doc_id: 'd5', name: '重点05.txt' },
    { doc_id: 'd6', name: '资料06.txt' },
    { doc_id: 'd7', name: '重点07.txt' },
    { doc_id: 'd8', name: '资料08.txt' },
    { doc_id: 'd9', name: '重点09.txt' },
  ]
  context.mock.method(api, 'runDocuments', async id => ({ run_id: id, documents }))
  const builds = context.mock.method(api, 'build', async () => run('accepted-page', 'queued'))
  const dialog = uploadDialog()
  const view = new Builds(uploadHost(() => [previous], previous.run_id), dialog)
  view.upload(previous.run_id)
  await settled()
  const { form } = dialog
  assert.equal(dialog.clicks, 0)
  dialog.files(new File(['新重点'], '重点00.txt'))
  assert.match(form.textContent, /第 1–4 份，共 10 份/)
  assert.match(form.textContent, /1 \/ 3/)
  assert.equal(form.querySelector('.build-upload-page').value, '1')

  form.querySelector('.build-upload-page').value = '3'
  clickUpload(form, '跳转')
  assert.match(form.textContent, /第 9–10 份，共 10 份/)
  assert.match(form.textContent, /3 \/ 3/)
  assert.equal(form.querySelector('.build-upload-page').value, '3')
  assert.equal(builds.mock.calls.length, 0)

  let prevented = false
  const pageInputOn3 = form.querySelector('.build-upload-page')
  pageInputOn3.value = '2'
  pageInputOn3.callbacks.keydown({ key: 'Enter', preventDefault() { prevented = true } })
  assert.equal(prevented, true)
  assert.match(form.textContent, /第 5–8 份，共 10 份/)
  assert.match(form.textContent, /2 \/ 3/)
  assert.equal(form.querySelector('.build-upload-page').value, '2')
  assert.equal(builds.mock.calls.length, 0)

  for (const invalid of ['0', '9', '1.5', 'abc', '-1', '']) {
    let invalidPrevented = false
    const currentInput = form.querySelector('.build-upload-page')
    currentInput.value = invalid
    currentInput.callbacks.keydown({ key: 'Enter', preventDefault() { invalidPrevented = true } })
    assert.equal(invalidPrevented, true)
    assert.match(form.textContent, /2 \/ 3/)
    assert.equal(form.querySelector('.build-upload-page').value, '2')

    const retryInput = form.querySelector('.build-upload-page')
    retryInput.value = invalid
    clickUpload(form, '跳转')
    assert.match(form.textContent, /2 \/ 3/)
    assert.equal(form.querySelector('.build-upload-page').value, '2')
  }
  assert.equal(builds.mock.calls.length, 0)

  form.querySelector('.build-upload-page').value = '3'
  clickUpload(form, '跳转')
  assert.match(form.textContent, /3 \/ 3/)

  const currentPageInput = form.querySelector('.build-upload-page')
  const search = Array.from(form.querySelectorAll('input')).find(
    el => el !== currentPageInput && el.type !== 'file' && el.type !== 'checkbox',
  )
  search.value = '重点'
  ;(search.callbacks.input ?? search.callbacks.change)({ target: search })
  assert.match(form.textContent, /共 5 份/)
  assert.match(form.textContent, /[12] \/ 2/)

  form.querySelector('.build-upload-page').value = '2'
  clickUpload(form, '跳转')
  assert.match(form.textContent, /第 5–5 份，共 5 份/)
  assert.match(form.textContent, /2 \/ 2/)
  assert.equal(form.querySelector('.build-upload-page').value, '2')

  form.querySelector('.build-upload-page').value = '3'
  clickUpload(form, '跳转')
  assert.match(form.textContent, /2 \/ 2/)
  assert.equal(form.querySelector('.build-upload-page').value, '2')

  form.querySelector('.build-upload-page').value = '1'
  clickUpload(form, '跳转')
  assert.match(form.textContent, /第 1–4 份，共 5 份/)
  assert.match(form.textContent, /1 \/ 2/)
  assert.match(form.querySelector('.build-upload-list').textContent, /重点00\.txt/)

  search.value = ''
  ;(search.callbacks.input ?? search.callbacks.change)({ target: search })
  assert.match(form.textContent, /第 1–4 份，共 10 份/)
  assert.match(form.textContent, /1 \/ 3/)

  dialog.confirm()
  form.querySelector('.build-upload-page').value = '2'
  clickUpload(form, '跳转')
  assert.match(form.textContent, /2 \/ 3/)
  assert.equal(find(form.querySelector('.outbound'), el => el.type === 'checkbox').checked, true)
  await dialog.send()
  assert.equal(builds.mock.calls.length, 1)
  assert.equal(builds.mock.calls[0].arguments[0].files.length, 1)
  assert.equal(builds.mock.calls[0].arguments[0].files[0].name, '重点00.txt')
  assert.equal(await builds.mock.calls[0].arguments[0].files[0].text(), '新重点')
})

test('回执不明锁定原弹窗，只有在同库重新核对历史后才允许发起新动作', async context => {
  browser(context)
  const builds = context.mock.method(api, 'build', async () => { throw new ApiError(0, null) })
  const show = []
  const host = { ...uploadHost(() => []), showRun: id => show.push(id) }
  const dialog = uploadDialog()
  const view = new Builds(host, dialog)
  view.upload()
  const file = new File(['合成资料'], '样例.txt')
  dialog.files(file)
  dialog.confirm()
  await dialog.send()
  assert.match(dialog.form.textContent, /回执待核实/)
  await dialog.send()
  assert.equal(builds.mock.callCount(), 1)
  clickUpload(dialog.form, '查看构建记录')
  assert.deepEqual(show, [''])
  view.upload()
  dialog.files(file)
  dialog.confirm()
  await dialog.send()
  assert.equal(builds.mock.callCount(), 1)
  const acknowledge = find(dialog.form, element => element.type === 'checkbox')
  acknowledge.checked = true
  acknowledge.callbacks.change()
  await dialog.send()
  assert.equal(builds.mock.callCount(), 2)
  assert.notEqual(builds.mock.calls[1].arguments[1], builds.mock.calls[0].arguments[1])
})
test('构建受理前关闭弹窗仍取得真实终态，且不抢回工作空间', async context => {
  browser(context)
  const receipt = Promise.withResolvers()
  context.mock.method(api, 'build', () => receipt.promise)
  const observed = []
  const host = { ...uploadHost(() => []), update: value => observed.push(value.status),
    showRun: () => assert.fail('用户已离开弹窗') }
  const dialog = uploadDialog()
  const view = new Builds(host, dialog)
  const id = 'accepted-after-close'
  const read = context.mock.method(api, 'run', async () => ({
    run: run(id, 'ready'), events: [], last_seq: 0, documents: [],
  }))
  view.upload()
  dialog.files(new File(['合成正文'], '制度.txt'))
  dialog.confirm()
  const pending = dialog.send()
  dialog.close()
  receipt.resolve(run(id, 'queued'))
  await pending
  await settled()
  assert.equal(read.mock.callCount(), 1)
  assert.deepEqual(observed, ['queued', 'ready'])
})
