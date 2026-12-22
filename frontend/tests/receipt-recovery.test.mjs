import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

function source(path) {
  return ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
}

const moduleUrl = script => `data:text/javascript;base64,${Buffer.from(script).toString('base64')}`
const clientUrl = moduleUrl(source('../src/api/client.ts'))
const { api, ApiError } = await import(clientUrl)
const { connectStream } = await import(moduleUrl(source('../src/api/stream.ts').replace("'./client'", JSON.stringify(clientUrl))))
const samples = JSON.parse(readFileSync(new URL('../../contracts/examples/接口契约样例.json', import.meta.url), 'utf8'))

/** 在测试期间覆写全局属性，并在结束后恢复原描述符。 */
function patchGlobal(context, name, value) {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, name)
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
  context.after(() => {
    if (descriptor) Object.defineProperty(globalThis, name, descriptor)
    else delete globalThis[name]
  })
}

let clientImportNonce = 0

/** 以动态唯一 data URL 导入客户端模块，避免复用模块级页面实例状态。 */
async function loadFreshClient() {
  clientImportNonce += 1
  const script = `${source('../src/api/client.ts')}\n// isolated-client-${clientImportNonce}`
  return import(moduleUrl(script))
}

test('桌面问答四个 POST 请求附带固定页面实例头、保留去重键且旧页面不能换号重投', async context => {
  const chat = samples.chat_created.payload
  let metaInstance = 'inst-page-1'
  patchGlobal(context, 'document', {
    querySelector(selector) {
      if (selector !== 'meta[name="wiki-instance"]') return null
      return {
        getAttribute(name) {
          return name === 'content' ? metaInstance : null
        },
      }
    },
  })

  const fresh = await loadFreshClient()
  const requests = []
  patchGlobal(context, 'fetch', async (url, init) => {
    const headers = new Headers(init?.headers)
    const method = (init?.method ?? 'GET').toUpperCase()
    requests.push({
      url: String(url),
      method,
      key: headers.get('Idempotency-Key'),
      instance: headers.get('X-Wiki-Instance'),
      hasInstance: headers.has('X-Wiki-Instance'),
      retryStream: headers.get('X-Wiki-Retry-Stream'),
      hasRetryStream: headers.has('X-Wiki-Retry-Stream'),
    })
    if (method === 'POST' && String(url) === '/api/v1/chats') {
      return new Response(JSON.stringify(chat), { status: 201, headers: { 'Content-Type': 'application/json' } })
    }
    if (method === 'DELETE') return new Response(null, { status: 204 })
    return new Response(JSON.stringify({ detail: 'rejected' }), {
      status: 409,
      headers: { 'Content-Type': 'application/json' },
    })
  })

  const created = await fresh.api.newChat(chat.run_id, 'key-new-chat')
  assert.equal(created.chat_id, chat.chat_id)

  // 页面加载后变更元信息，旧页面仍必须沿用原实例号且不能换号重投。
  metaInstance = 'inst-page-2'
  await assert.rejects(
    () => fresh.api.ask('chat-1', { question: '测试提问' }, 'key-ask'),
    error => error instanceof fresh.ApiError && error.status === 409,
  )
  await assert.rejects(
    () => fresh.api.compare('chat-1', 1, 'key-compare'),
    error => error instanceof fresh.ApiError && error.status === 409,
  )
  await assert.rejects(
    () => fresh.api.compare('chat-1', 1, 'key-compare-retry', 'stream-raw-1'),
    error => error instanceof fresh.ApiError && error.status === 409,
  )
  await assert.rejects(
    () => fresh.api.stop('chat-1', 1, 'stream-1', 'key-stop'),
    error => error instanceof fresh.ApiError && error.status === 409,
  )

  // 非四个问答 POST 请求不得附带实例头。
  await assert.rejects(
    () => fresh.api.renameChat('chat-1', '改名'),
    error => error instanceof fresh.ApiError && error.status === 409,
  )
  await fresh.api.deleteChat('chat-1')
  await assert.rejects(
    () => fresh.api.sources('chat-1'),
    error => error instanceof fresh.ApiError && error.status === 409,
  )

  assert.deepEqual(requests, [
    { url: '/api/v1/chats', method: 'POST', key: 'key-new-chat', instance: 'inst-page-1', hasInstance: true, retryStream: null, hasRetryStream: false },
    { url: '/api/v1/chats/chat-1/turns', method: 'POST', key: 'key-ask', instance: 'inst-page-1', hasInstance: true, retryStream: null, hasRetryStream: false },
    { url: '/api/v1/chats/chat-1/turns/1/compare', method: 'POST', key: 'key-compare', instance: 'inst-page-1', hasInstance: true, retryStream: null, hasRetryStream: false },
    { url: '/api/v1/chats/chat-1/turns/1/compare', method: 'POST', key: 'key-compare-retry', instance: 'inst-page-1', hasInstance: true, retryStream: 'stream-raw-1', hasRetryStream: true },
    { url: '/api/v1/chats/chat-1/turns/1/stop?stream_id=stream-1', method: 'POST', key: 'key-stop', instance: 'inst-page-1', hasInstance: true, retryStream: null, hasRetryStream: false },
    { url: '/api/v1/chats/chat-1', method: 'PATCH', key: null, instance: null, hasInstance: false, retryStream: null, hasRetryStream: false },
    { url: '/api/v1/chats/chat-1', method: 'DELETE', key: null, instance: null, hasInstance: false, retryStream: null, hasRetryStream: false },
    { url: '/api/v1/chats/chat-1/sources', method: 'GET', key: null, instance: null, hasInstance: false, retryStream: null, hasRetryStream: false },
  ])
})

