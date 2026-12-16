import { ApiError } from './client'

type StreamMessage = {
  /** 经校验的正整数事件编号。 */
  sequence: number
  /** 由服务端发送的业务数据，需按对应流核对归属。 */
  data: unknown
}

type ConnectionState = 'connected' | 'recovering' | 'unverified' | 'blocked'
type Outcome = 'advance' | 'finish' | 'ignore' | 'recover'
type Options = {
  /** 根据最后连续序号创建只读订阅地址。 */
  url: (after: number) => string
  /** 处理当前流的事件。 */
  receive: (message: StreamMessage, after: number) => Outcome
  /** 恢复权威快照，连接被服务端拒绝时允许复位游标。终态时返回空。 */
  snapshot: (after: number, rejected: boolean) => Promise<number | null>
  /** 显示连接状态，状态待核实时携带查询错误。 */
  status: (state: ConnectionState, error?: unknown) => void
}

export function connectStream(initial: number, options: Options) {
  let after = initial
  let source: EventSource | undefined
  let timer: number | undefined
  let closed = false
  let attempts = 0
  let rejectedConnections = 0
  let checking = false
  let onOnline: (() => void) | undefined

  function close() {
    closed = true
    source?.close()
    window.clearTimeout(timer)
    if (onOnline) window.removeEventListener('online', onOnline)
  }

  function waitForNetwork(resume: () => void) {
    if (onOnline) return
    options.status('recovering')
    onOnline = () => {
      onOnline = undefined
      if (!closed) resume()
    }
    window.addEventListener('online', onOnline, { once: true })
  }

  async function recover(rejected = false) {
    if (closed || checking) return
    source?.close()
    source = undefined
    if (!navigator.onLine) {
      waitForNetwork(() => void recover(rejected))
      return
    }
    checking = true
    options.status('recovering')
    try {
      const cursor = await options.snapshot(after, rejected)
      if (closed) return
      if (cursor === null) close()
      else if (rejectedConnections > 1) {
        close()
        options.status('blocked', new Error('服务未接受事件订阅，请重新读取最新状态。'))
      }
      else {
        after = cursor
        timer = window.setTimeout(open, Math.min(500 * 2 ** Math.min(attempts, 4), 8000))
        attempts += 1
      }
    } catch (error) {
      if (closed) return
      if (error instanceof ApiError && [403, 404].includes(error.status)) {
        close()
        options.status('blocked', error)
      }
      else {
        options.status('unverified', error)
        timer = window.setTimeout(() => void recover(rejected), Math.min(1000 * 2 ** Math.min(attempts, 4), 15000))
        attempts += 1
      }
    } finally {
      checking = false
    }
  }

  function open() {
    if (closed) return
    if (!navigator.onLine) {
      waitForNetwork(() => void recover())
      return
    }
    const connection = new EventSource(options.url(after))
    source = connection
    connection.onopen = () => {
      if (!closed && source === connection) {
        rejectedConnections = 0
        options.status('connected')
      }
    }
    connection.onerror = () => {
      if (closed || source !== connection) return
      const rejected = connection.readyState === EventSource.CLOSED
      if (rejected) rejectedConnections += 1
      void recover(rejected)
    }
    connection.onmessage = event => {
      if (closed || checking || connection !== source) return
      const sequence = Number(event.lastEventId)
      let data: unknown
      try {
        data = JSON.parse(event.data) as unknown
      } catch {
        void recover()
        return
      }
      if (!/^[1-9]\d*$/.test(event.lastEventId) || !Number.isSafeInteger(sequence) || !data
        || typeof data !== 'object' || !('seq' in data) || data.seq !== sequence) {
        void recover()
        return
      }
      const result = options.receive({ sequence, data }, after)
      if (result === 'finish') close()
      if (result === 'recover') void recover()
      if (result === 'advance') {
        after = sequence
        attempts = 0
      }
    }
  }

  open()
  return close
}
