import { actionKey, api, ApiError, isAnswer, isRetrievalEvent } from './api/client'
import type { Answer, AnswerEvent, Chat, Doc, Evidence, RetrievalEvent, Sources, Turn, Turns } from './api/contracts'
import { connectStream } from './api/stream'
import './chat-motion.css'
import { AnswerTiming, clockView, visibleAnswerFrame } from './chat-timing'
import type { ClockView } from './chat-timing'
import { button, Dialog, icon, loading, node, pressed, problem } from './dom'
import { markdown } from './markdown'
import { modelUnavailable, readModelRoute } from './model-route'
import { orb } from './motion'
import { Pager } from './pager'
import { documentReader, evidenceReader } from './reading'

const isActive = (answer: Answer | null | undefined) => answer?.status === 'queued' || answer?.status === 'running'
const labels: Record<NonNullable<Answer['evidence']>, string> = {
  cited: '引用来源已核验', unverified: '引用来源未完全核验',
  supported: '有依据', partial: '部分有依据', conflict: '存在冲突', missing: '本侧未找到', clarify: '需要澄清',
}
const modeName = (mode: Answer['mode']) => mode === 'wiki' ? '知识库回答' : '原文对照'
const progressLabels = {
  queued: '排队中', running: '处理中', preview: '生成中的文字 · 待核验', verified: '正在交付正文',
}

function retrievalTimeline(events: RetrievalEvent[]) {
  const timeline = node('ol', 'timeline retrieval-events', ...events.map(event =>
    node('li', '',
      node('strong', '', event.title),
      event.call_id && node('small', 'muted retrieval-call', `调用编号 ${event.call_id}`),
      node('p', 'retrieval-detail', event.detail))))
  timeline.setAttribute('role', 'list')
  return timeline
}

type Motion = { state: Parameters<typeof orb>[0], startedAt?: number }
type Execution = {
  motion: Motion
  events: RetrievalEvent[]
  retrievalDone: boolean
  elapsed?: number | null
}

// 模型请求与回执也进入过程列表，但它们不会打断正在呈现的正文。
const modelTraceTitles = new Set(['发送模型请求', '模型回执', '模型请求未完成'])

function motion(state: Motion['state']): Motion {
  return { state, startedAt: performance.now() }
}

type LiveTrace = {
  trace: HTMLDetailsElement
  sync: () => void
  stream: string
  openNodes: () => boolean[]
}

function retrievalNodes(opened: readonly boolean[] = []) {
  const milestones = node('div', 'answer-trace-nodes')
  milestones.setAttribute('role', 'group')
  milestones.setAttribute('aria-label', '检索节点')
  const list = node('ol', 'timeline retrieval-events answer-trace-events')
  list.setAttribute('role', 'list')
  const details: HTMLDetailsElement[] = []
  let shown: RetrievalEvent[] = []

  function sync(events: RetrievalEvent[]) {
    if (events.length < shown.length || shown.some((item, index) => events[index] !== item)) {
      milestones.replaceChildren()
      list.replaceChildren()
      details.length = 0
      shown = []
    }
    for (const event of events.slice(shown.length)) {
      const summary = node('summary', '', event.title)
      const detail = node('details', '', summary,
        event.call_id && node('small', 'muted retrieval-call', '调用编号 ' + event.call_id),
        node('p', 'retrieval-detail', event.detail))
      detail.open = Boolean(opened[shown.length])
      const step = button(`${shown.length + 1} · ${event.title}`, () => {
        detail.open = !detail.open
        updateExpanded()
        if (detail.open) summary.scrollIntoView({ block: 'nearest' })
      }, 'chip')
      function updateExpanded() {
        step.setAttribute('aria-expanded', String(detail.open))
      }
      updateExpanded()
      detail.addEventListener('toggle', updateExpanded)
      milestones.append(step)
      details.push(detail)
      list.append(node('li', '', detail))
      shown.push(event)
    }
    milestones.hidden = list.hidden = shown.length === 0
  }

  return { milestones, list, sync, openNodes: () => details.map(detail => detail.open) }
}

function liveTrace(activity: Activity, previous?: LiveTrace): LiveTrace {
  const sameStream = previous?.stream === activity.stream
  const status = node('span')
  const timeline = retrievalNodes(sameStream ? previous.openNodes() : [])
  const trace = node('details', 'answer-trace',
    node('summary', '', '检索过程 · ', status), timeline.milestones, timeline.list)
  trace.open = sameStream && previous.trace.open

  function sync() {
    const { events, retrievalDone, motion } = activity.execution
    const label = retrievalDone ? '检索结束' : motion.state === 'jumping' ? '正在检索'
      : activity.text.trim() ? '正在生成正文' : '等待检索记录'
    if (status.textContent !== label) status.textContent = label
    timeline.sync(events)
  }

  sync()
  return { trace, sync, stream: activity.stream, openNodes: timeline.openNodes }
}

type ProgressNodes = {
  label: HTMLElement
  text: HTMLElement
  logo: HTMLElement
  motion: Motion
  trace: LiveTrace
}

type Submission = {
  timing: AnswerTiming
} & ({ mode: 'wiki', question: string, previous: number }
  | { mode: 'raw', turn: number, previous: string | undefined })

type Activity = {
  /** 正在呈现的原始轮次。 */
  turn: number
  /** 当前运行侧，知识库或原文。 */
  mode: Answer['mode']
  /** 服务端本次执行唯一标识。 */
  stream: string
  /** 流内当前可见文字，首次已核验增量替换临时预览。 */
  text: string
  /** 排队、查证、临时预览或核验后交付正文的阶段。 */
  phase: keyof typeof progressLabels
  /** 当前执行的查读步骤及球形标志状态，重连沿用。 */
  execution: Execution
  /** 连接异常时展示的短说明，正常时为空。 */
  notice: string
  /** 连接关闭后等待用户重读当前会话。 */
  blocked: boolean
  /** 关闭当前只读订阅的方法。 */
  close: () => void
}

function progressLabel(activity: Activity) {
  if (!activity.notice) {
    if (activity.phase === 'running') {
      if (activity.execution.retrievalDone) return '正在生成回答'
      if (activity.execution.motion.state === 'jumping') return '正在检索'
    }
    return progressLabels[activity.phase]
  }
  return activity.phase === 'preview' ? activity.notice + ' 当前文字待核验。' : activity.notice
}

type Drawer =
  | { kind: 'trace', turn: number, mode: Answer['mode'], backToComparison: boolean }
  | { kind: 'evidence' | 'comparison', turn: number, mode: Answer['mode'] }
  | { kind: 'citation', turn: number, mode: Answer['mode'], citation: string, body: HTMLElement, returnToTrace: boolean | undefined }
  | { kind: 'sources', filter: 'all' | 'cited' | 'retrieved' }
  | { kind: 'document', body: HTMLElement, back: 'all' | 'cited' | 'retrieved' }

