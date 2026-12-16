import { actionKey, api, ApiError, isAnswer } from './api/client'
import type { Answer, AnswerEvent, Chat, Doc, Evidence, Sources, Turn, Turns } from './api/contracts'
import { connectStream } from './api/stream'
import { button, Dialog, icon, loading, node, pressed, problem } from './dom'
import { markdown } from './markdown'
import { modelUnavailable, readModelRoute } from './model-route'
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

type ProgressNodes = { label: HTMLElement, text: HTMLElement }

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
  /** 连接异常时展示的短说明，正常时为空。 */
  notice: string
  /** 连接关闭后等待用户重读当前会话。 */
  blocked: boolean
  /** 关闭当前只读订阅的方法。 */
  close: () => void
}

function progressLabel(activity: Activity) {
  if (!activity.notice) return progressLabels[activity.phase]
  return activity.phase === 'preview' ? activity.notice + ' 当前文字待核验。' : activity.notice
}

type Drawer =
  | { kind: 'trace' | 'evidence' | 'comparison', turn: number, mode: Answer['mode'] }
  | { kind: 'citation', turn: number, mode: Answer['mode'], citation: string, body: HTMLElement }
  | { kind: 'sources', filter: 'all' | 'cited' | 'retrieved' }
  | { kind: 'document', body: HTMLElement, back: 'all' | 'cited' | 'retrieved' }

