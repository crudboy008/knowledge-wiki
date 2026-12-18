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