type ChatHost = {
  /** 选中并打开某个服务端会话。 */
  open: (chat: Chat, turn?: number) => void
  /** 退出已删除或已从服务端失效的会话。 */
  invalid: (chat: Chat | null, reason: 'deleted' | 'lost') => void
  /** 刷新左栏会话记录。 */
  refresh: () => Promise<boolean>
  /** 打开库内的新建动作，仍由页面确定当前版本。 */
  create?: () => void
  /** 在输入区显示会话永久绑定的库与版本。 */
  scope?: (chat: Chat) => { name: string, version: string } | null
}

export class Conversation {
  /** 当前页面公布的模型外发渠道与配置状态。 */
  private readonly model = readModelRoute()
  /** 当前可见会话正文容器，离开时为空。 */
  private target: HTMLElement | null = null
  /** 当前会话，只能读取其绑定版本。 */
  private chat: Chat | null = null
  /** 已知历史轮次，按轮次由早到晚排列。 */
  private turns: Turns = []
  /** 每次应用轮次事件后递增，用于废弃同时在途的旧列表。 */
  private turnRevision = 0
  /** 正在补读终态轮次信息的编号，同一轮只允许一次补读。 */
  private turnReads = new Set<number>()
  /** 按会话暂存用户未发送草稿，仅保留于当前页面内存。 */
  private drafts = new Map<string, string>()
  /** 当前页的未发送草稿控件。 */
  private input: HTMLTextAreaElement | null = null
  /** 当前页的发送按钮。 */
  private send: HTMLButtonElement | null = null
  /** 只滚动消息区，输入区保持可见。 */
  private talk: HTMLElement | null = null
  /** 只滚动查证区，独立于对话。 */
  private side: HTMLElement | null = null
  /** 当前请求或快照正在恢复。 */
  private pending = false
  /** 切换会话时递增，防止旧会话回写。 */
  private revision = 0
  /** 当前会话唯一允许的活动运行。 */
  private activity: Activity | null = null
  /** 临时查证栏的范围和模式，收起后为空。 */
  private drawer: Drawer | null = null
  /** 同一会话的已确认资料，打开资料和回答结束时再次读取。 */
  private sources: Sources | null = null
  /** 会话内资料读取序号，只采用最近发起的一次请求。 */
  private sourceRevision = 0
  /** 会话资料最近读取错误，暂无错误时为空。 */
  private sourceError: unknown = null
  /** 页面错误，如未取得受理回执或删除失败。 */
  private error: unknown = null
  /** 独立原文侧的操作错误，保留在对应轮次的对照栏。 */
  private rawError: { turn: number, error: unknown } | null = null
  /** 用户从证据或缺口入口定位到的原始轮次。 */
  private located: number | undefined
  /** 主区域与查证栏各自的活动回答，窄屏可能同时呈现同一流。 */
  private mainProgress: ProgressNodes | null = null
  private drawerProgress: ProgressNodes | null = null
  /** 对照栏收起时，在输入区上方展示其状态。 */
  private rawProgressLabel: HTMLElement | null = null
  /** 桌面和窄屏共用的查证栏背景。 */
  private shade: HTMLButtonElement | null = null
  /** 收起查证栏后，始终可见的原文执行入口。 */
  private rawControls: HTMLElement | null = null
  /** 待开始的会话创建请求，禁止重复发送。 */
  private creating = false
  /** 分版本保留待核实的创建请求，切换知识库时不覆盖。 */
  private readonly creationUnknown = new Set<string>()
  /** 快照是否仍待核对，核对前禁用新推理动作。 */
  private stateUnknown = false
  /** 未取得回执的问题及提交前轮次，用于随下一份快照核对。 */
  private askUnknown: { question: string, previous: number } | null = null
  /** 本次点击至拿到执行流编号前的计时及受理范围。 */
  private submission: Submission | null = null
  /** 当前会话按流隔离的实时检索与动画。 */
  private executions = new Map<string, Execution>()
  /** 当前会话各执行侧的浏览器读数。 */
  private timings = new Map<string, AnswerTiming>()
  private clockViews: { timing: AnswerTiming, view: ClockView, active: boolean }[] = []
  private finishingClocks = new Set<AnswerTiming>()
  private clockFrame = false
  private clockInterval: number | undefined
  private sourcePages = new Map<string, Pager>()
  private sourceFilters = new Map<string, 'all' | 'cited' | 'retrieved'>()

  constructor(private readonly host: ChatHost, private readonly dialog: Dialog) {}

  get selected() {
    return this.chat
  }

  mount(target: HTMLElement, chat: Chat | null, version: string, turn?: number, snapshot?: Turns) {
    this.leave()
    this.target = target
    if (!chat) {
      const compose = node('div', 'chat-empty panel',
        node('h1', '', '智能问答'), node('p', 'muted', '选择一个对话，或在当前知识版本中新建对话。'),
        button('新建对话', () => this.host.create ? this.host.create() : void this.create(version), 'primary'),
      )
      target.replaceChildren(node('div', 'wrap', compose))
      return
    }
    this.chat = chat
    this.located = turn
    const current = this.revision
    this.mountChat()
    if (snapshot) {
      this.turns = snapshot
      this.resume()
      if (turn !== undefined) this.jump(turn, 'wiki')
      else this.render()
      return
    }
    this.pending = true
    this.render()
    void this.load(current).then(() => {
      if (this.revision !== current) return
      if (turn !== undefined) this.jump(turn, 'wiki')
      else if (this.talk) this.talk.scrollTop = this.talk.scrollHeight
    })
  }

  leave() {
    this.revision += 1
    this.activity?.close()
    this.activity = null
    this.submission = null
    this.executions.clear()
    this.timings.clear()
    this.finishingClocks.clear()
    this.clockViews = []
    this.clockFrame = false
    this.stopClockInterval()
    this.target = this.talk = this.side = null
    this.rawControls = null
    this.mainProgress = this.drawerProgress = this.rawProgressLabel = null
    this.chat = null
    this.drawer = null
    this.sources = null
    this.sourceError = this.error = null
    this.rawError = null
    this.askUnknown = null
    this.stateUnknown = this.pending = false
    this.turns = []
    this.turnReads.clear()
  }

  async create(version: string) {
    if (this.creating) return
    if (this.creationUnknown.has(version)) {
      const gate = node('div', '', node('p', '', '上次创建未取得回执。请先核对左侧会话列表，确认是否需要再建一条。'),
        button('确认新建对话', () => {
          this.creationUnknown.delete(version)
          this.dialog.close()
          void this.create(version)
        }, 'primary'))
      this.dialog.show('确认新建对话', gate)
      void this.host.refresh()
      return
    }
    this.creating = true
    const scope = this.revision
    try {
      const chat = await api.newChat(version, actionKey())
      if (chat.run_id !== version) throw new Error('会话与当前知识版本不一致。')
      if (scope === this.revision) this.host.open(chat)
      else void this.host.refresh()
    } catch (error) {
      if (error instanceof ApiError && error.receiptUncertain) {
        this.creationUnknown.add(version)
        const checked = await this.host.refresh()
        if (scope === this.revision) this.dialog.show('会话创建回执待核实',
          node('div', '', problem(error), node('p', 'notice', checked
            ? '已重新读取会话列表，请核对左侧对话。' : '暂时无法读取会话列表，请在左栏重试。')))
      } else if (scope === this.revision) {
        this.dialog.show('无法创建会话', problem(error, () => {
          this.dialog.close()
          void this.create(version)
        }))
      }
    } finally {
      this.creating = false
    }
  }

