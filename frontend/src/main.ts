import './style.css'
import './motion.css'
import './pager.css'
import './evaluation.css'
import './libraries.css'
import { readEvaluationSummary, renderEvaluation } from './evaluation'
import { actionKey, api, ApiError } from './api/client'
import { openPageMaintenance } from './page-maintenance'
import { openVersionChanges } from './version-changes'
import type { Chat, Chats, Library, Run, Turns, UncheckedRange } from './api/contracts'
import { activeRun, Builds } from './builds'
import { Conversation } from './chat'
import { button, dateTime, Dialog, icon, loading, node, problem } from './dom'
import { action, Libraries, libraryIcon, libraryMark, libraryVersions, versionNumber, versionTitle } from './libraries'
import { documentReader, documentRow, renderArchives, renderDocuments, renderKnowledge } from './reading'
import { uncheckedLabel, uncheckedNotice, uncheckedRanges } from './unchecked'

const navigation = {
  overview: '知识概览', documents: '原始资料', knowledge: '知识页面', chat: '智能问答',
  versions: '版本管理', runs: '构建记录', evaluation: '评测中心', archives: '历史演示材料',
} as const
type View = keyof typeof navigation
type LibraryView = { view: View; chat: string | null; run: string | null }
type Saved = { active: string | null; workspaces: Record<string, LibraryView>; recent: Record<string, number> }
const storageKey = 'knowledge-wiki.libraries'
const emptyView: LibraryView = { view: 'overview', chat: null, run: null }

function savedWorkspace(): Saved {
  try {
    const raw = JSON.parse(sessionStorage.getItem(storageKey) ?? 'null')
    if (raw && typeof raw === 'object') {
      return {
        active: typeof raw.active === 'string' ? raw.active : null,
        workspaces: Object.fromEntries(Object.entries(raw.workspaces ?? {}).filter(([, item]) =>
          item && typeof item === 'object' && 'view' in item
          && typeof item.view === 'string' && Object.hasOwn(navigation, item.view))) as Record<string, LibraryView>,
        recent: Object.fromEntries(Object.entries(raw.recent ?? {}).filter(([, stamp]) =>
          typeof stamp === 'number' && Number.isFinite(stamp))) as Record<string, number>,
      }
    }
  } catch {
    // 禁用浏览器存储时仍可在当前页面使用工作空间。
  }
  return { active: null, workspaces: {}, recent: {} }
}

function sameValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b)
      && a.length === b.length
      && a.every((item, index) => sameValue(item, b[index]))
  }
  const left = a as Record<string, unknown>
  const right = b as Record<string, unknown>
  const keys = Object.keys(left)
  return keys.length === Object.keys(right).length
    && keys.every(key => Object.prototype.hasOwnProperty.call(right, key) && sameValue(left[key], right[key]))
}

class Workspace {
  /** 全部库和构建摘要，显示前按所属库筛选。 */
  private libraries: Library[] = []
  private runs: Run[] = []
  private chats: Chats = []
  private chatRevision = 0
  private overviewRevision = 0
  private readonly saved = savedWorkspace()
  private active: string | null = null
  private state = { ...emptyView }
  private selectedChat: Chat | null = null
  private readonly dialog = new Dialog()
  private readonly sidebar = node('aside', 'sidebar')
  private readonly header = node('header', 'topbar')
  private readonly content = node('div', 'content')
  private readonly alert = node('div', 'workspace-alert')
  private readonly versionAlert = node('div', 'workspace-alert')
  private shownUnchecked: UncheckedRange[] | undefined
  private readonly shade = button('', () => this.toggleNav(false), 'nav-shade')
  private readonly builds: Builds
  private readonly conversation: Conversation
  private readonly manager: Libraries
  private readonly statistics = new Map<string, { documents?: number, pages?: number }>()
  private initialized = false
  private openRevision = 0
  private notice: HTMLElement | null = null
  private error: unknown = null
  private chatsError = false
  private refreshing: Promise<void> | null = null
  private refreshAgain = false
  private collapsed = false
  private readonly changingCurrent = new Set<string>()

