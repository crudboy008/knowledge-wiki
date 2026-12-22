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

const clientUrl = moduleUrl('../src/api/client.ts')
const domUrl = moduleUrl('../src/dom.ts', { './api/client': clientUrl })
const { api, ApiError, isAnswer } = await import(clientUrl)
const { Conversation } = await import(moduleUrl('../src/chat.ts', {
  './api/client': clientUrl,
  './api/stream': moduleUrl('../src/api/stream.ts', { './client': clientUrl }),
  './dom': domUrl,
  './chat-motion.css': scriptUrl(''),
  './chat-timing': moduleUrl('../src/chat-timing.ts', { './dom': domUrl }),
  './motion': scriptUrl(`import { node } from ${JSON.stringify(domUrl)}
export function orb(state, startedAt) {
  const ball = node('span', 'orb')
  ball.dataset.motion = state
  ball.dataset.started = startedAt
  return ball
}`),
  './pager': moduleUrl('../src/pager.ts'),
  // 执行对话提供的引用匹配规则，Markdown 分词和净化由阅读用例另验。
  './markdown': scriptUrl(`import { button, node } from ${JSON.stringify(domUrl)}
export function markdown(value, reference) {
  const block = node('div', 'markdown')
  let offset = 0
  for (const match of value.matchAll(reference.pattern)) {
    const [marker] = match
    const target = reference.resolve(marker)
    block.append(value.slice(offset, match.index), target ? button(target.label, target.open, 'inline-reference') : marker)
    offset = match.index + marker.length
  }
  block.append(value.slice(offset))
  return block
}`),
  './model-route': moduleUrl('../src/model-route.ts'),
  './reading': scriptUrl(`import { node } from ${JSON.stringify(domUrl)}
export const documentReader = null, evidenceReader = (run, citation) => node('p', '', run + ' / ' + citation)`),
}))
const samples = JSON.parse(readFileSync(new URL('../../contracts/examples/接口契约样例.json', import.meta.url), 'utf8'))
const chat = samples.chat_created.payload
const running = samples.turn_running.payload
const done = { ...running, wiki: samples.answer_done.payload.result }
const settle = () => new Promise(resolve => setImmediate(resolve))

function conversation(turn = running) {
  const view = new Conversation({ refresh: async () => true }, {})
  view.chat = chat
  view.turns = [turn]
  return view
}

test('密钥未配置时拦截提问、新对照及重试，保留已有对照的查看入口', async context => {
  const deepSeek = 'DeepSeek 官方 API · DeepSeek V4.1 Flash'
  const unavailable = '模型服务未配置，请在服务端配置模型与密钥后重启服务。已有知识可阅读。'
  let route = deepSeek
  const original = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'document', { configurable: true, value: {
    querySelector(selector) {
      const content = selector.includes('wiki-model-ready') ? 'false' : route
      return content ? { content } : null
    },
  } })
  context.after(() => {
    if (original) Object.defineProperty(globalThis, 'document', original)
    else delete globalThis.document
  })
  const ask = context.mock.method(api, 'ask', async () => assert.fail('不能外发问题'))
  const compare = context.mock.method(api, 'compare', async () => assert.fail('不能发起对照'))
  const missingDocument = globalThis.document
  for (const extraRoute of ['千问 · qwen-plus', '自定义模型服务 · custom-model', undefined]) {
    route = extraRoute
    const blocked = conversation({ ...done, raw: null })
    blocked.input = { value: '收购金额是多少？' }
    blocked.send = {}
    blocked.updateComposer()
    assert.equal(blocked.send.disabled, true)
    await blocked.ask(blocked.input.value)
    await blocked.compare(blocked.turns[0])
    assert.equal(blocked.drawer, null)
  }
  if (original) Object.defineProperty(globalThis, 'document', original)
  else delete globalThis.document
  let mounted = conversation()
  mounted.turns = []
  mountComposer(context, mounted)
  const baseQuery = document.querySelector?.bind(document)
  let ready = 'false'
  document.querySelector = selector => {
    if (selector.includes('wiki-model-')) {
      const content = selector.includes('wiki-model-ready') ? ready : route
      return content ? { content } : null
    }
    return baseQuery ? baseQuery(selector) : null
  }
  for (const [nextRoute, nextReady, wording] of [
    [deepSeek, 'true', `问题将发送至${deepSeek}`],
    [deepSeek, 'false', unavailable],
    ['千问 · qwen-plus', 'true', '问题将发送至千问 · qwen-plus'],
    ['千问 · qwen-plus', 'false', unavailable],
    ['自定义模型服务 · custom-model', 'true', '问题将发送至自定义模型服务 · custom-model'],
    ['自定义模型服务 · custom-model', 'false', unavailable],
    [undefined, undefined, '问题将发送至当前配置的模型服务'],
    [undefined, 'false', unavailable],
  ]) {
    route = nextRoute
    ready = nextReady
    mounted = conversation()
    mounted.turns = []
    mounted.target = document.createElement('main')
    mounted.target.attached = true
    mounted.mountChat()
    assert.ok(mounted.target.textContent.includes(wording))
    if (nextRoute !== deepSeek) assert.ok(!mounted.target.textContent.includes('DeepSeek'))
    mounted.input.value = '收购金额是多少？'
    mounted.updateComposer()
    assert.equal(Boolean(mounted.send.disabled), nextReady === 'false')
  }
  route = deepSeek
  Object.defineProperty(globalThis, 'document', { configurable: true, value: missingDocument })
  const view = conversation({ ...done, raw: null })
  view.input = { value: '收购金额是多少？' }
  view.send = {}
  view.updateComposer()
  assert.equal(view.send.disabled, true)
  await view.ask(view.input.value)
  await view.compare(view.turns[0])
  assert.equal(view.drawer, null)
  for (const status of ['done', 'failed', 'stopped']) {
    const raw = { ...done.wiki, mode: 'raw', status }
    const turn = { ...done, raw }
    view.turns = [turn]
    await view.compare(turn)
    assert.deepEqual(view.drawer, { kind: 'comparison', turn: turn.turn_no, mode: 'raw' })
  }
  assert.equal(ask.mock.callCount(), 0)
  assert.equal(compare.mock.callCount(), 0)
})