  manage() {
    const chat = this.chat
    if (!chat) return
    const input = node('input')
    input.value = chat.title
    input.required = true
    const error = node('div')
    const actions = node('div', 'row end')
    const save = node('button', 'primary', '保存名称')
    save.type = 'submit'
    const form = node('form', '', node('label', 'field', '会话名称', input), error, actions)
    const remove = button('删除会话', () => this.confirmDelete(chat), 'danger')
    remove.disabled = this.busy()
    if (remove.disabled) form.append(node('p', 'muted', '请先停止生成，或等待当前回答完成。'))
    actions.append(remove, save)
    form.addEventListener('submit', async event => {
      event.preventDefault()
      if (!input.value.trim() || save.disabled) return
      save.disabled = true
      try {
        const updated = await api.renameChat(chat.chat_id, input.value.trim())
        if (this.chat?.chat_id !== chat.chat_id) return
        this.chat = updated
        if (form.isConnected) this.dialog.close()
        void this.host.refresh()
      } catch (failure) {
        error.replaceChildren(problem(failure))
      } finally {
        save.disabled = false
      }
    })
    this.dialog.show('管理会话', form)
  }

  private confirmDelete(chat: Chat) {
    const feedback = node('div')
    const remove = button('确认删除', async () => {
      if (this.busy() || chat.chat_id !== this.chat?.chat_id) return
      remove.disabled = true
      const scope = this.revision
      try {
        await api.deleteChat(chat.chat_id)
        this.drafts.delete(chat.chat_id)
        this.sourcePages.delete(chat.chat_id)
        this.sourceFilters.delete(chat.chat_id)
        if (feedback.isConnected && this.dialog.element.open) this.dialog.close()
        this.host.invalid(chat, 'deleted')
      } catch (error) {
        if (feedback.isConnected && this.dialog.element.open) feedback.replaceChildren(problem(error))
        if (scope === this.revision && error instanceof ApiError && (error.status === 409 || error.receiptUncertain)) {
          if (error.receiptUncertain) void this.host.refresh()
          this.reload()
        }
        remove.disabled = false
      }
    }, 'danger')
    this.dialog.show('删除会话', node('div', '', node('p', '', `将删除「${chat.title}」的消息、资料使用记录与会话发现。`),
      feedback, node('div', 'row end', button('返回', () => this.manage()), remove)))
  }

  showSources() {
    if (!this.chat) return
    if (this.drawer?.kind === 'sources' || this.drawer?.kind === 'document') {
      this.closeDrawer()
      return
    }
    this.drawer = { kind: 'sources', filter: this.sourceFilters.get(this.chat.chat_id) ?? 'all' }
    this.render()
    void this.loadSources()
  }

  closeDrawer() {
    this.drawer = null
    this.render()
  }

  private async loadSources() {
    const chat = this.chat
    const scope = this.revision
    if (!chat) return
    const request = ++this.sourceRevision
    const current = () => scope === this.revision && request === this.sourceRevision
    this.sourceError = null
    try {
      const result = await api.sources(chat.chat_id)
      if (current()) this.sources = result
    } catch (error) {
      if (current()) this.sourceError = error
    }
    if (current() && this.drawer?.kind === 'sources') this.renderDrawer()
  }

  private refreshOpenSources() {
    if (this.drawer?.kind === 'sources' || this.drawer?.kind === 'document') void this.loadSources()
  }

  private mountChat() {
    const current = this.chat
    if (!this.target || !current) return
    const layout = node('div', 'chatgrid solo')
    const talk = node('div', 'talk')
    talk.setAttribute('aria-label', '对话消息')
    talk.addEventListener('scroll', () => this.refreshClocks(), { passive: true })
    const form = node('form', 'compose')
    const input = node('textarea')
    input.rows = 1
    input.placeholder = '向当前知识版本提问…'
    input.setAttribute('aria-label', '输入问题')
    input.value = this.drafts.get(current.chat_id) ?? ''
    const send = node('button', 'send')
    send.type = 'submit'
    send.title = '发送问题'
    send.setAttribute('aria-label', '发送问题')
    send.append(icon('send'))
    const outbound = node('small', '', this.model.ready ? `问题将发送至${this.model.destination}。` : modelUnavailable)
    outbound.id = 'chat-compose-destination'
    input.setAttribute('aria-describedby', outbound.id)
    const scope = this.host.scope?.(current)
    const binding = scope ? node('span', 'boundScope', node('span', '', scope.name), ` · ${scope.version}`) : null
    if (binding && scope) {
      const lock = icon('chat')
      lock.querySelector('path')?.setAttribute('d', 'M5 10h14v11H5zm3 0V7a4 4 0 0 1 8 0v3')
      binding.prepend(lock)
      binding.title = `本会话固定查询${scope.name} · ${scope.version}`
    }
    form.append(input, node('div', 'row compose-footer', binding, outbound, send))
    form.addEventListener('submit', event => {
      event.preventDefault()
      void this.ask(input.value)
    })
    let composing = false
    input.addEventListener('compositionstart', () => { composing = true })
    input.addEventListener('compositionend', () => { composing = false })
    input.addEventListener('keydown', event => {
      if (event.key !== 'Enter' || event.shiftKey || composing || event.isComposing || event.keyCode === 229) return
      event.preventDefault()
      if (!event.repeat) void this.ask(input.value)
    })
    input.addEventListener('input', () => {
      this.drafts.set(current.chat_id, input.value)
      this.updateComposer()
    })
    const side = node('section', 'side')
    side.setAttribute('aria-label', '查证工作区')
    side.addEventListener('scroll', () => this.refreshClocks(), { passive: true })
    const rawControls = node('div', 'row raw-controls')
    rawControls.hidden = true
    const shade = button('', () => this.closeDrawer(), 'drawer-shade')
    shade.setAttribute('aria-label', '收起查证栏')
    shade.tabIndex = -1
    this.target.replaceChildren(layout)
    layout.append(node('div', 'chat', talk, node('div', 'compose-area', rawControls, form)), shade, side)
    this.input = input
    this.send = send
    this.talk = talk
    this.side = side
    this.shade = shade
    this.rawControls = rawControls
    this.updateComposer()
  }

  private busy() {
    return this.pending || this.stateUnknown || this.turns.some(turn => isActive(turn.wiki) || isActive(turn.raw))
  }

  private canAsk(question: string) {
    return Boolean(question) && this.model.ready && !this.busy()
  }

  private updateComposer() {
    if (this.send) this.send.disabled = !this.canAsk(this.input?.value.trim() ?? '')
  }

