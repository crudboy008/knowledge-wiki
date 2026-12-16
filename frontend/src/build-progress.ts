import type { Doc, Event, RunDetail } from './api/contracts'
import { dateTime, node } from './dom'

const roleNames: Readonly<Record<string, string>> = {
  builder: '构建规划', extractor: '知识提取', resolver: '疑问处理', analyzer: '知识核查', organizer: '全局整理',
}
const batchPhase = new Map([['extractor', '提取'], ['analyzer', '核查']])
const statuses: readonly Event['status'][] = ['queued', 'running', 'ready', 'failed', 'incomplete', 'cancelled']
const attemptLabels: Record<NonNullable<Event['batch_state']>, string> = {
  started: '执行中', succeeded: '已完成', failed: '本次失败', interrupted: '已中断',
}
const isText = (value: unknown): value is string => typeof value === 'string' && value.length > 0
const isNullableText = (value: unknown) => value === null || isText(value)
const isIndex = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0

export function roleName(role: string) {
  return Object.hasOwn(roleNames, role) ? roleNames[role] : role
}

export function isBuildEvent(value: unknown): value is Event {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const event = value as Record<string, unknown>
  if (!isIndex(event.seq) || !isText(event.run_id) || !statuses.includes(event.status as Event['status'])
    || !isNullableText(event.phase) || !isNullableText(event.agent) || !isNullableText(event.batch)
    || !Array.isArray(event.doc_ids) || !event.doc_ids.every(isText) || !isText(event.message)
    || !isNullableText(event.tool) || !(event.elapsed_ms === null || event.elapsed_ms === 0 || isIndex(event.elapsed_ms))
    || !isText(event.at) || Number.isNaN(Date.parse(event.at))) return false
  if (event.attempt === undefined && event.batch_state === undefined) return true
  if (!isIndex(event.attempt) || event.status !== 'running' || !isText(event.agent) || !isText(event.batch)
    || !isText(event.phase) || batchPhase.get(event.agent) !== event.phase) return false
  return event.batch_state === undefined || (event.tool === null && isText(event.batch_state)
    && Object.hasOwn(attemptLabels, event.batch_state))
}

type Attempt = {
  /** 本批此次执行的服务端序号，从一开始。 */
  number: number
  /** 最近一次有效状态，已接收的终态保持不变。 */
  state: NonNullable<Event['batch_state']>
  /** 此次执行涉及的资料和已知工具事件，按实际到达顺序。 */
  events: Event[]
}

function trackedBatches(events: Event[]) {
  const phases = new Map<string, Map<string, Map<number, Attempt>>>()
  for (const event of events) {
    const { phase, agent, batch, attempt, batch_state: state } = event
    if (!phase || !agent || !batch || attempt === undefined || batchPhase.get(agent) !== phase) continue
    let batches = phases.get(phase)
    let attempts = batches?.get(batch)
    let current = attempts?.get(attempt)
    if (state && !current) {
      batches ??= new Map()
      attempts ??= new Map()
      current = { number: attempt, state, events: [] }
      phases.set(phase, batches)
      batches.set(batch, attempts)
      attempts.set(attempt, current)
    }
    if (!current) continue
    current.events.push(event)
    // 工具事件、重复启动和迟到的状态不会重新打开已结束的尝试。
    if (current.state === 'started' && state) current.state = state
  }
  return phases
}

function sourceNames(event: Event, documents: ReadonlyMap<string, Doc>) {
  return event.doc_ids.map(id => documents.get(id)?.name ?? id)
}

function attemptState(attempt: Attempt, detail: RunDetail, phase: string) {
  return attempt.state === 'started' && (detail.run.status !== 'running' || detail.run.phase !== phase)
    ? '未记录结果' : attemptLabels[attempt.state]
}

export function buildProgress(detail: RunDetail, remembered: (key: string) => boolean | undefined) {
  const { events, documents, run } = detail
  const docs = new Map(documents.map(doc => [doc.doc_id, doc]))
  const progress = node('section', 'panel', node('h2', '', '运行记录'))
  if (!events.length) {
    progress.append(node('p', 'muted', '暂无运行事件。'))
    return progress
  }

  const phases = trackedBatches(events)
  const fold = (key: string, title: string, openByDefault: boolean) => {
    const group = node('details', 'build-event-group', node('summary', '', title))
    group.dataset.eventGroup = key
    group.dataset.runId = run.run_id
    group.open = remembered(key) ?? openByDefault
    return group
  }
  const wide = window.matchMedia('(min-width: 721px)').matches
  for (const [phase, batches] of phases) {
    const stage = node('section', 'build-stage', node('h3', '', phase))
    const grid = node('div', 'build-batches')
    for (const [batch, attempts] of batches) {
      const list = [...attempts.values()]
      const latest = list.reduce((later, candidate) => later.number < candidate.number ? candidate : later)
      const group = fold(JSON.stringify([phase, batch]), `批次 ${batch} · ${attemptState(latest, detail, phase)}`, wide)
      for (const attempt of list) {
        const names = [...new Set(attempt.events.flatMap(event => sourceNames(event, docs)))]
        group.append(node('div', 'build-attempt', node('strong', '',
          `第 ${attempt.number} 次尝试 · ${attemptState(attempt, detail, phase)}`),
        names.length > 0 && node('small', 'muted', names.join('、')),
        node('ul', 'plain-list', ...attempt.events.map(event =>
          node('li', '', `#${event.seq} · ${event.tool ? `${event.tool} · ` : ''}${event.message}`)))))
      }
      grid.append(group)
    }
    stage.append(grid)
    progress.append(stage)
  }

  const timeline = node('ol', 'timeline')
  for (const event of events) {
    const metadata = [
      event.phase, event.agent ? roleName(event.agent) : null, event.batch,
      event.attempt === undefined ? null : `第 ${event.attempt} 次尝试`,
      event.batch_state === 'started' ? '已启动' : event.batch_state ? attemptLabels[event.batch_state] : null, event.tool,
      event.elapsed_ms === null ? null : `${event.elapsed_ms} 毫秒`, ...sourceNames(event, docs),
    ].filter(Boolean)
    timeline.append(node('li', '', node('small', '', `#${event.seq} · ${dateTime(event.at)}`), node('p', '', event.message),
      metadata.length > 0 && node('small', '', metadata.join(' · '))))
  }
  if (phases.size) {
    const history = fold('timeline', '完整事件顺序', false)
    history.append(timeline)
    progress.append(history)
  } else progress.append(timeline)
  return progress
}
