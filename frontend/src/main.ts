import './style.css'
import { api, ApiError } from './api/client'
import type { Chat, Chats, Run, Turns, UncheckedRange } from './api/contracts'
import { activeRun, Builds, runName } from './builds'
import { Conversation } from './chat'
import { button, dateTime, Dialog, icon, loading, node, problem } from './dom'
import { renderArchives, renderDocuments, renderKnowledge } from './reading'
import { uncheckedLabel, uncheckedNotice, uncheckedRanges } from './unchecked'

const navigation = {
  overview: '概览', documents: '原始资料', runs: '构建记录', knowledge: '知识页面',
  chat: '智能问答', archives: '历史演示材料',
} as const
type View = keyof typeof navigation
type WorkspaceState = {
  /** 上次访问的工作区页面。 */
  view: View
  /** 选中的版本编号。 */
  version: string | null
  /** 可恢复的会话编号，未打开会话时为空。 */
  chat: string | null
  /** 选中的构建记录，列表页时为空。 */
  run: string | null
}

const storageKey = 'knowledge-wiki.workspace'
const blank: WorkspaceState = { view: 'overview', version: null, chat: null, run: null }

function savedWorkspace(): WorkspaceState {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(storageKey) ?? 'null')
    if (!value || typeof value !== 'object' || !('view' in value)
      || typeof value.view !== 'string' || !Object.hasOwn(navigation, value.view)) return { ...blank }
    return {
      view: value.view as View,
      version: 'version' in value && typeof value.version === 'string' ? value.version : null,
      chat: 'chat' in value && typeof value.chat === 'string' ? value.chat : null,
      run: 'run' in value && typeof value.run === 'string' ? value.run : null,
    }
  } catch {
    return { ...blank }
  }
}

class Workspace {
  /** 按创建时间显示的全部构建历史。 */
  private runs: Run[] = []
  /** 左栏只显示当前版本的会话。 */
  private chats: Chats = []
  /** 左栏最近一次会话列表请求。 */
  private chatRevision = 0
  /** 当前导航和可恢复资源。 */
  private readonly state = savedWorkspace()
  /** 打开的会话摘要，始终绑定其原版本。 */
  private selectedChat: Chat | null = null
  /** 当前工作区共享弹窗。 */
  private readonly dialog = new Dialog()
  /** 工作区导航栏。 */
  private readonly sidebar = node('aside', 'sidebar')
  /** 正文区域外的顶部栏。 */
  private readonly header = node('header', 'topbar')
  /** 正文挂载点。 */
  private readonly content = node('div', 'content')
  /** 当前工作区状态说明。 */
  private readonly alert = node('div', 'workspace-alert')
  /** 在版本页面保留构建核查提示，独立于临时状态说明。 */
  private readonly versionAlert = node('div', 'workspace-alert')
  private shownUnchecked: UncheckedRange[] | undefined
  /** 窄屏侧栏蒙层。 */
  private readonly shade = button('', () => this.toggleNav(false), 'nav-shade')
  /** 构建与问答模块。 */
  private readonly builds: Builds
  private readonly conversation: Conversation
  /** 尚未加载过任务列表时用于保留初始状态。 */
  private initialized = false
  /** 正在恢复指定会话时递增，忽略旧恢复请求。 */
  private openRevision = 0
  /** 临时状态提醒，如会话失效和发布完成。 */
  private notice: HTMLElement | null = null
  /** 后端读取失败，保留之前有效的列表。 */
  private error: unknown = null
  /** 后端会话列表读取失败，原版本资料仍可独立阅读。 */
  private chatsError: unknown = null
  /** 是否正在读取当前工作区。 */
  private refreshing = false
  /** 已经挂载过内容的页面，用于保留独立的历史材料读取。 */
  private mountedView: View | null = null