  private async load(scope: number) {
    const chat = this.chat
    if (!chat) return
    try {
      let turns: Turns
      let started: number
      do {
        started = this.turnRevision
        turns = await api.turns(chat.chat_id)
        if (scope !== this.revision) return
      } while (started !== this.turnRevision)
      if (turns.some(turn => turn.chat_id !== chat.chat_id)) throw new Error('收到的轮次与当前会话不一致。')
      this.turns = turns
      for (const turn of turns) {
        this.acceptSubmission(turn)
        this.finishAnswer(turn.wiki)
        if (turn.raw) this.finishAnswer(turn.raw)
      }
      this.submission = null
      const unknown = this.askUnknown
      if (unknown && turns.some(turn => turn.turn_no > unknown.previous && turn.question === unknown.question)) {
        this.clearDraft(chat.chat_id, unknown.question)
      }
      this.askUnknown = null
      this.stateUnknown = false
      this.error = null
      this.resume()
      this.refreshOpenSources()
    } catch (error) {
      if (scope !== this.revision) return
      this.error = error
      this.stateUnknown = true
      if (error instanceof ApiError && error.problem?.code === 'CHAT_NOT_FOUND') {
        this.host.invalid(chat, 'lost')
        return
      }
    } finally {
      if (scope === this.revision) {
        this.pending = false
        this.render()
      }
    }
  }

  private reload() {
    if (!this.chat || this.pending) return
    this.pending = true
    this.activity?.close()
    this.activity = null
    void this.load(this.revision)
  }

  private setTurn(turn: Turn) {
    if (this.chat?.chat_id !== turn.chat_id) return
    this.acceptSubmission(turn)
    this.finishAnswer(turn.wiki)
    if (turn.raw) this.finishAnswer(turn.raw)
    const existing = this.turns.findIndex(item => item.turn_no === turn.turn_no)
    const previous = this.turns[existing]
    if (existing < 0) this.turns.push(turn)
    else this.turns[existing] = turn
    this.turnRevision += 1
    if (this.activity && this.activity.turn === turn.turn_no) {
      const answer = this.activity.mode === 'wiki' ? turn.wiki : turn.raw
      if (answer?.stream_id !== this.activity.stream || !isActive(answer)) {
        this.activity.close()
        this.activity = null
      }
    }
    this.resume()
    if ((isActive(previous?.wiki) && !isActive(turn.wiki))
      || (isActive(previous?.raw) && !isActive(turn.raw))) this.refreshOpenSources()
    void this.host.refresh()
  }

  private acceptSubmission(turn: Turn) {
    const submission = this.submission
    if (!submission) return
    const answer = submission.mode === 'wiki'
      ? turn.turn_no > submission.previous && turn.question === submission.question ? turn.wiki : null
      : turn.turn_no === submission.turn && turn.raw?.stream_id !== submission.previous ? turn.raw : null
    if (!answer) return
    submission.timing.bind(turn.chat_id, answer.stream_id)
    this.timings.set(answer.stream_id, submission.timing)
    this.submission = null
  }

  private finishAnswer(answer: Answer) {
    if (isActive(answer)) return
    const timing = this.timings.get(answer.stream_id)
    let executed = this.executions.get(answer.stream_id)
    if (!executed && timing?.startedAt != null) {
      executed = { motion: { state: 'idle' }, events: [], retrievalDone: false }
      this.executions.set(answer.stream_id, executed)
    }
    if (executed) {
      if (executed.elapsed === undefined) {
        if (answer.status === 'failed' || answer.status === 'stopped') executed.motion = motion(answer.status)
        else if (executed.motion.state !== 'success') executed.motion = { state: 'idle' }
      }
      executed.elapsed = answer.elapsed_ms ?? executed.elapsed ?? null
    }
    if (!timing || timing.startedAt === null || timing.terminal) return
    timing.sawBody(answer.answer)
    timing.terminal = true
    this.finishingClocks.add(timing)
  }

  private showClock(timing: AnswerTiming, active: boolean, tokens: number | null, body: HTMLElement | null = null, end: HTMLElement | null = null, serverElapsed: number | null | undefined = null) {
    const view = clockView(timing, active, tokens, body, end, serverElapsed)
    if (timing.startedAt !== null && !timing.finished) this.clockViews.push({ timing, view, active })
    return view.row
  }

  private refreshClocks() {
    this.clockViews = this.clockViews.filter(({ view }) => view.row.isConnected !== false)
    if (!this.clockViews.length && !this.finishingClocks.size) {
      this.stopClockInterval()
      return
    }
    if (!this.clockFrame || (document.hidden && this.finishingClocks.size)) {
      const scope = this.revision
      const capture = () => {
        if (scope !== this.revision) return
        this.clockFrame = false
        const timings = new Set([...this.finishingClocks, ...this.clockViews.map(({ timing }) => timing)])
        for (const timing of timings) {
          timing.capture(this.clockViews.filter(item => item.timing === timing).map(item => item.view), visibleAnswerFrame)
        }
        this.finishingClocks.clear()
        for (const { timing, view, active } of this.clockViews) timing.update(view, active)
        this.clockViews = this.clockViews.filter(({ timing }) => !timing.finished)
      }
      this.clockFrame = true
      if (document.hidden) capture()
      else requestAnimationFrame(capture)
    }
    const running = this.clockViews.some(({ active, timing }) => active && !timing.terminal)
    if (!running) this.stopClockInterval()
    else if (this.clockInterval === undefined && typeof window !== 'undefined' && typeof window.setInterval === 'function') {
      this.clockInterval = window.setInterval(() => this.refreshClocks(), 100)
    }
  }

  private stopClockInterval() {
    if (this.clockInterval === undefined) return
    window.clearInterval(this.clockInterval)
    this.clockInterval = undefined
  }

  private async ask(draft: string) {
    const current = this.chat
    const question = draft.trim()
    if (!current || !this.canAsk(question)) return
    const previous = this.turns.at(-1)?.turn_no ?? 0
    this.submission = { mode: 'wiki', question, previous, timing: new AnswerTiming(performance.now()) }
    this.error = null
    this.pending = true
    this.render()
    const scope = this.revision
    try {
      const turn = await api.ask(current.chat_id, { question }, actionKey())
      if (scope !== this.revision) return
      if (turn.chat_id !== current.chat_id) throw new Error('问题受理结果与当前会话不一致。')
      this.clearDraft(current.chat_id, question)
      this.setTurn(turn)
      this.jump(turn.turn_no, 'wiki', false)
    } catch (error) {
      if (scope === this.revision) {
        if (error instanceof ApiError && error.receiptUncertain) {
          this.askUnknown = { question, previous }
        } else this.submission = null
        await this.resolveAction(error, scope)
      }
    } finally {
      if (scope === this.revision) {
        this.pending = false
        this.render()
      }
    }
  }

  private clearDraft(chatId: string, submitted: string) {
    if (this.drafts.get(chatId)?.trim() === submitted) {
      this.drafts.delete(chatId)
      if (this.input) this.input.value = ''
    }
  }