type ChatHost = {
  /** 选中并打开某个服务端会话。 */
  open: (chat: Chat, turn?: number) => void
  /** 退出已删除或已从服务端失效的会话。 */
  invalid: (chat: Chat | null, reason: 'deleted' | 'lost') => void
  /** 刷新左栏会话记录。 */
  refresh: () => Promise<boolean>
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
  /** 实际外发确认控件，每次发送后重置。 */
  private confirm: HTMLInputElement | null = null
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
  /** 最近一次创建请求对应的待核实版本。 */
  private creationUnknown: string | null = null
  /** 快照是否仍待核对，核对前禁用新推理动作。 */
  private stateUnknown = false
  /** 未取得回执的问题及提交前轮次，用于随下一份快照核对。 */
  private askUnknown: { question: string, previous: number } | null = null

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
        button('新建对话', () => this.create(version), 'primary'),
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
    if (this.creationUnknown === version) {
      const gate = node('div', '', node('p', '', '上次创建未取得回执。请先核对左侧会话列表，确认是否需要再建一条。'),
        button('确认新建对话', () => {
          this.creationUnknown = null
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
        this.creationUnknown = version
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
    this.drawer = { kind: 'sources', filter: 'all' }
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
    const form = node('form', 'compose')
    const input = node('textarea')
    input.rows = 2
    input.placeholder = '向当前知识版本提问…'
    input.setAttribute('aria-label', '输入问题')
    input.value = this.drafts.get(current.chat_id) ?? ''
    const confirm = node('input')
    confirm.type = 'checkbox'
    confirm.disabled = !this.model.ready
    const send = node('button', 'send')
    send.type = 'submit'
    send.title = '发送问题'
    send.setAttribute('aria-label', '发送问题')
    send.append(icon('send'))
    const consent = node('label', 'check compose-consent', confirm, '我确认问题可外发')
    const outbound = this.model.ready ? `问题将发送至${this.model.destination}。` : modelUnavailable
    consent.title = outbound
    form.append(input, node('div', 'row', node('div', 'consent',
      consent, node('small', '', outbound)), send))
    form.addEventListener('submit', event => {
      event.preventDefault()
      if (!this.busy() && confirm.checked && input.value.trim()) void this.ask(input.value.trim())
    })
    input.addEventListener('input', () => {
      this.drafts.set(current.chat_id, input.value)
      this.updateComposer()
    })
    confirm.addEventListener('change', () => this.updateComposer())
    const side = node('section', 'side')
    side.setAttribute('aria-label', '查证工作区')
    const rawControls = node('div', 'row raw-controls')
    rawControls.hidden = true
    const shade = button('', () => this.closeDrawer(), 'drawer-shade')
    shade.setAttribute('aria-label', '收起查证栏')
    shade.tabIndex = -1
    this.target.replaceChildren(layout)
    layout.append(node('div', 'chat', talk, node('div', 'compose-area', rawControls, form)), shade, side)
    this.input = input
    this.send = send
    this.confirm = confirm
    this.talk = talk
    this.side = side
    this.shade = shade
    this.rawControls = rawControls
    this.updateComposer()
  }

  private busy() {
    return this.pending || this.stateUnknown || this.turns.some(turn => isActive(turn.wiki) || isActive(turn.raw))
  }

  private updateComposer() {
    if (this.send) this.send.disabled = !this.model.ready || this.busy() || !this.confirm?.checked || !this.input?.value.trim()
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

  private async ask(question: string) {
    const current = this.chat
    if (!current || !this.model.ready || !this.confirm?.checked || this.busy()) return
    this.error = null
    this.pending = true
    this.render()
    const scope = this.revision
    const previous = this.turns.at(-1)?.turn_no ?? 0
    try {
      const turn = await api.ask(current.chat_id, { question, confirmed: true }, actionKey())
      if (scope !== this.revision) return
      if (turn.chat_id !== current.chat_id) throw new Error('问题受理结果与当前会话不一致。')
      this.clearDraft(current.chat_id, question)
      this.setTurn(turn)
      this.jump(turn.turn_no, 'wiki', false)
    } catch (error) {
      if (scope === this.revision) {
        if (error instanceof ApiError && error.receiptUncertain) {
          this.askUnknown = { question, previous }
          if (this.confirm) this.confirm.checked = false
        }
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
    if (this.confirm) this.confirm.checked = false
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
    this.rawError = null
    this.pending = true
    this.error = null
    this.jump(turn.turn_no, 'raw', false)
    const scope = this.revision
    try {
      const updated = await api.compare(turn.chat_id, turn.turn_no, actionKey())
      if (scope === this.revision) this.setTurn(updated)
    } catch (error) {
      if (scope === this.revision) {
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
    const activity: Activity = {
      turn: turn.turn_no, mode: answer.mode, stream: answer.stream_id, text: '', notice: '', blocked: false, close: () => {},
      phase: answer.status === 'queued' ? 'queued' : 'running',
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
        if (event.kind === 'preview' || event.kind === 'delta') {
          if (sequence !== after + 1 || event.result !== null) return 'recover'
          const piece = event.delta
          if (event.kind === 'preview' && activity.phase === 'verified') return 'recover'
          if (event.kind === 'preview' && piece === null) {
            activity.text = ''
            activity.phase = 'running'
          } else {
            if (typeof piece !== 'string' || !piece.length) return 'recover'
            if (event.kind === 'delta' && activity.phase !== 'verified') activity.text = ''
            activity.text += piece
            activity.phase = event.kind === 'preview' ? 'preview' : 'verified'
          }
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
    }
    if (this.rawProgressLabel && activity.mode === 'raw') this.rawProgressLabel.textContent = `原文对照 · ${label}`
    if (talk && atBottom) talk.scrollTop = talk.scrollHeight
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
    this.drawer = selected ? null : { kind, turn: turn.turn_no, mode }
    this.render()
  }

  private openCitation(turn: Turn, mode: Answer['mode'], citation: Evidence) {
    if (!this.chat) return
    this.drawer = {
      kind: 'citation', turn: turn.turn_no, mode, citation: citation.cid,
      body: evidenceReader(this.chat.run_id, citation.cid),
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

  private answer(turn: Turn, answer: Answer, comparisonCard = false) {
    const block = node('section', comparisonCard ? 'comparison-card' : 'answer')
    const mode = answer.mode
    const title = node('div', 'answer-label')
    if (mode === 'wiki') {
      const image = node('img')
      image.src = '/assets/wiki.png'
      image.alt = ''
      title.append(node('span', 'brand-mark', image))
    }
    title.append(modeName(mode))
    block.append(title)
    if (isActive(answer)) {
      const activity = this.activity?.stream === answer.stream_id && this.activity.turn === turn.turn_no
        && this.activity.mode === mode ? this.activity : null
      const label = node('span', 'tag', activity ? progressLabel(activity) : answer.status === 'queued' ? '排队中' : '处理中')
      const text = node('p', 'reply preview', activity?.text ?? '')
      if (activity) {
        if (comparisonCard) this.drawerProgress = { label, text }
        else this.mainProgress = { label, text }
      }
      block.append(label, text)
      const stop = button('停止生成', () => void this.stop(turn, answer), 'chip')
      stop.disabled = this.pending
      block.append(stop)
      if (activity?.blocked) block.append(button('重新读取回答状态', () => this.reload(), 'chip'))
      return block
    }
    if (answer.status === 'stopped') block.append(node('p', 'notice', '已停止生成。'))
    else if (answer.status === 'failed') {
      const issue = answer.error ? new ApiError(500, answer.error) : new Error('回答执行失败，请稍后再试。')
      block.append(problem(issue))
    }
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
    }
    const expectsGap = mode === 'wiki' && (answer.evidence === 'partial' || answer.evidence === 'missing')
    if (expectsGap && turn.gap) block.append(node('p', 'notice answer-gaps', `资料未覆盖 · ${turn.gap}`))
    if (answer.status === 'done') {
      const costs = [
        answer.elapsed_ms === null ? '耗时未返回' : `耗时 ${answer.elapsed_ms} 毫秒`,
        answer.tokens === null ? '词元未返回' : `${answer.tokens} 词元`,
      ]
      block.append(node('p', 'muted answer-metrics', costs.join(' · ')))
    }
    const controls = node('div', 'answer-actions')
    const selected = this.drawer && 'turn' in this.drawer && this.drawer.turn === turn.turn_no && this.drawer.mode === mode
    if (citations.length) controls.append(pressed(button('查看证据', () => this.showEvidence(turn, mode, 'evidence'), 'chip'),
      Boolean(selected && (this.drawer?.kind === 'evidence' || this.drawer?.kind === 'citation'))))
    if (answer.trace.length) controls.append(pressed(button('检索过程', () => this.showEvidence(turn, mode, 'trace'), 'chip'),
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
    const filters = node('div', 'filters')
    for (const [kind, label] of [['all', sources.complete ? '全部' : '已记录'], ['cited', '已引用'], ['retrieved', '仅检索']] as const) {
      const count = kind === 'all' ? sources.items.length : sources.items.filter(item => item.category === kind).length
      filters.append(pressed(button(`${label} · ${count}`, () => {
        this.drawer = { kind: 'sources', filter: kind }
        this.renderDrawer()
      }, 'chip'), filter === kind))
    }
    body.append(filters)
    const items = sources.items.filter(item => filter === 'all' || filter === item.category)
    if (!items.length) body.append(node('p', 'muted', sources.complete ? '暂无符合条件的资料。' : '暂无符合条件的已确认记录。'))
    for (const source of items) {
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

  private renderDrawer() {
    const side = this.side
    const drawer = this.drawer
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
    else if (drawer.kind === 'citation') side.append(button('← 返回证据', () => {
      this.drawer = { kind: 'evidence', turn: drawer.turn, mode: drawer.mode }
      this.render()
    }, 'link'), drawer.body)
    else {
      const turn = this.turns.find(entry => entry.turn_no === drawer.turn)
      const answer = drawer.mode === 'wiki' ? turn?.wiki : turn?.raw
      if (!turn) return
      side.append(node('p', 'muted', `第 ${turn.turn_no} 轮 · ${turn.resolved_question ?? turn.question}`))
      if (drawer.kind === 'comparison') {
        side.append(node('div', 'mobile-knowledge', this.answer(turn, turn.wiki, true)))
        if (answer) side.append(this.answer(turn, answer, true))
        else if (this.pending) side.append(loading('正在提交原文对照…'))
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
        if (answer?.status === 'failed' || answer?.status === 'stopped') {
          const retry = button(answer.status === 'stopped' ? '重新对照' : '重试对照', () => void this.compare(turn), 'chip')
          retry.disabled = !this.model.ready || this.busy()
          side.append(retry)
        }
      } else if (answer && !isActive(answer)) {
        side.append(node('p', 'muted', modeName(drawer.mode)))
        if (drawer.kind === 'trace') side.append(node('ol', 'timeline', ...answer.trace.map(item => node('li', '', item))))
        else {
          if (!answer.citations.length) side.append(node('p', 'muted', '本侧暂无引用。'))
          answer.citations.forEach((citation, index) => {
            side.append(node('article', 'source-row',
              button(`[${index + 1}] 查看资料行段`, () => this.openCitation(turn, drawer.mode, citation), 'link'),
              node('p', '', citation.zh.excerpt),
              node('small', '', [citation.as_of, citation.basis].filter(Boolean).join(' · '))))
          })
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
    this.mainProgress = null
    const items = this.turns.map(turn => {
      const bubble = node('p', `bubble${this.located === turn.turn_no ? ' located' : ''}`, turn.question)
      bubble.dataset.turn = String(turn.turn_no)
      return node('article', 'turn', bubble, this.answer(turn, turn.wiki))
    })
    talk.replaceChildren(...items)
    if (!items.length && !this.pending && !this.error) {
      talk.append(node('div', 'welcome', node('h1', '', '智能问答'),
        node('p', 'muted', '输入问题，查阅当前知识版本中的事实和来源。')))
    }
    if (!items.length && this.pending) talk.append(loading('正在读取对话…'))
    if (this.error) talk.append(problem(this.error, this.stateUnknown ? () => this.reload() : undefined))
    this.renderDrawer()
    this.renderRawControls()
    this.updateComposer()
    talk.scrollTop = nearEnd ? talk.scrollHeight : top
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