test('缺少页面实例元信息或无 DOM 环境时安全导入，缺失实例头由后端 409 拒绝且不重投', async context => {
  const chat = samples.chat_created.payload
  patchGlobal(context, 'document', { querySelector: () => null })
  const freshNoMeta = await loadFreshClient()

  let calls = 0
  let captured = null
  patchGlobal(context, 'fetch', async (url, init) => {
    calls += 1
    const headers = new Headers(init?.headers)
    captured = {
      url: String(url),
      key: headers.get('Idempotency-Key'),
      hasInstance: headers.has('X-Wiki-Instance'),
    }
    return new Response(JSON.stringify({ detail: 'missing instance' }), {
      status: 409,
      headers: { 'Content-Type': 'application/json' },
    })
  })

  await assert.rejects(
    () => freshNoMeta.api.newChat(chat.run_id, 'key-missing-inst'),
    error => error instanceof freshNoMeta.ApiError && error.status === 409,
  )
  assert.equal(calls, 1)
  assert.deepEqual(captured, { url: '/api/v1/chats', key: 'key-missing-inst', hasInstance: false })

  // 验证无 DOM 离线导入不会抛出异常。
  delete globalThis.document
  const freshNoDom = await loadFreshClient()
  assert.equal(typeof freshNoDom.api.newChat, 'function')
})