  private async resolveAction(error: unknown, scope: number) {
    const uncertain = error instanceof ApiError && error.receiptUncertain
    if (uncertain || (error instanceof ApiError && error.status === 409)) {
      await this.load(scope)
    }
    if (scope === this.revision) {
      if (uncertain) this.error = new Error(this.stateUnknown
        ? '回执待核实，当前对话暂时无法读取。请重新读取状态。'
        : '回执待核实。已重新读取当前对话，请核对轮次后再继续。')
      else if (!this.stateUnknown) this.error = error
    }
  }

  private canViewComparison(turn: Turn) {
    return isActive(turn.raw) || turn.raw?.status === 'done' || (!this.model.ready && Boolean(turn.raw))
  }

  private async compare(turn: Turn) {
    if (this.canViewComparison(turn)) {
      this.jump(turn.turn_no, 'raw', false)
      return
    }
    if (!this.model.ready || this.busy() || isActive(turn.wiki)) return
    if (turn.raw && !this.executions.has(turn.raw.stream_id)) {
      this.executions.set(turn.raw.stream_id, {
        motion: { state: turn.raw.status === 'failed' ? 'failed' : 'stopped', startedAt: 0 },
        events: [], retrievalDone: false, elapsed: turn.raw.elapsed_ms,
      })
    }
    this.submission = { mode: 'raw', turn: turn.turn_no, previous: turn.raw?.stream_id, timing: new AnswerTiming(performance.now()) }
    this.rawError = null
    this.pending = true
    this.error = null
    this.jump(turn.turn_no, 'raw', false)
    const scope = this.revision
    try {
      const retryFrom = turn.raw && (turn.raw.status === 'failed' || turn.raw.status === 'stopped') ? turn.raw.stream_id : undefined
      const updated = retryFrom === undefined
        ? await api.compare(turn.chat_id, turn.turn_no, actionKey())
        : await api.compare(turn.chat_id, turn.turn_no, actionKey(), retryFrom)
      if (scope === this.revision) this.setTurn(updated)
    } catch (error) {
      if (scope === this.revision) {
        if (!(error instanceof ApiError && error.receiptUncertain)) this.submission = null
        await this.resolveAction(error, scope)
        if (scope === this.revision && this.error) {
          this.rawError = { turn: turn.turn_no, error: this.error }
          this.error = null
        }
      }
    } finally {
      if (scope === this.revision) {
        this.pending = false
        this.render()
      }
    }
  }

  private async stop(turn: Turn, answer: Answer) {
    if (this.pending || !isActive(answer)) return
    this.error = null
    if (answer.mode === 'raw') this.rawError = null
    this.pending = true
    this.render()
    const scope = this.revision
    try {
      const updated = await api.stop(turn.chat_id, turn.turn_no, answer.stream_id, actionKey())
      if (scope === this.revision) this.setTurn(updated)
    } catch (error) {
      if (scope === this.revision) {
        await this.resolveAction(error, scope)
        if (scope === this.revision && answer.mode === 'raw' && this.error) {
          this.rawError = { turn: turn.turn_no, error: this.error }
          this.error = null
        }
      }
    } finally {
      if (scope === this.revision) {
        this.pending = false
        this.render()
      }
    }
  }

  private resume() {
    if (this.activity) return
    const turn = this.turns.find(entry => isActive(entry.wiki) || isActive(entry.raw))
    if (!turn) return
    const answer = isActive(turn.wiki) ? turn.wiki : turn.raw
    if (!answer) return
    const previous = this.executions.get(answer.stream_id)
    const execution: Execution = {
      motion: previous?.motion.state === 'success' ? previous.motion : { state: 'idle' },
      events: [], retrievalDone: false,
    }
    this.executions.set(answer.stream_id, execution)
    const activity: Activity = {
      turn: turn.turn_no, mode: answer.mode, stream: answer.stream_id, text: '', notice: '', blocked: false, close: () => {},
      phase: answer.status === 'queued' ? 'queued' : 'running',
      execution,
    }
    this.activity = activity
    const scope = this.revision
    const current = () => this.activity === activity && this.revision === scope && this.chat?.chat_id === turn.chat_id
    activity.close = connectStream(0, {
      url: after => api.answerEvents(turn.chat_id, turn.turn_no, activity.stream, after),
      receive: ({ sequence, data }, after) => {
        if (!current() || sequence <= after) return 'ignore'
        const event = data as AnswerEvent
        if (event.chat_id !== turn.chat_id || event.turn_no !== turn.turn_no ||
          event.mode !== activity.mode || event.stream_id !== activity.stream) return 'ignore'
        if (event.kind === 'retrieval' || event.kind === 'retrieval_done') {
          if (sequence !== after + 1 || event.delta !== null || event.result !== null || execution.retrievalDone) return 'recover'
          if (event.kind === 'retrieval') {
            if (!isRetrievalEvent(event.retrieval)) return 'recover'
            execution.events.push(event.retrieval)
            if (execution.motion.state === 'idle'
              && (!activity.text.trim() || !modelTraceTitles.has(event.retrieval.title))) {
              execution.motion = motion('jumping')
            }
          } else {
            if (event.retrieval !== undefined) return 'recover'
            execution.retrievalDone = true
            if (execution.motion.state !== 'success') execution.motion = motion('success')
          }
          if (activity.phase === 'queued') activity.phase = 'running'
          this.renderProgress(activity)
          return 'advance'
        }
        if (event.retrieval !== undefined) return 'recover'
        if (event.kind === 'preview' || event.kind === 'delta') {
          if (sequence !== after + 1 || event.result !== null) return 'recover'
          const piece = event.delta
          if (event.kind === 'preview' && activity.phase === 'verified') return 'recover'
          if (event.kind === 'preview' && piece === null) {
            if (execution.motion.state === 'idle' && activity.text.trim()) execution.motion = motion('jumping')
            activity.text = ''
            activity.phase = 'running'
          } else {
            if (typeof piece !== 'string' || !piece.length) return 'recover'
            if (event.kind === 'delta' && activity.phase !== 'verified') activity.text = ''
            activity.text += piece
            activity.phase = event.kind === 'preview' ? 'preview' : 'verified'
            if (execution.motion.state === 'jumping' && activity.text.trim()) execution.motion = { state: 'idle' }
          }
          this.timings.get(activity.stream)?.sawBody(activity.text)
          this.renderProgress(activity)
          return 'advance'
        }
        const result = event.result
        const snapshot = this.turns.find(item => item.turn_no === event.turn_no)
        if (event.delta !== null || !snapshot || !['done', 'stopped', 'failed'].includes(event.kind)
          || !isAnswer(result, activity.mode) || result.status !== event.kind || result.stream_id !== activity.stream) return 'recover'
        this.activity = null
        this.setTurn(activity.mode === 'wiki' ? { ...snapshot, wiki: result } : { ...snapshot, raw: result })
        void this.refreshTurn(turn.chat_id, turn.turn_no, scope)
        this.render()
        return 'finish'
      },
      snapshot: async (after, rejected) => {
        const updated = await api.turn(turn.chat_id, turn.turn_no)
        if (!current()) return null
        if (updated.chat_id !== turn.chat_id || updated.turn_no !== turn.turn_no) throw new Error('轮次快照与当前回答不一致。')
        this.setTurn(updated)
        if (rejected && after > 0 && current()) {
          activity.text = ''
          execution.events = []
          execution.retrievalDone = false
          if (execution.motion.state !== 'success') execution.motion = { state: 'idle' }
          const latest = activity.mode === 'wiki' ? updated.wiki : updated.raw
          activity.phase = latest?.status === 'queued' ? 'queued' : 'running'
        }
        this.render()
        return current() ? rejected ? 0 : after : null
      },
      status: (state, error) => {
        if (!current()) return
        if (error instanceof ApiError && error.problem?.code === 'CHAT_NOT_FOUND') {
          this.host.invalid(this.chat, 'lost')
          return
        }
        activity.blocked = state === 'blocked'
        activity.notice = state === 'recovering' ? '正在恢复…' : state === 'unverified'
          ? '回答状态待核实。' : activity.blocked ? '回答连接已关闭，状态待核实。' : ''
        this.render()
      },
    })
  }

