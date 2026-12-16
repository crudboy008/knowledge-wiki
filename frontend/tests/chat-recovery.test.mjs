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
const { api, ApiError } = await import(clientUrl)
const { Conversation } = await import(moduleUrl('../src/chat.ts', {
  './api/client': clientUrl,
  './api/stream': moduleUrl('../src/api/stream.ts', { './client': clientUrl }),
  './dom': domUrl,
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
const samples = JSON.parse(readFileSync(new URL('../../docs/04-契约样例.json', import.meta.url), 'utf8'))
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
  const original = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'document', { configurable: true, value: {
    querySelector(selector) {
      return { content: selector.includes('wiki-model-ready') ? 'false' : 'DeepSeek 官方 API · DeepSeek V4.1 Flash' }
    },
  } })
  context.after(() => {
    if (original) Object.defineProperty(globalThis, 'document', original)
    else delete globalThis.document
  })
  const ask = context.mock.method(api, 'ask', async () => assert.fail('不能外发问题'))
  const compare = context.mock.method(api, 'compare', async () => assert.fail('不能发起对照'))
  const view = conversation({ ...done, raw: null })
  view.input = { value: '收购金额是多少？' }
  view.confirm = { checked: true }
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
    classList = { add: name => { this.className += ` ${name}` } }

    constructor(tag) { super(); this.tag = tag }
    append(...children) { this.children.push(...children) }
    replaceChildren(...children) { this.children = children }
    setAttribute() {}
    querySelector() { return null }
    get childNodes() { return this.children }
    get descendants() { return this.children.flatMap(child => child instanceof Element ? [child, ...child.descendants] : []) }
    get textContent() {
      return this.children.map(child => child instanceof Element ? child.textContent : child).join('')
    }
    set textContent(value) { this.replaceChildren(value) }
  }
  const globals = { document: { createElement: tag => new Element(tag) }, requestAnimationFrame: fn => fn() }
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
    assert.equal(title.descendants.find(child => child.tag === 'img').src, '/assets/wiki.png')
    assert.equal(title.descendants.find(child => child.tag === 'img').alt, '')
  }
  assert.equal(titles(view.side)[1].textContent, '原文对照')
  assert.equal(titles(view.side)[1].descendants.length, 0)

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
  assert.match(talk.textContent, /处理中/)
  connection.deliver(previewEvent(4, '另一段临时文字'))
  connection.deliver({ ...samples.answer_first_delta.payload, seq: 5 })
  connection.deliver({ ...samples.answer_next_delta.payload, seq: 6 })
  assert.equal(progress(talk).textContent, '每股八美元。[1]')
  assert.ok(!talk.textContent.includes('待核验'))

  connection.deliver({ ...finalEvent, seq: 7 })
  await settle()
  assert.equal(progress(talk), undefined)
  assert.equal(titles(talk)[0].descendants.find(child => child.tag === 'img').src, '/assets/wiki.png')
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
  for (const [id, reconnect] of timers) {
    timers.delete(id)
    reconnect()
  }
  const second = connections[1]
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
  view.confirm = { checked: true }
  await view.ask(question)
  assert.deepEqual(send.mock.calls[0].arguments.slice(0, 2), [chat.chat_id, { question, confirmed: true }])
  assert.equal(view.confirm.checked, false)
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
