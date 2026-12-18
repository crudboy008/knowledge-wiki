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
const rollMs = 460
const glintMs = 680

function stageIndex(phase: string | null | undefined) {
  if (phase === '准备资料' || phase === '规划' || phase === '构建规划') return 0
  // 发布复验使用最后一个展示槽位，事件详情保留实际阶段。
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
  private readonly fill = node('div', 'build-stage-fill')
  private readonly ball = orb('idle')
  private readonly stages: HTMLButtonElement[]
  private readonly status = node('span', 'build-process-status')
  private readonly source = node('select', 'build-process-source')
  private readonly scope = node('label', 'build-trace-scope', node('span', '', '追踪范围'), this.source)
  private readonly panel = node('div', 'build-phase-panel')
  private readonly history = node('div', 'build-history')
  private readonly archiveEvents = node('details', 'build-event-group build-archived-events',
    node('summary', '', '阶段事件'))
  private readonly replayButton = button('回放过程', () => this.toggleReplay(), 'chip build-replay-toggle')
  private readonly replayActions = node('div', 'build-replay-actions')
  private readonly replayStatus = node('span', 'muted')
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
    if (this.quiet.matches && this.previousFrame) this.showStaticBall(this.previousFrame)
  }

  constructor(
    readonly runId: string,
    private readonly expanded: Map<string, boolean>,
    private readonly showDocument: (doc: Doc) => void,
  ) {
    this.stages = stages.map((stage, index) => {
      const marker = button('', () => {
        this.picked = this.picked === index ? null : index
        this.render(false)
        if (this.archiveEvents.isConnected) this.archiveEvents.open = true
      }, 'build-stage-pin')
      marker.style.left = `${index * 100 / (stages.length - 1)}%`
      marker.setAttribute('aria-label', `查看${stage.name}阶段`)
      const dot = node('span', 'build-stage-dot', '·')
      dot.setAttribute('aria-hidden', 'true')
      marker.append(dot, node('span', 'build-stage-label', stage.name))
      return marker
    })
    this.status.setAttribute('role', 'status')
    this.source.addEventListener('change', () => this.selectDocument(this.source.value))
    this.path.append(node('div', 'build-stage-rail', this.fill), ...this.stages, this.ball)
    this.ball.classList.add('build-stage-orb')
    this.quiet.addEventListener('change', this.syncMotionPreference)
    this.replayActions.append(this.replayStatus, this.previous, this.pause, this.next)
    this.archiveEvents.dataset.eventGroup = 'archive-events'
    this.archiveEvents.dataset.runId = this.runId
    this.archiveEvents.open = this.expanded.get('archive-events') ?? false
    this.element.append(node('div', 'build-process-heading', node('h2', '', '文档加工过程'), this.replayButton),
      this.status, this.path, this.replayActions, this.scope, this.panel, this.history)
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

  private step(amount: number) {
    if (this.cursor === null || !this.detail) return
    this.paused = true
    this.cursor = Math.min(this.detail.events.length, Math.max(1, this.cursor + amount))
    this.render(true)
    this.schedule()
  }

  private schedule() {
    window.clearTimeout(this.replayTimer)
    if (this.paused || this.cursor === null || !this.detail) return
    const events = this.detail.events
    const current = events[this.cursor - 1]
    const next = events[this.cursor]
    if (!current || !next) {
      this.paused = true
      this.render(false)
      return
    }
    const duration = Date.parse(next.at) - Date.parse(current.at)
    const changesStage = stageIndex(current.phase) !== stageIndex(next.phase)
    // 回放读取真实序号。压缩长间隔，给跨槽位的转场留出时间。
    this.replayTimer = window.setTimeout(() => {
      if (this.cursor === null) return
      this.cursor += 1
      this.render(true)
      this.schedule()
    }, Math.min(1600, Math.max(changesStage ? 930 : 90, duration)))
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

  private render(animate: boolean) {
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
    if (this.status.textContent !== summary) this.status.textContent = summary
    this.stages.forEach((pin, index) => {
      const isCurrent = frame.stage === index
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
    this.replayStatus.textContent = this.cursor === null ? '' : `历史回放 · ${this.cursor} / ${detail.events.length} 条事件`
    this.previous.disabled = this.cursor === null || this.cursor <= 1
    this.next.disabled = this.cursor === null || this.cursor >= detail.events.length
    this.pause.disabled = this.next.disabled
    this.pause.textContent = this.paused ? '继续' : '暂停'

    this.moveBall(frame, animate)
    this.renderDetails(frame, picked, Boolean(unchecked))
  }

  private moveBall(frame: Frame, animate: boolean) {
    const previous = this.previousFrame
    const seq = frame.events.at(-1)?.seq ?? 0
    this.previousFrame = { stage: frame.stage, status: frame.status, seq }
    if (previous?.stage === frame.stage && previous.status === frame.status && previous.seq === seq) return

    const failed = isFailure(frame.status)
    const cancelled = frame.status === 'cancelled'
    const canAnimate = animate && previous && !this.quiet.matches
    if (failed || cancelled || !canAnimate || frame.stage < previous.stage || seq < previous.seq) {
      const flashFailure = Boolean(failed && canAnimate && !isFailure(previous.status))
      this.showStaticBall(frame, flashFailure)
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
    if (this.motionTimer === undefined) this.playNextSlot()
  }

  private clearMotion() {
    window.clearTimeout(this.motionTimer)
    this.motionTimer = undefined
    this.motionQueue.length = 0
  }

  private showStaticBall(frame: Pick<Frame, 'stage' | 'status'>, flashFailure = false) {
    this.clearMotion()
    this.positionBall(Math.max(0, frame.stage), false)
    if (isFailure(frame.status)) setOrb(this.ball, 'failed', flashFailure ? performance.now() : 0)
    else setOrb(this.ball, frame.status === 'cancelled' ? 'stopped' : 'idle', 0)
  }

  private positionBall(stage: number, rolling: boolean) {
    this.ballStage = stage
    const position = stage / (stages.length - 1)
    this.path.dataset.rolling = String(rolling)
    this.ball.style.left = `${position * 100}%`
    this.fill.style.width = `${position * 100}%`
    const logo = this.ball.querySelector<HTMLElement>('.logo')
    if (logo) logo.style.transform = `rotate(${position * this.path.clientWidth / 13}rad)`
  }

  private playNextSlot() {
    const stage = this.motionQueue.shift()
    if (stage === undefined) return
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
    const hasSharedScope = shared || index === 0
    const batches = trackedBatches(events)
    const seenAttempts = new Set<number>()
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
      const group = this.fold(JSON.stringify([stage.name, batch]), `批次 ${batch} · ${attemptState(latest, frame, stage.name)}`,
        batches.size <= 4 && window.matchMedia('(min-width: 721px)').matches)
      if (names.length) group.append(node('small', 'build-batch-sources', `本批资料 · ${names.join('、')}`))
      for (const attempt of list) {
        attempt.events.forEach(event => seenAttempts.add(event.seq))
        group.append(node('div', 'build-attempt', node('strong', '', `第 ${attempt.number} 次尝试 · ${attemptState(attempt, frame, stage.name)}`),
          eventList(attempt.events, this.documents, false)))
      }
      grid.append(group)
    }
    if (doc && !hasSharedScope) content.push(node('p', 'muted', '按事件中的资料编号定位批次。尝试状态和工具摘要适用于整个批次。'))
    if (grid.childElementCount) content.push(grid)

    const other = events.filter(event =>
      !seenAttempts.has(event.seq) && (!doc || hasSharedScope || event.doc_ids.includes(doc.doc_id)))
    if (other.length) content.push(eventList(other, this.documents, true))
    if (!grid.childElementCount && !other.length) content.push(node('p', 'muted',
      doc && !hasSharedScope && events.length ? '这份资料暂无可关联的阶段记录。' : '暂无此阶段的事件。'))
    this.panel.replaceChildren(...content)

    if (!frame.events.length) this.history.replaceChildren(node('p', 'muted', '暂无运行事件。'))
    else {
      const history = this.fold('timeline', `运行记录 · 完整事件顺序（${frame.events.length} 条）`, false)
      const showEvents = () => {
        if (history.open && !history.querySelector('.timeline')) {
          history.append(eventList(frame.events, this.documents, true))
        }
      }
      history.addEventListener('toggle', showEvents)
      showEvents()
      this.history.replaceChildren(history)
    }
    if (focused !== undefined) {
      const group = [...this.element.querySelectorAll<HTMLDetailsElement>('.build-event-group')]
        .find(item => item.dataset.eventGroup === focused)
      group?.querySelector('summary')?.focus({ preventScroll: true })
    }
  }
}