test('connectStream 空闲超时走只读快照回查，有效事件刷新计时且关闭与失联清理旧回调', async context => {
  const timers = new Map()
  const cleared = []
  const listeners = new Map()
  const sources = []
  let nextTimerId = 1

  patchGlobal(context, 'navigator', { onLine: true })
  patchGlobal(context, 'window', {
    setTimeout(fn, delay) {
      const id = nextTimerId++
      timers.set(id, { fn, delay, cleared: false })
      return id
    },
    clearTimeout(id) {
      const entry = timers.get(id)
      if (entry) entry.cleared = true
      cleared.push(id)
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(fn)
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn)
    },
  })
  patchGlobal(context, 'EventSource', class FakeEventSource {
    static CLOSED = 2
    constructor(url) {
      this.url = url
      this.readyState = 0
      this.closed = false
      this.onopen = null
      this.onerror = null
      this.onmessage = null
      sources.push(this)
    }
    close() {
      this.closed = true
      this.readyState = FakeEventSource.CLOSED
    }
  })

  const snapshots = []
  const statuses = []
  const stop = connectStream(0, {
    url: after => `/api/v1/chats/stream?after=${after}`,
    receive: message => (message.sequence === 1 ? 'advance' : 'ignore'),
    snapshot: async (after, rejected) => {
      snapshots.push({ after, rejected })
      return 3
    },
    status: state => statuses.push(state),
  })

  // 建连后立即启动空闲计时器，onopen 不重复计时。
  assert.equal(sources.length, 1)
  assert.equal(timers.size, 1)
  assert.equal(timers.get(1).delay, 30_000)

  sources[0].onopen()
  assert.equal(statuses.at(-1), 'connected')
  assert.equal(timers.size, 1)
  assert.equal(timers.get(1).cleared, false)

  // 有效业务事件推进游标并重置计时器，旧计时器迟到回调必须失效。
  sources[0].onmessage({ lastEventId: '1', data: JSON.stringify({ seq: 1 }) })
  assert.equal(timers.get(1).cleared, true)
  assert.equal(timers.size, 2)
  assert.equal(timers.get(2).delay, 30_000)
  timers.get(1).fn()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(snapshots.length, 0)
  assert.equal(sources[0].closed, false)

  // 被忽略的重复或无关事件不得刷新空闲计时器，避免无限延期。
  sources[0].onmessage({ lastEventId: '2', data: JSON.stringify({ seq: 2 }) })
  assert.equal(timers.get(2).cleared, false)
  assert.equal(timers.size, 2)

  // 空闲超时触发只读回查快照，并按既有退避重连新游标。
  timers.get(2).fn()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(sources[0].closed, true)
  assert.deepEqual(snapshots, [{ after: 1, rejected: false }])
  assert.equal(timers.size, 3)
  assert.equal(timers.get(3).delay, 500)

  // 重连后立即启动计时器，onopen 不重复计时，关闭清理且关闭后的迟到回调无效。
  timers.get(3).fn()
  assert.equal(sources.length, 2)
  assert.equal(sources[1].url, '/api/v1/chats/stream?after=3')
  assert.equal(timers.size, 4)
  assert.equal(timers.get(4).delay, 30_000)
  sources[1].onopen()
  assert.equal(timers.size, 4)
  assert.equal(timers.get(4).cleared, false)
  stop()
  assert.equal(timers.get(4).cleared, true)
  assert.equal(sources[1].closed, true)
  timers.get(4).fn()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(snapshots.length, 1)

  // 连接一直不打开时也会按空闲超时仅执行只读回查，重连继续计时且关闭后无迟到回查或重连。
  const pendingSnapshots = []
  const pendingStatuses = []
  const pendingSourceStart = sources.length
  const stopPending = connectStream(0, {
    url: after => `/api/v1/chats/stream?after=${after}`,
    receive: () => 'advance',
    snapshot: async (after, rejected) => {
      pendingSnapshots.push({ after, rejected })
      return 5
    },
    status: state => pendingStatuses.push(state),
  })
  const pendingIdleId = nextTimerId - 1
  assert.equal(sources.length, pendingSourceStart + 1)
  assert.equal(timers.get(pendingIdleId).delay, 30_000)
  assert.equal(pendingStatuses.includes('connected'), false)

  timers.get(pendingIdleId).fn()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(sources[pendingSourceStart].closed, true)
  assert.deepEqual(pendingSnapshots, [{ after: 0, rejected: false }])
  assert.equal(sources.length, pendingSourceStart + 1)
  const pendingReconnectId = nextTimerId - 1
  assert.equal(timers.get(pendingReconnectId).delay, 500)

  timers.get(pendingReconnectId).fn()
  assert.equal(sources.length, pendingSourceStart + 2)
  assert.equal(sources[pendingSourceStart + 1].url, '/api/v1/chats/stream?after=5')
  const pendingReconnectedIdleId = nextTimerId - 1
  assert.notEqual(pendingReconnectedIdleId, pendingReconnectId)
  assert.equal(timers.get(pendingReconnectedIdleId).delay, 30_000)
  assert.equal(timers.get(pendingReconnectedIdleId).cleared, false)

  stopPending()
  assert.equal(sources[pendingSourceStart + 1].closed, true)
  assert.equal(timers.get(pendingReconnectedIdleId).cleared, true)
  const timerCountAfterPendingClose = timers.size
  timers.get(pendingReconnectedIdleId).fn()
  timers.get(pendingReconnectId).fn()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(pendingSnapshots.length, 1)
  assert.equal(sources.length, pendingSourceStart + 2)
  assert.equal(timers.size, timerCountAfterPendingClose)

  // 失联出错与断网时均清理空闲计时器，不误触发迟到回查。
  const stopOnError = connectStream(0, {
    url: after => `/api/v1/chats/stream?after=${after}`,
    receive: () => 'advance',
    snapshot: async (after, rejected) => {
      snapshots.push({ after, rejected })
      return null
    },
    status: () => {},
  })
  const errSource = sources.at(-1)
  errSource.onopen()
  const errIdleId = nextTimerId - 1
  assert.equal(timers.get(errIdleId).delay, 30_000)
  globalThis.navigator.onLine = false
  errSource.onerror()
  assert.equal(timers.get(errIdleId).cleared, true)
  assert.equal(listeners.get('online')?.size, 1)
  timers.get(errIdleId).fn()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(snapshots.length, 1)
  stopOnError()
  assert.equal(listeners.get('online')?.size, 0)
  assert.ok(cleared.includes(1) && cleared.includes(4) && cleared.includes(errIdleId))
})

