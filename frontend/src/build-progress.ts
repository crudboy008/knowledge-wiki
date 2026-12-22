import type { Doc, Event, RunDetail } from './api/contracts'
import { button, dateTime, node, pressed } from './dom'
import { orb, setOrb } from './motion'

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

const stages = [
  { name: '准备', title: '准备资料与规划' },
  { name: '提取', title: '知识提取' },
  { name: '解疑', title: '集中解疑' },
  { name: '核查', title: '知识核查' },
  { name: '整理', title: '全局整理' },
] as const

const isActive = (status: Event['status']) => status === 'queued' || status === 'running'
const isFailure = (status: Event['status']) => status === 'failed' || status === 'incomplete'
// 滚动时长与阶段轨道样式一致，到达后的反光使用共享球的完整周期。
const rollMs = 1600
const glintMs = 680
// 历史速览按真实阶段分段，每段的播放时长（毫秒）不代表实际耗时。
const overviewMs = 3000
// 最后一段给成功回执预留可见距离，避免发布检查时球身覆盖终点。
const beforePublish = 0.74
const activityToolWeights = new Map([
  ['read_lines', 1], ['search', 1], ['list_pages', 1],
  ['edit_page', 3], ['write_page', 3], ['resolve_issue', 4],
])

function stageIndex(phase: string | null | undefined) {
  if (phase === '准备资料' || phase === '规划' || phase === '构建规划') return 0
  // 发布检查仍在整理段内，仅成功回执能点亮独立终点。
  if (phase === '发布检查') return stages.length - 1
  return stages.findIndex(stage => stage.name === phase)
}

type Frame = {
  /** 截至实际事件游标的完整公开轨迹。 */
  events: Event[]
  /** 当前或最后一个有记录的阶段槽位，未记录为 −1。 */
  stage: number
  /** 当前实际阶段，终态时为空。 */
  phase: string | null
  /** 对应快照或回放事件前缀的任务状态。 */
  status: Event['status']
  /** 按槽位分组的已观测事件。 */
  stages: Event[][]
}

function processFrame(detail: RunDetail, cursor: number | null): Frame {
  const events = cursor === null ? detail.events : detail.events.slice(0, cursor)
  const latest = events.at(-1)
  const status = cursor === null ? detail.run.status : latest?.status ?? 'queued'
  const phase = (cursor === null ? detail.run.phase : latest?.phase) ?? null
  const stageEvents: Event[][] = stages.map(() => [])
  let lastStage = -1
  for (const event of events) {
    const index = stageIndex(event.phase)
    if (index < 0) continue
    stageEvents[index]?.push(event)
    lastStage = index
  }
  const current = stageIndex(phase)
  return { events, status, phase, stages: stageEvents, stage: current < 0 ? lastStage : current }
}

// 计划给出分母，只有本阶段、计划内且有成功回执的批次才能计入。重试按批次去重。
function batchProgress(detail: RunDetail, frame: Frame) {
  const role = frame.phase === '提取' ? 'extractor' : frame.phase === '核查' ? 'analyzer' : null
  if (!role || !detail.plan || frame.status !== 'running') return
  const planned = new Set(detail.plan.steps.filter(step => step.agent === role).flatMap(step => step.inputs))
  if (!planned.size) return
  const done = new Set<string>()
  for (const event of frame.stages[frame.stage] ?? []) {
    if (event.agent === role && event.batch && planned.has(event.batch) && event.batch_state === 'succeeded') {
      done.add(event.batch)
    }
  }
  return { done: done.size, total: planned.size }
}

const activityWeight = (records: Event[]) =>
  records.reduce((total, event) => total + (activityToolWeights.get(event.tool ?? '') ?? 0), 0)

// 解疑与整理的工具活动分段累积，等待期间按已过时间缓慢前移。两者都只表示动效。
function activityOffset(phase: string | null, effort: number, elapsedMs: number) {
  if (phase === '发布检查') return beforePublish
  if (phase !== '解疑' && phase !== '整理') return
  const steps = Math.floor(effort / 6)
  const seconds = Math.max(0, elapsedMs) / 1000
  const actions = 0.39 * (1 - Math.exp(-steps / (phase === '解疑' ? 22 : 38)))
  const wait = 0.28 * (1 - Math.exp(-seconds / (phase === '解疑' ? 670 : 2450))) + 0.05 * seconds / (seconds + 12)
  return actions + wait
}

const batchOffset = (batches: NonNullable<ReturnType<typeof batchProgress>>) => batches.done / (batches.total + 1)

type Attempt = {
  /** 本批此次执行的服务端序号，从一开始。 */
  number: number
  /** 最近一次有效状态，已接收的终态保持不变。 */
  state: NonNullable<Event['batch_state']>
  /** 此次执行的公开事件。 */
  events: Event[]
}

function trackedBatches(events: Event[]) {
  const batches = new Map<string, Map<number, Attempt>>()
  for (const event of events) {
    const { phase, agent, batch, attempt, batch_state: state } = event
    if (!phase || !agent || !batch || attempt === undefined || batchPhase.get(agent) !== phase) continue
    let attempts = batches.get(batch)
    let current = attempts?.get(attempt)
    if (state && !current) {
      attempts ??= new Map()
      current = { number: attempt, state, events: [] }
      batches.set(batch, attempts)
      attempts.set(attempt, current)
    }
    if (!current) continue
    current.events.push(event)
    // 工具事件、重复启动和迟到的状态不会重新打开已结束的尝试。
    if (current.state === 'started' && state) current.state = state
  }
  return batches
}

function sourceNames(event: Event, docs: ReadonlyMap<string, Doc>) {
  return event.doc_ids.map(id => docs.get(id)?.name ?? id)
}

function attemptState(attempt: Attempt, frame: Frame, phase: string) {
  return attempt.state === 'started' && (frame.status !== 'running' || frame.phase !== phase)
    ? '未记录结果' : attemptLabels[attempt.state]
}

const LOG_PAGE_SIZE = 20
const HISTORY_PAGE_SIZE = 30
const STAGE_ONLY_BATCH = '__stage__'

interface StreamState {
  page: number
  paused: boolean
  scrollTop: number | null
  lastCount: number
  lastMaxSeq: number
  pendingNew: number
}

interface StageLogState extends StreamState {
  batch: string
  attempt: number | null
  onlyErrors: boolean
}

interface BatchCardInfo {
  batch: string
  card: HTMLDetailsElement
  events: Event[]
  anomalies: number
}

function makeStreamState(): StreamState {
  return { page: 1, paused: false, scrollTop: null, lastCount: 0, lastMaxSeq: 0, pendingNew: 0 }
}

function makeStageLogState(): StageLogState {
  return { ...makeStreamState(), batch: '', attempt: null, onlyErrors: false }
}

function isErrorText(text: string): boolean {
  return /失败|异常|错误|超时|取消|中断|未记录|未核查|降级|告警|警告|error|fail|timeout|exception/i.test(text)
}

function isAnomalyEvent(event: Event, badAttempts: ReadonlySet<string>): boolean {
  if (event.batch && event.attempt !== undefined && badAttempts.has(`${event.batch}#${event.attempt}`)) return true
  if (event.batch_state) {
    const raw = String(event.batch_state)
    const label = attemptLabels[event.batch_state] ?? ''
    if (isErrorText(label)) return true
    if (!['started', 'completed', 'succeeded', 'done', 'ok', 'ready', 'finished', 'passed'].includes(raw)) return true
  }
  return isErrorText(event.message)
}