  private renderProgress(activity: Activity) {
    const talk = activity.mode === 'wiki' ? this.talk : null
    const atBottom = talk && talk.scrollHeight - talk.scrollTop - talk.clientHeight < 40
    const label = progressLabel(activity)
    for (const progress of [this.mainProgress, this.drawerProgress]) {
      if (!progress) continue
      progress.label.textContent = label
      progress.text.textContent = activity.text
      progress.trace.sync()
      if (progress.motion !== activity.execution.motion) {
        progress.motion = activity.execution.motion
        progress.logo.replaceChildren(orb(progress.motion.state, progress.motion.startedAt))
      }
    }
    if (this.rawProgressLabel && activity.mode === 'raw') this.rawProgressLabel.textContent = `原文对照 · ${label}`
    if (talk && atBottom) talk.scrollTop = talk.scrollHeight
    this.refreshClocks()
  }

  private async refreshTurn(chatId: string, number: number, scope: number) {
    if (scope !== this.revision || this.turnReads.has(number)) return
    this.turnReads.add(number)
    try {
      const updated = await api.turn(chatId, number)
      if (scope !== this.revision || updated.chat_id !== chatId || updated.turn_no !== number) return
      const existing = this.turns.find(turn => turn.turn_no === number)
      if (!existing || isActive(existing.wiki) || isActive(existing.raw)
        || existing.wiki.stream_id !== updated.wiki.stream_id || existing.raw?.stream_id !== updated.raw?.stream_id
        || existing.wiki.status !== updated.wiki.status || existing.raw?.status !== updated.raw?.status) return
      this.setTurn(updated)
    } catch {
      // 保留已确认的回答，允许在当前轮重查补全问题和待补材料。
    } finally {
      if (scope === this.revision) {
        this.turnReads.delete(number)
        this.render()
      }
    }
  }

  private jump(turn: number, mode: Answer['mode'], highlight = true) {
    if (highlight) this.located = turn
    if (mode === 'raw') this.drawer = { kind: 'comparison', turn, mode }
    this.render()
    const talk = this.talk
    if (talk) requestAnimationFrame(() => {
      if (this.talk === talk) talk.querySelector<HTMLElement>(`[data-turn="${turn}"]`)?.scrollIntoView({ block: 'nearest' })
    })
  }

  private showEvidence(turn: Turn, mode: Answer['mode'], kind: 'evidence' | 'trace') {
    const selected = this.drawer?.kind === kind && this.drawer.turn === turn.turn_no && this.drawer.mode === mode
    const backToComparison = this.drawer?.kind === 'comparison' && this.drawer.turn === turn.turn_no
    this.drawer = selected ? null : kind === 'trace'
      ? { kind, turn: turn.turn_no, mode, backToComparison }
      : { kind, turn: turn.turn_no, mode }
    if (kind === 'trace' && this.side) this.side.scrollTop = 0
    this.render()
  }

  private openCitation(turn: Turn, mode: Answer['mode'], citation: Evidence) {
    if (!this.chat) return
    this.drawer = {
      kind: 'citation', turn: turn.turn_no, mode, citation: citation.cid,
      body: evidenceReader(this.chat.run_id, citation.cid),
      returnToTrace: this.drawer?.kind === 'trace' && this.drawer.turn === turn.turn_no && this.drawer.mode === mode
        ? this.drawer.backToComparison : undefined,
    }
    this.render()
  }

  private comparisonControl(turn: Turn) {
    const canView = Boolean(turn.raw) || this.rawError?.turn === turn.turn_no
    const label = isActive(turn.raw) ? '查看生成中的对照' : turn.raw?.status === 'done' ? '查看对照结果'
      : canView ? '查看对照状态' : '原文对照'
    const selected = this.drawer?.kind === 'comparison' && this.drawer.turn === turn.turn_no
    const control = button(label, () => {
      if (!canView) void this.compare(turn)
      else if (selected) this.closeDrawer()
      else this.jump(turn.turn_no, 'raw', false)
    }, 'chip')
    control.disabled = !canView && (!this.model.ready || this.busy())
    return pressed(control, selected)
  }