test('buildForm 仅在续跑携带预览摘要且存在额外授权时附带 extra_rounds 多值字段', async () => {
  const fresh = await loadFreshClient()

  // 无额外授权时不附带 extra_rounds。
  const withoutExtra = fresh.buildForm({
    confirmed: true,
    resume_run_id: 'run-1',
    preview_digest: 'sha256:abc',
  })
  assert.deepEqual(withoutExtra.getAll('extra_rounds'), [])

  // 缺少 preview_digest 或 resume_run_id 时不附带 extra_rounds。
  const missingDigest = fresh.buildForm({
    confirmed: true,
    resume_run_id: 'run-1',
    extra_rounds: ['round-1'],
  })
  assert.deepEqual(missingDigest.getAll('extra_rounds'), [])

  const missingResume = fresh.buildForm({
    confirmed: true,
    preview_digest: 'sha256:abc',
    extra_rounds: ['round-1'],
  })
  assert.deepEqual(missingResume.getAll('extra_rounds'), [])

  // 同时具备 preview_digest、resume_run_id 与 extra_rounds 时逐条多值追加。
  const withExtra = fresh.buildForm({
    confirmed: true,
    resume_run_id: 'run-1',
    preview_digest: 'sha256:abc',
    extra_rounds: ['round-2', 'round-3'],
  })
  assert.equal(withExtra.get('resume_run_id'), 'run-1')
  assert.equal(withExtra.get('preview_digest'), 'sha256:abc')
  assert.deepEqual(withExtra.getAll('extra_rounds'), ['round-2', 'round-3'])
})