function localStream(context) {
  const connections = []
  const timers = new Map()
  let timerNo = 0
  class EventSource {
    static CLOSED = 2
    readyState = 0
    constructor(url) {
      this.url = url
      connections.push(this)
    }
    close() {
      this.readyState = EventSource.CLOSED
    }
    deliver(data) {
      this.onmessage({ lastEventId: String(data.seq), data: JSON.stringify(data) })
    }
  }
  const globals = {
    EventSource,
    navigator: { onLine: true },
    window: {
      innerWidth: 1440, innerHeight: 900,
      setTimeout(fn) {
        timers.set(++timerNo, fn)
        return timerNo
      },
      clearTimeout: id => timers.delete(id),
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
  return { connections, timers }
}

function localTalk(context, view) {
  class Element extends EventTarget {
    children = []
    dataset = {}
    scrollTop = 0
    scrollHeight = 0
    clientHeight = 0
    classList = {
      add: name => { this.className += ` ${name}` },
      contains: name => this.className?.split(' ').includes(name),
      toggle: () => {},
    }
    attributes = {}
    attached = false

    constructor(tag) { super(); this.tag = tag }
    append(...children) {
      for (const child of children) if (child instanceof Element) child.parentElement = this
      this.children.push(...children)
    }
    replaceChildren(...children) {
      for (const child of this.children) if (child instanceof Element) child.parentElement = null
      this.children = []
      this.append(...children)
    }
    setAttribute(name, value) { this.attributes[name] = value }
    querySelector() { return null }
    scrollIntoView() { this.scrolled = true }
    closest(selector) {
      const candidates = selector.split(', ').map(item => item.slice(1))
      if (candidates.some(name => this.classList.contains(name))) return this
      return this.parentElement?.closest(selector)
    }
    get isConnected() { return this.attached || Boolean(this.parentElement?.isConnected) }
    getBoundingClientRect() { return this.bounds ?? { top: 1, bottom: 100, left: 1, right: 100, width: 99, height: 99 } }
    get childNodes() { return this.children }
    get descendants() { return this.children.flatMap(child => child instanceof Element ? [child, ...child.descendants] : []) }
    get textContent() {
      return this.children.map(child => child instanceof Element ? child.textContent : child).join('')
    }
    set textContent(value) { this.replaceChildren(value) }
  }
  const globals = {
    document: { createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), querySelector: () => null },
    requestAnimationFrame: fn => fn(),
  }
  for (const [name, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    context.after(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  view.talk = new Element()
  return view.talk
}

function control(root, label) {
  const found = root.descendants.find(child => child.tag === 'button' && child.textContent === label)
  assert.ok(found, `找不到按钮「${label}」`)
  return found
}

function mountComposer(context, view) {
  localTalk(context, view)
  view.target = document.createElement('main')
  view.target.attached = true
  view.mountChat()
  const form = view.target.descendants.find(child => child.tag === 'form')
  return {
    form,
    type(value) {
      view.input.value = value
      view.input.dispatchEvent(new Event('input'))
    },
    submit: () => form.dispatchEvent(new Event('submit', { cancelable: true })),
  }
}

test('首问直接发送正文，空白、正在提交和生成中均拦截', async context => {
  const { connections } = localStream(context)
  const receipt = Promise.withResolvers()
  const send = context.mock.method(api, 'ask', () => receipt.promise)
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  assert.match(composer.form.textContent, /问题将发送至当前配置的模型服务/)
  assert.equal(view.input.rows, 1)
  assert.equal(view.input.attributes['aria-describedby'], 'chat-compose-destination')
  assert.doesNotMatch(composer.form.textContent, /回车发送|回车换行/)
  assert.ok(!composer.form.descendants.some(child => child.type === 'checkbox'))
  assert.equal(view.send.disabled, true)

  composer.type(' \n\t ')
  assert.equal(view.send.disabled, true)
  composer.submit()
  assert.equal(send.mock.callCount(), 0)

  const question = '收购金额是多少？'
  composer.type(` ${question}\n`)
  assert.equal(view.send.disabled, false)
  composer.submit()
  assert.equal(view.send.disabled, true)
  composer.submit()
  assert.equal(send.mock.callCount(), 1)
  assert.deepEqual(send.mock.calls[0].arguments.slice(0, 2), [chat.chat_id, { question }])

  receipt.resolve({ ...running, question })
  await settle()
  assert.equal(view.input.value, '')
  assert.equal(connections.length, 1)
  composer.type('能给出处吗？')
  assert.equal(view.send.disabled, true)
  composer.submit()
  assert.equal(send.mock.callCount(), 1)
})

test('提问回执和快照均不可读时停用发送，核对已受理轮次后只恢复订阅', async context => {
  const { connections } = localStream(context)
  const question = '收购金额是多少？'
  const accepted = { ...running, question }
  const send = context.mock.method(api, 'ask', async () => { throw new ApiError(0, null) })
  let reachable = false
  const turns = context.mock.method(api, 'turns', async () => {
    if (!reachable) throw new ApiError(0, null)
    return [accepted]
  })
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  composer.type(question)
  composer.submit()
  await settle()

  assert.match(view.talk.textContent, /回执待核实/)
  assert.equal(view.input.value, question)
  assert.equal(view.send.disabled, true)
  composer.submit()
  assert.equal(send.mock.callCount(), 1)

  reachable = true
  control(view.talk, '重试').dispatchEvent(new Event('click'))
  await settle()
  assert.equal(turns.mock.callCount(), 2)
  assert.equal(send.mock.callCount(), 1)
  assert.deepEqual(view.turns, [accepted])
  assert.equal(view.input.value, '')
  assert.equal(connections.length, 1)
})

const finalEvent = samples.answer_done.payload
const previewEvent = (seq, delta) => ({
  ...samples.answer_first_delta.payload, seq, kind: 'preview', delta,
})

test('知识库标题在主区域和对照抽屉使用同一标志，预览仅以文本追加、撤回并由正文替换', async context => {
  const { connections } = localStream(context)
  const raw = samples.comparison_done_event.payload.result
  const view = conversation({ ...running, raw })
  const talk = localTalk(context, view)
  view.side = document.createElement('section')
  view.drawer = { kind: 'comparison', turn: running.turn_no, mode: 'raw' }
  context.mock.method(api, 'turn', async () => ({ ...done, raw }))
  view.resume()
  view.render()
  const progress = root => root.descendants.find(child => child.className === 'reply preview')
  const titles = root => root.descendants.filter(child => child.className === 'answer-label')
  const [connection] = connections

  for (const title of [...titles(talk), titles(view.side)[0]]) {
    assert.equal(title.textContent, '知识库回答')
    assert.equal(title.descendants.filter(child => child.className === 'orb').length, 1)
  }
  assert.equal(titles(view.side)[1].textContent, '原文对照')
  assert.equal(titles(view.side)[1].descendants.filter(child => child.className === 'orb').length, 1)

  connection.deliver(previewEvent(1, '<b>临时文字</b>'))
  connection.deliver(previewEvent(1, '重复序号'))
  connection.deliver(previewEvent(2, '\n下一段 [1]'))
  for (const root of [talk, view.side]) {
    assert.equal(progress(root).textContent, '<b>临时文字</b>\n下一段 [1]')
    assert.equal(progress(root).descendants.length, 0)
    assert.match(root.textContent, /生成中的文字 · 待核验/)
  }
  connection.deliver(previewEvent(3, null))
  assert.equal(progress(talk).textContent, '')
  assert.equal(progress(view.side).textContent, '')
  assert.match(talk.textContent, /正在检索/)
  connection.deliver(previewEvent(4, '另一段临时文字'))
  connection.deliver({ ...samples.answer_first_delta.payload, seq: 5 })
  connection.deliver({ ...samples.answer_next_delta.payload, seq: 6 })
  assert.equal(progress(talk).textContent, '每股八美元。[1]')
  assert.ok(!talk.textContent.includes('待核验'))

  connection.deliver({ ...finalEvent, seq: 7 })
  await settle()
  assert.equal(progress(talk), undefined)
  assert.equal(titles(talk)[0].descendants.find(child => child.className === 'orb').dataset.motion, 'idle')
  assert.deepEqual(view.turns, [{ ...done, raw }])
})

test('预览断线使用最后连续位置恢复，换流快照丢弃旧文字与迟到片段', async context => {
  const { connections, timers } = localStream(context)
  let latest = running
  context.mock.method(api, 'turn', async () => latest)
  const view = conversation()
  const talk = localTalk(context, view)
  view.resume()
  view.render()
  const [original] = connections
  original.deliver(previewEvent(1, '第一段'))
  original.deliver(previewEvent(3, '跳号'))
  await settle()
  assert.equal(view.activity.text, '第一段')
  assert.match(talk.textContent, /正在恢复… 当前文字待核验。/)
  const [timer, reconnect] = timers.entries().next().value
  timers.delete(timer)
  reconnect()
  const second = connections[1]
  assert.match(second.url, /after=1$/)
  second.onopen()
  second.deliver(previewEvent(2, '第二段'))
  assert.equal(view.activity.text, '第一段第二段')
  latest = { ...running, wiki: { ...running.wiki, stream_id: 'new-stream' } }
  second.onerror()
  await settle()
  const third = connections[2]
  assert.match(third.url, /stream_id=new-stream&after=0$/)
  second.deliver(previewEvent(3, '已关闭连接的文字'))
  third.deliver(previewEvent(1, '其他流的文字'))
  assert.equal(view.activity.text, '')
  third.deliver({ ...previewEvent(1, '新流的文字'), stream_id: 'new-stream' })
  assert.equal(view.activity.text, '新流的文字')
})

test('检索事件按轮、按侧默认收起，保持步骤顺序和纯文本，失败或停止后可回查', context => {
  const stopped = samples.turn_stopped.payload
  const raw = samples.comparison_done_event.payload.result
  const failed = samples.answer_failed.payload.result
  const turn = {
    ...stopped,
    wiki: { ...stopped.wiki, trace: ['旧摘要'], retrieval_events: [
      { title: '知识侧搜索', detail: '搜索词：交易\n范围：知识库', call_id: 'wiki-read-1' },
      { title: '知识侧读取', detail: '第 4–6 行\n<img src=x onerror=alert(1)>' },
    ] },
    raw: { ...failed, mode: 'raw', stream_id: raw.stream_id, retrieval_events: [
      { title: '原文侧回执失败', detail: '游标无效。' },
    ] },
  }
  const view = conversation(turn)
  const talk = localTalk(context, view)
  const side = view.side = document.createElement('section')
  view.render()
  assert.equal(side.hidden, true)
  assert.match(talk.textContent, /已停止生成/)
  control(talk, '检索过程').dispatchEvent(new Event('click'))
  assert.equal(side.hidden, false)
  assert.match(side.textContent, /知识侧搜索[\s\S]*知识侧读取/)
  assert.match(side.textContent, /调用编号 wiki-read-1/)
  assert.doesNotMatch(side.textContent, /原文侧回执失败|旧摘要/)
  const read = side.descendants.filter(child => child.className === 'retrieval-detail')[1]
  assert.equal(read.textContent, '第 4–6 行\n<img src=x onerror=alert(1)>')
  assert.equal(read.descendants.length, 0)
  const first = control(side, '1 · 知识侧搜索')
  const second = control(side, '2 · 知识侧读取')
  assert.equal(first.attributes['aria-expanded'], 'true')
  assert.equal(second.attributes['aria-expanded'], 'false')
  second.dispatchEvent(new Event('click'))
  assert.equal(second.attributes['aria-expanded'], 'true')
  assert.equal(read.parentElement.open, true)
  assert.equal(read.parentElement.children[0].scrolled, true)
  second.dispatchEvent(new Event('click'))
  assert.equal(read.parentElement.open, false)

  control(side, '收起').dispatchEvent(new Event('click'))
  control(talk, '查看对照状态').dispatchEvent(new Event('click'))
  const rawCard = side.descendants.filter(child => child.className === 'comparison-card')[1]
  control(rawCard, '检索过程').dispatchEvent(new Event('click'))
  assert.match(side.textContent, /原文侧回执失败/)
  assert.doesNotMatch(side.textContent, /知识侧搜索/)
  control(side, '← 返回原文对照').dispatchEvent(new Event('click'))
  assert.equal(view.drawer.kind, 'comparison')
})

test('旧快照沿用检索摘要，缺失记录保持未知，接口拒绝畸形检索事件', context => {
  const { retrieval_events: _, ...legacy } = done.wiki
  const view = conversation({ ...done, wiki: { ...legacy, trace: ['旧摘要'] } })
  const talk = localTalk(context, view)
  const side = view.side = document.createElement('section')
  assert.equal(isAnswer(legacy, 'wiki'), true)
  for (const retrieval_events of [null, {}, [{ title: '读取', detail: '' }],
    [{ title: '读取', detail: '返回', call_id: '' }]]) {
    assert.equal(isAnswer({ ...legacy, retrieval_events }, 'wiki'), false)
  }
  view.render()
  control(talk, '检索过程').dispatchEvent(new Event('click'))
  assert.match(side.textContent, /本侧仅有检索摘要。旧摘要/)
  view.turns = [{ ...done, wiki: { ...legacy, trace: [] } }]
  view.render()
  assert.match(side.textContent, /本侧暂无可显示的检索记录/)
  assert.doesNotMatch(side.textContent, /零命中|0 条/)
  assert.equal(side.descendants.some(child => child.className === 'answer-trace-nodes'), false)
})

test('原文换流后仅在当前轮遗留面板分别折叠过往失败和停止的明细', context => {
  const raw = samples.comparison_done_event.payload.result
  const failed = { stream_id: 'raw-failed', status: 'failed', elapsed_ms: 340, retrieval_events: [
    { title: '上次查读失败', detail: '<img src=x> 游标无效' },
  ] }
  const stopped = { stream_id: 'raw-stopped', status: 'stopped', retrieval_events: [] }
  const previous_retrievals = [failed, stopped]
  const answer = { ...raw, retrieval_events: [{ title: '本次读取完成', detail: '第 8 行\n交付正文' }], previous_retrievals }
  assert.equal(isAnswer(answer, 'raw'), true)
  assert.equal(isAnswer({ ...answer, previous_retrievals: [failed, failed] }, 'raw'), false)
  assert.equal(isAnswer({ ...answer, previous_retrievals: [{ ...failed, stream_id: raw.stream_id }] }, 'raw'), false)
  assert.equal(isAnswer({ ...answer, previous_retrievals: [{ ...failed, status: 'done' }] }, 'raw'), false)
  assert.equal(isAnswer({ ...done.wiki, previous_retrievals }, 'wiki'), false)
  const turn = { ...done, raw: answer }
  const view = conversation(turn)
  const talk = localTalk(context, view)
  const side = view.side = document.createElement('section')
  view.render()
  control(talk, '查看对照结果').dispatchEvent(new Event('click'))
  const rawCard = side.descendants.filter(child => child.className === 'comparison-card')[1]
  control(rawCard, '检索过程').dispatchEvent(new Event('click'))
  const history = side.descendants.filter(child => child.tag === 'details' && child.children[0].textContent.startsWith('过往执行'))
  assert.equal(history.length, 2)
  assert.match(history[0].textContent, /过往执行 1 · 失败.*执行编号 raw-failed/)
  assert.match(history[0].textContent, /后端耗时 0.34 秒/)
  assert.match(history[1].textContent, /过往执行 2 · 已停止.*后端耗时 未采集.*该次执行暂无可显示的检索记录/)
  const current = side.descendants.find(child => child.classList.contains('answer-trace-events'))
  assert.match(current.textContent, /本次读取完成/)
  assert.doesNotMatch(current.textContent, /上次查读失败/)
  assert.equal(history[0].descendants.some(child => child.tag === 'img'), false)
  assert.doesNotMatch(talk.textContent, /过往执行|上次查读失败/)
})

for (const state of ['failed', 'stopped']) {
  test(`知识侧${state === 'failed' ? '失败' : '停止'}快照清除预览并保留独立原文对照入口`, async context => {
    const { connections } = localStream(context)
    const terminal = samples[`answer_${state}`].payload
    context.mock.method(api, 'turn', async () => ({ ...running, wiki: terminal.result }))
    const view = conversation()
    const talk = localTalk(context, view)
    view.resume()
    view.render()
    connections[0].deliver(previewEvent(1, '不能进入历史的预览'))
    assert.match(talk.textContent, /不能进入历史的预览/)
    connections[0].deliver({ ...terminal, seq: 2 })
    await settle()
    assert.equal(view.activity, null)
    assert.ok(!talk.textContent.includes('不能进入历史的预览'))
    assert.equal(control(talk, '原文对照').disabled, false)
    assert.deepEqual(view.turns, [{ ...running, wiki: terminal.result }])
  })
}

const reportedConflict = {
  ...finalEvent.result,
  evidence: 'conflict',
  answer: '甲方称每股八美元，乙方称每股九美元。[1]',
  citations: [{
    ...finalEvent.result.citations[0],
    zh: { start: 1, end: 2, excerpt: '甲方称每股八美元。乙方称每股九美元。' },
  }],
}

test('知识侧失败、停止、需澄清或没有补全问题时都能手动对照原文', async context => {
  const diagnostic = '原文检索第 2 次调用失败，未收到有效游标。'
  const failed = samples.answer_failed.payload.result
  const stopped = { ...failed, status: 'stopped', error: null }
  const clarified = { ...done.wiki, evidence: 'clarify', answer: '请明确所指报告。', citations: [] }
  const cited = { ...done.wiki, evidence: 'cited' }
  const view = conversation()
  const talk = localTalk(context, view)
  const raw = samples.comparison_done_event.payload.result
  let settledTurn
  const compare = context.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.ok(url.endsWith(`/chats/${chat.chat_id}/turns/${settledTurn.turn_no}/compare`))
    assert.equal(options.method, 'POST')
    assert.equal(options.body, undefined)
    return Response.json(settledTurn, { status: 202 })
  })
  let requests = 0

  for (const wiki of [{ ...failed, error: { ...failed.error, message: diagnostic } }, stopped, clarified, cited]) {
    const turn = { ...done, resolved_question: null, wiki, raw: null }
    settledTurn = { ...turn, raw }
    view.turns = [turn]
    view.drawer = null
    view.render()
    if (wiki.status === 'failed') assert.ok(talk.textContent.includes(diagnostic))
    assert.equal(compare.mock.callCount(), requests)
    const compareButton = control(talk, '原文对照')
    assert.equal(compareButton.disabled, false)
    compareButton.dispatchEvent(new Event('click'))
    await view.compare(turn)
    await settle()
    assert.equal(compare.mock.callCount(), ++requests)
    assert.deepEqual(view.turns, [settledTurn])
  }
})

test('停止的知识侧可查看已完成的原文，只有已登记的半角引用能打开行段', context => {
  const raw = {
    ...samples.comparison_done_event.payload.result,
    evidence: 'unverified',
    answer: '原有数字［1］、补零[01]、嵌套[[1]]、链接[1](#)和未知[8]均为正文。核验引文[1]。',
    citations: [done.wiki.citations[0]],
  }
  const wiki = { ...samples.answer_failed.payload.result, status: 'stopped', error: null }
  const turn = { ...done, resolved_question: null, wiki, raw }
  const view = conversation(turn)
  const talk = localTalk(context, view)
  view.side = document.createElement('section')
  const compare = context.mock.method(api, 'compare', async () => assert.fail('查看已完成的对照必须只读'))

  view.render()
  control(talk, '查看对照结果').dispatchEvent(new Event('click'))
  assert.ok(view.side.textContent.includes(turn.question))
  assert.ok(view.side.textContent.includes('引用来源未完全核验'))
  assert.ok(view.side.textContent.includes(raw.answer))
  const inline = view.side.descendants.filter(child => child.className === 'inline-reference')
  assert.deepEqual(inline.map(child => child.textContent), ['[1]'])
  inline[0].dispatchEvent(new Event('click'))
  assert.equal(view.drawer.citation, raw.citations[0].cid)
  assert.ok(view.side.textContent.includes(raw.citations[0].cid))
  assert.equal(compare.mock.callCount(), 0)
})

for (const [label, result, evidenceLabel] of [
  ['同一行段记载双方说法，单条引用可完成冲突回答', reportedConflict, '存在冲突'],
  ['金额与引文不符时仍按收到的正文展示', {
    ...finalEvent.result, answer: '甲公司以每股九美元收购乙公司。[1]',
    citations: [{ ...finalEvent.result.citations[0], zh: { start: 1, end: 1, excerpt: '甲公司以每股八美元收购乙公司。' } }],
  }, '有依据'],
  ['收购主体与引文不符时仍按收到的正文展示', {
    ...finalEvent.result, answer: '丙公司以每股八美元收购乙公司。[1]',
    citations: [{ ...finalEvent.result.citations[0], zh: { start: 1, end: 1, excerpt: '甲公司以每股八美元收购乙公司。' } }],
  }, '有依据'],
]) {
  test(label, async context => {
    const { connections, timers } = localStream(context)
    const completed = { ...done, wiki: result }
    const fetchSnapshot = context.mock.method(globalThis, 'fetch', async () => Response.json(completed))
    const view = conversation()
    const talk = localTalk(context, view)

    view.resume()
    const [connection] = connections
    connection.deliver({ ...finalEvent, result })
    assert.equal(view.activity, null)
    assert.deepEqual(view.turns, [completed])
    const answer = talk.children[0].children[1]
    assert.equal(answer.children[1].textContent, evidenceLabel)
    assert.equal(answer.children[2].textContent, result.answer)
    assert.match(answer.textContent, /查看证据/)

    await settle()
    assert.equal(fetchSnapshot.mock.callCount(), 1)
    assert.deepEqual(view.turns, [completed])
    assert.equal(connection.readyState, 2)
    assert.equal(timers.size, 0)
  })
}

for (const [label, citations] of [
  ['没有引用', []],
  ['不同位置复用同一引用编号', [reportedConflict.citations[0], {
    ...reportedConflict.citations[0], zh: { start: 3, end: 3, excerpt: '双方尚未确认。' },
  }]],
]) {
  test(`冲突终态${label}时拒绝提交，重查也拒绝同样的快照`, async context => {
    const { connections, timers } = localStream(context)
    const invalid = { ...reportedConflict, citations }
    const fetchSnapshot = context.mock.method(globalThis, 'fetch', async () => Response.json({ ...done, wiki: invalid }))
    const view = conversation()
    view.resume()
    const [connection] = connections
    connection.deliver(samples.answer_first_delta.payload)
    connection.deliver({ ...finalEvent, result: invalid })
    await settle()

    assert.equal(connection.readyState, 2)
    assert.equal(fetchSnapshot.mock.callCount(), 1)
    assert.deepEqual(view.turns, [running])
    assert.equal(view.activity.text, samples.answer_first_delta.payload.delta)
    assert.equal(view.activity.notice, '回答状态待核实。')
    assert.equal(timers.size, 1)
  })
}

test('下一轮已升级为引用的资料，保留全部已确认记录并忽略迟到的旧读取', async context => {
  const before = samples.chat_sources_incomplete.payload
  const upgraded = structuredClone(before)
  upgraded.items[1].category = 'cited'
  upgraded.items[1].uses.push({ turn_no: 2, mode: 'wiki', retrieved: true, cited: true })
  const old = Promise.withResolvers()
  const responses = [old.promise, Promise.resolve(upgraded)]
  const sources = context.mock.method(api, 'sources', () => responses.shift())
  const view = conversation()
  view.drawer = { kind: 'sources', filter: 'all' }
  const initial = view.loadSources()
  view.setTurn(done)
  await settle()
  old.resolve(before)
  await initial
  assert.equal(sources.mock.callCount(), 2)
  assert.equal(view.sources.complete, false)
  assert.equal(view.sources.items[1].category, 'cited')
  assert.deepEqual(view.sources.items[1].uses.map(use => use.turn_no), [1, 2])
})

test('首段后去重，跳号从连续位置重接，断线终态快照刷新打开的资料', async context => {
  const { connections, timers } = localStream(context)
  let latest = running
  const details = context.mock.method(api, 'turn', async () => latest)
  const sources = context.mock.method(api, 'sources', async () => samples.chat_sources.payload)
  const ask = context.mock.method(api, 'ask', async () => assert.fail('只读恢复不能重提问题'))
  const view = conversation()
  view.drawer = { kind: 'sources', filter: 'all' }
  view.resume()
  const [first] = connections
  first.deliver(samples.answer_first_delta.payload)
  first.deliver(samples.answer_first_delta.payload)
  assert.equal(view.activity.text, '每股')
  first.deliver({ ...samples.answer_next_delta.payload, seq: 3 })
  await settle()
  assert.equal(first.readyState, 2)
  const due = [...timers]
  assert.ok(due.length > 0)
  for (const [id, reconnect] of due) {
    if (!timers.delete(id)) continue
    reconnect()
  }
  const second = connections[1]
  assert.equal(connections.length, 2)
  assert.notEqual(second.readyState, 2)
  assert.ok(timers.size > 0)
  assert.equal(new URL(second.url, 'http://localhost').searchParams.get('after'), '1')
  first.deliver({ ...samples.answer_next_delta.payload, delta: '旧连接迟到的内容' })
  second.deliver(samples.answer_next_delta.payload)
  assert.equal(view.activity.text, '每股八美元。[1]')
  latest = done
  second.onerror()
  await settle()
  assert.equal(view.activity, null)
  assert.deepEqual(view.turns, [done])
  assert.equal(view.sources.items[0].category, 'cited')
  assert.equal(details.mock.callCount(), 2)
  assert.equal(sources.mock.callCount(), 1)
  assert.equal(ask.mock.callCount(), 0)
  assert.equal(timers.size, 0)
})

test('终态内外流不同或证据状态不相容时重读，完整同流终态可跨序号提交', async context => {
  const { connections, timers } = localStream(context)
  const details = context.mock.method(api, 'turn', async () => latest)
  const view = conversation()
  const final = samples.answer_done.payload
  let latest = running
  view.resume()
  connections[0].deliver(samples.answer_first_delta.payload)
  const invalid = [
    { ...final.result, stream_id: 'other-stream' },
    { ...final.result, evidence: 'missing' },
  ]
  for (const [index, result] of invalid.entries()) {
    connections[index].deliver({ ...final, result })
    await settle()
    assert.equal(connections[index].readyState, 2)
    assert.equal(view.activity.text, '每股')
    assert.deepEqual(view.turns, [running])
    const [id, reconnect] = timers.entries().next().value
    timers.delete(id)
    reconnect()
    assert.match(connections[index + 1].url, /after=1$/)
  }
  latest = done
  connections[2].deliver({ ...final, seq: final.seq + 4 })
  await settle()
  assert.equal(details.mock.callCount(), 3)
  assert.equal(view.activity, null)
  assert.deepEqual(view.turns, [done])
  assert.equal(timers.size, 0)
})

test('停止回执待核实时，晚到的旧列表不能把已完整接收的结果改回生成中', async context => {
  const { connections, timers } = localStream(context)
  const stale = Promise.withResolvers()
  let fetchCount = 0
  context.mock.method(api, 'turns', () => ++fetchCount === 1 ? stale.promise : Promise.resolve([done]))
  context.mock.method(api, 'turn', async () => done)
  const stop = context.mock.method(api, 'stop', async () => { throw new ApiError(0, null) })
  const view = conversation()
  view.resume()
  const stopping = view.stop(running, running.wiki)
  await settle()
  assert.equal(fetchCount, 1)
  connections[0].deliver(samples.answer_done.payload)
  stale.resolve([running])
  await stopping
  assert.equal(fetchCount, 2)
  assert.deepEqual(view.turns, [done])
  assert.equal(view.activity, null)
  assert.equal(stop.mock.callCount(), 1)
  assert.equal(connections.length, 1)
  assert.equal(timers.size, 0)
})

test('补全问题暂未读取时可对照原问题，补读轮次详情保持只读且不重复发起', async context => {
  const { connections } = localStream(context)
  const retry = Promise.withResolvers()
  const replies = [() => { throw new ApiError(0, null) }, () => retry.promise]
  const details = context.mock.method(api, 'turn', async () => replies.shift()())
  const compare = context.mock.method(api, 'compare', async () => done)
  const view = conversation({ ...running, resolved_question: null })
  view.resume()
  connections[0].deliver(samples.answer_done.payload)
  await settle()
  assert.deepEqual(view.turns[0].wiki, done.wiki)
  assert.equal(view.turns[0].resolved_question, null)
  assert.equal(compare.mock.callCount(), 0)

  const read = view.refreshTurn(chat.chat_id, running.turn_no, view.revision)
  await view.refreshTurn(chat.chat_id, running.turn_no, view.revision)
  assert.equal(details.mock.callCount(), 2)
  await view.compare(view.turns[0])
  assert.equal(compare.mock.callCount(), 1)
  assert.equal(compare.mock.calls[0].arguments[3], undefined)
  retry.resolve(done)
  await read
  assert.deepEqual(view.turns, [done])
  assert.equal(compare.mock.callCount(), 1)
})

test('旧版会话内追问保留前轮，终态按正文顺序交付同一资料的两处证据', async context => {
  const { connections } = localStream(context)
  const previous = { ...done, raw: samples.comparison_done_event.payload.result }
  const question = '那修订前后的口径各是什么？'
  const pending = {
    ...running, turn_no: previous.turn_no + 1, question, resolved_question: null,
    wiki: { ...running.wiki, stream_id: 'follow-up' }, raw: null,
  }
  const send = context.mock.method(api, 'ask', async () => pending)
  const compare = context.mock.method(api, 'compare', async () => assert.fail('追问不会自动对照'))
  const first = done.wiki.citations[0]
  const second = {
    ...first, cid: 'amended', zh: { start: 5, end: 6, excerpt: '修订后改用按股结算。' },
    original: { start: 12, end: 12, excerpt: 'The amendment introduced settlement per share.' },
  }
  const result = {
    ...done.wiki, stream_id: pending.wiki.stream_id,
    answer: '修订后改用按股结算。[1]\n原口径见旧条款。[2]', citations: [second, first],
  }
  const completed = { ...pending, resolved_question: '这笔交易在修订前后的口径各是什么？', wiki: result }
  const details = context.mock.method(api, 'turn', async () => completed)
  const view = conversation(previous)
  const composer = mountComposer(context, view)
  composer.type(question)
  assert.equal(view.send.disabled, false)
  composer.submit()
  await settle()
  assert.deepEqual(send.mock.calls[0].arguments.slice(0, 2), [chat.chat_id, { question }])
  assert.equal(view.input.value, '')
  assert.deepEqual(view.turns, [previous, pending])
  const [connection] = connections
  const url = new URL(connection.url, 'http://localhost')
  assert.match(url.pathname, new RegExp(`/chats/${chat.chat_id}/turns/${pending.turn_no}/events$`))
  assert.equal(url.searchParams.get('stream_id'), pending.wiki.stream_id)
  const delta = {
    ...samples.answer_first_delta.payload, turn_no: pending.turn_no,
    stream_id: pending.wiki.stream_id, delta: '临时文本',
  }
  connection.deliver({ ...delta, turn_no: previous.turn_no, stream_id: previous.wiki.stream_id })
  assert.equal(view.activity.text, '')
  connection.deliver(delta)
  assert.equal(view.activity.text, '临时文本')
  connection.deliver({ ...delta, seq: 2, kind: 'done', delta: null, result })
  await settle()
  assert.equal(view.activity, null)
  assert.equal(connection.readyState, 2)
  assert.deepEqual(view.turns, [previous, completed])
  assert.deepEqual(details.mock.calls[0].arguments, [chat.chat_id, pending.turn_no])
  assert.equal(send.mock.callCount(), 1)
  assert.equal(compare.mock.callCount(), 0)
})

for (const state of ['stopped', 'failed']) {
  test(`对照${state === 'stopped' ? '停止' : '失败'}后手动换流并保留主回答，完成后只读查看`, async context => {
    const { connections } = localStream(context)
    const terminal = samples[`comparison_${state}`].payload
    const completion = samples.comparison_done_event.payload
    const previous = {
      ...done,
      raw: { ...terminal.result, status: 'running', error: null },
    }
    const retry = { ...previous, raw: { ...previous.raw, stream_id: completion.stream_id, status: 'queued' } }
    const final = { ...done, raw: completion.result }
    let latest = { ...done, raw: terminal.result }
    context.mock.method(api, 'turn', async () => latest)
    const compare = context.mock.method(api, 'compare', async () => retry)
    const view = conversation(previous)
    view.resume()
    connections[0].deliver(samples.comparison_delta.payload)
    assert.equal(view.activity.text, '原文中')
    connections[0].deliver(terminal)
    assert.equal(view.activity, null)
    assert.deepEqual(view.turns[0].raw, terminal.result)
    assert.deepEqual(view.turns[0].wiki, done.wiki)
    await view.compare(view.turns[0])
    assert.equal(view.activity.stream, completion.stream_id)
    assert.equal(compare.mock.calls[0].arguments[3], terminal.result.stream_id)
    const delayed = { ...completion, stream_id: terminal.stream_id, result: { ...completion.result, stream_id: terminal.stream_id } }
    connections[0].deliver(delayed)
    connections[1].deliver(delayed)
    assert.equal(view.activity.stream, completion.stream_id)
    latest = final
    connections[1].deliver(completion)
    await view.compare(view.turns[0])
    assert.equal(compare.mock.callCount(), 1)
    assert.equal(connections.length, 2)
    assert.deepEqual(view.turns, [final])
  })
}
test('实时检索按同流连续序号绘制，跳号重接后保留已显示的节点，结束只反光一次', async context => {
  const { connections, timers } = localStream(context)
  const view = conversation()
  const talk = localTalk(context, view)
  const search = { title: '搜索知识页', detail: '查询词：交易\n<img src=x>', call_id: 'lookup-1' }
  const read = { title: '读取知识页', detail: '第 1–2 行' }
  const terminal = { ...finalEvent.result, retrieval_events: [search, read] }
  let latest = running
  context.mock.method(api, 'turn', async () => latest)
  view.resume()
  view.render()
  const [first] = connections
  const trace = () => talk.descendants.find(child => child.className === 'answer-trace')
  const ball = () => talk.descendants.find(child => child.className === 'orb')
  const retrieval = (seq, row) => ({ ...previewEvent(seq, null), kind: 'retrieval', retrieval: row })
  assert.equal(ball().dataset.motion, 'idle')
  first.deliver(retrieval(1, search))
  trace().open = true
  const jumping = ball()
  assert.equal(jumping.dataset.motion, 'jumping')
  assert.match(trace().textContent, /正在检索.*搜索知识页.*调用编号 lookup-1/)
  assert.equal(trace().descendants.some(child => child.tag === 'img'), false)
  first.deliver(retrieval(1, read))
  first.deliver({ ...retrieval(2, read), stream_id: 'earlier-answer' })
  assert.doesNotMatch(trace().textContent, /读取知识页/)
  first.deliver(retrieval(3, read))
  await settle()
  assert.equal(first.readyState, 2)
  assert.equal(trace().open, true)
  assert.match(trace().textContent, /搜索知识页/)
  const [timer, reconnect] = timers.entries().next().value
  timers.delete(timer)
  reconnect()
  const next = connections[1]
  assert.match(next.url, /after=1$/)
  next.deliver(retrieval(2, read))
  assert.match(trace().textContent, /搜索知识页[\s\S]*读取知识页/)
  assert.equal(ball().dataset.started, jumping.dataset.started)
  next.deliver({ ...previewEvent(3, null), kind: 'retrieval_done' })
  const reflected = ball().dataset.started
  assert.equal(ball().dataset.motion, 'success')
  assert.match(trace().textContent, /检索结束/)
  next.deliver({ ...previewEvent(4, '正文') })
  assert.equal(ball().dataset.started, reflected)
  latest = { ...done, wiki: terminal }
  next.deliver({ ...finalEvent, seq: 5, result: terminal })
  await settle()
  assert.equal(ball().dataset.motion, 'success')
  assert.equal(ball().dataset.started, reflected)
  assert.match(talk.textContent, /检索过程/)
  assert.deepEqual(view.turns, [latest])
})

test('回车与发送共用提交，输入法、Shift 换行与长按重复不发送', async context => {
  localStream(context)
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  const receipt = Promise.withResolvers()
  const ask = context.mock.method(api, 'ask', () => receipt.promise)
  const key = flags => Object.assign(new Event('keydown', { cancelable: true }), { key: 'Enter', ...flags })
  const text = '先查交易价格。\n再列出证据。'
  composer.type(text)
  for (const event of [key({ shiftKey: true }), key({ isComposing: true }), key({ keyCode: 229 })]) {
    view.input.dispatchEvent(event)
    assert.equal(event.defaultPrevented, false)
  }
  view.input.dispatchEvent(new Event('compositionstart'))
  const composing = key({})
  view.input.dispatchEvent(composing)
  assert.equal(composing.defaultPrevented, false)
  view.input.dispatchEvent(new Event('compositionend'))
  const repeated = key({ repeat: true })
  view.input.dispatchEvent(repeated)
  assert.equal(repeated.defaultPrevented, true)
  assert.equal(ask.mock.callCount(), 0)
  const send = key({})
  view.input.dispatchEvent(send)
  assert.equal(send.defaultPrevented, true)
  assert.equal(ask.mock.callCount(), 1)
  assert.deepEqual(ask.mock.calls[0].arguments.slice(0, 2), [chat.chat_id, { question: text }])
  composer.submit()
  assert.equal(ask.mock.callCount(), 1)
  receipt.resolve({ ...running, question: text })
  await settle()
  assert.match(view.talk.textContent, /先查交易价格。\n再列出证据。/)
})

test('两侧独立记录公布时点，原文重试使用新计时，刷新保留已经测得的读数', async context => {
  const { connections } = localStream(context)
  const storage = new Map()
  const original = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  Object.defineProperty(globalThis, 'sessionStorage', {
    configurable: true,
    value: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  })
  context.after(() => {
    if (original) Object.defineProperty(globalThis, 'sessionStorage', original)
    else delete globalThis.sessionStorage
  })
  let now = 1000
  context.mock.method(performance, 'now', () => now)
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  const question = '按实际到达帧计时'
  const initial = { ...running, question }
  const completed = { ...done, question, wiki: { ...done.wiki, tokens: 0, elapsed_ms: 250 } }
  const rawFailedEvent = samples.comparison_failed.payload
  const rawDoneEvent = samples.comparison_done_event.payload
  const inProgressRaw = { ...rawFailedEvent.result, status: 'running', error: null }
  const inProgressRetry = { ...inProgressRaw, stream_id: rawDoneEvent.stream_id }
  let latest = initial
  context.mock.method(api, 'ask', async () => initial)
  context.mock.method(api, 'turn', async () => latest)
  const rawAttempts = [inProgressRaw, inProgressRetry]
  const compare = context.mock.method(api, 'compare', async () => ({
    ...completed, raw: rawAttempts.shift(),
  }))
  composer.type(question)
  composer.submit()
  await settle()
  const row = root => root.descendants.find(child => child.className.includes('answer-clock'))
  assert.match(row(view.talk).textContent, /首段响应 等待正文.*词元待返回/)
  now = 1200
  connections[0].deliver({ ...previewEvent(1, null), kind: 'retrieval',
    retrieval: { title: '搜索知识页', detail: '搜索请求' } })
  assert.match(row(view.talk).textContent, /首段响应 等待正文.*总耗时 0.20 秒/)
  now = 1500
  connections[0].deliver(previewEvent(2, '   '))
  assert.match(row(view.talk).textContent, /首段响应 等待正文/)
  now = 1750
  connections[0].deliver(previewEvent(3, '首段正文'))
  assert.match(row(view.talk).textContent, /首段响应 0.75 秒.*总耗时 0.75 秒/)
  now = 2600
  latest = completed
  connections[0].deliver({ ...finalEvent, seq: 4, result: completed.wiki })
  await settle()
  assert.match(row(view.talk).textContent, /首段响应 0.75 秒.*总耗时 1.60 秒.*0 词元/)
  assert.doesNotMatch(view.talk.textContent, /后端耗时/)
  control(view.talk, '检索过程').dispatchEvent(new Event('click'))
  assert.match(view.side.textContent, /后端耗时 0.25 秒/)
  view.closeDrawer()

  const rawClock = () => {
    const rows = view.side.descendants.filter(child => child.className.includes('answer-clock'))
    return rows.at(-1).textContent
  }
  now = 3000
  await view.compare(view.turns[0])
  assert.match(rawClock(), /等待正文.*0.00 秒.*词元待返回/)
  now = 3550
  latest = { ...completed, raw: rawFailedEvent.result }
  connections[1].deliver(rawFailedEvent)
  await settle()
  assert.match(rawClock(), /首段响应 无正文.*总耗时 0.55 秒.*词元未返回/)
  assert.equal(view.side.descendants.filter(child => child.className === 'orb').at(-1).dataset.motion, 'failed')
  now = 3900
  await view.compare(view.turns[0])
  assert.match(rawClock(), /等待正文.*0.00 秒.*词元待返回/)
  now = 5050
  latest = { ...completed, raw: rawDoneEvent.result }
  connections[2].deliver(rawDoneEvent)
  await settle()
  assert.match(rawClock(), /首段响应 1.15 秒.*总耗时 1.15 秒/)
  assert.match(row(view.talk).textContent, /首段响应 0.75 秒.*总耗时 1.60 秒/)
  const target = view.target
  view.mount(target, chat, chat.run_id, undefined, [latest])
  assert.match(row(view.talk).textContent, /首段响应 0.75 秒.*总耗时 1.60 秒.*0 词元/)
  await view.compare(view.turns[0])
  assert.match(rawClock(), /首段响应 1.15 秒.*总耗时 1.15 秒/)
  assert.equal(compare.mock.callCount(), 2)
})

test('页内曾看见的首段保持原读数，后台收到的终态耗时显示未采集', async context => {
  const { connections } = localStream(context)
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  const question = '检查后台收包'
  const initial = { ...running, question }
  const complete = { ...done, question }
  let now = 1000
  context.mock.method(performance, 'now', () => now)
  context.mock.method(api, 'ask', async () => initial)
  context.mock.method(api, 'turn', async () => complete)
  composer.type(question)
  composer.submit()
  await settle()
  now += 500
  connections[0].deliver(previewEvent(1, '可见首段'))
  now += 700
  document.hidden = true
  connections[0].deliver({ ...finalEvent, seq: 2 })
  await settle()
  document.hidden = false
  view.render()
  const row = view.talk.descendants.find(child => child.className.includes('answer-clock'))
  assert.match(row.textContent, /首段响应 0.50 秒/)
  assert.doesNotMatch(row.textContent, /总耗时|未采集/)
})

for (const mode of ['wiki', 'raw']) {
  for (const outcome of ['done', 'failed']) {
    const side = mode === 'wiki' ? '知识库' : '原文对照'
    const result = outcome === 'done' ? '完成' : '失败'
    test(`${side}正文出现时暂停弹跳，正文撤回或再查读继续 · ${result}`, async context => {
      const { connections } = localStream(context)
      const terminal = mode === 'wiki' ? samples[`answer_${outcome}`].payload
        : samples[outcome === 'done' ? 'comparison_done_event' : 'comparison_failed'].payload
      const answer = { ...terminal.result, status: 'running', answer: null, evidence: null, citations: [], error: null }
      const turn = mode === 'wiki' ? { ...running, wiki: answer } : { ...done, raw: answer }
      const completed = { ...turn, [mode]: terminal.result }
      const view = conversation(turn)
      localTalk(context, view)
      const root = mode === 'wiki' ? view.talk : (view.side = document.createElement('section'))
      if (mode === 'raw') view.drawer = { kind: 'comparison', turn: turn.turn_no, mode }
      context.mock.method(api, 'turn', async () => completed)
      view.resume()
      view.render()
      const [connection] = connections
      const phase = () => root.descendants.filter(child => child.className === 'orb').at(-1).dataset
      const trace = () => root.descendants.find(child => child.className === 'answer-trace')
      const base = {
        chat_id: turn.chat_id, turn_no: turn.turn_no, mode, stream_id: answer.stream_id, result: null,
      }
      let seq = 0
      const retrieval = title => connection.deliver({
        ...base, seq: ++seq, kind: 'retrieval', delta: null, retrieval: { title, detail: '脱敏记录' },
      })
      const preview = delta => connection.deliver({ ...base, seq: ++seq, kind: 'preview', delta })

      retrieval('发送模型请求')
      assert.equal(phase().motion, 'jumping')
      preview('  ')
      assert.equal(phase().motion, 'jumping')
      preview('临时正文')
      assert.equal(phase().motion, 'idle')
      assert.match(trace().textContent, /正在生成正文/)
      retrieval('模型回执')
      assert.equal(phase().motion, 'idle')
      preview(null)
      assert.equal(phase().motion, 'jumping')
      retrieval('读取授权行段')
      preview('续写正文')
      assert.equal(phase().motion, 'idle')
      retrieval('关键词搜索')
      assert.equal(phase().motion, 'jumping')
      preview('末段正文')
      assert.equal(phase().motion, 'idle')
      let successAt
      if (outcome === 'done') {
        connection.deliver({ ...base, seq: ++seq, kind: 'retrieval_done', delta: null })
        assert.equal(phase().motion, 'success')
        successAt = phase().started
        connection.deliver({ ...base, seq: ++seq, kind: 'delta', delta: '已校验正文' })
        assert.equal(phase().started, successAt)
      }
      connection.deliver({ ...terminal, seq: ++seq })
      await settle()
      assert.equal(phase().motion, outcome === 'done' ? 'success' : 'failed')
      if (outcome === 'done') assert.equal(phase().started, successAt)
      assert.deepEqual(view.turns, [completed])
    })
  }
}

test('生成中刷新保留已观察的首段，重放正文和终态不补算丢失的起点', async context => {
  const { connections } = localStream(context)
  const saved = new Map()
  const original = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  Object.defineProperty(globalThis, 'sessionStorage', {
    configurable: true,
    value: { getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value) },
  })
  context.after(() => {
    if (original) Object.defineProperty(globalThis, 'sessionStorage', original)
    else delete globalThis.sessionStorage
  })
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  const question = '验证生成中刷新'
  const initial = { ...running, question }
  const complete = { ...done, question }
  const ask = context.mock.method(api, 'ask', async () => initial)
  context.mock.method(api, 'turn', async () => complete)
  let now = 1000
  context.mock.method(performance, 'now', () => now)
  composer.type(question)
  composer.submit()
  await settle()
  now = 1800
  const preview = previewEvent(1, '刷新前可见的临时文本')
  connections[0].deliver(preview)
  const metrics = () => view.talk.descendants.find(child => child.className.includes('answer-clock')).textContent
  assert.match(metrics(), /首段响应 0.80 秒.*总耗时 0.80 秒/)
  const target = view.target
  view.mount(target, chat, chat.run_id, undefined, [initial])
  assert.equal(connections.length, 2)
  assert.equal(connections[0].readyState, 2)
  assert.match(connections[1].url, /after=0$/)
  assert.match(metrics(), /首段响应 0.80 秒.*总耗时 计时中.*词元待返回/)
  now = 2500
  connections[1].deliver(preview)
  connections[1].deliver({ ...finalEvent, seq: 2 })
  await settle()
  assert.match(metrics(), /首段响应 0.80 秒/)
  assert.doesNotMatch(metrics(), /总耗时|未采集/)
  assert.equal(ask.mock.callCount(), 1)
})

const withElapsed = (v, elapsed_ms) => !v || typeof v !== 'object' ? v : Array.isArray(v) ? v.map(x => withElapsed(x, elapsed_ms)) : Object.assign(Object.fromEntries(Object.entries(v).map(([k, x]) => [k, withElapsed(x, elapsed_ms)])), 'tokens' in v ? { elapsed_ms } : {})

const runTurn = async (context, q, hidden) => {
  const { connections } = localStream(context)
  const view = conversation()
  view.turns = []
  const composer = mountComposer(context, view)
  let now = 1000
  context.mock.method(performance, 'now', () => now)
  context.mock.method(api, 'ask', async () => ({ ...running, question: q }))
  context.mock.method(api, 'turn', async () => withElapsed({ ...done, question: q }, 3450))
  if (hidden) document.hidden = true
  composer.type(q)
  composer.submit()
  await settle()
  now = 1400
  connections[0].deliver(previewEvent(1, '首段'))
  now = 2200
  connections[0].deliver({ ...finalEvent, seq: 2 })
  await settle()
  if (hidden) { document.hidden = false; view.render() }
  return view.talk.descendants.find(c => c.className.includes('answer-clock')).textContent
}

test('历史回答隐藏缺首段并标注后端耗时含0与均缺失', context => { localTalk(context, conversation());
  for (const [ms, re] of [[1500, /后端耗时 1.50 秒/], [0, /后端耗时 0.00 秒/], [null, null]]) {
    const view = conversation()
    const target = document.createElement('main'); target.attached = true; view.mount(target, chat, chat.run_id, undefined, [withElapsed(done, ms)])
    const row = view.talk.descendants.find(c => c.className.includes('answer-clock'))
    assert.doesNotMatch(row.textContent, /首段响应|总耗时|未采集/)
    if (re) assert.match(row.textContent, re)
    else assert.doesNotMatch(row.textContent, /后端耗时/)
    assert.match(row.textContent, /词元/)
  }
})

test('页内浏览器耗时优先于后端耗时', async context => {
  const text = await runTurn(context, '耗时口径', false)
  assert.match(text, /首段响应 0.40 秒.*总耗时 1.20 秒/)
  assert.doesNotMatch(text, /后端耗时|未采集/)
})

test('后台缺首段终态隐藏首段并标注后端耗时', async context => {
  const text = await runTurn(context, '后台缺首段', true)
  assert.match(text, /后端耗时 3.45 秒/)
  assert.doesNotMatch(text, /首段响应|总耗时|未采集/)
})

test('历史缓存no-text隐藏首段且浏览器总耗时优先', context => {
  localTalk(context, conversation())
  const original = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  try {
    Object.defineProperty(globalThis, 'sessionStorage', {
      configurable: true,
      value: {
        getItem: key => String(key).startsWith('wiki.answer.timing.') ? JSON.stringify({ first: 'no-text', total: 1200 }) : null,
        setItem() {},
      },
    })
    const view = conversation()
    const target = document.createElement('main'); target.attached = true
    view.mount(target, chat, chat.run_id, undefined, [withElapsed(done, 3450)])
    const row = view.talk.descendants.find(c => c.className.includes('answer-clock'))
    assert.match(row.textContent, /总耗时 1.20 秒/)
    assert.doesNotMatch(row.textContent, /首段响应|无正文|后端耗时|未采集/)
    assert.match(row.textContent, /词元/)
  } finally {
    if (original) Object.defineProperty(globalThis, 'sessionStorage', original)
    else delete globalThis.sessionStorage
  }
})