  private answer(turn: Turn, answer: Answer, comparisonCard = false, previous?: ProgressNodes | null) {
    const block = node('section', comparisonCard ? 'comparison-card' : 'answer')
    const mode = answer.mode
    const execution = this.executions.get(answer.stream_id)
    const mark: Motion = execution?.motion ?? (answer.status === 'failed' ? { state: 'failed', startedAt: 0 } : { state: 'idle' })
    const logo = node('span', 'answer-logo', orb(mark.state, mark.startedAt))
    block.append(node('div', 'answer-label', logo, modeName(mode)))
    let timing = this.timings.get(answer.stream_id)
    if (!timing) {
      timing = AnswerTiming.restore(turn.chat_id, answer.stream_id)
      this.timings.set(answer.stream_id, timing)
    }
    if (isActive(answer)) {
      const activity = this.activity?.stream === answer.stream_id && this.activity.turn === turn.turn_no
        && this.activity.mode === mode ? this.activity : null
      const label = node('span', 'tag', activity ? progressLabel(activity) : answer.status === 'queued' ? '排队中' : '处理中')
      const text = node('p', 'reply preview', activity?.text ?? '')
      block.append(label)
      if (activity) {
        const trace = liveTrace(activity, previous?.trace)
        const progress = { label, text, logo, motion: mark, trace }
        if (comparisonCard) this.drawerProgress = progress
        else this.mainProgress = progress
        block.append(trace.trace)
      }
      block.append(text, this.showClock(timing, true, null, text))
      const stop = button('停止生成', () => void this.stop(turn, answer), 'chip')
      stop.disabled = this.pending
      block.append(stop)
      if (activity?.blocked) block.append(button('重新读取回答状态', () => this.reload(), 'chip'))
      return block
    }
    let end: HTMLElement | null = null
    let body: HTMLElement | null = null
    if (answer.status === 'stopped') end = node('p', 'notice', '已停止生成。')
    else if (answer.status === 'failed') {
      const issue = answer.error ? new ApiError(500, answer.error) : new Error('回答执行失败，请稍后再试。')
      end = problem(issue)
    }
    if (end) block.append(end)
    const citations = answer.citations
    if (answer.evidence) block.append(node('span', 'tag', labels[answer.evidence]))
    if (answer.answer) {
      if (answer.answer.includes('【历史值】')) block.append(node('span', 'tag historical', '含历史值'))
      const reply = markdown(answer.answer, {
        // 半角正整数标记只由服务端在核验证据后生成，模型原有的数字括注保留为全角。
        pattern: /(?<!\[)\[[1-9]\d*\](?![\](])/g,
        resolve: marker => {
          const citation = citations[Number(marker.slice(1, -1)) - 1]
          return citation ? { label: marker, title: `查看引用 ${marker}`, open: () => this.openCitation(turn, mode, citation) } : null
        },
      })
      reply.classList.add('reply')
      const drawer = this.drawer
      if (drawer?.kind === 'citation' && drawer.turn === turn.turn_no && drawer.mode === mode) {
        const number = citations.findIndex(citation => citation.cid === drawer.citation) + 1
        reply.querySelector(`[aria-label="查看引用 [${number}]"]`)?.setAttribute('aria-pressed', 'true')
      }
      block.append(reply)
      body = end = reply
    }
    const expectsGap = mode === 'wiki' && (answer.evidence === 'partial' || answer.evidence === 'missing')
    if (expectsGap && turn.gap) block.append(node('p', 'notice answer-gaps', `资料未覆盖 · ${turn.gap}`))
    block.append(this.showClock(timing, false, answer.tokens, body, end, (answer as { tokens: number | null, elapsed_ms?: number | null | undefined }).elapsed_ms))
    const controls = node('div', 'answer-actions')
    const selected = this.drawer && 'turn' in this.drawer && this.drawer.turn === turn.turn_no && this.drawer.mode === mode
    if (citations.length) controls.append(pressed(button('查看证据', () => this.showEvidence(turn, mode, 'evidence'), 'chip'),
      Boolean(selected && (this.drawer?.kind === 'evidence' || this.drawer?.kind === 'citation'))))
    controls.append(pressed(button('检索过程', () => this.showEvidence(turn, mode, 'trace'), 'chip'),
      Boolean(selected && this.drawer?.kind === 'trace')))
    if (mode === 'wiki' && !comparisonCard) controls.append(this.comparisonControl(turn))
    if (mode === 'wiki' && !comparisonCard && expectsGap && !turn.gap) {
      const reading = this.turnReads.has(turn.turn_no)
      const retry = button(reading ? '正在读取本轮信息…' : '重新读取本轮信息', () => {
        void this.refreshTurn(turn.chat_id, turn.turn_no, this.revision)
        this.render()
      }, 'chip')
      retry.disabled = reading
      controls.append(retry)
    }
    if (controls.childNodes.length) block.append(controls)
    return block
  }

  private sourceDetail(doc: Doc, filter: 'all' | 'cited' | 'retrieved') {
    if (!this.chat) return
    this.drawer = { kind: 'document', body: documentReader({ version: this.chat.run_id, document: doc }), back: filter }
    this.renderDrawer()
  }

  private renderSources(filter: 'all' | 'cited' | 'retrieved') {
    const body = node('div')
    const sources = this.sources
    if (this.sourceError) body.append(problem(this.sourceError, () => void this.loadSources()))
    if (!sources) {
      if (!this.sourceError) body.append(loading('正在读取会话资料…'))
      return body
    }
    if (!sources.complete) body.append(node('p', 'notice', '部分检索记录不完整，仅展示已确认的资料，实际检索范围可能更大。'))
    const chatId = this.chat?.chat_id
    let pager = chatId ? this.sourcePages.get(chatId) : undefined
    if (!pager && chatId) {
      pager = new Pager('份', 5)
      this.sourcePages.set(chatId, pager)
    }
    const filters = node('div', 'filters')
    for (const [kind, label] of [['all', sources.complete ? '全部' : '已记录'], ['cited', '已引用'], ['retrieved', '仅检索']] as const) {
      const count = kind === 'all' ? sources.items.length : sources.items.filter(item => item.category === kind).length
      filters.append(pressed(button(`${label} · ${count}`, () => {
        if (kind !== filter) pager?.reset()
        if (chatId) this.sourceFilters.set(chatId, kind)
        this.drawer = { kind: 'sources', filter: kind }
        this.renderDrawer()
      }, 'chip'), filter === kind))
    }
    body.append(filters)
    const items = sources.items.filter(item => filter === 'all' || filter === item.category)
    if (!items.length) body.append(node('p', 'muted', sources.complete ? '暂无符合条件的资料。' : '暂无符合条件的已确认记录。'))
    const page = pager?.slice(items) ?? items
    if (pager) body.append(pager.controls(items.length, () => this.renderDrawer()))
    for (const source of page) {
      const row = node('article', 'source-row',
        button(source.document.name, () => this.sourceDetail(source.document, filter), 'link'),
        node('span', 'tag', source.category === 'cited' ? '已引用' : '仅检索'))
      for (const use of source.uses) {
        row.append(button(`第 ${use.turn_no} 轮 · ${modeName(use.mode)} · ${use.cited ? '引用' : '检索'}`, () => {
          this.drawer = null
          this.jump(use.turn_no, use.mode)
        }, 'chip'))
      }
      body.append(row)
    }
    return body
  }

  private renderRetrieval(side: HTMLElement, answer: Answer) {
    const history = answer.mode === 'raw' ? answer.previous_retrievals : undefined
    if (history?.length) side.append(node('h3', '', '本次原文对照'))
    side.append(this.backendClock(answer.elapsed_ms))
    const events = answer.retrieval_events ?? this.executions.get(answer.stream_id)?.events
    if (events?.length) {
      const timeline = retrievalNodes([true])
      timeline.sync(events)
      side.append(timeline.milestones, timeline.list)
    } else if (answer.trace.length) {
      side.append(node('p', 'muted', '本侧仅有检索摘要。'),
        node('ol', 'timeline', ...answer.trace.map(item => node('li', '', item))))
    } else {
      side.append(node('p', 'muted', '本侧暂无可显示的检索记录。'))
    }
    if (!history?.length) return
    side.append(node('h3', '', '过往原文对照'))
    history.forEach((execution, index) => {
      const status = execution.status === 'failed' ? '失败' : '已停止'
      side.append(node('details', '',
        node('summary', '', `过往执行 ${index + 1} · ${status}`),
        node('p', 'muted', `执行编号 ${execution.stream_id}`),
        this.backendClock(execution.elapsed_ms ?? this.executions.get(execution.stream_id)?.elapsed),
        execution.retrieval_events.length ? retrievalTimeline(execution.retrieval_events)
          : node('p', 'muted', '该次执行暂无可显示的检索记录。')))
    })
  }

  private backendClock(elapsed: number | null | undefined) {
    return node('p', 'muted backend-clock', '后端耗时 ' + (elapsed == null ? '未采集' : (elapsed / 1000).toFixed(2) + ' 秒'))
  }

  private renderCitations(side: HTMLElement, turn: Turn, answer: Answer) {
    answer.citations.forEach((citation, index) => {
      side.append(node('article', 'source-row',
        button(`[${index + 1}] 查看资料行段`, () => this.openCitation(turn, answer.mode, citation), 'link'),
        node('p', 'chat-question', citation.zh.excerpt),
        node('small', '', [citation.as_of, citation.basis].filter(Boolean).join(' · '))))
    })
  }

  private renderDrawer() {
    const side = this.side
    const drawer = this.drawer
    const previousDrawerProgress = this.drawerProgress
    this.drawerProgress = null
    if (!side) return
    side.hidden = !drawer
    if (this.shade) this.shade.hidden = !drawer
    side.parentElement?.classList.toggle('solo', !drawer)
    side.parentElement?.classList.toggle('compare', drawer?.kind === 'comparison')
    if (!drawer) return
    const title = {
      comparison: '原文对照', sources: '会话资料', evidence: '查看证据',
      trace: '检索过程', citation: '引用详情', document: '资料详情',
    }[drawer.kind]
    const head = node('div', 'row drawer-head', node('h2', '', title), button('收起', () => this.closeDrawer(), 'chip'))
    const previous = side.scrollTop
    side.replaceChildren(head)
    if (drawer.kind === 'sources') side.append(this.renderSources(drawer.filter))
    else if (drawer.kind === 'document') side.append(button('← 返回会话资料', () => {
      this.drawer = { kind: 'sources', filter: drawer.back }
      this.renderDrawer()
    }, 'link'), drawer.body)
    else if (drawer.kind === 'citation') side.append(button(drawer.returnToTrace === undefined ? '← 返回证据' : '← 返回检索过程', () => {
      this.drawer = drawer.returnToTrace === undefined ? { kind: 'evidence', turn: drawer.turn, mode: drawer.mode }
        : { kind: 'trace', turn: drawer.turn, mode: drawer.mode, backToComparison: drawer.returnToTrace }
      this.render()
    }, 'link'), drawer.body)
    else {
      const turn = this.turns.find(entry => entry.turn_no === drawer.turn)
      const answer = drawer.mode === 'wiki' ? turn?.wiki : turn?.raw
      if (!turn) return
      side.append(node('p', 'muted chat-question', `第 ${turn.turn_no} 轮 · ${turn.resolved_question ?? turn.question}`))
      if (drawer.kind === 'comparison') {
        side.append(node('div', 'mobile-knowledge', this.answer(turn, turn.wiki, true, previousDrawerProgress)))
        const submitting = this.pending && !this.stateUnknown && this.submission?.mode === 'raw'
          && this.submission.turn === turn.turn_no ? this.submission : null
        if (submitting) side.append(loading('正在提交原文对照…'), this.showClock(submitting.timing, true, null))
        else if (answer) side.append(this.answer(turn, answer, true, previousDrawerProgress))
        if (this.rawError?.turn === turn.turn_no) {
          side.append(problem(this.rawError.error, this.stateUnknown ? () => {
            this.rawError = null
            this.reload()
          } : undefined))
          if (!answer) {
            const retry = button('重试对照', () => void this.compare(turn), 'chip')
            retry.disabled = !this.model.ready || this.busy()
            side.append(retry)
          }
        }
        if (!submitting && (answer?.status === 'failed' || answer?.status === 'stopped')) {
          const retry = button(answer.status === 'stopped' ? '重新对照' : '重试对照', () => void this.compare(turn), 'chip')
          retry.disabled = !this.model.ready || this.busy()
          side.append(retry)
        }
      } else if (answer) {
        side.append(node('p', 'muted', modeName(drawer.mode)))
        if (drawer.kind === 'trace') {
          if (drawer.backToComparison) side.append(button('← 返回原文对照', () => {
            this.drawer = { kind: 'comparison', turn: turn.turn_no, mode: 'raw' }
            side.scrollTop = 0
            this.render()
          }, 'link'))
          this.renderRetrieval(side, answer)
          if (answer.citations.length) {
            side.append(node('h3', '', '最终引用'))
            this.renderCitations(side, turn, answer)
          }
        } else {
          if (!answer.citations.length) side.append(node('p', 'muted', '本侧暂无引用。'))
          this.renderCitations(side, turn, answer)
        }
      }
    }
    side.scrollTop = previous
  }

  private render() {
    const talk = this.talk
    if (!talk || !this.chat) return
    const top = talk.scrollTop
    const nearEnd = talk.scrollHeight - top - talk.clientHeight < 40
    const previousMainProgress = this.mainProgress
    this.mainProgress = null
    this.clockViews = []
    const items = this.turns.map(turn => {
      const bubble = node('p', `bubble${this.located === turn.turn_no ? ' located' : ''}`, turn.question)
      bubble.dataset.turn = String(turn.turn_no)
      return node('article', 'turn', bubble, this.answer(turn, turn.wiki, false, previousMainProgress))
    })
    talk.replaceChildren(...items)
    if (!items.length && !this.pending && !this.error) {
      talk.append(node('div', 'welcome', node('h1', '', '智能问答'),
        node('p', 'muted', '输入问题，查阅当前知识版本中的事实和来源。')))
    }
    if (this.pending && !this.stateUnknown && this.submission?.mode === 'wiki') {
      talk.append(loading('正在提交问题…'), this.showClock(this.submission.timing, true, null))
    } else if (!items.length && this.pending) talk.append(loading('正在读取对话…'))
    if (this.error) talk.append(problem(this.error, this.stateUnknown ? () => this.reload() : undefined))
    this.renderDrawer()
    this.renderRawControls()
    this.updateComposer()
    talk.scrollTop = nearEnd ? talk.scrollHeight : top
    this.refreshClocks()
  }

  private renderRawControls() {
    const controls = this.rawControls
    this.rawProgressLabel = null
    if (!controls) return
    const turn = this.turns.find(item => isActive(item.raw))
    const raw = turn?.raw
    controls.hidden = !turn || (this.drawer?.kind === 'comparison' && this.drawer.turn === turn.turn_no)
    controls.replaceChildren()
    if (!turn || !raw || controls.hidden) return
    const stop = button('停止原文对照', () => void this.stop(turn, raw), 'chip')
    stop.disabled = this.pending
    const label = this.activity ? progressLabel(this.activity) : raw.status === 'queued' ? '排队中' : '处理中'
    this.rawProgressLabel = node('span', 'muted', `原文对照 · ${label}`)
    controls.append(this.rawProgressLabel,
      button('查看生成中的对照', () => void this.compare(turn), 'chip'), stop)
    if (this.activity?.blocked) controls.append(button('重新读取回答状态', () => this.reload(), 'chip'))
  }
}