function isDesktopWide(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia('(min-width: 721px)').matches
    : true
}

function setDisabled(el: HTMLElement, disabled: boolean): void {
  if (disabled) el.setAttribute('disabled', '')
  else el.removeAttribute?.('disabled')
}

function eventList(events: Event[], docs: ReadonlyMap<string, Doc>, full: boolean) {
  const timeline = node('ol', full ? 'timeline' : 'build-event-list')
  for (const event of events) {
    const metadata = [
      event.phase, event.agent ? roleName(event.agent) : null,
      event.batch ? `批次 ${event.batch}` : null,
      event.attempt === undefined ? null : `第 ${event.attempt} 次尝试`,
      event.batch_state === 'started' ? '已启动' : event.batch_state ? attemptLabels[event.batch_state] : null,
      event.tool ? `${event.tool}（工具）` : null,
      event.elapsed_ms === null ? null : `${event.elapsed_ms} 毫秒`, ...(full ? sourceNames(event, docs) : []),
    ].filter(Boolean)
    timeline.append(node('li', '', node('small', '', `#${event.seq} · ${dateTime(event.at)}`), node('p', '', event.message),
      metadata.length > 0 && node('small', '', metadata.join(' · '))))
  }
  return timeline
}

export class BuildProgress {
  readonly element = node('section', 'panel build-progress')
  private readonly path = node('div', 'phase-path build-stage-path')
  private readonly fill = node('div', 'build-stage-fill', node('i', 'build-stage-beam'))
  private readonly finishLabel = node('span', 'build-stage-label', '发布')
  private readonly finish = node('span', 'build-stage-pin build-finish',
    node('span', 'build-stage-dot', '·'), this.finishLabel)
  private readonly ball = orb('idle')
  private readonly stages: HTMLButtonElement[]
  private readonly status = node('span', 'build-process-status')
  private readonly liveEvent = node('div', 'build-live-event muted')
  private readonly source = node('select', 'build-process-source')
  private readonly scope = node('label', 'build-trace-scope', node('span', '', '追踪范围'), this.source)
  private readonly panel = node('div', 'build-phase-panel')
  private readonly history = node('div', 'build-history')
  private readonly archiveEvents = node('details', 'build-event-group build-archived-events',
    node('summary', '', '阶段事件'))
  private readonly replayButton = button('回放过程', () => this.toggleReplay(), 'chip build-replay-toggle')
  private readonly replayActions = node('div', 'build-replay-actions')
  private readonly scrubber = node('input', 'build-replay-slider')
  private readonly eventNumber = node('input', 'build-replay-number')
  private readonly total = node('span', 'muted')
  private readonly currentEvent = node('div', 'build-replay-event')
  /** 每个可回放阶段首次出现的真实事件序号。 */
  private readonly firstEvents = new Map<number, number>()
  /** 只存有记录的阶段边界，起点含受理事件，终点为最终回执。 */
  private overview: { seq: number; stage: number }[] = []
  /** 历史播放位置，整数为阶段边界，小数为段内播放比例。 */
  private playhead = 0
  /** 按事件顺序钳制的归档时间戳（毫秒），下标从一开始对应事件序号。 */
  private replayTimes: number[] = []
  /** 至少有一条成功回执的历史阶段，在回执到达前也使用批次进度（零）。 */
  private readonly replayBatchStages = new Set<number>()
  /** 实时已确认批次对应的轨道位置，留出阶段交接距离。 */
  private batchPosition: number | undefined
  /** 无固定总量时，球和橙线同步示意活动，不改变实际完成量。 */
  private activity: { stage: number; start: number; phase: string; effort: number } | undefined
  /** 段内示意动画的刷新计时器，不参与事件和批次统计。 */
  private activityTimer: number | undefined
  private readonly pause = button('暂停', () => this.togglePause(), 'chip')
  private readonly previous = button('上一步', () => this.step(-1), 'chip')
  private readonly next = button('下一步', () => this.step(1), 'chip')
  /** 当前构建详情，事件以服务端连续序号进入。 */
  private detail: RunDetail | undefined
  /** 当前材料清单，以资料编号关联服务端事件。 */
  private documents = new Map<string, Doc>()
  /** 手动查看的阶段槽位，空表示跟随事件。 */
  private picked: number | null = null
  /** 选择的资料编号，空字符串表示全部资料。 */
  private selected = ''
  /** 手动回放已显示的事件数，空表示实时或最终快照。 */
  private cursor: number | null = null
  /** 历史回放是否等待用户手动继续。 */
  private paused = false
  /** 历史回放的下一条事件计时器。 */
  private replayTimer: number | undefined
  /** 真实事件已到达、等待球依次呈现的阶段槽位。 */
  private readonly motionQueue: number[] = []
  /** 正在滚动或反光的装饰计时器。 */
  private motionTimer: number | undefined
  /** 球当前定位的槽位，滚动中表示本段目的地。 */
  private ballStage = 0
  /** 用户当前的减少动效偏好。 */
  private readonly quiet = window.matchMedia('(prefers-reduced-motion: reduce)')
  /** 最近一次展示的实际阶段、状态与连续事件序号。 */
  private previousFrame: (Pick<Frame, 'stage' | 'status'> & { seq: number }) | undefined
  private readonly syncMotionPreference = () => {
    this.render(false, false)
  }