test('离线时等待网络恢复，只在恢复后读取快照和续接', async context => {
  const callbacks = new Map()
  const timers = new Map()
  const connectionUrls = []
  const globals = {
    navigator: { onLine: false },
    EventSource: class {
      constructor(url) { connectionUrls.push(url) }
      close() {}
    },
    window: {
      addEventListener: (type, callback) => callbacks.set(type, callback),
      removeEventListener: type => callbacks.delete(type),
      setTimeout: callback => { timers.set(timers.size, callback); return timers.size - 1 },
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
  const reads = []
  const close = connectStream(4, {
    url: after => `/events?after=${after}`,
    receive: () => 'ignore',
    snapshot: async after => { reads.push(after); return 5 },
    status: () => {},
  })
  assert.deepEqual(reads, [])
  assert.deepEqual(connectionUrls, [])
  assert.equal(timers.size, 0)
  globals.navigator.onLine = true
  const resume = callbacks.get('online')
  callbacks.delete('online')
  resume()
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(reads, [4])
  for (const [id, open] of timers) {
    timers.delete(id)
    open()
  }
  assert.deepEqual(connectionUrls, ['/events?after=5'])
  close()
})

test('写入成功状态搭配截断或无效正文时，回执待核实且客户端只提交一次', async context => {
  const queued = samples.build_accepted.payload
  const chat = samples.chat_created.payload
  const turn = samples.turn_running.payload
  const cases = [
    [() => api.build({ confirmed: true, sample_id: 's1' }, 'build'), 202, '{"run_id":'],
    [() => api.build({ confirmed: true, sample_id: 's1' }, 'build'), 202, JSON.stringify({ run_id: queued.run_id })],
    [() => api.build({ confirmed: true, sample_id: 's1' }, 'build'), 204, null],
    [() => api.newChat(chat.run_id, 'create'), 201, JSON.stringify({ ...chat, run_id: 'other' })],
    [() => api.ask(turn.chat_id, { question: '价格是多少？' }, 'ask'), 202, '{}'],
    [() => api.compare(turn.chat_id, turn.turn_no, 'compare'), 202, JSON.stringify(turn)],
  ]
  let response
  const fetch = context.mock.method(globalThis, 'fetch', async () => response)
  for (const [submit, status, body] of cases) {
    response = new Response(body, { status })
    await assert.rejects(submit(), error => error instanceof ApiError && error.status === status && error.receiptUncertain)
  }
  assert.equal(fetch.mock.callCount(), cases.length)
})

test('共享受理回执可通过客户端校验，网关受理前错误仍保留原状态', async context => {
  const queued = samples.build_accepted.payload
  const chat = samples.chat_created.payload
  const turn = samples.turn_running.payload
  const failed = {
    code: 'MODEL_UNAVAILABLE', message: '模型网关暂不可用。', request_id: 'req-1', items: [], retryable: true,
  }
  const replies = [
    Response.json(queued, { status: 202 }),
    Response.json(chat, { status: 201 }),
    Response.json(turn, { status: 202 }),
    Response.json(failed, { status: 502 }),
  ]
  const fetch = context.mock.method(globalThis, 'fetch', async () => replies.shift())
  assert.deepEqual(await api.build({ confirmed: true, sample_id: 's1' }, 'build'), queued)
  assert.deepEqual(await api.newChat(chat.run_id, 'create'), chat)
  assert.deepEqual(await api.ask(turn.chat_id, { question: turn.question }, 'ask'), turn)
  assert.deepEqual(JSON.parse(fetch.mock.calls[2].arguments[1].body), { question: turn.question })
  await assert.rejects(api.ask(turn.chat_id, { question: turn.question }, 'ask-2'),
    error => error instanceof ApiError && !error.receiptUncertain && error.problem?.code === 'MODEL_UNAVAILABLE')
})

test('事件流的快照读取被拒绝后关闭连接，不继续安排重连', async () => {
  const globals = ['window', 'navigator', 'EventSource']
  const originals = globals.map(name => Object.getOwnPropertyDescriptor(globalThis, name))
  let connection
  let timers = 0
  const states = []
  class EventSource {
    static CLOSED = 2
    readyState = 0
    close() {
      this.readyState = EventSource.CLOSED
    }
    constructor() {
      connection = this
    }
  }
  Object.defineProperty(globalThis, 'window', {
    configurable: true, value: { setTimeout: () => ++timers, clearTimeout: () => {} },
  })
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { onLine: true } })
  Object.defineProperty(globalThis, 'EventSource', { configurable: true, value: EventSource })
  try {
    for (const status of [403, 404]) {
      const blocked = Promise.withResolvers()
      const close = connectStream(0, {
        url: () => '/api/v1/runs/r1/events',
        receive: () => 'ignore',
        snapshot: async () => { throw new ApiError(status, null) },
        status(state) {
          states.push(state)
          if (state === 'blocked') blocked.resolve()
        },
      })
      connection.onerror()
      await blocked.promise
      assert.equal(connection.readyState, EventSource.CLOSED)
      close()
    }
    assert.deepEqual(states, ['recovering', 'blocked', 'recovering', 'blocked'])
    assert.equal(timers, 0)
  } finally {
    globals.forEach((name, index) => {
      const original = originals[index]
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
})