  constructor(private readonly root: HTMLElement) {
    this.builds = new Builds({
      runs: () => this.runs, refresh: () => this.refresh(),
      update: run => this.updateRun(run),
      showRun: id => this.navigate('runs', id || null),
      showVersion: id => this.selectVersion(id, 'overview'),
    }, this.dialog)
    this.conversation = new Conversation({
      open: (chat, turn) => this.openChat(chat, turn),
      invalid: (chat, reason) => this.invalidateChat(chat, reason),
      refresh: () => this.refreshChats(),
    }, this.dialog)
    this.sidebar.setAttribute('aria-label', '工作空间')
    this.shade.setAttribute('aria-label', '收起工作空间导航')
    this.shade.tabIndex = -1
    this.alert.hidden = true
    this.versionAlert.hidden = true
    this.root.append(this.sidebar, this.shade,
      node('main', 'workspace', this.header, this.alert, this.versionAlert, this.content))
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !this.dialog.element.open) {
        this.toggleNav(false)
        if (this.state.view === 'chat') this.conversation.closeDrawer()
      }
    })
    this.drawShell()
    this.content.replaceChildren(node('div', 'wrap', loading('正在读取工作空间…')))
    void this.refresh()
  }

  private versions() {
    return this.runs.filter(run => run.status === 'ready').sort((a, b) => {
      const order = Date.parse(b.finished_at ?? b.created_at) - Date.parse(a.finished_at ?? a.created_at)
      return order || (b.run_id > a.run_id ? 1 : b.run_id === a.run_id ? 0 : -1)
    })
  }

  private persist() {
    if (!this.initialized) return
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(this.state))
    } catch {
      // 浏览器限制会话存储时，当前工作区仍可使用。
    }
  }

  private async refresh() {
    if (this.refreshing) return
    this.refreshing = true
    const first = !this.initialized
    const saved = first && this.state.view === 'chat' ? this.state.chat : null
    const scope = this.openRevision
    try {
      const [runs, chat] = await Promise.all([
        api.runs(), saved ? api.chat(saved).catch(error => error as unknown) : Promise.resolve(null),
      ])
      this.error = null
      this.runs = runs
      this.initialized = true
      if (saved && scope === this.openRevision && chat && typeof chat === 'object' && 'chat_id' in chat) {
        const recovered = chat as Chat
        if (recovered.chat_id === saved && this.versions().some(run => run.run_id === recovered.run_id)) {
          this.openChat(recovered)
          return
        }
      }
      if (saved && scope === this.openRevision) {
        if (chat instanceof ApiError && chat.problem?.code === 'CHAT_NOT_FOUND') {
          this.state.chat = null
          this.notice = node('p', 'notice', '旧会话已失效，请新建对话。仍可查看已发布版本。')
        } else {
          this.notice = problem(chat ?? new Error('暂时无法恢复原会话。'), () => void this.recoverChat(saved))
        }
      }
      if (!this.versions().some(run => run.run_id === this.state.version)) this.state.version = this.versions()[0]?.run_id ?? null
      this.drawShell()
      if (this.state.view === 'overview' || (first && this.mountedView !== this.state.view)) this.drawView()
      else this.builds.refreshList()
      void this.refreshChats()
    } catch (error) {
      this.error = error
      if (!this.initialized && this.mountedView === null) this.content.replaceChildren(node('div', 'wrap', node('h1', '', '概览'),
        node('p', 'muted', '暂时无法读取工作空间。')))
      this.drawShell()
      this.drawAlerts()
    } finally {
      this.refreshing = false
    }
  }

  private async refreshChats() {
    const version = this.state.version
    const request = ++this.chatRevision
    if (!version) return false
    let loaded = false
    try {
      const chats = await api.chats(version)
      if (this.chatRevision !== request) return false
      this.chats = chats.filter(chat => chat.run_id === version)
      this.chatsError = null
      loaded = true
    } catch (error) {
      if (this.chatRevision !== request) return false
      this.chatsError = error
    }
    this.drawShell()
    return loaded
  }

  private updateRun(run: Run) {
    const previous = this.runs.find(item => item.run_id === run.run_id)
    this.runs = [run, ...this.runs.filter(item => item.run_id !== run.run_id)]
      .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
    if (run.status === 'ready' && previous && previous.status !== 'ready') {
      if (this.state.version === null) this.state.version = run.run_id
      this.notice = node('div', 'row notice', node('span', '', `构建 #${run.run_id} 已发布。`),
        button('查看新版本', () => this.selectVersion(run.run_id, 'overview'), 'chip'))
    }
    this.drawShell()
    this.drawAlerts()
    this.builds.refreshList()
  }

  private toggleNav(open: boolean) {
    this.root.classList.toggle('nav-open', open)
  }

  private navigate(view: View, run: string | null = null) {
    this.openRevision += 1
    this.toggleNav(false)
    if (this.notice?.matches('[role="status"]')) {
      this.notice = null
      this.drawAlerts()
    }
    if (this.mountedView === view && this.state.view === view && this.state.run === run
      && (view === 'archives' || view === 'runs')) return
    this.state.view = view
    this.state.run = run
    this.drawShell()
    this.drawView()
  }

  private selectVersion(version: string, view = this.state.view) {
    this.state.version = version
    this.state.chat = null
    this.selectedChat = null
    this.chats = []
    this.chatsError = null
    this.notice = null
    this.navigate(view === 'runs' ? 'overview' : view)
    void this.refreshChats()
  }

  private openChat(chat: Chat, turn?: number, snapshot?: Turns) {
    this.openRevision += 1
    if (this.state.version !== chat.run_id) {
      this.chats = []
      this.chatsError = null
      this.state.version = chat.run_id
    }
    this.selectedChat = chat
    this.state.chat = chat.chat_id
    this.state.view = 'chat'
    this.notice = null
    this.toggleNav(false)
    this.drawShell()
    this.drawView(turn, snapshot)
    void this.refreshChats()
  }

  private invalidateChat(chat: Chat | null, reason: 'deleted' | 'lost') {
    if (chat && (chat.run_id !== this.state.version || chat.chat_id !== this.state.chat)) {
      if (chat.run_id === this.state.version) void this.refreshChats()
      return
    }
    if (reason === 'lost') this.notice = node('p', 'notice', '该会话已失效，请新建对话。仍可查看已发布版本。')
    this.selectedChat = null
    this.state.chat = null
    this.drawShell()
    if (this.state.view === 'chat') this.drawView()
    void this.refreshChats()
  }

  private async recoverChat(id: string, turn?: number, gap?: { current: () => boolean, refresh: () => void }) {
    const scope = ++this.openRevision
    const current = () => scope === this.openRevision && (!gap || gap.current())
    this.toggleNav(false)
    this.notice = loading('正在恢复会话…')
    this.drawAlerts()
    try {
      const [chat, snapshot] = await Promise.all([api.chat(id), turn === undefined ? undefined : api.turns(id)])
      if (!current()) return
      if (chat.chat_id !== id || (turn !== undefined && chat.run_id !== this.state.version)) {
        throw new Error('该问题与选中的版本或会话不一致。')
      }
      if (turn !== undefined && (!snapshot || !snapshot.some(item => item.chat_id === id && item.turn_no === turn))) {
        this.notice = node('p', 'notice', '原始问题已失效。')
        this.drawAlerts()
        gap?.refresh()
        return
      }
      if (snapshot?.some(item => item.chat_id !== id)) throw new Error('收到的轮次与当前会话不一致。')
      this.openChat(chat, turn, snapshot)
    } catch (error) {
      if (!current()) return
      if (turn !== undefined && error instanceof ApiError && error.status === 404) {
        this.notice = node('p', 'notice', '原始问题已失效。')
        gap?.refresh()
      } else if (error instanceof ApiError && error.problem?.code === 'CHAT_NOT_FOUND') {
        this.notice = node('p', 'notice', '该会话已失效，请新建对话。仍可查看已发布版本。')
        if (this.state.chat === id) this.invalidateChat(null, 'lost')
        else void this.refreshChats()
      } else this.notice = problem(error, () => void this.recoverChat(id, turn, gap))
      this.drawAlerts()
    } finally {
      if (scope === this.openRevision && gap && !gap.current() && this.notice?.matches('[role="status"]')) {
        this.notice = null
        this.drawAlerts()
      }
    }
  }

  private renameVersion(run: Run) {
    const input = node('input')
    input.required = true
    input.value = run.version_name ?? ''
    const save = node('button', 'primary', '保存名称')
    save.type = 'submit'
    const error = node('div')
    const form = node('form', '', node('label', 'field', '版本名称', input), error, node('div', 'row end', save))
    form.addEventListener('submit', async event => {
      event.preventDefault()
      if (!input.value.trim() || save.disabled) return
      save.disabled = true
      try {
        const updated = await api.renameVersion(run.run_id, input.value.trim())
        this.updateRun(updated)
        if (form.isConnected) this.dialog.close()
        if (this.state.view === 'overview') this.drawView()
      } catch (failure) {
        error.replaceChildren(problem(failure))
      } finally {
        save.disabled = false
      }
    })
    this.dialog.show('修改版本名', form)
  }

  private drawAlerts() {
    this.alert.hidden = !this.error && !this.notice
    this.alert.replaceChildren()
    if (this.error) this.alert.append(problem(this.error, () => void this.refresh()))
    if (this.notice) this.alert.append(this.notice)
    this.persist()
  }

  private drawVersionAlert(selected?: Run) {
    const show = ['overview', 'knowledge', 'chat'].includes(this.state.view)
    const ranges = show ? uncheckedRanges(selected) : undefined
    if (ranges === this.shownUnchecked) return
    this.shownUnchecked = ranges
    this.versionAlert.hidden = !ranges
    this.versionAlert.replaceChildren(...(ranges ? [uncheckedNotice(ranges, this.dialog)] : []))
  }

  private drawShell() {
    const position = this.sidebar.scrollTop
    const version = this.state.version
    const versions = this.versions()
    const brandImage = node('img')
    brandImage.src = '/assets/wiki.png'
    brandImage.alt = ''
    const brand = node('div', 'brand row',
      node('span', 'brand-title', node('span', 'brand-mark', brandImage), '知识库'))
    const close = button('', () => this.toggleNav(false), 'mobile icon')
    close.append(icon('close'))
    close.setAttribute('aria-label', '收起导航')
    brand.append(close)
    const build = button('', () => this.builds.choose(), 'primary')
    build.append(icon('plus'), this.runs.some(activeRun) ? '查看运行中的构建' : '新建构建任务')
    build.disabled = !this.initialized
    const select = node('select')
    select.id = 'knowledge-version'
    const label = node('label', 'sidebar-title', '知识库版本')
    label.htmlFor = select.id
    select.disabled = !versions.length
    if (!versions.length) select.append(node('option', '', this.initialized ? '暂无已发布版本' : '正在读取…'))
    for (const [index, run] of versions.entries()) {
      const option = node('option', '', (uncheckedRanges(run) ? `${uncheckedLabel} · ` : '')
        + runName(run) + (index === 0 ? '（最新）' : ''))
      if (run.run_id === version) select.title = option.textContent ?? ''
      option.value = run.run_id
      select.append(option)
    }
    if (version) select.value = version
    select.addEventListener('change', () => this.selectVersion(select.value))
    const nav = node('nav', 'sidebar-nav')
    nav.setAttribute('aria-label', '工作空间页面')
    for (const view of Object.keys(navigation) as View[]) {
      const control = button('', () => this.navigate(view), view === this.state.view ? 'on' : '')
      control.append(icon(view), navigation[view])
      if (view === this.state.view) control.setAttribute('aria-current', 'page')
      control.disabled = !version && (view === 'documents' || view === 'knowledge' || view === 'chat')
      nav.append(control)
    }
    this.sidebar.replaceChildren(brand, build, label, select, node('div', 'sidebar-title', '工作空间'), nav)
    if (version) {
      const fresh = button('', () => void this.conversation.create(version), 'new-chat')
      fresh.append(icon('plus'), '新建对话')
      this.sidebar.append(fresh, node('div', 'sidebar-title', '最近对话'))
      if (this.chatsError) this.sidebar.append(button('重试读取对话', () => void this.refreshChats(), 'link'))
      for (const chat of this.chats) {
        const item = button(chat.title, () => void this.recoverChat(chat.chat_id),
          `recent ${this.state.view === 'chat' && chat.chat_id === this.state.chat ? 'on' : ''}`)
        item.title = chat.title
        this.sidebar.append(item)
      }
    }
    this.sidebar.scrollTop = position
    const menu = button('', () => this.toggleNav(true), 'mobile icon')
    menu.setAttribute('aria-label', '打开工作空间导航')
    menu.append(icon('menu'))
    const selected = versions.find(run => run.run_id === version)
    this.header.replaceChildren(node('div', 'row breadcrumb', menu,
      node('span', 'breadcrumb-home', '知识库'), node('span', 'breadcrumb-divider', '/'), node('strong', '', navigation[this.state.view])))
    if (this.state.view === 'runs') this.header.append(node('span', 'scope', '全部版本'))
    else if (selected) this.header.append(node('span', 'scope', runName(selected)))
    if (this.state.view === 'chat' && this.selectedChat) this.header.append(node('div', 'header-actions',
      button('会话资料', () => this.conversation.showSources(), 'chip'), button('管理', () => this.conversation.manage())))
    this.drawVersionAlert(selected)
    this.drawAlerts()
    this.persist()
  }

  private drawView(turn?: number, snapshot?: Turns) {
    this.builds.unmount()
    this.conversation.leave()
    this.mountedView = this.state.view
    this.content.classList.toggle('conversation', this.state.view === 'chat')
    this.content.scrollTop = 0
    if (this.state.view === 'runs') this.builds.mount(this.content, this.state.run)
    if (this.state.view === 'archives') renderArchives(this.content, this.dialog)
    const selected = this.versions().find(run => run.run_id === this.state.version)
    if (this.state.view === 'overview') this.drawOverview(selected)
    if ((!selected) && ['chat', 'documents', 'knowledge'].includes(this.state.view)) this.drawOverview()
    else if (selected) {
      if (this.state.view === 'documents') renderDocuments(this.content, selected.run_id, this.dialog)
      if (this.state.view === 'knowledge') renderKnowledge(this.content, selected.run_id, this.dialog,
        (id, number, gap) => void this.recoverChat(id, number, gap))
      if (this.state.view === 'chat') this.conversation.mount(this.content, this.selectedChat, selected.run_id, turn, snapshot)
    }
    this.persist()
  }

  private drawOverview(selected?: Run) {
    const wrap = node('div', 'wrap overview', node('h1', '', '概览'))
    if (!selected) {
      const available = button('新建构建任务', () => this.builds.choose(), 'primary')
      available.disabled = !this.initialized
      const history = button('构建记录', () => this.navigate('runs'), 'chip')
      wrap.append(node('section', 'panel empty-state', node('h2', '', '暂无已发布版本'),
        node('p', 'muted', '选择公开或合成资料发起构建。发布后可阅读知识页面、核对引用并提问。'),
        node('div', 'row left', available, history)))
      this.content.replaceChildren(wrap)
      return
    }
    wrap.append(node('div', 'row version-heading',
      node('h2', '', runName(selected)), button('修改版本名', () => this.renameVersion(selected), 'chip')),
    node('p', 'muted', `由构建 #${selected.run_id} 发布${selected.finished_at ? ` · ${dateTime(selected.finished_at)}` : ''}`))
    for (const [view, label] of [
      ['documents', '原始资料'], ['runs', '查看本版本构建过程'], ['knowledge', '浏览知识页面'],
    ] as const) {
      const line = button('', () => this.navigate(view, view === 'runs' ? selected.run_id : null), 'line')
      line.append(icon(view), node('strong', '', label), node('span', 'line-end', '→'))
      wrap.append(line)
    }
    wrap.append(button('进入智能问答', () => this.navigate('chat'), 'primary overview-action'))
    this.content.replaceChildren(wrap)
  }
}

const app = document.querySelector<HTMLElement>('#app')
if (!app) throw new Error('缺少知识库工作区装配节点。')
new Workspace(app)