  constructor(
    readonly runId: string,
    private readonly expanded: Map<string, boolean>,
    private readonly showDocument: (doc: Doc) => void,
  ) {
    this.stages = stages.map((stage, index) => {
      const marker = button('', () => {
        if (this.cursor !== null) {
          const first = this.firstEvents.get(index)
          if (first) this.seek(first)
          return
        }
        this.picked = this.picked === index ? null : index
        this.render(false)
        if (this.archiveEvents.isConnected) this.archiveEvents.open = true
      }, 'build-stage-pin')
      marker.style.left = `${index * 100 / stages.length}%`
      marker.setAttribute('aria-label', `查看${stage.name}阶段`)
      const dot = node('span', 'build-stage-dot', '·')
      dot.setAttribute('aria-hidden', 'true')
      marker.append(dot, node('span', 'build-stage-label', stage.name))
      return marker
    })
    this.status.setAttribute('role', 'status')
    this.fill.setAttribute('aria-hidden', 'true')
    this.source.addEventListener('change', () => this.selectDocument(this.source.value))
    this.path.append(node('div', 'build-stage-rail', this.fill), ...this.stages, this.finish, this.ball)
    this.ball.classList.add('build-stage-orb')
    this.quiet.addEventListener('change', this.syncMotionPreference)
    this.scrubber.type = 'range'
    this.scrubber.min = '1'
    this.scrubber.setAttribute('aria-label', '回放进度')
    // 拖动时只预览目标事件，松开后一次更新阶段明细。
    this.scrubber.addEventListener('input', () => {
      this.pauseForSeek()
      this.showPosition(Number(this.scrubber.value))
    })
    this.scrubber.addEventListener('change', () => this.seek(Number(this.scrubber.value)))
    this.eventNumber.type = 'number'
    this.eventNumber.min = '1'
    this.eventNumber.required = true
    this.eventNumber.setAttribute('aria-label', '跳转到事件编号')
    this.eventNumber.addEventListener('focus', () => {
      this.pauseForSeek()
      this.eventNumber.select()
    })
    const jump = () => {
      if (this.eventNumber.reportValidity()) this.seek(Number(this.eventNumber.value))
    }
    this.eventNumber.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault()
        jump()
      }
    })
    this.replayActions.append(node('span', 'muted', '快速回放'), this.scrubber,
      node('div', 'build-replay-group', this.eventNumber, this.total, button('跳转', jump, 'chip')),
      node('div', 'build-replay-group', this.previous, this.pause, this.next), this.currentEvent)
    this.archiveEvents.addEventListener('toggle', () => {
      if (this.archiveEvents.open && this.archiveEvents.isConnected) this.render(false)
    })
    this.archiveEvents.dataset.eventGroup = 'archive-events'
    this.archiveEvents.dataset.runId = this.runId
    this.archiveEvents.open = this.expanded.get('archive-events') ?? false
    this.element.append(node('div', 'build-process-heading', node('h2', '', '文档加工过程'), this.replayButton),
      this.status, this.path, this.liveEvent, this.replayActions, this.scope, this.panel, this.history)
  }

  setTraceAvailable(available: boolean) {
    if (available === (this.archiveEvents.parentElement === this.element)) return
    if (available) {
      this.archiveEvents.append(this.scope, this.panel, this.history)
      this.element.append(this.archiveEvents)
    } else {
      this.archiveEvents.remove()
      this.element.append(this.scope, this.panel, this.history)
    }
  }

  update(detail: RunDetail) {
    this.detail = detail
    if (detail.documents.length !== this.documents.size || detail.documents.some(doc => {
      const known = this.documents.get(doc.doc_id)
      return !known || known.name !== doc.name || known.has_original !== doc.has_original
    })) {
      this.documents = new Map(detail.documents.map(doc => [doc.doc_id, doc]))
      this.source.replaceChildren(this.option('', `全部资料 · ${detail.documents.length} 份`),
        ...detail.documents.map(doc => this.option(doc.doc_id, doc.name)))
      if (!this.documents.has(this.selected)) this.selected = ''
      this.source.value = this.selected
    }
    this.scope.hidden = this.documents.size === 0
    if (this.cursor !== null && (isActive(detail.run.status) || this.cursor > detail.events.length)) this.stopReplay()
    else this.render(this.cursor === null)
  }

  selectDocument(id: string, focus = false) {
    this.selected = this.documents.has(id) ? id : ''
    this.source.value = this.selected
    if (focus) {
      // 从材料清单打开轨迹时，优先进入有该资料证据的提取或核查槽位。
      const at = this.detail && processFrame(this.detail, this.cursor).stages.findIndex((events, index) =>
        (index === 1 || index === 3) && events.some(event => event.doc_ids.includes(id)))
      this.picked = at !== undefined && at >= 0 ? at : 1
    }
    this.render(false)
    if (focus) {
      if (this.archiveEvents.isConnected) this.archiveEvents.open = true
      this.source.focus()
    }
  }

  dispose() {
    this.rememberGroups()
    window.clearTimeout(this.replayTimer)
    this.quiet.removeEventListener('change', this.syncMotionPreference)
    this.clearMotion()
    this.path.dataset.flowing = 'false'
    setOrb(this.ball, 'idle', 0)
  }

  private option(value: string, title: string) {
    const option = node('option', '', title)
    option.value = value
    return option
  }

  private toggleReplay() {
    if (this.cursor !== null) {
      this.stopReplay()
      return
    }
    if (!this.detail?.events.length || isActive(this.detail.run.status)) return
    this.firstEvents.clear()
    this.replayBatchStages.clear()
    this.replayTimes = [0]
    let time = 0
    for (const event of this.detail.events) {
      const index = stageIndex(event.phase)
      if (index >= 0 && !this.firstEvents.has(index)) this.firstEvents.set(index, event.seq)
      time = Math.max(time, Date.parse(event.at) || time)
      this.replayTimes.push(time)
    }
    const fullFrame = processFrame(this.detail, null)
    for (const stage of [1, 3] as const) {
      const phase = stages[stage].name
      if (batchProgress(this.detail, { ...fullFrame, stage, phase, status: 'running' })?.done) {
        this.replayBatchStages.add(stage)
      }
    }
    const count = this.detail.events.length
    this.overview = [{ seq: 1, stage: 0 }]
    for (const [stage, seq] of this.firstEvents) {
      if (seq === 1) this.overview[0] = { stage, seq }
      else if (stage > 0 && seq < count) this.overview.push({ stage, seq })
    }
    const last = this.overview.at(-1)!
    const published = this.detail.events.at(-1)?.status === 'ready'
    if (count > 1) this.overview.push({ seq: count, stage: published ? stages.length : last.stage })
    this.playhead = 0
    this.scrubber.max = this.eventNumber.max = String(count)
    this.scrubber.disabled = count === 1
    this.total.textContent = `/ ${count}`
    this.cursor = 1
    this.paused = false
    this.picked = null
    // 回到首条历史事件，结束终态快照正在显示的动效。
    this.previousFrame = undefined
    this.render(false)
    const only = this.detail.events.length === 1 ? this.detail.events[0] : undefined
    if (only && isFailure(only.status) && !this.quiet.matches) setOrb(this.ball, 'failed', performance.now())
    this.schedule()
  }

  private stopReplay() {
    window.clearTimeout(this.replayTimer)
    this.cursor = null
    this.previousFrame = undefined
    this.render(false)
  }

  private togglePause() {
    this.paused = !this.paused
    this.render(false)
    this.schedule()
  }

  private pauseForSeek() {
    window.clearTimeout(this.replayTimer)
    this.paused = true
    this.path.dataset.spinning = 'false'
    this.path.dataset.flowing = 'false'
    this.path.dataset.rolling = 'false'
    this.path.dataset.overview = 'false'
    this.pause.textContent = '继续'
    if (this.cursor !== null) this.showPosition(this.cursor)
  }

  private showPosition(seq: number) {
    const event = this.detail?.events[seq - 1]
    if (!event) return
    this.eventNumber.value = String(seq)
    const text = !this.paused && seq < this.detail!.events.length
      ? `${stages[stageIndex(event.phase)]?.title ?? '构建受理'} · 暂停可查看当前事件`
      : [`#${seq}`, event.phase, event.batch, event.message].filter(Boolean).join(' · ')
    if (this.currentEvent.textContent !== text) this.currentEvent.textContent = text
    this.currentEvent.title = text
    this.scrubber.setAttribute('aria-valuetext', text)
  }

  private seek(seq: number, animate = false) {
    const event = this.detail?.events[seq - 1]
    if (this.cursor === null || !event) return
    this.pauseForSeek()
    this.picked = null
    this.cursor = seq
    const end = this.overview.findIndex(item => item.seq > seq)
    const start = this.overview[end - 1]
    this.playhead = start ? end - 1 + this.replayFraction(start.seq, this.overview[end]!.seq, seq) : this.overview.length - 1
    // 跨阶段跳转直接定位，避免依次补播中间节点的滚动和反光。
    const failed = isFailure(event.status)
    if (!animate && !failed) this.previousFrame = undefined
    this.render(animate || failed)
  }

  private step(amount: number) {
    if (this.cursor !== null) this.seek(this.cursor + amount, true)
  }

  private replayFraction(from: number, to: number, seq: number) {
    const start = this.replayTimes[from]!
    const end = this.replayTimes[to]!
    if (end === start) return (seq - from) / (to - from)
    // 边界同刻的末条事件仍属于前一阶段，手动定位时不能提前进入下一段。
    return Math.min(1 - 1e-9, (this.replayTimes[seq]! - start) / (end - start))
  }

  private replaySequence(from: number, to: number, fraction: number) {
    const start = this.replayTimes[from]!
    const end = this.replayTimes[to]!
    if (end === start) return from + Math.floor((to - from) * fraction)
    const time = start + (end - start) * fraction
    let low = from
    let high = to
    while (low + 1 < high) {
      const middle = Math.floor((low + high) / 2)
      if (this.replayTimes[middle]! <= time) low = middle
      else high = middle
    }
    return low
  }

  private schedule() {
    window.clearTimeout(this.replayTimer)
    if (this.paused || this.cursor === null || !this.detail) return
    const last = this.overview.length - 1
    if (this.playhead >= last) {
      this.paused = true
      this.render(false)
      return
    }
    // 用单调时钟定位，避免数千次定时器和页面绘制造成累计等待。
    const origin = performance.now() - this.playhead * overviewMs
    const tick = () => {
      if (this.cursor === null || this.paused) return
      const prior = Math.floor(this.playhead * 3)
      this.playhead = Math.min(last, (performance.now() - origin) / overviewMs)
      const index = Math.floor(this.playhead)
      const from = this.overview[index]!
      const to = this.overview[index + 1]
      const fraction = this.playhead - index
      this.cursor = to ? Math.max(this.cursor, this.replaySequence(from.seq, to.seq, fraction)) : from.seq
      if (!to) {
        this.paused = true
        this.render(true)
        return
      }
      this.render(false, Math.floor(this.playhead * 3) !== prior)
      this.replayTimer = window.setTimeout(tick, 100)
    }
    this.replayTimer = window.setTimeout(tick, 100)
  }

  private fold(key: string, title: string, openByDefault: boolean) {
    const group = node('details', 'build-event-group', node('summary', '', title))
    group.dataset.eventGroup = key
    group.dataset.runId = this.runId
    group.open = this.expanded.get(key) ?? openByDefault
    return group
  }

  private rememberGroups() {
    for (const group of this.element.querySelectorAll<HTMLDetailsElement>('.build-event-group')) {
      if (group.dataset.eventGroup !== undefined) this.expanded.set(group.dataset.eventGroup, group.open)
    }
  }

  private render(animate: boolean, refreshDetails = true) {
    if (!this.detail) return
    const detail = this.detail
    const frame = processFrame(detail, this.cursor)
    const picked = this.picked ?? Math.max(frame.stage, 0)
    const report = this.cursor === null || this.cursor === detail.events.length ? detail : null
    const unchecked = frame.status === 'ready' && (report?.run.unchecked ?? report?.report?.unchecked)?.length
    const stageName = stages[frame.stage]?.name
    const summary = frame.status === 'queued' ? '等待开始'
      : frame.status === 'ready' ? '构建已发布'
      : frame.status === 'cancelled' ? '构建已取消'
      : isFailure(frame.status) ? (stageName ? `最后记录阶段 · ${stageName} · 未发布` : '构建未发布，暂无阶段记录')
      : this.cursor === null && detail.run.cancel_requested ? '取消处理中'
      : frame.phase ? `当前阶段 · ${frame.phase}` : '构建中 · 等待阶段记录'
    const live = this.cursor === null && isActive(frame.status)
    const processing = live && frame.status === 'running' && !detail.run.cancel_requested
    const batches = batchProgress(detail, frame)
    const status = batches && (live || this.replayBatchStages.has(frame.stage))
      ? `${summary} · 已完成 ${batches.done} / ${batches.total} 批` : summary
    if (this.status.textContent !== status) this.status.textContent = status
    this.batchPosition = processing && batches && batches.done > 0 ? frame.stage + batchOffset(batches) : undefined
    const published = frame.status === 'ready'
    this.finishLabel.textContent = published ? '已发布' : '发布'
    this.finish.dataset.stageState = published ? 'current' : 'pending'
    if (processing && (frame.phase === '解疑' || frame.phase === '整理' || frame.phase === '发布检查')) {
      const records = frame.stages[frame.stage] ?? []
      const first = Date.parse(records[0]?.at ?? '')
      const last = Date.parse(records.at(-1)?.at ?? '')
      const sameStage = this.activity?.stage === frame.stage ? this.activity : undefined
      const elapsed = last - first
      const start = Math.min(sameStage?.start ?? Infinity, performance.now() - (elapsed > 0 ? elapsed : 0))
      this.activity = { stage: frame.stage, start, effort: activityWeight(records), phase: frame.phase }
    } else this.activity = undefined
    if (!this.activity || this.activity.stage !== this.previousFrame?.stage) this.stopActivity()
    const latest = live && frame.events.at(-1)
    this.liveEvent.hidden = !latest
    this.liveEvent.textContent = latest ? latest.message : ''
    this.liveEvent.title = this.liveEvent.textContent
    this.stages.forEach((pin, index) => {
      const first = this.firstEvents.get(index)
      pin.disabled = this.cursor !== null && !first
      pin.title = this.cursor === null ? '' : first ? `跳到第 ${first} 条事件` : '本阶段没有事件记录'
      const isCurrent = !published && frame.stage === index
      const seen = Boolean(frame.stages[index]?.length) || isCurrent
      pin.dataset.stageState = isCurrent ? isFailure(frame.status) ? 'failed' : 'current' : seen ? 'visited' : 'pending'
      pin.dataset.warning = String(Boolean(index === 3 && unchecked))
      pressed(pin, picked === index)
      pin.setAttribute('aria-current', isCurrent ? 'step' : 'false')
      const dot = pin.querySelector('.build-stage-dot')
      if (dot) dot.textContent = index === 3 && unchecked ? '!' : seen && !isCurrent ? '✓' : '·'
    })

    this.replayButton.hidden = isActive(detail.run.status) || !detail.events.length
    this.replayButton.textContent = this.cursor === null ? '回放过程' : '结束回放'
    this.replayActions.hidden = this.cursor === null
    if (this.cursor !== null) {
      this.scrubber.value = String(this.cursor)
      this.showPosition(this.cursor)
    }
    this.previous.disabled = this.cursor === null || this.cursor <= 1
    this.next.disabled = this.cursor === null || this.cursor >= detail.events.length
    this.pause.disabled = this.next.disabled
    this.pause.textContent = this.paused ? '继续' : '暂停'

    const playing = this.cursor !== null && !this.paused && !this.next.disabled && isActive(frame.status)
    const wasPlaying = this.path.dataset.overview === 'true'
    if (!playing && wasPlaying) this.path.dataset.rolling = 'false'
    this.path.dataset.spinning = String((playing || processing) && !this.quiet.matches)
    this.path.dataset.flowing = this.path.dataset.spinning
    this.path.dataset.overview = String(playing)
    this.moveBall(frame, animate, batches, wasPlaying)
    if (!refreshDetails) return
    // 折叠的阶段事件在展开时按最新位置绘制，避免每一步重建数千行隐藏内容。
    if (this.archiveEvents.parentElement === this.element && !this.archiveEvents.open) return
    this.renderDetails(frame, picked, Boolean(unchecked))
  }

  private moveBall(frame: Frame, animate: boolean, batches: ReturnType<typeof batchProgress>, wasPlaying: boolean) {
    const previous = this.previousFrame
    const seq = frame.events.at(-1)?.seq ?? 0
    this.previousFrame = { stage: frame.stage, status: frame.status, seq }
    if (this.cursor !== null && isActive(frame.status) && this.playhead < this.overview.length - 1) {
      const index = Math.floor(this.playhead)
      const from = this.overview[index]!
      const to = this.overview[index + 1]!
      this.clearMotion()
      const position = this.replayBallPosition(frame, batches, from, to, this.playhead - index)
      const transition = !this.paused && !this.quiet.matches && Boolean(previous)
      this.positionBall(transition && wasPlaying ? Math.max(this.ballStage, position) : position, transition)
      if (!previous || previous.stage !== frame.stage) {
        const flash = Boolean(!this.quiet.matches && previous && frame.stage > previous.stage && (!this.paused || animate))
        setOrb(this.ball, flash ? 'success' : 'idle', flash ? performance.now() : 0)
      }
      return
    }
    if (this.quiet.matches) {
      this.showStaticBall(frame)
      if (this.batchPosition !== undefined) this.positionBall(this.batchPosition, false)
      return
    }
    if (this.activity && this.motionTimer === undefined && (!previous || previous.stage === frame.stage) && !this.quiet.matches) {
      if (this.activityTimer === undefined) this.advanceActivity()
      return
    }
    if (this.batchPosition !== undefined && this.motionTimer === undefined
      && (!previous || previous.stage === frame.stage)) {
      this.positionBall(this.batchPosition, Boolean(previous && !this.quiet.matches))
      return
    }
    if (previous?.stage === frame.stage && previous.status === frame.status && previous.seq === seq) return

    const failed = isFailure(frame.status)
    const cancelled = frame.status === 'cancelled'
    const canAnimate = animate && previous && !this.quiet.matches
    if (this.cursor !== null && this.paused && !wasPlaying) {
      this.showStaticBall(frame, Boolean(failed && canAnimate && !isFailure(previous.status)))
      if (canAnimate && frame.status === 'ready' && previous.status !== 'ready') {
        setOrb(this.ball, 'success', performance.now())
      }
      return
    }
    if (failed || cancelled || !canAnimate || frame.stage < previous.stage || seq < previous.seq) {
      const flashFailure = Boolean(failed && canAnimate && !isFailure(previous.status))
      const stoppedPosition = this.ballStage
      this.showStaticBall(frame, flashFailure)
      // 自动回放收到失败或取消回执时冻结已播放位置，手动定位仍按选中事件展示。
      if (wasPlaying && (failed || cancelled)) this.positionBall(Math.max(this.ballStage, stoppedPosition), false)
      return
    }

    // 同槽位的事件与发布回执保留在途转场。恢复快照中新增的阶段按实际事件序号入队。
    let queued = previous.stage
    for (const event of frame.events.slice(previous.seq)) {
      const index = stageIndex(event.phase)
      if (index <= queued || index > frame.stage) continue
      this.motionQueue.push(index)
      queued = index
    }
    if (frame.stage > queued) this.motionQueue.push(frame.stage)
    if (frame.status === 'ready' && previous.status !== 'ready') this.motionQueue.push(stages.length)
    if (this.motionTimer === undefined) this.playNextSlot()
  }

  private replayBallPosition(frame: Frame, batches: ReturnType<typeof batchProgress>,
    from: { seq: number; stage: number }, to: { seq: number; stage: number }, fraction: number) {
    if (this.quiet.matches) return from.stage
    const start = this.replayTimes[from.seq]!
    const elapsed = (this.replayTimes[to.seq]! - start) * fraction
    const withinStage = activityOffset(frame.phase, activityWeight(frame.stages[frame.stage] ?? []), elapsed)
      ?? (batches && this.replayBatchStages.has(frame.stage) ? batchOffset(batches) : undefined)
    const end = to.stage === stages.length ? to.stage - 1 + beforePublish : to.stage
    if (withinStage === undefined) return from.stage + (end - from.stage) * fraction
    const position = from.stage + withinStage
    // 最后约 600 毫秒平滑衔接下一槽位，最终回执前保留发布间距。
    const handoff = Math.max(0, (fraction - 0.8) / 0.2)
    return position + Math.max(0, end - position) * handoff * handoff * (3 - 2 * handoff)
  }

  private stopActivity() {
    window.clearTimeout(this.activityTimer)
    this.activityTimer = undefined
  }

  private advanceActivity() {
    this.stopActivity()
    const activity = this.activity
    if (!activity || this.quiet.matches || this.motionTimer !== undefined) return
    const offset = activityOffset(activity.phase, activity.effort, performance.now() - activity.start) ?? 0
    this.positionBall(Math.max(this.ballStage, activity.stage + offset), true)
    if (activity.phase !== '发布检查') this.activityTimer = window.setTimeout(() => this.advanceActivity(), 500)
  }

  private clearMotion() {
    this.stopActivity()
    window.clearTimeout(this.motionTimer)
    this.motionTimer = undefined
    this.motionQueue.length = 0
  }

  private showStaticBall(frame: Pick<Frame, 'stage' | 'status'>, flashFailure = false) {
    this.clearMotion()
    this.positionBall(frame.status === 'ready' ? stages.length : Math.max(0, frame.stage), false)
    if (isFailure(frame.status)) setOrb(this.ball, 'failed', flashFailure ? performance.now() : 0)
    else setOrb(this.ball, frame.status === 'cancelled' ? 'stopped' : 'idle', 0)
  }

  private positionBall(stage: number, rolling: boolean) {
    this.ballStage = stage
    this.path.dataset.rolling = String(rolling)
    const position = `${stage * 100 / stages.length}%`
    this.ball.style.left = position
    this.fill.style.width = position
  }

  private playNextSlot() {
    const stage = this.motionQueue.shift()
    if (stage === undefined) {
      if (this.batchPosition !== undefined) this.positionBall(this.batchPosition, !this.quiet.matches)
      if (this.activity) this.advanceActivity()
      return
    }
    const rolling = stage !== this.ballStage
    this.positionBall(stage, rolling)
    const arrived = () => {
      this.path.dataset.rolling = 'false'
      setOrb(this.ball, 'success', performance.now())
      this.motionTimer = window.setTimeout(() => {
        this.motionTimer = undefined
        this.playNextSlot()
      }, glintMs)
    }
    if (rolling) {
      setOrb(this.ball, 'idle', 0)
      this.motionTimer = window.setTimeout(arrived, rollMs)
    } else arrived()
  }

  private readonly stageStates = new Map<string, StageLogState>()
  private readonly historyState: StreamState = makeStreamState()

  private stageLogState(stageName: string): StageLogState {
    let state = this.stageStates.get(stageName)
    if (!state) {
      state = makeStageLogState()
      this.stageStates.set(stageName, state)
    }
    return state
  }

  private captureScrollPositions(): void {
    const stageViewport = this.panel.querySelector<HTMLElement>('.build-log-viewport')
    const stageName = stageViewport?.dataset.stage
    if (stageViewport && stageName) {
      const state = this.stageStates.get(stageName)
      if (state) state.scrollTop = stageViewport.scrollTop
    }
    const historyViewport = this.history.querySelector<HTMLElement>('.build-history-viewport')
    if (historyViewport) this.historyState.scrollTop = historyViewport.scrollTop
  }

  private findStickyToc(): HTMLElement | null {
    let ancestor: HTMLElement | null = this.element.parentElement
    while (ancestor) {
      const toc = ancestor.querySelector?.<HTMLElement>('.build-run-toc')
      if (toc) return toc
      if (ancestor.className?.split(/\s+/).includes('content')) break
      ancestor = ancestor.parentElement
    }
    return typeof document !== 'undefined' && typeof document.querySelector === 'function'
      ? document.querySelector<HTMLElement>('.build-run-toc')
      : null
  }

  private stageLogScrollMargin(): number {
    const toc = this.findStickyToc()
    const height = Math.ceil(toc?.getBoundingClientRect?.().height ?? toc?.offsetHeight ?? 0)
    return Number.isFinite(height) && height > 0 ? Math.max(68, height + 16) : 68
  }

  private scrollStageLogIntoView(host: HTMLElement): void {
    const target = host.querySelector<HTMLElement>('.build-log-panel') ?? host
    if (target.style) target.style.scrollMarginTop = `${this.stageLogScrollMargin()}px`
    target.scrollIntoView?.({
      behavior: this.quiet.matches ? 'auto' : 'smooth',
      block: 'start',
      inline: 'nearest',
    })
  }

  private syncStream(state: StreamState, events: Event[], pageSize: number): { total: number; totalPages: number; slice: Event[] } {
    const total = events.length
    const totalPages = Math.max(1, Math.ceil(total / pageSize))
    const last = events[events.length - 1]
    const maxSeq = last ? last.seq : 0
    if (total === 0) {
      state.page = 1
      state.pendingNew = 0
      state.scrollTop = null
    } else if (state.lastMaxSeq > 0 && maxSeq < state.lastMaxSeq) {
      state.pendingNew = 0
      if (!state.paused || state.page > totalPages) state.page = totalPages
    } else if (state.lastMaxSeq > 0 && maxSeq > state.lastMaxSeq) {
      const added = events.filter(item => item.seq > state.lastMaxSeq).length
      if (state.paused && added > 0) state.pendingNew += added
      else if (!state.paused) {
        state.page = totalPages
        state.pendingNew = 0
      }
    } else if (state.lastMaxSeq === 0 && !state.paused) {
      state.page = totalPages
    }
    state.page = Math.min(Math.max(1, state.page), totalPages)
    state.lastCount = total
    state.lastMaxSeq = maxSeq
    const start = (state.page - 1) * pageSize
    return { total, totalPages, slice: events.slice(start, start + pageSize) }
  }

  private applyStreamScroll(viewport: HTMLElement | null, state: StreamState): void {
    if (!viewport) return
    if (state.paused) {
      if (state.scrollTop !== null) viewport.scrollTop = state.scrollTop
      return
    }
    if (viewport.scrollHeight > 0) {
      viewport.scrollTop = viewport.scrollHeight
      state.scrollTop = viewport.scrollTop
    }
  }

  private attachStreamScroll(viewport: HTMLElement, state: StreamState, totalPages: number, onNotice: () => void): void {
    viewport.addEventListener('scroll', () => {
      state.scrollTop = viewport.scrollTop
      const overflow = viewport.scrollHeight > viewport.clientHeight + 8
      const gap = viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop
      if (overflow && gap > 24) {
        if (!state.paused) {
          state.paused = true
          onNotice()
        }
      } else if (state.paused && state.page >= totalPages && (!overflow || gap <= 24)) {
        state.paused = false
        state.pendingNew = 0
        onNotice()
      }
    })
  }

  private renderStageLog(
    host: HTMLElement,
    stageName: string,
    stageTitle: string,
    batchCards: BatchCardInfo[],
    otherEvents: Event[],
    badAttempts: ReadonlySet<string>,
    emptyMessage: string,
    syncBatchSelection: () => void,
  ): void {
    const state = this.stageLogState(stageName)
    const seen = new Set<number>()
    const allEvents: Event[] = []
    for (const item of batchCards) {
      for (const event of item.events) {
        if (seen.has(event.seq)) continue
        seen.add(event.seq)
        allEvents.push(event)
      }
    }
    for (const event of otherEvents) {
      if (seen.has(event.seq)) continue
      seen.add(event.seq)
      allEvents.push(event)
    }
    allEvents.sort((left, right) => left.seq - right.seq)

    const batchMap = new Map(batchCards.map(item => [item.batch, item]))
    if (state.batch && state.batch !== STAGE_ONLY_BATCH && !batchMap.has(state.batch)) {
      state.batch = ''
      state.attempt = null
      state.page = 1
      state.paused = false
      state.pendingNew = 0
      state.scrollTop = null
      state.lastCount = 0
      state.lastMaxSeq = 0
    } else if (state.batch === STAGE_ONLY_BATCH && !otherEvents.length) {
      state.batch = ''
      state.attempt = null
    }

    const rawScoped = state.batch === STAGE_ONLY_BATCH
      ? otherEvents
      : state.batch
        ? (batchMap.get(state.batch)?.events ?? [])
        : allEvents
    const batchScoped = [...rawScoped].sort((left, right) => left.seq - right.seq)
    const attemptNums = [...new Set(batchScoped.map(item => item.attempt).filter((num): num is number => num !== undefined))]
      .sort((left, right) => left - right)
    if (state.attempt !== null && !attemptNums.includes(state.attempt)) state.attempt = null

    const attemptScoped = state.attempt === null
      ? batchScoped
      : batchScoped.filter(item => item.attempt === state.attempt)
    const anomalyEvents = attemptScoped.filter(item => isAnomalyEvent(item, badAttempts))
    const filtered = state.onlyErrors ? anomalyEvents : attemptScoped
    const { total, totalPages, slice } = this.syncStream(state, filtered, LOG_PAGE_SIZE)

    const rerender = () => {
      this.renderStageLog(host, stageName, stageTitle, batchCards, otherEvents, badAttempts, emptyMessage, syncBatchSelection)
    }
    const resetFilter = () => {
      state.page = 1
      state.paused = false
      state.pendingNew = 0
      state.scrollTop = null
      state.lastCount = 0
      state.lastMaxSeq = 0
    }

    const filters = node('div', 'build-log-filters')
    if (batchCards.length > 0) {
      const batchSelect = document.createElement('select')
      batchSelect.className = 'build-log-select'
      batchSelect.setAttribute('aria-label', '按批次筛选')
      const addOpt = (value: string, label: string) => {
        const opt = document.createElement('option')
        opt.value = value
        opt.textContent = label
        batchSelect.append(opt)
      }
      addOpt('', `全部批次（${allEvents.length}）`)
      for (const item of batchCards) addOpt(item.batch, `批次 ${item.batch}（${item.events.length}）`)
      if (otherEvents.length > 0) addOpt(STAGE_ONLY_BATCH, `阶段关联事件（${otherEvents.length}）`)
      batchSelect.value = state.batch
      batchSelect.addEventListener('change', () => {
        state.batch = batchSelect.value
        state.attempt = null
        resetFilter()
        rerender()
      })
      filters.append(batchSelect)
    }
    if (attemptNums.length > 0) {
      const attemptSelect = document.createElement('select')
      attemptSelect.className = 'build-log-select'
      attemptSelect.setAttribute('aria-label', '按尝试筛选')
      const allOpt = document.createElement('option')
      allOpt.value = ''
      allOpt.textContent = '全部尝试'
      attemptSelect.append(allOpt)
      for (const num of attemptNums) {
        const opt = document.createElement('option')
        opt.value = String(num)
        opt.textContent = `第 ${num} 次尝试`
        attemptSelect.append(opt)
      }
      attemptSelect.value = state.attempt === null ? '' : String(state.attempt)
      attemptSelect.addEventListener('change', () => {
        state.attempt = attemptSelect.value ? Number(attemptSelect.value) : null
        resetFilter()
        rerender()
      })
      filters.append(attemptSelect)
    }
    const errorBtn = button(`仅看异常（${anomalyEvents.length}）`, () => {
      state.onlyErrors = !state.onlyErrors
      resetFilter()
      rerender()
    }, state.onlyErrors ? 'build-filter-btn is-active' : 'build-filter-btn')
    errorBtn.setAttribute('aria-pressed', state.onlyErrors ? 'true' : 'false')
    filters.append(errorBtn)
    if (state.batch || state.attempt !== null || state.onlyErrors) {
      filters.append(button('重置筛选', () => {
        state.batch = ''
        state.attempt = null
        state.onlyErrors = false
        resetFilter()
        rerender()
      }, 'link'))
    }

    const notice = node('div', 'build-log-notice')
    const updateNotice = () => {
      if (!state.paused) {
        notice.hidden = true
        notice.classList.add('is-hidden')
        notice.replaceChildren()
        return
      }
      notice.hidden = false
      notice.classList.remove('is-hidden')
      notice.replaceChildren(
        node('span', '', state.pendingNew > 0 ? `已暂停自动跟随 · 新增 ${state.pendingNew} 条记录` : '已暂停自动跟随（上翻或翻页中）'),
        button('回最新', () => {
          state.paused = false
          state.pendingNew = 0
          state.page = totalPages
          state.scrollTop = null
          rerender()
        }, 'build-latest-btn'),
      )
    }
    updateNotice()

    const viewport = node('div', 'build-log-viewport')
    viewport.dataset.stage = stageName
    if (slice.length > 0) viewport.append(eventList(slice, this.documents, true))
    else viewport.append(node('p', 'muted', allEvents.length === 0 ? emptyMessage : '当前筛选条件下暂无匹配记录。'))
    this.attachStreamScroll(viewport, state, totalPages, updateNotice)

    const head = node('div', 'build-log-head',
      node('strong', '', batchCards.length > 0 ? `${stageTitle} · 共享记录区` : `${stageTitle} · 阶段记录`),
      node('small', 'muted', `显示 ${total} / ${allEvents.length} 条${total > 0 && !state.paused ? ' · 自动跟随最新' : ''}`))

    const section = node('section', 'build-log-panel', head, filters, notice, viewport)
    if (total > 0) {
      const prevBtn = button('上一页', () => {
        if (state.page <= 1) return
        state.page -= 1
        state.paused = true
        state.scrollTop = 0
        rerender()
      }, 'build-page-btn')
      setDisabled(prevBtn, state.page <= 1)
      const nextBtn = button('下一页', () => {
        if (state.page >= totalPages) return
        state.page += 1
        state.paused = true
        state.scrollTop = 0
        rerender()
      }, 'build-page-btn')
      setDisabled(nextBtn, state.page >= totalPages)
      section.append(node('div', 'build-log-pager',
        prevBtn,
        node('span', 'muted', `第 ${state.page} / ${totalPages} 页 · 共 ${total} 条`),
        nextBtn,
        (state.page < totalPages || state.paused) && button('回最新', () => {
          state.paused = false
          state.pendingNew = 0
          state.page = totalPages
          state.scrollTop = null
          rerender()
        }, 'build-latest-btn')))
    }

    host.replaceChildren(section)
    syncBatchSelection()
    this.applyStreamScroll(viewport, state)
  }

  private renderHistoryContent(history: HTMLDetailsElement, events: Event[]): void {
    const state = this.historyState
    const { total, totalPages, slice } = this.syncStream(state, events, HISTORY_PAGE_SIZE)
    const rerender = () => this.renderHistoryContent(history, events)
    const notice = node('div', 'build-log-notice')
    const updateNotice = () => {
      if (!state.paused) {
        notice.hidden = true
        notice.classList.add('is-hidden')
        notice.replaceChildren()
        return
      }
      notice.hidden = false
      notice.classList.remove('is-hidden')
      notice.replaceChildren(
        node('span', '', state.pendingNew > 0 ? `已暂停自动跟随 · 新增 ${state.pendingNew} 条记录` : '已暂停自动跟随（上翻或翻页中）'),
        button('回最新', () => {
          state.paused = false
          state.pendingNew = 0
          state.page = totalPages
          state.scrollTop = null
          rerender()
        }, 'build-latest-btn'),
      )
    }
    updateNotice()
    const viewport = node('div', 'build-history-viewport', eventList(slice, this.documents, true))
    this.attachStreamScroll(viewport, state, totalPages, updateNotice)
    const prevBtn = button('上一页', () => {
      if (state.page <= 1) return
      state.page -= 1
      state.paused = true
      state.scrollTop = 0
      rerender()
    }, 'build-page-btn')
    setDisabled(prevBtn, state.page <= 1)
    const nextBtn = button('下一页', () => {
      if (state.page >= totalPages) return
      state.page += 1
      state.paused = true
      state.scrollTop = 0
      rerender()
    }, 'build-page-btn')
    setDisabled(nextBtn, state.page >= totalPages)
    const pager = node('div', 'build-log-pager',
      prevBtn,
      node('span', 'muted', `第 ${state.page} / ${totalPages} 页 · 共 ${total} 条`),
      nextBtn,
      (state.page < totalPages || state.paused) && button('回最新', () => {
        state.paused = false
        state.pendingNew = 0
        state.page = totalPages
        state.scrollTop = null
        rerender()
      }, 'build-latest-btn'))
    const existing = history.querySelector<HTMLElement>('.build-history-panel')
    if (existing) existing.replaceChildren(notice, viewport, pager)
    else history.append(node('div', 'build-history-panel', notice, viewport, pager))
    this.applyStreamScroll(viewport, state)
  }

  private renderDetails(frame: Frame, index: number, unchecked: boolean) {
    const stage = stages[index]
    if (!stage) return
    const doc = this.documents.get(this.selected)
    const events = frame.stages[index] ?? []
    const shared = index === 2 || index === 4
    const stageStatus = index === 3 && unchecked ? '部分未核查'
      : frame.stage === index
        ? isFailure(frame.status) ? '未发布' : frame.status === 'cancelled' ? '已取消'
          : frame.status === 'ready' ? (index === 4 ? '已发布' : '最后记录阶段')
            : stageIndex(frame.phase) === index ? '执行中' : '最后记录阶段'
        : events.length ? '阶段已结束' : '暂无记录'
    const details = node('div', 'build-phase-heading',
      node('h3', '', stage.title), node('span', 'tag', stageStatus),
      node('small', '', shared ? '全库共享' : index === 0 ? '构建任务共用' : doc?.name ?? '全部资料'))
    if (this.picked !== null) details.append(button('跟随进度', () => {
      this.picked = null
      this.render(false)
      this.stages[Math.max(0, frame.stage)]?.focus()
    }, 'link'))
    const active = document.activeElement
    const focused = active?.tagName === 'SUMMARY' ? active.parentElement?.dataset.eventGroup : undefined
    this.rememberGroups()
    const content: HTMLElement[] = [details]
    if (doc && frame.status === 'ready') {
      const open = button('查看资料正文', () => this.showDocument(doc), 'link')
      open.setAttribute('aria-haspopup', 'dialog')
      content.push(open)
    }
    this.captureScrollPositions()
    const hasSharedScope = shared || index === 0
    const isBatchStage = index === 1 || index === 3
    const batches = isBatchStage ? trackedBatches(events) : new Map<string, Map<number, Attempt>>()
    const seenAttempts = new Set<number>()
    const badAttempts = new Set<string>()
    const batchCards: BatchCardInfo[] = []
    let onSelectBatch: (batch: string) => void = () => {}
    const byBatch = new Map<string, Event[]>()
    for (const event of events) {
      if (!event.batch) continue
      const list = byBatch.get(event.batch) ?? []
      list.push(event)
      byBatch.set(event.batch, list)
    }
    const grid = node('div', 'build-batches')
    for (const [batch, attempts] of batches) {
      const batchEvents = byBatch.get(batch) ?? []
      if (doc && !batchEvents.some(event => event.doc_ids.includes(doc.doc_id))) continue
      const names = [...new Set(batchEvents.flatMap(event => sourceNames(event, this.documents)))]
      const list = [...attempts.values()].sort((left, right) => left.number - right.number)
      const latest = list[list.length - 1]
      if (!latest) continue
      const latestLabel = attemptState(latest, frame, stage.name)
      const attemptRows = node('div', 'build-attempt-summary-list')
      const attemptEventTotal = list.reduce((sum, item) => sum + item.events.length, 0)
      const group = this.fold(JSON.stringify([stage.name, batch]), `批次 ${batch} · ${latestLabel} · ${list.length} 次尝试`,
        batches.size <= 4 && isDesktopWide())
      group.classList.add('build-batch-card')
      group.dataset.batch = batch
      const cardBody = node('div', 'build-batch-body')
      if (names.length) {
        const sources = node('div', 'build-batch-sources',
          node('span', 'build-batch-sources-label', '本批资料：'),
          node('span', 'build-batch-sources-text', names.join('、')))
        sources.setAttribute('title', names.join('、'))
        cardBody.append(sources)
      }
      cardBody.append(attemptRows, node('div', 'build-batch-actions',
        button(`查看本批记录（${attemptEventTotal}）`, () => onSelectBatch(batch), 'build-batch-action')))
      group.append(cardBody)
      const batchInfo: BatchCardInfo = { batch, card: group, events: [], anomalies: 0 }
      batchCards.push(batchInfo)
      for (const attempt of list) {
        attempt.events.forEach(event => seenAttempts.add(event.seq))
        const stateText = attemptState(attempt, frame, stage.name)
        if (isErrorText(stateText)) badAttempts.add(`${batch}#${attempt.number}`)
        const errCount = attempt.events.filter(event => isAnomalyEvent(event, badAttempts)).length
        batchInfo.events.push(...attempt.events)
        batchInfo.anomalies += errCount
        if (errCount > 0) group.classList.add('has-anomaly')
        const attemptNum = attempt.number
        attemptRows.append(node('div', 'build-attempt-row',
          node('span', 'build-attempt-meta', node('strong', '', `第 ${attemptNum} 次尝试`), ` · ${stateText} · ${attempt.events.length} 条`,
            errCount > 0 && node('span', 'build-anomaly-pill', `异常 ${errCount}`))))
        const lastMsg = attempt.events[attempt.events.length - 1]?.message.trim()
        if (lastMsg) {
          const msgEl = node('div', 'build-attempt-msg', lastMsg)
          msgEl.title = lastMsg
          attemptRows.append(msgEl)
        }
        // 尝试日志改由下方共享限高记录区展示
      }
      grid.append(group)
    }
    const stageBody: HTMLElement[] = []
    if (doc && !hasSharedScope) stageBody.push(node('p', 'muted', '按事件中的资料编号定位批次。尝试状态和工具摘要适用于整个批次。'))
    if (grid.childElementCount) {
      const anomalyBatches = batchCards.filter(item => item.anomalies > 0).length
      const batchBar = node('div', 'build-batch-toolbar',
        node('span', 'muted', `批次摘要 · 共 ${batchCards.length} 批${anomalyBatches > 0 ? ` · ${anomalyBatches} 批含异常` : ''}`),
        node('div', 'build-batch-toolbar-actions',
          button('全部展开', () => {
            for (const item of batchCards) item.card.open = true
            this.rememberGroups()
          }, 'build-tool-btn'),
          button('全部收起', () => {
            for (const item of batchCards) item.card.open = false
            this.rememberGroups()
          }, 'build-tool-btn')))
      stageBody.push(batchBar, grid)
    }

    const other = events.filter(event =>
      !seenAttempts.has(event.seq) && (!doc || hasSharedScope || event.doc_ids.includes(doc.doc_id)))
    const logHost = node('div', 'build-log-host')
    stageBody.push(logHost)
    const stageCount = batchCards.reduce((sum, item) => sum + item.events.length, 0) + other.length
    const stageFold = this.fold(JSON.stringify(['stage', stage.name]), `阶段详情 · ${stage.title}（${stageCount} 条记录）`, true)
    stageFold.classList.add('build-stage-fold')
    stageFold.append(...stageBody)
    stageFold.addEventListener('toggle', () => {
      if (stageFold.open) {
        const viewport = logHost.querySelector<HTMLElement>('.build-log-viewport')
        this.applyStreamScroll(viewport, this.stageLogState(stage.name))
      }
    })
    content.push(stageFold)
    const emptyStageMessage =
      doc && !hasSharedScope && events.length ? '这份资料暂无可关联的阶段记录。' : '暂无此阶段的事件。'
    this.panel.replaceChildren(...content)
    const syncBatchSelection = () => {
      const activeBatch = this.stageLogState(stage.name).batch
      for (const item of batchCards) item.card.classList?.toggle?.('is-selected', activeBatch === item.batch)
    }
    const renderLog = () => {
      this.renderStageLog(logHost, stage.name, stage.title, batchCards, other, badAttempts, emptyStageMessage, syncBatchSelection)
    }
    onSelectBatch = (batch: string) => {
      const state = this.stageLogState(stage.name)
      state.batch = batch
      state.attempt = null
      state.paused = false
      state.pendingNew = 0
      state.scrollTop = null
      state.lastCount = 0
      state.lastMaxSeq = 0
      state.page = 1
      renderLog()
      this.scrollStageLogIntoView(logHost)
    }
    renderLog()

    if (!frame.events.length) this.history.replaceChildren(node('p', 'muted', '暂无运行事件。'))
    else {
      const history = this.fold('timeline', `运行记录 · 完整事件顺序（${frame.events.length} 条）`, false)
      const showEvents = () => {
        if (history.open) {
          this.renderHistoryContent(history, frame.events)
        }
      }
      history.addEventListener('toggle', showEvents)
      showEvents()
      this.history.replaceChildren(history)
      if (history.open) {
        const viewport = history.querySelector<HTMLElement>('.build-history-viewport')
        this.applyStreamScroll(viewport, this.historyState)
      }
    }
    if (focused !== undefined) {
      const group = [...this.element.querySelectorAll<HTMLDetailsElement>('.build-event-group')]
        .find(item => item.dataset.eventGroup === focused)
      group?.querySelector('summary')?.focus({ preventScroll: true })
    }
  }
}