  constructor(private readonly root: HTMLElement) {
    this.builds = new Builds({
      runs: () => this.libraryRuns(),
      allRuns: () => this.runs,
      library: () => this.library,
      refresh: () => this.refresh(),
      update: (run, libraryId) => this.updateRun(run, libraryId),
      showRun: id => this.showRun(id),
      showChanges: id => this.openChanges(id),
      showVersion: id => { void this.setCurrent(id, true) },
      showVersions: () => this.navigate('versions'),
    }, this.dialog)
    this.conversation = new Conversation({
      open: (chat, turn) => this.openChat(chat, turn),
      invalid: (chat, reason) => this.invalidateChat(chat, reason),
      refresh: () => this.refreshChats(),
      scope: chat => {
        const library = this.owner(chat.run_id)
        return library ? { name: library.name, version: versionNumber(this.versions(library), chat.run_id) } : null
      },
      create: () => this.newChat(),
    }, this.dialog)
    this.manager = new Libraries({
      libraries: () => this.libraries,
      runs: id => this.libraryRuns(id),
      recent: id => Object.hasOwn(this.saved.recent, id) ? this.saved.recent[id] ?? 0 : 0,
      select: (id, view, run) => this.enter(id, view, run),
      save: library => this.saveLibrary(library),
      upload: id => { if (this.active === id) this.builds.upload() },
      chat: version => this.conversation.create(version),
      counts: version => this.statistics.get(version),
    }, this.dialog)
    this.sidebar.setAttribute('aria-label', '工作空间')
    this.shade.setAttribute('aria-label', '收起工作空间导航')
    this.shade.tabIndex = -1
    this.alert.hidden = true
    this.versionAlert.hidden = true
    this.root.append(this.sidebar, this.shade,
      node('main', 'workspace', this.header, this.alert, this.versionAlert, this.content))
    document.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || this.dialog.element.open) return
      this.toggleNav(false)
      if (this.state.view === 'chat') this.conversation.closeDrawer()
    })
    this.drawShell()
    this.content.replaceChildren(node('div', 'wrap', loading('正在读取工作空间…')))
    void this.refresh()
  }

  private get library() {
    return this.libraries.find(item => item.library_id === this.active && !item.archived) ?? null
  }

  private owner(runId: string) {
    return this.libraries.find(library => library.run_ids.includes(runId))
  }

  private libraryRuns(id = this.active) {
    const membership = new Set(this.libraries.find(library => library.library_id === id)?.run_ids)
    return this.runs.filter(run => membership.has(run.run_id))
  }

  private versions(library = this.library) {
    return library ? libraryVersions(this.libraryRuns(library.library_id)).filter(run => !(library.candidate_run_ids ?? []).includes(run.run_id) && !(library.discarded_run_ids ?? []).includes(run.run_id)) : []
  }

  private current(library = this.library) {
    return this.versions(library).find(run => run.run_id === library?.current_run_id)
  }

  private persist() {
    if (!this.initialized) return
    this.saved.active = this.active
    if (this.active) this.saved.workspaces = { ...this.saved.workspaces, [this.active]: { ...this.state } }
    try { sessionStorage.setItem(storageKey, JSON.stringify(this.saved)) } catch { /* 会话存储不可用。 */ }
  }

  private refresh(): Promise<void> {
    if (this.refreshing) {
      this.refreshAgain = true
      return this.refreshing
    }
    this.refreshing = this.load(!this.initialized).finally(() => {
      this.refreshing = null
      if (this.refreshAgain) {
        this.refreshAgain = false
        return this.refresh()
      }
    })
    return this.refreshing
  }

  private async load(first: boolean) {
    const previousCurrent = this.current()?.run_id
    try {
      const [runs, libraries] = await Promise.all([api.runs(), api.libraries()])
      this.error = null
      this.runs = runs.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
      this.libraries = libraries
      this.initialized = true
      if (first) {
        if (location.hash === '#evaluation') {
          history.replaceState(null, '', location.pathname + location.search)
          const evaluation = libraries.find(item => item.evaluation && !item.archived)
          if (evaluation) { this.enter(evaluation.library_id, 'evaluation'); return }
        } else if (this.saved.active) {
          const restore = libraries.find(item => item.library_id === this.saved.active && !item.archived)
          if (restore) { this.enter(restore.library_id); return }
        }
      }
      if (this.active && !this.library) { this.goHome(); return }
      this.drawShell()
      if (first || !this.library || ['versions', 'overview'].includes(this.state.view)
        || (previousCurrent !== this.current()?.run_id && ['documents', 'knowledge'].includes(this.state.view))) {
        this.drawView()
      } else this.builds.refreshList()
      void this.refreshChats()
    } catch (error) {
      this.error = error
      if (!this.initialized) this.content.replaceChildren(node('div', 'wrap', node('h1', '', '我的知识库'),
        node('p', 'muted', '暂时无法读取工作空间。')))
      this.drawShell()
    }
  }

  private async refreshChats() {
    const request = ++this.chatRevision
    const maxAttempts = 3
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      const library = this.library
      const versions = this.versions(library)
      if (!library || !versions.length) {
        this.chatsError = false
        this.chats = []
        this.drawShell()
        return false
      }
      const libraryId = library.library_id
      const initialIds = new Set(versions.map(run => run.run_id))
      const sameVersionSet = (ids: Set<string>) =>
        ids.size === initialIds.size && versions.every(run => ids.has(run.run_id))
      this.chats = this.chats.filter(chat => initialIds.has(chat.run_id))
      try {
        const reply = await api.libraryChats(libraryId)
        if (this.chatRevision !== request || this.active !== libraryId || this.library?.library_id !== libraryId) return false
        const currentVersions = this.versions(this.library)
        const versionIds = new Set(currentVersions.map(run => run.run_id))
        if (!sameVersionSet(versionIds)) {
          if (!currentVersions.length) {
            this.chatsError = false
            this.chats = []
            this.drawShell()
            return false
          }
          if (attempt + 1 < maxAttempts) continue
          this.chatsError = true
          this.chats = this.chats
            .filter(chat => versionIds.has(chat.run_id))
            .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
          this.drawShell()
          return false
        }
        if (!reply || reply.library_id !== libraryId || !Array.isArray(reply.chats) || !Array.isArray(reply.failed_run_ids)) {
          throw new Error('最近对话与当前知识库不一致。')
        }
        const failed = new Set(reply.failed_run_ids.filter(id => versionIds.has(id)))
        const fresh = reply.chats.filter(chat => versionIds.has(chat.run_id) && !failed.has(chat.run_id))
        const retained = this.chats.filter(chat => failed.has(chat.run_id))
        this.chatsError = failed.size > 0
        this.chats = [...fresh, ...retained]
          .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
        this.drawShell()
        return !this.chatsError && currentVersions.length > 0
      } catch {
        if (this.chatRevision !== request || this.active !== libraryId || this.library?.library_id !== libraryId) return false
        const currentVersions = this.versions(this.library)
        const versionIds = new Set(currentVersions.map(run => run.run_id))
        if (!sameVersionSet(versionIds)) {
          if (!currentVersions.length) {
            this.chatsError = false
            this.chats = []
            this.drawShell()
            return false
          }
          if (attempt + 1 < maxAttempts) continue
        }
        this.chatsError = true
        this.chats = this.chats
          .filter(chat => versionIds.has(chat.run_id))
          .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
        this.drawShell()
        return false
      }
    }
    return false
  }

  private saveLibrary(library: Library, redraw = true) {
    const exists = this.libraries.some(item => item.library_id === library.library_id)
    this.libraries = exists ? this.libraries.map(item => item.library_id === library.library_id ? library : item)
      : [library, ...this.libraries]
    if (!redraw) return
    if (library.archived && this.active === library.library_id) { this.goHome(); return }
    this.drawShell()
    if (!this.library || ['versions', 'overview'].includes(this.state.view)) this.drawView()
  }

  private updateRun(run: Run, libraryId?: string) {
    const previous = this.runs.find(item => item.run_id === run.run_id)
    const library = libraryId ? this.libraries.find(item => item.library_id === libraryId) : this.owner(run.run_id)
    const owned = Boolean(library && library.run_ids.includes(run.run_id))
    if (previous && owned && sameValue(previous, run)) return
    const runLatest = run.latest_run_id
    const nextLatest = runLatest && runLatest !== run.run_id
      && Boolean(library && library.run_ids.includes(runLatest))
      ? runLatest
      : null
    this.runs = [run, ...this.runs.filter(item => item.run_id !== run.run_id).map(item => (
      nextLatest && library && library.run_ids.includes(item.run_id)
      && item.latest_run_id === run.run_id && item.run_id !== nextLatest
        ? { ...item, latest_run_id: nextLatest }
        : item
    ))]
      .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
    if (library && !owned) {
      this.saveLibrary({ ...library, run_ids: [...library.run_ids, run.run_id] }, false)
    }
    if (run.status === 'ready' && previous?.status !== 'ready') void this.refresh()
    this.drawShell()
    this.builds.refreshList()
  }

  private toggleNav(open: boolean) {
    this.root.classList.toggle('nav-open', open)
  }

  private goHome() {
    this.persist()
    this.openRevision += 1
    this.chatRevision += 1
    this.active = null
    this.state = { ...emptyView }
    this.selectedChat = null
    this.notice = null
    this.toggleNav(false)
    this.dialog.close()
    this.drawShell()
    this.drawView()
  }

  private enter(id: string, view?: View, run?: string) {
    const library = this.libraries.find(item => item.library_id === id && !item.archived)
    if (!library) return
    this.persist()
    this.active = id
    this.saved.recent = { ...this.saved.recent, [id]: Date.now() }
    const saved = Object.hasOwn(this.saved.workspaces, id) ? this.saved.workspaces[id] : undefined
    this.state = saved ? { ...saved }
      : { ...emptyView, view: this.current(library) ? 'overview' : this.libraryRuns(id).length ? 'runs' : 'versions' }
    this.chats = []
    this.chatsError = false
    this.chatRevision += 1
    this.selectedChat = null
    this.dialog.close()
    const requested = view ?? this.state.view
    const chosen = requested === 'archives' && library.library_id !== 'default' ? 'overview' : requested
    this.navigate(chosen, chosen === 'runs' ? run ?? this.state.run : null)
    if (chosen === 'chat' && !view && this.state.chat) void this.recoverChat(this.state.chat)
    void this.refreshChats()
  }

  private showRun(id: string) {
    if (!id) { this.navigate('runs'); return }
    const library = this.owner(id)
    if (!library || library.archived) return
    if (library.library_id !== this.active) this.enter(library.library_id, 'runs', id)
    else this.navigate('runs', id)
  }

  private navigate(view: View, run: string | null = null, evaluationSets = false) {
    this.openRevision += 1
    this.toggleNav(false)
    this.notice = null
    this.state.view = view
    this.state.run = run && this.libraryRuns().some(item => item.run_id === run) ? run : null
    this.drawShell()
    this.drawView(undefined, undefined, evaluationSets)
  }

  private async setCurrent(id: string, overview = false, onError?: (error: unknown) => void) {
    const library = this.library
    if (!library || !this.versions(library).some(run => run.run_id === id)) return
    if (this.changingCurrent.has(library.library_id)) return
    this.changingCurrent.add(library.library_id)
    const scope = this.openRevision
    try {
      const saved = library.current_run_id === id ? library : await api.updateLibrary(library.library_id, { current_run_id: id, expected_current_run_id: library.current_run_id }, actionKey())
      this.saveLibrary(saved)
      if (overview && this.active === saved.library_id && scope === this.openRevision) {
        this.dialog.close()
        this.navigate('overview')
      }
    } catch (error) {
      if (onError) onError(error)
      else if (this.active === library.library_id) {
        this.notice = problem(error, () => void this.setCurrent(id, overview))
        this.drawAlerts()
      }
    } finally { this.changingCurrent.delete(library.library_id) }
  }

  private openChat(chat: Chat, turn?: number, snapshot?: Turns) {
    const library = this.owner(chat.run_id)
    if (!library || library.archived || !this.versions(library).some(run => run.run_id === chat.run_id)) return
    if (library.library_id !== this.active) {
      this.persist()
      this.active = library.library_id
      this.state = { ...emptyView }
      this.chats = []
      this.chatsError = false
      this.chatRevision += 1
    }
    this.saved.recent = { ...this.saved.recent, [library.library_id]: Date.now() }
    this.openRevision += 1
    this.selectedChat = chat
    this.state.chat = chat.chat_id
    this.state.view = 'chat'
    this.state.run = null
    this.notice = null
    this.toggleNav(false)
    this.drawShell()
    this.drawView(turn, snapshot)
    void this.refreshChats()
  }

  private invalidateChat(chat: Chat | null, reason: 'deleted' | 'lost') {
    if (chat && (this.owner(chat.run_id)?.library_id !== this.active || chat.chat_id !== this.state.chat)) {
      void this.refreshChats()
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
      if (chat.chat_id !== id || this.owner(chat.run_id)?.library_id !== this.active
        || !this.versions().some(run => run.run_id === chat.run_id)
        || (turn !== undefined && chat.run_id !== this.current()?.run_id)) {
        throw new Error('该问题与选中的知识库、版本或会话不一致。')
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

  private newChat() {
    if (!this.library) { this.manager.pickChat(); return }
    const current = this.current()
    if (current) void this.conversation.create(current.run_id)
  }

  private renameVersion(run: Run) {
    const input = node('input')
    input.required = true
    input.value = run.version_name ?? ''
    const save = node('button', 'primary', '保存名称')
    save.type = 'submit'
    const error = node('div')
    const form = node('form', 'libDialog', node('label', 'field', '版本名称', input), error, node('div', 'row end', save))
    form.addEventListener('submit', async event => {
      event.preventDefault()
      if (!input.value.trim() || save.disabled) return
      save.disabled = true
      try {
        this.updateRun(await api.renameVersion(run.run_id, input.value.trim()))
        if (form.isConnected) this.dialog.close()
        if (['versions', 'overview'].includes(this.state.view)) this.drawView()
      } catch (failure) { error.replaceChildren(problem(failure)) }
      finally { save.disabled = false }
    })
    this.dialog.show('修改版本名', form)
    input.focus()
  }

  private chooseVersion(library: Library) {
    const versions = this.versions(library)
    const panel = node('div', 'libDialog')
    const error = node('div')
    for (const run of [...versions].reverse().slice(0, 5)) {
      const line = button('', () => {
        if (panel.getAttribute('aria-busy') === 'true') return
        panel.setAttribute('aria-busy', 'true')
        void this.setCurrent(run.run_id, true, failure => error.replaceChildren(problem(failure)))
          .finally(() => panel.removeAttribute('aria-busy'))
      }, 'line')
      line.append((library.current_run_id === run.run_id ? '✓　' : '') + versionTitle(versions, run))
      if (uncheckedRanges(run)) line.append(node('small', '', uncheckedLabel))
      panel.append(line)
    }
    panel.append(error, button('查看全部版本 →', () => {
      this.dialog.close()
      this.navigate('versions')
    }, 'plain'))
    this.dialog.show(`${library.name} · 选择版本`, panel)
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

  private brand(canGoHome = false) {
    const picture = node('img')
    picture.src = '/assets/wiki.png'
    picture.alt = ''
    const identity = node('span', 'bankIdentity', node('span', 'brand-mark', picture),
      node('strong', '', '宁波银行'), node('span', 'bankProduct', '知识库'))
    if (!canGoHome) return identity
    const home = button('', () => this.goHome(), 'wkBack')
    home.setAttribute('aria-label', '宁波银行知识库，返回全部知识库')
    home.append(identity)
    return home
  }

  private drawShell() {
    const library = this.library
    this.root.classList.toggle('lobbyMode', !library)
    this.root.classList.toggle('folded', Boolean(library && this.collapsed))
    if (!library) {
      this.sidebar.replaceChildren()
      const fresh = action('新建对话', () => this.newChat())
      fresh.disabled = !this.initialized
      this.header.replaceChildren(this.brand(), fresh)
      this.drawVersionAlert()
      this.drawAlerts()
      return
    }
    const upperPosition = this.sidebar.querySelector<HTMLElement>('.sidebar-upper')?.scrollTop ?? 0
    const position = this.sidebar.querySelector<HTMLElement>('.localHistory')?.scrollTop ?? 0
    const versions = this.versions(library)
    const selected = this.current(library)
    const versionLabel = selected ? versionNumber(versions, selected.run_id) : '暂无已发布版本'
    const managed = this.libraryRuns().find(activeRun)
    const switcher = button('', () => this.manager.showSwitch(library), 'libswitch')
    switcher.setAttribute('aria-label', `切换知识库，当前为${library.name}`)
    switcher.append(node('span', '', library.name,
      node('small', '', versionLabel + (selected ? selected === versions.at(-1) ? ' · 最新版本' : ' · 历史版本' : ''))), '⌄')
    const upload = managed ? button('查看构建进度', () => this.showRun(managed.run_id), 'primary upload-action')
      : action('上传文档', () => this.builds.upload(), 'primary upload-action')
    const uploadExtras: Node[] = []
    if (managed) {
      const blockedUpload = action('上传文档', () => this.builds.upload(), 'upload-action')
      blockedUpload.disabled = true
      blockedUpload.title = '建库执行中，暂不可上传文档'
      uploadExtras.push(blockedUpload, node('small', 'muted', '建库执行中，暂不可上传文档'))
    }
    const newChat = action('新建对话', () => this.newChat(), 'new-chat')
    newChat.disabled = !selected
    newChat.title = selected ? `使用 ${versionLabel} 新建对话` : '暂无已发布版本，发布后可新建对话'
    const chatNote = node('small', 'muted chat-note', selected ? `问答使用版本：${versionLabel}（旧会话保留原版本）` : '暂无已发布版本，发布后可新建对话')
    const makeNav = (items: View[], label: string) => {
      const nav = node('nav', 'sidebar-nav')
      nav.setAttribute('aria-label', label)
      for (const view of items) {
        const control = button('', () => {
          if (view === 'chat' && !this.selectedChat && this.state.chat) {
            this.navigate(view)
            void this.recoverChat(this.state.chat)
          } else this.navigate(view)
        })
        control.append(icon(view === 'versions' ? 'overview' : view), navigation[view])
        if (view === this.state.view) control.setAttribute('aria-current', 'page')
        control.disabled = !selected && ['documents', 'knowledge', 'chat'].includes(view)
        nav.append(control)
      }
      return nav
    }
    const upper = node('div', 'sidebar-upper')
    upper.append(this.brand(true), switcher, upload, ...uploadExtras, node('div', 'sidebar-title', '工作空间'),
      makeNav(['overview', 'documents', 'knowledge', 'chat'], '工作空间页面'), node('div', 'sidebar-title', '本库管理'),
      makeNav(['versions', 'runs', 'evaluation'], '本库管理'), newChat, chatNote)
    this.sidebar.replaceChildren(upper)
    upper.scrollTop = upperPosition
    if (selected) {
      const openAllChats = () => {
        const content = document.createElement('div')
        content.className = 'allChatsModal'
        const search = document.createElement('input')
        search.type = 'search'
        search.className = 'allChatsSearch'
        search.placeholder = '搜索当前知识库对话标题或版本...'
        search.setAttribute('aria-label', '搜索当前知识库对话')
        const summary = node('div', 'allChatsMeta muted')
        const list = node('div', 'allChatsList')
        const renderList = () => {
          const keyword = search.value.trim().toLowerCase()
          const matched = keyword ? this.chats.filter(chat =>
            `${chat.title} ${versionNumber(versions, chat.run_id)}`.toLowerCase().includes(keyword)) : this.chats
          summary.textContent = keyword
            ? `匹配 ${matched.length} / ${this.chats.length} 条对话`
            : `当前知识库共 ${this.chats.length} 条对话`
          list.replaceChildren()
          if (!matched.length) {
            list.append(node('div', 'allChatsEmpty muted',
              this.chats.length ? '未找到匹配的对话' : '当前知识库暂无对话，可点击“新建对话”开始提问。'))
            return
          }
          for (const chat of matched) {
            const active = this.state.view === 'chat' && chat.chat_id === this.state.chat
            const item = button('', () => {
              this.dialog.close()
              void this.recoverChat(chat.chat_id)
            }, `allChatItem${active ? ' on' : ''}`)
            item.title = chat.title
            item.append(node('span', 'allChatTitle', chat.title),
              node('small', 'muted', `${library.name} · ${versionNumber(versions, chat.run_id)}`))
            if (active) item.setAttribute('aria-current', 'page')
            list.append(item)
          }
        }
        search.addEventListener('input', renderList)
        content.append(search, summary)
        if (this.chatsError) {
          content.append(button('重试读取对话', () => {
            this.dialog.close()
            void this.refreshChats()
          }, 'link'))
        }
        content.append(list)
        renderList()
        this.dialog.show(`全部对话 · ${library.name}（${this.chats.length}）`, content)
      }
      const chatsSection = node('div', 'sidebar-chats')
      const head = node('div', 'chat-head')
      const allChats = button(`全部对话 (${this.chats.length})`, () => openAllChats(), 'all-chats-btn')
      allChats.title = `查看当前知识库「${library.name}」的全部对话（共 ${this.chats.length} 条）`
      head.append(node('div', 'sidebar-title', '最近对话'), allChats)
      chatsSection.append(head)
      if (this.chatsError) chatsSection.append(button('重试读取对话', () => void this.refreshChats(), 'link'))
      const history = node('div', 'localHistory')
      if (!this.chats.length && !this.chatsError) {
        history.append(node('div', 'chat-empty muted', '当前知识库暂无对话'))
      }
      for (const chat of this.chats) {
        const active = this.state.view === 'chat' && chat.chat_id === this.state.chat
        const item = button('', () => void this.recoverChat(chat.chat_id), `recent scopedChat${active ? ' on' : ''}`)
        item.title = chat.title
        item.append(node('span', '', chat.title),
          node('small', '', `${library.name} · ${versionNumber(versions, chat.run_id)}`))
        if (active) item.setAttribute('aria-current', 'page')
        history.append(item)
      }
      chatsSection.append(history)
      this.sidebar.append(chatsSection)
      history.scrollTop = position
    }
    const fold = button('', () => {
      this.collapsed = !this.collapsed
      this.drawShell()
      this.header.querySelector<HTMLButtonElement>('.foldControl')?.focus()
    }, 'foldControl')
    fold.append(libraryIcon('fold'))
    fold.title = this.collapsed ? '展开侧栏' : '收起侧栏'
    fold.setAttribute('aria-label', fold.title)
    const mobile = button('', () => this.toggleNav(true), 'mobile icon')
    mobile.setAttribute('aria-label', '打开工作空间导航')
    mobile.append(icon('menu'))
    const crumbs = node('div', 'wkCrumb', this.collapsed && this.brand(true),
      fold, mobile, button('全部知识库', () => this.goHome(), 'wkText'), '/',
      node('b', '', library.name), '/', node('span', '', navigation[this.state.view]))
    this.header.replaceChildren(crumbs)
    const chat = this.state.view === 'chat' ? this.selectedChat : null
    const chatVersion = chat && versions.find(run => run.run_id === chat.run_id)
    if (chatVersion) {
      this.header.append(node('span', 'scope', `会话 ${versionNumber(versions, chatVersion.run_id)}`
        + (chatVersion.run_id === selected?.run_id ? '' : ` · 工作空间 ${versionLabel}`)))
    } else if (['versions', 'runs', 'evaluation', 'archives'].includes(this.state.view)) {
      this.header.append(node('span', 'scope', '本库全部版本'))
    } else if (selected) {
      this.header.append(button(`${versionLabel} · 切换版本`, () => this.chooseVersion(library), 'chip wkVersion'))
    }
    if (chat) this.header.append(node('div', 'header-actions',
      button('会话资料', () => this.conversation.showSources(), 'chip'), button('管理', () => this.conversation.manage())))
    this.drawVersionAlert(chatVersion || selected)
    this.drawAlerts()
  }

  private drawView(turn?: number, snapshot?: Turns, evaluationSets = false) {
    this.builds.unmount()
    this.conversation.leave()
    const library = this.library
    const view = this.state.view
    this.content.classList.toggle('conversation', Boolean(library && view === 'chat'))
    this.content.scrollTop = 0
    if (!library) { this.manager.mount(this.content); return }
    const selected = this.current(library)
    if (view === 'versions') this.drawVersions(library)
    else if (view === 'runs') this.builds.mount(this.content, this.state.run)
    else if (view === 'evaluation') renderEvaluation(this.content, this.dialog, library.evaluation,
      library.evaluation_run_id, this.libraryRuns(), evaluationSets, () => this.navigate('overview'))
    else if (view === 'archives' && library.library_id === 'default') renderArchives(this.content, this.dialog)
    else if (view === 'overview' || !selected) this.drawOverview(library, selected)
    else if (view === 'documents') renderDocuments(this.content, selected.run_id, this.dialog,
      () => this.builds.upload(selected.run_id))
    else if (view === 'knowledge') renderKnowledge(this.content, {
      runId: selected.run_id, label: `${library.name} ${versionNumber(this.versions(library), selected.run_id)}`,
    }, this.dialog,
      (id, number, gap) => void this.recoverChat(id, number, gap))
    else if (view === 'chat') this.conversation.mount(this.content, this.selectedChat,
      this.selectedChat?.run_id ?? selected.run_id, turn, snapshot)
    this.persist()
  }

  private withdrawSeq = 0

  private openChanges(id: string) {
    const library = this.library
    if (!library) return
    openVersionChanges(this.dialog, library, id, {
      activate: async (confirm?: boolean) => {
        if (this.library?.library_id !== library.library_id) return
        const saved = await api.updateLibrary(
          library.library_id,
          {
            current_run_id: id,
            expected_current_run_id: library.current_run_id,
            ...(confirm ? { confirm_unresolved: true } : {}),
          },
          actionKey(),
        )
        if (this.library?.library_id === saved.library_id) this.saveLibrary(saved)
        await this.refresh()
      },
      refresh: () => this.refresh(),
    })
  }

  private async openWithdraw(library: Library, base: string) {
    const seq = ++this.withdrawSeq; const withdrawOpenRevision = this.openRevision; const withdrawLoadingNode = node('p', '', '正在读取…'); this.dialog.show('撤回单件原件', withdrawLoadingNode); const isWithdrawLoadingCurrent = (): boolean => this.withdrawSeq === seq && this.state.view === 'versions' && this.openRevision === withdrawOpenRevision && this.dialog.element.open && this.dialog.element.contains(withdrawLoadingNode)
    const isCurrent = () =>
      (seq === this.withdrawSeq && this.state.view === 'versions' && this.openRevision === withdrawOpenRevision)
      && this.library?.library_id === library.library_id
      && !this.library.archived
      && this.library.current_run_id === base
    try {
      const { documents } = await api.runDocuments(base); if (!isWithdrawLoadingCurrent()) return
      if (!isCurrent()) return
      const body = node('div', '')
      if (documents.length === 0) {
        body.append(node('p', '', document.createTextNode('当前版本没有可撤回的原件。')))
      } else {
        const docLabel = (doc: { doc_id: string; name: string }) => {
          const name = doc.name.trim()
          return name && name !== doc.doc_id ? `${name} (${doc.doc_id})` : doc.doc_id
        }
        for (const doc of documents) {
          body.append(
            node(
              'div',
              'row',
              node('span', '', document.createTextNode(docLabel(doc))),
              button('撤回', () => {
                if (!isCurrent()) return
                this.dialog.element.close()
                this.builds.withdraw(base, doc, documents.length)
              }),
            ),
          )
        }
      }
      body.append(node('div', 'row', button('关闭', () => { this.dialog.element.close() })))
      this.dialog.show('撤回单件原件', body)
    } catch (error) {
      if (!isCurrent()) return
      if (isWithdrawLoadingCurrent()) this.dialog.show('撤回原件失败', problem(error))
    }
  }

  private drawVersions(library: Library) {
    const versions = this.versions(library)
    const more = button('···', () => this.manager.more(library), 'more')
    more.setAttribute('aria-label', '知识库更多操作')
    const panel = node('div', 'lib', node('div', 'row', node('h1', '', library.name),
      node('div', 'libgroup', action('添加文档', () => this.builds.upload(), 'primary upload-action'), more)),
    node('p', 'libintro', library.description))
    const versionsTab = button(`版本管理　${versions.length}`, () => this.navigate('versions'), 'active')
    versionsTab.setAttribute('aria-current', 'page')
    const historyTab = button(`构建记录　${this.libraryRuns().length}`, () => this.navigate('runs'))
    panel.append(node('nav', 'library-tabs', versionsTab, historyTab))
    {
      const base = library.current_run_id
      if (!library.archived && base) {
        panel.append(
          node(
            'div',
            'row',
            button('追加文档', () => { this.builds.append() }),
            button('知识页维护', () => {
              openPageMaintenance(this.dialog, library, base, async (id: string, foreground: boolean) => {
                await this.refresh()
                if (foreground && this.library?.library_id === library.library_id) this.showRun(id)
              })
            }),
            button('撤回单件原件', () => { void this.openWithdraw(library, base) }),
          ),
        )
      }
      const candidates = library.candidate_run_ids ?? []
      if (candidates.length > 0) {
        const pending = node('div', '')
        pending.append(node('p', '', document.createTextNode('待启用候选版本')))
        for (const candidateId of candidates) {
          pending.append(
            node(
              'div',
              'row',
              node('span', '', document.createTextNode(candidateId)),
              button('预览差异', () => { this.openChanges(candidateId) }),
            ),
          )
        }
        panel.append(pending)
      }
    }
    if (!versions.length) {
      panel.append(node('div', 'libempty', node('h2', '', '还没有可用版本'),
        this.libraryRuns().length ? button('查看构建记录', () => this.navigate('runs'), 'chip') : '添加文档，开始首次构建。'))
      this.content.replaceChildren(panel)
      return
    }
    const search = node('input')
    search.type = 'search'
    search.placeholder = '搜索版本名称或版本号'
    search.setAttribute('aria-label', search.placeholder)
    const filter = node('select')
    filter.setAttribute('aria-label', '筛选版本')
    filter.add(new Option('全部版本', 'all'))
    filter.add(new Option(uncheckedLabel, 'unchecked'))
    const order = node('select')
    order.setAttribute('aria-label', '版本排序')
    order.add(new Option('最新优先', 'new'))
    order.add(new Option('最早优先', 'old'))
    const rows = node('div')
    let page = 0
    const draw = () => {
      const matching = versions.filter(run => versionTitle(versions, run).toLocaleLowerCase()
        .includes(search.value.toLocaleLowerCase().trim()) && (filter.value === 'all' || Boolean(uncheckedRanges(run))))
      if (order.value === 'new') matching.reverse()
      const pages = Math.max(1, Math.ceil(matching.length / 5))
      page = Math.min(page, pages - 1)
      const entries = matching.slice(page * 5, page * 5 + 5).map(run => {
        const current = run.run_id === library.current_run_id
        const latest = run === versions.at(-1)
        const meta = this.statistics.get(run.run_id)
        const rename = button('···', () => this.renameVersion(run), 'more')
        rename.setAttribute('aria-label', '修改版本名')
        return node('article', 'librow', libraryMark(3), node('div', '',
          node('div', 'libgroup', node('b', '', versionTitle(versions, run)),
            current ? node('span', 'miniTag', '当前使用') : latest && node('span', 'miniTag', '最新'),
            uncheckedRanges(run) && node('span', 'miniTag quiet', uncheckedLabel)),
          node('div', 'libmeta', node('span', '', dateTime(run.finished_at ?? run.created_at)),
            meta?.documents !== undefined && node('span', '', `${meta.documents} 份文档`),
            meta?.pages !== undefined && node('span', '', `${meta.pages} 个知识页面`))),
        node('div', 'libgroup', !current && button('设为当前', () => void this.setCurrent(run.run_id), 'chip'),
          button('构建过程', () => this.showRun(run.run_id), 'plain'),
          button('基于此版本构建', () => this.builds.upload(run.run_id), 'chip'), rename))
      })
      const prev = button('上一页', () => { page -= 1; draw() }, 'chip')
      const next = button('下一页', () => { page += 1; draw() }, 'chip')
      prev.disabled = page <= 0
      next.disabled = page >= pages - 1
      rows.replaceChildren(...(entries.length ? entries : [node('div', 'libempty', '没有匹配记录')]),
        node('div', 'libpages', node('span', '', `共 ${matching.length} 条 · 每页 5 条`), prev, `${page + 1} / ${pages}`, next))
    }
    const reset = () => { page = 0; draw() }
    search.addEventListener('input', reset)
    filter.addEventListener('change', reset)
    order.addEventListener('change', reset)
    panel.append(node('div', 'libbar', search, filter, order), rows)
    this.content.replaceChildren(panel)
    draw()
  }

  private drawOverview(library: Library, selected?: Run) {
    const revision = ++this.overviewRevision
    const fresh = action('新建对话', () => this.newChat(), 'primary upload-action')
    fresh.disabled = !selected
    const versions = this.versions(library)
    const wrap = node('div', 'lib wkSummary', node('div', 'row',
      node('div', 'libgroup', libraryMark(), node('h1', '', library.name)), fresh),
    library.description && node('p', 'libintro', library.description))
    if (!selected) {
      const managed = this.libraryRuns().find(activeRun)
      const emptyUpload = managed
        ? button('查看构建进度', () => this.showRun(managed.run_id), 'primary upload-action')
        : action('上传文档', () => this.builds.upload(), 'primary upload-action')
      const emptyUploadExtras: Node[] = []
      if (managed) {
        const blockedUpload = action('上传文档', () => this.builds.upload(), 'upload-action')
        blockedUpload.disabled = true
        blockedUpload.title = '建库执行中，暂不可上传文档'
        emptyUploadExtras.push(blockedUpload)
      }
      wrap.append(node('div', 'libempty', node('h2', '', '暂无已发布版本'),
        managed ? node('small', 'muted', '建库执行中，暂不可上传文档') : null,
        node('div', 'libgroup', emptyUpload, ...emptyUploadExtras,
          button('构建记录', () => this.navigate('runs'), 'chip'))))
      this.content.replaceChildren(wrap)
      return
    }
    const docTotal = node('strong', '', '…')
    const pageTotal = node('strong', '', '…')
    const stats = node('div', 'wkStats')
    for (const [label, view, value] of [
      ['原始资料', 'documents', docTotal], ['知识页面', 'knowledge', pageTotal],
      ['已发布版本', 'versions', node('strong', '', String(versions.length))],
      ['构建记录', 'runs', node('strong', '', String(this.libraryRuns().length))],
    ] as const) {
      const stat = button('', () => this.navigate(view), 'wkStat')
      stat.append(node('span', '', label, node('i', '', '↗')), value)
      stats.append(stat)
    }
    const meta = node('small', '', `${dateTime(selected.finished_at ?? selected.created_at)} 发布`)
    wrap.append(stats,
      node('div', 'wkSection row', node('h2', '', '当前版本'), button('管理版本　›', () => this.navigate('versions'), 'plain')),
      node('div', 'wkCurrent', node('div', '', node('div', 'libgroup',
        node('b', '', versionTitle(versions, selected)),
        node('span', 'miniTag', selected === versions.at(-1) ? '最新发布' : '历史版本'),
        uncheckedRanges(selected) && node('span', 'miniTag quiet', uncheckedLabel)), meta),
      node('div', 'libgroup', button('查看构建过程', () => this.showRun(selected.run_id), 'chip'),
        button('切换版本', () => this.chooseVersion(library), 'chip'))))
    if (library.evaluation) this.appendEvaluationOverview(wrap)
    const documents = node('div', '', loading())
    wrap.append(node('div', 'wkSection row', node('h2', '', '原始资料'),
      button('查看全部　›', () => this.navigate('documents'), 'plain')), documents)
    this.content.replaceChildren(wrap)
    const version = selected.run_id
    const mounted = wrap.parentNode === this.content
    const matchesCurrent = this.current(library)?.run_id === version
    const stale = () => this.overviewRevision !== revision
      || this.active !== library.library_id
      || this.library?.library_id !== library.library_id
      || (mounted && wrap.parentNode !== this.content)
      || (matchesCurrent ? this.current()?.run_id !== version : !this.versions().some(run => run.run_id === version))
    const setStats = (stats: { documents?: number, pages?: number }) => {
      this.statistics.set(version, { ...this.statistics.get(version), ...stats })
    }
    void api.runOverview(version).then(overview => {
      if (stale()) return
      if (!overview || overview.run_id !== version) throw new Error('资料清单与当前版本不一致。')
      if (
        !Number.isInteger(overview.document_count) || overview.document_count < 0
        || !Number.isInteger(overview.page_count) || overview.page_count < 0
        || !Array.isArray(overview.documents)
        || overview.documents.length !== Math.min(4, overview.document_count)
      ) {
        throw new Error('知识库概览数据无效。')
      }
      setStats({ documents: overview.document_count, pages: overview.page_count })
      docTotal.textContent = String(overview.document_count)
      pageTotal.textContent = String(overview.page_count)
      meta.append(` · ${overview.document_count} 份资料`)
      documents.replaceChildren(...overview.documents.slice(0, 4).map(document => documentRow(document, () =>
        this.dialog.show('资料详情', documentReader({ version, document })))))
    }).catch(error => {
      if (stale()) return
      docTotal.textContent = '—'
      pageTotal.textContent = '—'
      documents.replaceChildren(problem(error, () => {
        if (stale()) return
        const currentLibrary = this.library
        if (!currentLibrary || currentLibrary.library_id !== library.library_id) return
        const target = this.versions(currentLibrary).find(run => run.run_id === version)
        if (!target) return
        this.drawOverview(currentLibrary, target)
      }))
    })
    if (library.library_id === 'default') {
      wrap.append(button('并购历史演示样例 →', () => this.navigate('archives'), 'plain'))
    }
  }

  private appendEvaluationOverview(wrap: HTMLElement) {
    const summary = node('div')
    wrap.append(node('div', 'wkSection row', node('h2', '', '本库评测'),
      button('评测中心　›', () => this.navigate('evaluation'), 'plain')), summary)
    void readEvaluationSummary().then(pack => {
      if (!pack) return
      const number = new Intl.NumberFormat('zh-CN')
      const counts = `${number.format(pack.docs)} 份制度 · ${number.format(pack.questions)} 道题 · ${number.format(pack.points)} 个必要知识点`
      summary.append(node('div', 'wkCurrent',
        node('div', '', node('b', '', '银行制度 · 黄金数据集第二版'), node('small', '', counts)),
        button('查看评测集', () => this.navigate('evaluation', null, true), 'chip')))
    }).catch(() => { /* 目录读取失败时仍可从评测中心重试。 */ })
  }
}

const app = document.querySelector<HTMLElement>('#app')
if (!app) throw new Error('缺少知识库工作区装配节点。')
new Workspace(app)
