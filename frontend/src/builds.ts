import { actionKey, api, ApiError } from './api/client'
import type { Build, Library, PageLink, ResumePreview, Run, RunDetail as ContractRunDetail } from './api/contracts'
type RunDetail = ContractRunDetail & { readonly latest_run_id?: string | null }
import type { Doc } from './api/contracts'
import { openSourceAppend } from './source-append'
import { openSourceWithdrawal } from './source-withdrawal'
import { connectStream } from './api/stream'
import { BuildMaterials, checkListItem, issuePanel } from './build-materials'
import { BuildProgress, isBuildEvent, roleName } from './build-progress'
import './build-progress.css'
import { restartHeading, restartStagesKnown, restartSummary, resumeCounts, resumeHistory, runOverview } from './build-resume'
import { BuildTrace } from './build-trace'
import { BuildUpload } from './build-upload'
import { isBuildUsage, modelUsagePanel } from './build-usage'
import { button, dateTime, Dialog, icon, loading, node, problem } from './dom'
import { modelUnavailable, readModelRoute } from './model-route'
import { Pager } from './pager'
import { documentReader } from './reading'
import * as reading from './reading'
import { uncheckedLabel, uncheckedNotice, uncheckedRanges } from './unchecked'

export const runLabels: Record<Run['status'], string> = {
  queued: '已排队', running: '构建中', ready: '已发布', failed: '构建失败',
  incomplete: '构建不完整', cancelled: '已取消',
}

export const activeRun = (run: Run) => run.status === 'queued' || run.status === 'running'
const latestStatusShort: Record<Run['status'], string> = {
  queued: '已排队', running: '构建中', ready: '已发布', failed: '失败',
  incomplete: '不完整', cancelled: '已取消',
}
const segmentStatusShort: Record<Run['status'], string> = {
  queued: '本段排队', running: '本段运行', ready: '本段已发布', failed: '本段失败',
  incomplete: '本段不完整', cancelled: '本段已取消',
}
export const runBadgeTone = (run: Run) => (
  run.status === 'ready' ? 'ok' : ['failed', 'incomplete'].includes(run.status) ? 'bad' : ''
)
export const sameLibraryLatestRun = (run: Run, sameLibRuns: ReadonlyMap<string, Run>): Run | null => {
  if (!sameLibRuns.has(run.run_id)) return null
  const visited = new Set<string>([run.run_id])
  let current: Run | undefined = run
  let target: Run | null = null
  while (current?.latest_run_id) {
    const nextId = current.latest_run_id
    if (visited.has(nextId)) return null
    const next = sameLibRuns.get(nextId)
    if (!next) return null
    visited.add(nextId)
    target = next
    current = next
  }
  return target
}
export const resumedLatestLabel = (latest: Run) => {
  const base = activeRun(latest) && latest.cancel_requested ? '取消处理中' : latestStatusShort[latest.status]
  const phase = activeRun(latest) && latest.phase ? ` · ${latest.phase}` : ''
  return `已续接 · 最新${base}${phase}`
}
export const oldSegmentLabel = (run: Run) => (
  activeRun(run) && run.cancel_requested ? '本段取消中' : segmentStatusShort[run.status]
)
export const matchesRunFilter = (
  run: Run,
  number: number,
  query: string,
  statusFilter: string,
  sameLibRuns: ReadonlyMap<string, Run>,
  formattedCreatedAt: string,
) => {
  const latest = sameLibraryLatestRun(run, sameLibRuns)
  const effective = latest ?? run
  const statusOk = !statusFilter || (statusFilter === 'active'
    ? activeRun(effective)
    : statusFilter === effective.status || (statusFilter === 'failed' && effective.status === 'incomplete'))
  if (!statusOk) return false
  if (!query) return true
  const extra = latest
    ? `${resumedLatestLabel(latest)} ${runLabels[latest.status]} ${latest.phase ?? ''} ${latest.version_name ?? ''} ${oldSegmentLabel(run)}`
    : `${runLabels[run.status]} ${run.phase ?? ''}`
  const text = `第 ${number} 次构建 ${run.run_id} ${run.version_name ?? ''} ${run.created_at} ${formattedCreatedAt} ${extra}`
  return text.toLocaleLowerCase().includes(query)
}
export const runName = (run: Run) => run.version_name ?? `版本 ${run.run_id}`
export const runBadge = (run: Run) => node('span',
  `tag ${run.status === 'ready' ? 'ok' : ['failed', 'incomplete'].includes(run.status) ? 'bad' : ''}`,
  activeRun(run) && run.cancel_requested ? '取消处理中' : runLabels[run.status],
)

type BuildHost = {
  /** 当前库的全部任务，包括未发布的历史。 */
  runs: () => Run[]
  /** 全局任务列表，用于检查全局构建名额。 */
  allRuns: () => Run[]
  /** 当前工作空间的知识库，首页为空。 */
  library: () => Library | null
  /** 重新读取服务端任务列表。 */
  refresh: () => Promise<void>
  /** 更新某次任务摘要与左侧状态。 */
  update: (run: Run, libraryId?: string) => void
  /** 打开指定构建记录。 */
  showRun: (id: string) => void
  /** 切换到已经发布的版本。 */
  showVersion: (id: string) => void
  /** 返回本库的版本管理。 */
  showChanges: (id: string) => void
  showVersions: () => void
}

type RunView = {
  /** 此详情当前挂载的页面容器。 */
  target: HTMLElement
  /** 任务标题和主要操作。 */
  head: HTMLElement
  /** 按追溯档案是否可用放在进度前或追溯后的用量和计划。 */
  metrics: HTMLElement
  /** 随事件更新的加工过程展示。 */
  progress: BuildProgress
  /** 按真实档案浏览的批次、文档、节点和页面证据。 */
  trace: BuildTrace
  /** 构建报告区域。 */
  report: HTMLElement
  /** 本次构建的输入清单。 */
  materials: BuildMaterials
  /** 当前任务的同库预览，只随当前详情保留。 */
  resume?: { libraryId: string; preview?: ResumePreview; error?: unknown }
  /** 已经打开的续接弹窗，用于合并连续点击。 */
  resumeDialog?: HTMLElement
}

type RunListFilter = {
  /** 用户输入的任务编号、版本名或日期。 */
  query: string
  /** 未选时为全部构建状态。 */
  status: '' | 'active' | 'failed' | 'ready' | 'cancelled'
  /** 最早优先由用户开启，默认最新优先。 */
  oldest: boolean
  /** 本库构建记录翻页状态。 */
  pager: Pager
}

export class Builds {
  /** 当前页面公布的模型外发渠道与配置状态。 */
  private readonly model = readModelRoute()
  /** 本次浏览器页面已知的构建来源，仅内存保留。 */
  private inputs = new Map<string, Build>()
  /** 已读取的构建快照。 */
  private details = new Map<string, RunDetail>()
  /** 最近一次主动读取详情的失败，允许在现有快照中重试。 */
  private detailErrors = new Map<string, unknown>()
  /** 按任务记住本页内角色用量的展开状态。 */
  private usageExpanded = new Map<string, boolean>()
  /** 保留用户对各任务批次与完整时间线的开合选择。 */
  private eventExpanded = new Map<string, Map<string, boolean>>()
  /** 按构建保留输入资料列表的页码与每页份数。 */
  private materialPages = new Map<string, Pager>()
  /** 按库保存历史搜索、筛选与翻页位置。 */
  private runListFilters = new Map<string, RunListFilter>()
  /** 同一任务收到新事件时，保留现有阶段图和资料控件。 */
  private runView: RunView | undefined
  /** 已订阅任务对应的关闭方法。 */
  private streams = new Map<string, () => void>()
  /** 构建详情中展示的连接状态。 */
  private streamState = new Map<string, string>()
  /** 连接失效后由用户主动重读的任务。 */
  private blocked = new Set<string>()
  /** 构建详情的在途读取任务。 */
  private loadingRuns = new Set<string>()
  /** 在途读取结束后，仍需获取终态详情的任务。 */
  private terminalReloads = new Set<string>()
  /** 当前构建记录容器，离开时为空。 */
  private target: HTMLElement | null = null
  /** 正在显示的构建任务，列表状态下为空。 */
  private selected: string | null = null
  /** 构建取消请求尚未返回的任务。 */
  private stopping = new Set<string>()
  /** 正在发送的构建表单，用于限制重复提交。 */
  private readonly pendingWithdrawals = new Map<string, string>()
  private submitting = false
  /** 各库已发出且未收到回执的动作，查阅目标库的构建历史后才可再次尝试。 */
  private readonly uncertain = new Set<string>()
  /** 回执未确认时，按库和原任务保留确认前的后继编号。 */
  private readonly pendingResumes = new Map<string, string | null>()

  constructor(private readonly host: BuildHost, private readonly dialog: Dialog) {}

  mount(target: HTMLElement, id: string | null) {
    if (this.runView?.target !== target || this.runView?.progress.runId !== id) this.leaveRun()
    this.target = target
    this.selected = id
    this.render()
    if (id && !this.streams.has(id)) void this.load(id)
  }

  unmount() {
    this.leaveRun()
    this.target = null
  }

  refreshList() {
    if (this.target && (this.selected === null || this.details.get(this.selected)?.run.status === 'ready')) this.render()
  }

  upload(reuse?: string) {
    this.choose(reuse, undefined, true)
  }

  append() {
    const library = this.host.library()
    if (!library?.current_run_id || library.archived || !this.checkBuildSlot(library)) return
    const base = library.current_run_id
    const version = this.host.runs().find(run => run.run_id === base)
    openSourceAppend({
      library, base, versionLabel: version?.version_name ? `${version.version_name}（${base}）` : base,
      model: this.model, uncertain: this.uncertain.has(library.library_id),
      submit: (input, isOpen) => this.submitBuild(library, input, isOpen),
      showHistory: () => { if (this.host.library()?.library_id === library.library_id) this.mountList() },
    }, this.dialog)
  }

  withdraw(base: string, doc: Doc, count: number) {
    const library = this.host.library()
    if (!library || library.archived || library.current_run_id !== base) return
    const libraryId = library.library_id
    const inTarget = () => this.host.library()?.library_id === libraryId
    const version = this.host.runs().find(run => run.run_id === base)
    const scope = JSON.stringify([libraryId, base, doc.doc_id])
    openSourceWithdrawal({
      library, base, document: doc, total: count, destination: this.model.destination,
      versionLabel: version?.version_name ? `${version.version_name}（${base}）` : base,
      submit: async () => {
        if (this.submitting) throw new Error('已有构建请求正在提交，请等待结果。')
        const pending = this.pendingWithdrawals.get(scope)
        if (!pending && (!inTarget() || this.host.library()?.current_run_id !== base)) {
          throw new Error('当前版本已变化，请关闭弹窗并刷新后重新选择。')
        }
        const key = pending ?? actionKey()
        this.pendingWithdrawals.set(scope, key)
        this.submitting = true
        try {
          const receipt = await api.withdrawSource(libraryId, { base_run_id: base, doc_id: doc.doc_id, confirmed: true }, key)
          this.pendingWithdrawals.delete(scope)
          return receipt.run_id
        } catch (error) {
          if (!(error instanceof ApiError) || !error.receiptUncertain) this.pendingWithdrawals.delete(scope)
          if (error instanceof ApiError && (error.status === 409 || error.receiptUncertain)) void this.host.refresh()
          throw error
        } finally {
          this.submitting = false
        }
      },
      openTask: async (id, isOpen) => {
        const detail = await this.readDetail(id)
        this.host.update(detail.run, libraryId)
        if (isOpen() && inTarget()) {
          this.dialog.close()
          this.host.showRun(id)
        }
        else void this.load(id)
      },
    }, this.dialog)
  }

  private checkBuildSlot(library: Library) {
    if (this.submitting) return false
    const busy = this.host.allRuns().find(activeRun)
    if (!busy) return true
    if (library.run_ids.includes(busy.run_id)) this.host.showRun(busy.run_id)
    else this.dialog.show('已有构建正在运行', node('div', '',
      node('p', '', '另一知识库正在构建。完成或取消后可以再上传。'),
      button('查看构建进度', () => { this.dialog.close(); this.host.showRun(busy.run_id) }, 'primary')))
    return false
  }

  choose(reuse?: string, retry?: RunDetail, pickImmediately = false) {
    if (this.submitting) return
    const library = this.host.library()
    if (!library || library.archived) return
    const id = library.library_id
    const runs = this.host.runs().filter(run => library.run_ids.includes(run.run_id))
    if (!this.checkBuildSlot(library)) return
    if (retry?.run.operation === 'append') { this.append(); return }
    const blocked = new Set([...(library.candidate_run_ids ?? []), ...(library.discarded_run_ids ?? [])])
    const versions = runs.filter(run => run.status === 'ready' && !blocked.has(run.run_id))
      .sort((a, b) => Date.parse(a.finished_at ?? a.created_at) - Date.parse(b.finished_at ?? b.created_at)
        || (a.run_id < b.run_id ? -1 : a.run_id > b.run_id ? 1 : 0))
    const previous = retry && runs.some(run => run.run_id === retry.run.run_id)
      ? this.inputs.get(retry.run.run_id) : undefined
    const requested = previous ? previous.base_run_id : retry ? undefined : reuse ?? library.current_run_id
    if (requested && !versions.some(run => run.run_id === requested)) {
      this.dialog.show('无法读取基础版本', node('p', '', '请选择本库已发布的版本后重试。'))
      return
    }
    const inTarget = () => {
      const current = this.host.library()
      return current?.library_id === id && !current.archived
    }
    const upload = new BuildUpload({
      library, versions, base: requested ?? '', model: this.model,
      previous, original: retry && !previous ? retry.documents : undefined,
      uncertain: this.uncertain.has(id),
      showHistory: () => { if (inTarget()) this.mountList() },
      submit: (input, stillOpen) => this.submitBuild(library, input, stillOpen),
    }, this.dialog)
    upload.open(pickImmediately && reuse ? '添加文档' : '上传文档', pickImmediately)
  }

  private async submitBuild(library: Library, input: Build, stillOpen: () => boolean) {
    const id = library.library_id
    const inTarget = () => {
      const current = this.host.library()
      return current?.library_id === id && !current.archived
    }
    if (this.submitting || !inTarget()) throw new Error('工作空间已变化，请重新打开上传弹窗。')
    if (input.operation === 'append' && this.host.library()?.current_run_id !== input.base_run_id) {
      throw new Error('当前版本已变化，请刷新后重新选择。')
    }
    if (input.base_run_id && !this.host.runs().some(run =>
      run.run_id === input.base_run_id && run.status === 'ready')) {
      throw new Error('所选基础版本已不可用，请重新打开上传弹窗。')
    }
    this.submitting = true
    let response: Run
    try {
      response = await api.build(input, actionKey(), id)
    } catch (error) {
      if (error instanceof ApiError && error.receiptUncertain) this.uncertain.add(id)
      if (error instanceof ApiError && (error.status === 409 || error.receiptUncertain)) void this.host.refresh()
      throw error
    } finally {
      this.submitting = false
    }
    this.uncertain.delete(id)
    this.inputs.set(response.run_id, input)
    this.host.update(response, id)
    if (stillOpen() && inTarget()) {
      this.dialog.close()
      this.host.showRun(response.run_id)
    } else {
      // 弹窗已关闭或用户已离开该库，仍跟踪终态，不抢走当前页面。
      void this.load(response.run_id)
    }
  }

  private mountList() {
    this.host.showRun('')
  }

  private listRuns = new Map<string, Run>()
  private knownLibRuns = new Map<string, Set<string>>()
  private historyToken = 0
  private historySlot: HTMLElement | null = null
  private fullHistoryCache = new Map<string, { key: string, history: NonNullable<RunDetail['history']> }>()
  private fullHistoryInflight = new Map<string, { key: string, promise: Promise<RunDetail> }>()
  private chainMonitorInflight = new Set<string>()

  private resolveCachedLatestRun(cached: Run, allRuns: Run[]): Run | null {
    if (this.listRuns.has(cached.run_id)) return sameLibraryLatestRun(cached, this.listRuns)
    const knownLib = this.knownLibRuns.get(cached.run_id)
    const scoped = new Map((knownLib ? allRuns.filter(item => knownLib.has(item.run_id)) : allRuns)
      .map(item => [item.run_id, item]))
    return sameLibraryLatestRun(cached, scoped)
  }

  private async readDetail(id: string, quick = true) {
    const detail = await api.run(id, quick)
    if (detail.run.run_id !== id) throw new Error('收到的构建编号与当前任务不一致。')
    if (!Array.isArray(detail.events) || detail.events.length !== detail.last_seq
      || !detail.events.every((event, index) => isBuildEvent(event) && event.run_id === id && event.seq === index + 1)) {
      throw new Error('构建快照的事件不完整或归属不一致。')
    }
    return detail
  }

  private async load(id: string, terminal = false) {
    if (this.loadingRuns.has(id)) {
      if (terminal) this.terminalReloads.add(id)
      return
    }
    this.loadingRuns.add(id)
    try {
      const detail = await this.readDetail(id)
      if (this.terminalReloads.has(id)) return
      const known = this.details.get(id)
      if (known && !activeRun(known.run) && (known.last_seq > detail.last_seq || activeRun(detail.run))) {
        throw new Error('读取的终态详情较旧，请重试。')
      }
      // 主动读取时在途的快照可能早于已经显示的事件。
      if (known && known.last_seq > detail.last_seq) return
      this.details.set(id, detail)
      this.detailErrors.delete(id)
      if (!activeRun(detail.run)) {
        this.streams.get(id)?.()
        this.streams.delete(id)
      }
      if (!this.streams.has(id)) {
        this.blocked.delete(id)
        this.streamState.delete(id)
      }
      this.host.update(detail.run)
      this.renderIf(id)
      if (activeRun(detail.run) && !this.streams.has(id)) this.watch(id, detail.last_seq)
    } catch (error) {
      if (!this.terminalReloads.has(id)) {
        this.detailErrors.set(id, error)
        if (error instanceof ApiError && error.status === 409 && error.problem?.code === 'STATE_CHANGED') {
          this.details.delete(id)
          if (this.target && this.selected === id) void this.host.refresh()
        }
        this.renderIf(id)
      }
    } finally {
      this.loadingRuns.delete(id)
      if (this.terminalReloads.delete(id)) await this.load(id)
    }
  }

  private watch(id: string, after: number) {
    const stop = connectStream(after, {
      url: seq => api.runEvents(id, seq),
      receive: ({ sequence, data }, cursor) => {
        const detail = this.details.get(id)
        if (!detail || sequence <= cursor || (typeof data === 'object' && data && 'run_id' in data && data.run_id !== id)) return 'ignore'
        if (sequence !== cursor + 1) return 'recover'
        // 主动刷新可能已读到更高序号，后到的旧事件只推进订阅游标。
        if (sequence <= detail.last_seq) return 'advance'
        if (!isBuildEvent(data)) return 'recover'
        const event = data
        detail.events.push(event)
        detail.last_seq = sequence
        detail.run = { ...detail.run, status: event.status, phase: event.phase,
          cancel_requested: event.status === 'cancelled'
            || ((event.status === 'queued' || event.status === 'running') && detail.run.cancel_requested) }
        if (isBuildUsage(event.usage)) detail.usage = event.usage
        if (!activeRun(detail.run)) {
          this.streams.delete(id)
          this.streamState.delete(id)
          this.host.update(detail.run)
          this.renderIf(id)
          void this.load(id, true)
          return 'finish'
        }
        this.renderIf(id)
        if (!detail.plan && event.agent) void this.refreshPlan(id)
        this.host.update(detail.run)
        return 'advance'
      },
      snapshot: async (cursor, rejected) => {
        const detail = await this.readDetail(id)
        // 如果另一条读取路径先确认终态，已关闭连接的恢复结果不能覆盖它。
        if (this.streams.get(id) !== stop) return null
        const known = this.details.get(id)
        // 普通断线不回退。服务端拒绝订阅时，允许按权威详情复位越界游标。
        if (!rejected && detail.last_seq < Math.max(cursor, known?.last_seq ?? 0)) {
          throw new Error('恢复时读到的构建详情较旧，正在等待最新状态。')
        }
        this.details.set(id, detail)
        this.detailErrors.delete(id)
        this.host.update(detail.run)
        if (activeRun(detail.run)) {
          this.renderIf(id)
          return detail.last_seq
        }
        this.streams.delete(id)
        this.streamState.delete(id)
        this.renderIf(id)
        return null
      },
      status: state => {
        if (state === 'blocked') {
          this.streams.delete(id)
          this.blocked.add(id)
        }
        this.streamState.set(id, state === 'recovering' ? '正在恢复构建连接…'
          : state === 'unverified' ? '构建状态待核实，正在尝试重连。'
            : state === 'blocked' ? '构建连接已关闭。请重新读取任务状态。' : '')
        this.renderIf(id)
      },
    })
    this.streams.set(id, stop)
  }

  /** 事件不携带计划正文，首次显示角色活动时只补读计划。 */
  private plansLoading = new Set<string>()

  private async refreshPlan(id: string) {
    if (this.plansLoading.has(id)) return
    this.plansLoading.add(id)
    try {
      const received = await this.readDetail(id)
      const current = this.details.get(id)
      if (current && received.run.run_id === id && received.plan) {
        current.plan = received.plan
        this.renderIf(id)
      }
    } catch {
      // 流仍可继续。终态刷新将再次读取计划和报告。
    } finally {
      this.plansLoading.delete(id)
    }
  }

  private inResumeView(view: RunView, libraryId: string) {
    const library = this.host.library()
    return this.runView === view && library?.library_id === libraryId && !library.archived &&
      library.run_ids.includes(view.progress.runId)
  }

  private async readResumePreview(source: string, libraryId: string) {
    const preview = await api.resumePreview(source, libraryId)
    const redirect = preview?.mode === 'unavailable' && preview.eligible === false && preview.preview_digest === null
    if (!preview || typeof preview.resume_run_id !== 'string' || !preview.resume_run_id ||
      (preview.resume_run_id !== source && !redirect) ||
      !['extractor', 'resolver', 'resolver_restart', 'unavailable'].includes(preview.mode) ||
      !Array.isArray(preview.reasons) ||
      (preview.mode === 'extractor' && (preview.preview_digest !== null || preview.planning_required !== undefined) &&
        (preview.resume_stage !== 'extractor' || typeof preview.planning_required !== 'boolean' ||
         !preview.preview_digest || preview.delivery_status !== 'confirmed')) ||
      (preview.mode === 'resolver_restart' && !restartStagesKnown(preview))) {
      throw new Error('无法核实当前任务的续接预览。')
    }
    return preview
  }

  private resumeAction(view: RunView, library: Library) {
    const source = view.progress.runId
    const libraryId = library.library_id
    if (view.resume?.libraryId !== libraryId) {
      const state = { libraryId }
      view.resume = state
      void this.readResumePreview(source, libraryId).then(
        preview => Object.assign(state, { preview }),
        error => Object.assign(state, { error }),
      ).then(() => {
        if (this.inResumeView(view, libraryId)) this.renderIf(source)
      })
    }
    const { preview, error } = view.resume
    const pending = this.pendingResumes.has(JSON.stringify([libraryId, source]))
    const label = pending ? '查回受理结果'
      : error ? '重新核对续接条件'
      : !preview ? '正在核对续接条件…'
      : !preview.eligible ? '查看续接条件'
      : preview.mode === 'extractor' ? (preview.planning_required ? '从规划续接' : '继续提取')
      : preview.mode === 'resolver_restart' ? restartHeading(preview)
      : preview.successor_run_id ? '重新预览' : '从集中解疑续接'
    const action = button(label, () => this.resume(view, libraryId), 'primary')
    action.disabled = !pending && !preview && !error
    return action
  }

  private relatedRun(view: RunView, libraryId: string, id: string, label: string, beforeOpen?: () => void) {
    return button(label, async () => {
      if (!this.inResumeView(view, libraryId)) return
      if (!this.host.library()?.run_ids.includes(id)) await this.host.refresh()
      if (this.inResumeView(view, libraryId) && this.host.library()?.run_ids.includes(id)) {
        beforeOpen?.()
        this.host.showRun(id)
      }
    }, 'link')
  }

  private resume(view: RunView, libraryId: string) {
    if (!this.inResumeView(view, libraryId)) return
    const source = view.progress.runId
    const scope = JSON.stringify([libraryId, source])
    const isOpen = (panel: HTMLElement) => panel.isConnected &&
      (this.dialog.element?.open ?? true) && (this.dialog.body?.contains(panel) ?? true)
    if (view.resumeDialog && isOpen(view.resumeDialog)) return
    const panel = node('div')
    view.resumeDialog = panel
    const current = () => this.inResumeView(view, libraryId) && isOpen(panel)
    const close = button('取消', () => this.dialog.close())
    const actions = (...controls: HTMLElement[]) => node('div', 'row end', close, ...controls)
    let reading = false
    const read = async () => {
      if (reading || !current()) return
      reading = true
      panel.replaceChildren(loading('正在读取同库续接记录…'), actions())
      try {
        const preview = await this.readResumePreview(source, libraryId)
        if (!current()) return
        view.resume = { libraryId, preview }
        this.renderIf(source)
        if (this.pendingResumes.has(scope)) {
          const successor = preview.successor_run_id
          if (successor && successor !== this.pendingResumes.get(scope)) {
            await this.host.refresh()
            if (this.host.library()?.run_ids.includes(successor) && current()) {
              this.pendingResumes.delete(scope)
              this.renderIf(source)
              panel.replaceChildren(node('p', 'notice', `原任务已有登记的最新后继 #${successor}。`),
                actions(this.relatedRun(view, libraryId, successor, `查看最新后继任务 #${successor}`,
                  () => { if (current()) this.dialog.close() })))
              return
            }
          }
          if (current()) panel.replaceChildren(node('p', 'notice', '受理结果仍待核实。可再次查回同库受理记录。'),
            actions(button('查回受理结果', read, 'primary')))
          return
        }
        const restart = preview.mode === 'resolver_restart'
        const resolver = preview.mode === 'resolver' || restart
        const heading = restart ? restartHeading(preview)
          : resolver ? '从集中解疑续接' : preview.mode === 'extractor' ? (preview.planning_required ? '从规划续接' : '继续提取') : '续接条件'
        const origin = preview.resume_run_id
        const sourceDescription = restart || origin !== source ? `原提取汇合任务 #${origin}` : `原任务 #${source}`
        const reasons = preview.reasons.length ? node('ul', '', ...preview.reasons.map(reason => node('li', '', reason))) : null
        const successor = preview.successor_run_id
        const closeOnNavigate = () => { if (current()) this.dialog.close() }
        const links: HTMLElement[] = []
        if (successor && successor !== source) links.push(this.relatedRun(view, libraryId, successor,
          `查看已受理的后继任务 #${successor}`, closeOnNavigate))
        if (origin !== source) links.push(this.relatedRun(view, libraryId, origin,
          `查看原提取汇合任务 #${origin}`, closeOnNavigate))
        const local = restart && preview.local_publish === true
        const rawExtra: unknown = preview.extra_rounds
        const extraArray = Array.isArray(rawExtra) ? rawExtra : null
        const extraValidItems = extraArray !== null &&
          extraArray.every(item => typeof item === 'string' && item.trim().length > 0) &&
          new Set(extraArray).size === extraArray.length
        const extraRounds: string[] = extraArray && extraValidItems ? [...extraArray] : []
        const extraInvalid = rawExtra !== undefined && (
          extraArray === null ||
          !extraValidItems ||
          (extraRounds.length > 0 && (
            typeof preview.preview_digest !== 'string' || !preview.preview_digest.trim() ||
            !(resolver || preview.mode === 'extractor') ||
            local || preview.local_publish === true
          ))
        )
        if (!preview.eligible || preview.mode === 'unavailable' ||
          (resolver && (preview.resume_stage !== 'resolver' || !preview.preview_digest)) ||
          (restart && preview.delivery_status !== 'confirmed') ||
          extraInvalid) {
          panel.replaceChildren(node('h3', '', heading), node('p', '', sourceDescription),
            node('p', 'notice', '当前无法确认续接。'), ...(restart ? [restartSummary(preview)] : []),
            ...(reasons ? [reasons] : []), actions(...links, button('重新预览', read, 'chip')))
          return
        }
        const confirmedMode = preview.mode
        const confirmedStage = preview.resume_stage
        const confirmedDigest = preview.preview_digest
        const consentCheck = extraRounds.length ? node('input') : null
        const confirm = button(local ? '确认本机复核并登记' : `确认外发并${heading}`, async () => {
          if (!current() || this.submitting || confirm.disabled) return
          if (extraRounds.length && !consentCheck?.checked) {
            confirm.disabled = true
            return
          }
          if (!this.model.ready || this.uncertain.has(libraryId) || this.host.allRuns().some(activeRun)) {
            feedback.textContent = '请先核对模型连接与当前构建状态。'
            return
          }
          this.submitting = true
          confirm.disabled = true
          if (consentCheck) consentCheck.disabled = true
          feedback.replaceChildren(loading('正在等待读取受理回执…'))
          const input: Build = { confirmed: true, resume_run_id: source }
          if ((resolver || confirmedMode === 'extractor') && confirmedDigest) {
            input.resume_stage = confirmedStage
            input.preview_digest = confirmedDigest
          }
          if (extraRounds.length) input.extra_rounds = [...extraRounds]
          try {
            const run = await api.build(input, actionKey(), libraryId)
            this.host.update(run, libraryId)
            if (current()) {
              this.dialog.close()
              this.host.showRun(run.run_id)
            } else void this.load(run.run_id)
          } catch (error) {
            if (error instanceof ApiError && error.receiptUncertain) {
              this.pendingResumes.set(scope, successor)
              if (current()) void read()
            } else if (current()) {
              const changed = error instanceof ApiError && error.status === 409
              feedback.replaceChildren(problem(error),
                ...(changed ? [node('p', '', '续接状态已变化，请重新预览并核对后继任务。')] : []),
                button('重新预览', read, 'chip'))
            }
          } finally {
            this.submitting = false
            if (this.inResumeView(view, libraryId)) this.renderIf(source)
          }
        }, 'primary')
        const syncConfirm = () => {
          confirm.disabled = this.submitting || !this.model.ready || Boolean(consentCheck && !consentCheck.checked)
        }
        const consent = consentCheck ? node('label', 'extra-rounds-box', consentCheck,
          `我同意为这 ${extraRounds.length} 个未完成请求各额外发送一次，可能重复计费`) : null
        if (consentCheck) {
          consentCheck.className = 'extra-rounds-consent'
          consentCheck.type = 'checkbox'
          consentCheck.checked = false
          consentCheck.onchange = syncConfirm
          consentCheck.addEventListener?.('change', syncConfirm)
        }
        const feedback = node('div')
        syncConfirm()
        if (!this.model.ready) feedback.textContent = modelUnavailable
        panel.replaceChildren(node('h3', '', heading), node('p', '', `${this.host.library()?.name} · ${sourceDescription}`),
          ...(restart ? [restartSummary(preview)] : resolver ? [resumeCounts(preview),
            node('p', '', '沿用已完成的提取批次。本次继续未完成的解疑，查完后按原计划核查。旧任务保留，未交付的改动已隔离。')]
            : [node('p', '', preview.planning_required
              ? '原任务保留。先请求生成计划，再按已核实的分批提取、解疑、核查和整理。'
              : '原任务保留。在本库新建任务，沿用原资料，只补提未完成批次，再统一解疑、核查全部批次和整理。')]),
          node('p', '', local ? '仅在本机处理。核对失败时停止，不自动改为外发。'
            : `确认后将向${this.model.destination}发送建库所需内容并产生新的用量。核对失败时停止。`),
          ...(reasons ? [reasons] : []), ...links, ...(consent ? [consent] : []), feedback, actions(confirm))
      } catch (error) {
        if (current()) panel.replaceChildren(problem(error), actions(button('重新读取', read, 'chip')))
      } finally { reading = false }
    }
    this.dialog.show('核对构建续接', panel)
    void read()
  }

  private cancel(detail: RunDetail) {
    const id = detail.run.run_id
    if (this.stopping.has(id) || detail.run.cancel_requested) return
    const feedback = node('div')
    const control = button('确认取消', async () => {
      this.stopping.add(id)
      control.disabled = true
      this.renderIf(id)
      try {
        const current = await api.cancel(id, actionKey())
        const known = this.details.get(id)
        if (known && activeRun(known.run) && current.cancel_requested) {
          // 取消回执没有事件序号，只合并取消标记。阶段及终态由事件或新快照刷新。
          known.run = { ...known.run, cancel_requested: true }
          this.host.update(known.run)
        }
        if (feedback.isConnected) this.dialog.close()
        await this.load(id)
      } catch (error) {
        await this.load(id)
        feedback.replaceChildren(problem(error))
      } finally {
        this.stopping.delete(id)
        this.renderIf(id)
      }
    }, 'danger')
    this.dialog.show('取消构建', node('div', '', node('p', '', '任务将在下一处安全边界停止。'),
      feedback, node('div', 'row end', button('返回', () => this.dialog.close()), control)))
  }

  private renderIf(id: string) {
    if (this.selected === id) this.render()
  }

  private back() {
    const back = button('返回构建记录', () => this.mountList(), 'link')
    back.prepend('← ')
    return back
  }

  private runViewToken = 0
  private navDispose: (() => void) | null = null
  private tocNav: HTMLElement | null = null
  private tocProgress: HTMLElement | null = null
  private tocButtons = new Map<string, HTMLButtonElement>()
  private sectionNodes = new Map<string, HTMLElement>()
  private latestBanner: HTMLElement | null = null
  private overviewSlot: HTMLElement | null = null
  private activeActions: HTMLElement | null = null
  private headRow: HTMLElement | null = null
  private headTitle: HTMLElement | null = null
  private headUnchecked: HTMLElement | null = null
  private headFailureBox: HTMLElement | null = null
  private headFailureTitle: HTMLElement | null = null
  private headSyncKey = ''
  private fullHistoryInflightKeys = new WeakMap<object, string>()
  private chainTimerStop: (() => void) | null = null
  private chainTimerKey = ''
  private chainDetails = new Map<string, RunDetail>()
  private chainLastKnown = new Map<string, RunDetail>()
  private chainPolledSelf = new Map<string, RunDetail>()
  private chainInflight = new Set<string>()
  private chainLastFetch = new Map<string, number>()

  private isRunActive(status: string) {
    return !['ready', 'failed', 'cancelled', 'incomplete'].includes(status)
  }

  private statusLabel(status: string | null | undefined) {
    if (!status) return '未知状态'
    return Object.hasOwn(runLabels, status) ? runLabels[status as Run['status']] : '未知状态'
  }

  private collectUnseenSuccessors(currentId: string, detail: RunDetail, knownIds: Set<string>): string[] {
    const unseen: string[] = []
    const segments = detail.history?.segments ?? []
    const currentIdx = segments.findIndex(seg => seg.run_id === currentId)
    const tail = currentIdx >= 0 ? segments.slice(currentIdx + 1) : segments
    for (const seg of tail) {
      if (seg.run_id && seg.run_id !== currentId && !knownIds.has(seg.run_id)) unseen.push(seg.run_id)
    }
    const direct = detail.successor_run_id ?? null
    if (direct && direct !== currentId && !knownIds.has(direct)) unseen.push(direct)
    return unseen
  }

  private async refreshLibraryIfUnseen(
    id: string,
    currentId: string,
    detail: RunDetail,
    library: Library,
    token: number,
  ): Promise<Library | null> {
    const live = this.host.library()
    if (live && live.library_id !== library.library_id) return null
    const baseLibrary = live ?? library
    const knownIds = this.sameLibraryIds(baseLibrary)
    if (this.collectUnseenSuccessors(currentId, detail, knownIds).length === 0) return baseLibrary
    await this.host.refresh()
    if (token !== this.runViewToken || this.selected !== id || !this.target) return null
    const refreshed = this.host.library()
    if (!refreshed || refreshed.library_id !== library.library_id) return null
    return refreshed
  }

  private sameLibraryIds(library: Library | null | undefined) {
    const ids = new Set<string>()
    for (const runId of library?.run_ids ?? []) ids.add(runId)
    for (const item of this.host.runs?.() ?? []) ids.add(item.run_id)
    return ids
  }

  private resolveLatestChainRunId(
    id: string,
    detail: RunDetail,
    library: Library | null | undefined,
    previewSuccessor?: string | null,
  ): string | null {
    return this.resolveLatestChainRunIdWithLib(id, detail, library ?? undefined, previewSuccessor ?? null)
  }

  private resolveLatestChainRunIdWithLib(
    id: string,
    detail: RunDetail,
    library: Library | undefined,
    previewSuccessor?: string | null,
  ): string | null {
    const sameLib = this.sameLibraryIds(library)
    if (!library || !sameLib.has(id)) return null
    for (const runId of sameLib) this.knownLibRuns.set(runId, sameLib)
    const polledRaw: unknown = (this as unknown as { chainPolledSelf?: unknown }).chainPolledSelf
    const polledEntry = polledRaw instanceof Map
      ? polledRaw.get(id)
      : polledRaw && typeof polledRaw === 'object' && (polledRaw as { run?: { run_id?: string } }).run?.run_id === id
        ? polledRaw
        : undefined
    const polledSelf = (
      polledEntry && typeof polledEntry === 'object' && 'detail' in polledEntry && !('run' in polledEntry)
        ? (polledEntry as { detail?: RunDetail }).detail
        : polledEntry
    ) as RunDetail | undefined
    const selfDetail = polledSelf
      && (typeof polledSelf.last_seq !== 'number' || typeof detail.last_seq !== 'number' || polledSelf.last_seq >= detail.last_seq)
      ? polledSelf
      : detail
    const selfRec = selfDetail as unknown as { successor_run_id?: string | null }
    const selfRunRec = selfDetail.run as unknown as { successor_run_id?: string | null } | undefined
    const selfHistoryRec = selfDetail.history as unknown as { successor_run_id?: string | null, latest_run_id?: string | null, gaps?: string[] | null } | null | undefined
    const selfExplicitSuccessor = [
      selfDetail.latest_run_id,
      selfDetail.run?.latest_run_id,
      selfRec.successor_run_id,
      selfRunRec?.successor_run_id,
      selfHistoryRec?.successor_run_id,
      selfHistoryRec?.latest_run_id,
    ].find((c): c is string => Boolean(c && c !== id && sameLib.has(c)))
    const selfGaps = selfHistoryRec?.gaps
    if (
      selfDetail.history_pending
      && !selfExplicitSuccessor
      && Array.isArray(selfGaps)
      && selfGaps.includes('最新续接段待核实')
    ) {
      return null
    }
    const listRuns = this.host.runs?.() ?? []
    const listRun = listRuns.find(item => item.run_id === id)
    const detailLatest = [detail.latest_run_id, detail.run.latest_run_id]
      .find((c): c is string => Boolean(c && c !== id && sameLib.has(c)))
    const listLatest = listRun?.latest_run_id && listRun.latest_run_id !== id && sameLib.has(listRun.latest_run_id)
      ? listRun.latest_run_id : undefined
    const authoritative = detailLatest ?? (detail.history_pending ? listLatest : undefined)
    if (!previewSuccessor && authoritative) {
      let tip = authoritative
      const visited = new Set<string>([id, tip])
      const byId = new Map(listRuns.filter(item => sameLib.has(item.run_id)).map(item => [item.run_id, item]))
      while (true) {
        const d = this.chainDetails.get(tip)
        const r = byId.get(tip)
        const next = [d?.latest_run_id, d?.run.latest_run_id, d?.successor_run_id, r?.latest_run_id]
          .find((c): c is string => Boolean(c && sameLib.has(c) && !visited.has(c)))
        if (!next) break
        visited.add(next)
        tip = next
      }
      return tip
    }
    const fallbackLatest = detailLatest ?? listLatest
    if (!previewSuccessor && fallbackLatest) previewSuccessor = fallbackLatest
    const pickFromDetail = (currentId: string, d: RunDetail, extraSuccessor?: string | null): string | null => {
      const directLatest = [d.latest_run_id, d.run.latest_run_id]
        .find((c): c is string => Boolean(c && c !== currentId && sameLib.has(c)))
      if (!extraSuccessor && directLatest) extraSuccessor = directLatest
      let picked: string | null = null
      const segments = d.history?.segments ?? []
      const currentIdx = segments.findIndex(seg => seg.run_id === currentId)
      const tail = currentIdx >= 0 ? segments.slice(currentIdx + 1) : segments
      for (const seg of tail) {
        if (seg.run_id && seg.run_id !== currentId && sameLib.has(seg.run_id)) picked = seg.run_id
      }
      const direct = extraSuccessor ?? d.successor_run_id ?? null
      if (direct && direct !== currentId && sameLib.has(direct)) {
        if (!picked || !segments.some(seg => seg.run_id === direct)) picked = direct
      }
      return picked
    }
    const polled = this.chainPolledSelf.get(id)
    let latest = (polled ? pickFromDetail(id, polled, previewSuccessor) : null) ?? pickFromDetail(id, detail, previewSuccessor)
    if (!latest) return null
    const visited = new Set<string>([id, latest])
    while (true) {
      const nextDetail = this.chainDetails.get(latest)
      if (!nextDetail) break
      const further = pickFromDetail(latest, nextDetail, null)
      if (!further || visited.has(further)) break
      visited.add(further)
      latest = further
    }
    return latest
  }

  private disableOldSegmentResume(actions?: HTMLElement | null) {
    const targets = new Set<HTMLElement>()
    if (this.activeActions) targets.add(this.activeActions)
    if (actions) targets.add(actions)
    for (const target of targets) {
      const raw = target.children ?? target.childNodes ?? []
      for (const child of Array.from(raw as ArrayLike<Node>)) {
        const el = child as HTMLElement
        if (typeof el.tagName !== 'string' || el.tagName.toUpperCase() !== 'BUTTON') continue
        const text = el.textContent ?? ''
        if (!/续接|续跑|继续/.test(text)) continue
        const btn = el as HTMLButtonElement
        btn.disabled = true
        btn.setAttribute?.('aria-disabled', 'true')
        btn.title = '已有后继任务，禁止旧段重复续接'
      }
    }
  }

  private buildHeadBadge(id: string, detail: RunDetail, latestId: string | null): { badge: HTMLElement; key: string } {
    if (!latestId) {
      return { badge: runBadge(detail.run), key: `self:${detail.run.status}` }
    }
    const latestRun = this.latestKnownRun(id, latestId)
    if (latestRun) {
      const tone = runBadgeTone(latestRun)
      const label = resumedLatestLabel(latestRun)
      return {
        badge: node('span', `tag build-resumed-latest ${tone}`.trim(), label),
        key: `latest:${latestId}:${latestRun.status}:${tone}:${label}`,
      }
    }
    const latestStatus = this.latestKnownStatus(id, detail, latestId)
    const tone = latestStatus === 'ready' ? 'ok' : latestStatus === 'failed' || latestStatus === 'incomplete' ? 'bad' : ''
    const label = `已续接 · 最新${this.statusLabel(latestStatus)}`
    return {
      badge: node('span', `tag build-resumed-latest ${tone}`.trim(), label),
      key: `status:${latestId}:${latestStatus}:${tone}:${label}`,
    }
  }

  private syncRunHeader(id: string, detail: RunDetail, latestId: string | null) {
    if (this.selected !== id) return
    const run = detail.run
    const { badge, key: badgeKey } = this.buildHeadBadge(id, detail, latestId)
    const phase = ['failed', 'incomplete'].includes(run.status) && detail.events.length
      ? ([...detail.events].reverse().find(event => event.phase)?.phase ?? '')
      : ''
    const nextKey = `${id}|${run.status}|${latestId ?? ''}|${badgeKey}|${phase}`
    if (this.headSyncKey === nextKey) return
    this.headSyncKey = nextKey
    if (this.headRow && this.headTitle) {
      const items: HTMLElement[] = [this.headTitle, badge]
      if (latestId) items.push(node('small', 'muted build-old-status', oldSegmentLabel(run)))
      if (this.headUnchecked) items.push(this.headUnchecked)
      if (typeof this.headRow.replaceChildren === 'function') {
        this.headRow.replaceChildren(...items)
      } else {
        ;(this.headRow as unknown as { children: HTMLElement[] }).children = items
      }
    }
    if (this.headFailureBox && this.headFailureTitle && ['failed', 'incomplete'].includes(run.status)) {
      this.headFailureBox.className = latestId ? 'notice muted build-old-failure' : 'notice error'
      this.headFailureTitle.textContent = latestId
        ? (phase ? `历史分段记录 · ${oldSegmentLabel(run)} · ${phase}` : `历史分段记录 · ${oldSegmentLabel(run)}`)
        : (phase ? `最后记录阶段 · ${phase}` : '构建未发布')
    }
  }

  private scrollContainer(el: HTMLElement | null): HTMLElement | null {
    if (!el) return null
    if (typeof el.closest === 'function') {
      const found = el.closest('.content') as HTMLElement | null
      if (found) return found
    }
    let cur = el.parentElement ?? null
    while (cur) {
      const cls = cur.className
      if (typeof cls === 'string' && cls.split(/\s+/).includes('content')) return cur
      cur = cur.parentElement ?? null
    }
    return null
  }

  private createRunToc(target: HTMLElement) {
    this.tocButtons.clear()
    const items = [
      ['overview', '概览'],
      ['usage', '模型用量'],
      ['plan', '构建计划'],
      ['progress', '文档加工'],
      ['report', '报告'],
      ['trace', '全程追溯'],
      ['materials', '资料'],
    ] as const
    const links = node('div', 'build-toc-links')
    for (const [key, label] of items) {
      const btn = button(label, () => this.scrollToSection(target, key), 'build-toc-btn')
      this.tocButtons.set(key, btn)
      links.append(btn)
    }
    const progress = node('span', 'build-toc-progress', '当前进度：读取中')
    this.tocProgress = progress
    const topBtn = button('回顶部', () => this.scrollToTop(target), 'chip build-toc-top')
    const toc = node('nav', 'build-run-toc', links, node('div', 'build-toc-meta', progress, topBtn))
    toc.setAttribute?.('aria-label', '构建详情目录')
    this.tocNav = toc
    this.setActiveSection('overview')
    return toc
  }

  private setActiveSection(activeKey: string) {
    for (const [key, btn] of this.tocButtons) {
      const active = key === activeKey
      btn.className = active ? 'build-toc-btn is-active' : 'build-toc-btn'
      if (active) btn.setAttribute?.('aria-current', 'true')
      else btn.removeAttribute?.('aria-current')
    }
  }

  private scrollToSection(target: HTMLElement, key: string) {
    const sec = this.sectionNodes.get(key)
    if (!sec) return
    this.setActiveSection(key)
    const scroller = this.scrollContainer(target)
    const offset = (this.tocNav?.offsetHeight || 56) + 12
    if (scroller && typeof scroller.getBoundingClientRect === 'function' && typeof sec.getBoundingClientRect === 'function') {
      const top = Math.max(0, scroller.scrollTop + sec.getBoundingClientRect().top - scroller.getBoundingClientRect().top - offset)
      if (typeof scroller.scrollTo === 'function') scroller.scrollTo({ top, behavior: 'smooth' })
      else scroller.scrollTop = top
      return
    }
    if (typeof sec.scrollIntoView === 'function') sec.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  private scrollToTop(target: HTMLElement) {
    this.setActiveSection('overview')
    const scroller = this.scrollContainer(target)
    if (scroller) {
      if (typeof scroller.scrollTo === 'function') scroller.scrollTo({ top: 0, behavior: 'smooth' })
      else scroller.scrollTop = 0
      return
    }
    const win = globalThis.window
    if (win && typeof win.scrollTo === 'function') win.scrollTo({ top: 0, behavior: 'smooth' })
  }

  private bindRunScroll(target: HTMLElement, toc: HTMLElement) {
    const scroller = this.scrollContainer(target)
    if (!scroller || typeof scroller.addEventListener !== 'function') return
    const order = ['overview', 'usage', 'plan', 'progress', 'report', 'trace', 'materials'] as const
    const updateActive = () => {
      if (typeof scroller.getBoundingClientRect !== 'function') return
      const baseTop = scroller.getBoundingClientRect().top
      const offset = (toc.offsetHeight || 56) + 20
      let current: string = 'overview'
      for (const key of order) {
        const el = this.sectionNodes.get(key)
        if (!el || el.hidden || typeof el.getBoundingClientRect !== 'function') continue
        if (el.getBoundingClientRect().top - baseTop <= offset) current = key
      }
      this.setActiveSection(current)
    }
    let rafStop: (() => void) | null = null
    const win = globalThis.window
    const onScroll = () => {
      if (rafStop) return
      if (win && typeof win.requestAnimationFrame === 'function') {
        const handle = win.requestAnimationFrame(() => {
          rafStop = null
          updateActive()
        })
        rafStop = () => {
          if (typeof win.cancelAnimationFrame === 'function') win.cancelAnimationFrame(handle)
        }
      } else {
        updateActive()
      }
    }
    scroller.addEventListener('scroll', onScroll, { passive: true })
    this.navDispose = () => {
      rafStop?.()
      rafStop = null
      if (typeof scroller.removeEventListener === 'function') scroller.removeEventListener('scroll', onScroll)
    }
  }

  private latestKnownRun(id: string, latestId: string): Run | undefined {
    const confirmed = this.chainDetails.get(latestId)
    if (confirmed) return confirmed.run
    const fromHost = (this.host.runs?.() ?? []).find(item => item.run_id === latestId)
    if (fromHost) return fromHost
    const lastKnown = this.chainLastKnown.get(id)
    return lastKnown?.run.run_id === latestId ? lastKnown.run : undefined
  }

  private latestKnownStatus(id: string, detail: RunDetail, latestId: string): string | null {
    const run = this.latestKnownRun(id, latestId)
    if (run) return run.status
    const source = this.chainPolledSelf.get(id) ?? detail
    const seg = source.history?.segments.find(item => item.run_id === latestId)
    return seg?.status ?? null
  }

  private renderLatestBanner(
    id: string,
    detail: RunDetail,
    library: Library | null | undefined,
    latestId: string | null,
    openRelated: ((related: string, label: string) => HTMLElement) | null,
  ) {
    this.renderLatestBannerWithLib(id, detail, library ?? undefined, latestId, openRelated)
  }

  private renderLatestBannerWithLib(
    id: string,
    detail: RunDetail,
    library: Library | undefined,
    latestId: string | null,
    openRelated: ((related: string, label: string) => HTMLElement) | null,
  ) {
    const slot = this.latestBanner
    if (!slot) return
    if (!latestId || !library || !openRelated) {
      slot.hidden = true
      slot.replaceChildren()
      return
    }
    const activeEl = globalThis.document?.activeElement as HTMLElement | null
    const hadFocus = Boolean(activeEl && typeof slot.contains === 'function' && slot.contains(activeEl))
    const confirmedDetail = this.chainDetails.get(latestId)
    const run = this.latestKnownRun(id, latestId)
    const status = this.latestKnownStatus(id, detail, latestId)
    const phase = confirmedDetail?.run.phase
      ?? [...(confirmedDetail?.events ?? [])].reverse().find(ev => ev.phase)?.phase
      ?? run?.phase
      ?? null
    const updatedAt = confirmedDetail?.run.finished_at
      ?? confirmedDetail?.events.at(-1)?.at
      ?? confirmedDetail?.run.created_at
      ?? run?.finished_at
      ?? run?.created_at
      ?? null
    const metaParts = [
      this.progressPhaseText(status, this.statusLabel(status), phase, 'meta'),
      updatedAt ? `更新：${dateTime(updatedAt)}` : '',
      confirmedDetail ? '' : '未确认 · 上次已知',
    ].filter(Boolean)
    const badge = run
      ? runBadge(run)
      : node('span', `tag ${status === 'ready' ? 'ok' : status === 'failed' || status === 'incomplete' ? 'bad' : ''}`.trim(),
        this.statusLabel(status))
    const jump = openRelated(latestId, '查看最新进度')
    slot.hidden = false
    slot.replaceChildren(
      node('div', 'build-latest-banner',
        node('div', 'build-latest-row',
          node('div', 'build-latest-info',
            node('strong', '', '已续接 · 最新状态'),
            badge,
            metaParts.length > 0 && node('span', 'build-latest-meta', metaParts.join(' · '))),
          jump),
        node('p', 'muted build-latest-note', '当前查看历史分段，顶部状态与概览已同步链内最新；本段已禁止重复续接。')),
    )
    if (hadFocus) jump.focus?.({ preventScroll: true })
  }

  private renderOverviewSlot(id: string, detail: RunDetail, latestId: string | null) {
    const slot = this.overviewSlot
    if (!slot) return
    const confirmed = latestId ? this.chainDetails.get(latestId) : undefined
    const fallback = latestId ? this.chainLastKnown.get(id) : undefined
    const target = confirmed ?? (fallback?.run.run_id === latestId ? fallback : undefined) ?? detail
    if (latestId && target.run.run_id === latestId) {
      slot.replaceChildren(
        node('div', 'build-overview-meta',
          node('span', 'tag', `最新概览 #${latestId}`),
          !confirmed && node('span', 'muted', '上次已知')),
        runOverview(target),
      )
      return
    }
    if (latestId) {
      slot.replaceChildren(
        node('div', 'build-overview-meta',
          node('span', 'tag', '当前分段概览'),
          node('span', 'muted', `最新 #${latestId} 未确认 · 显示上次已知`)),
        runOverview(detail),
      )
      return
    }
    slot.replaceChildren(runOverview(detail))
  }

  private updateTocProgress(id: string, detail: RunDetail, latestId: string | null) {
    const el = this.tocProgress
    if (!el) return
    if (latestId) {
      const confirmed = this.chainDetails.get(latestId)
      const run = this.latestKnownRun(id, latestId)
      const status = this.latestKnownStatus(id, detail, latestId)
      const phase = confirmed?.run.phase
        ?? [...(confirmed?.events ?? [])].reverse().find(ev => ev.phase)?.phase
        ?? run?.phase
        ?? null
      const label = this.statusLabel(status)
      el.textContent = `当前进度：最新 #${latestId} · ${label}${this.progressPhaseText(status, label, phase, 'toc')}`
      return
    }
    const phase = detail.run.phase ?? [...detail.events].reverse().find(ev => ev.phase)?.phase ?? null
    const label = this.statusLabel(detail.run.status)
    el.textContent = `当前进度：${label}${this.progressPhaseText(detail.run.status, label, phase, 'toc')}`
  }

  private progressPhaseText(
    status: string | null | undefined,
    label: string,
    phase: string | null | undefined,
    style: 'toc' | 'meta',
  ): string {
    const trimmedPhase = phase?.trim() ?? ''
    if (!trimmedPhase) return ''
    const normalized = (status ?? '').trim().toLowerCase()
    if (normalized === 'running' || normalized === 'in_progress' || label === '运行中') {
      return style === 'toc' ? ` · ${trimmedPhase}` : `阶段：${trimmedPhase}`
    }
    if (
      normalized === 'failed'
      || normalized === 'error'
      || normalized === 'cancelled'
      || normalized === 'canceled'
      || label.includes('失败')
      || label.includes('取消')
    ) {
      return style === 'toc' ? ` · 最后记录：${trimmedPhase}` : `最后记录阶段：${trimmedPhase}`
    }
    return ''
  }

  private stopChainTimer() {
    this.chainTimerStop?.()
    this.chainTimerStop = null
    this.chainTimerKey = ''
  }

  private setChainTimer(key: string, intervalMs: number, task: () => void) {
    if (this.chainTimerKey === key && this.chainTimerStop) return
    this.stopChainTimer()
    const win = globalThis.window
    if (!win || typeof win.setInterval !== 'function' || typeof win.clearInterval !== 'function') return
    this.chainTimerKey = key
    const handle = win.setInterval(() => {
      if (globalThis.document?.hidden) return
      task()
    }, intervalMs)
    this.chainTimerStop = () => win.clearInterval(handle)
  }

  private syncChainMonitor(
    id: string,
    detail: RunDetail,
    library: Library | null | undefined,
    allowResume: boolean,
    latestId: string | null,
    openRelated: ((related: string, label: string) => HTMLElement) | null,
    actions: HTMLElement,
  ) {
    this.syncChainMonitorWithLib(id, detail, library ?? undefined, allowResume, latestId, openRelated, actions)
  }

  private syncChainMonitorWithLib(
    id: string,
    detail: RunDetail,
    library: Library | undefined,
    allowResume: boolean,
    latestId: string | null,
    openRelated: ((related: string, label: string) => HTMLElement) | null,
    actions: HTMLElement,
  ) {
    const token = this.runViewToken
    if (latestId && library) {
      const hasLatestDetail = this.chainDetails.has(latestId)
      const triggerFetch = () => {
        const inflight = this.chainMonitorInflight ?? (this.chainMonitorInflight = new Set<string>())
        const inflightKey = `${token}:${id}:${library.library_id}:${latestId}`
        if (inflight.has(inflightKey)) return
        inflight.add(inflightKey)
        let pending: unknown
        try {
          pending = this.fetchChainLatest(id, latestId, library, detail, allowResume, openRelated, actions, token)
        } catch (err) {
          inflight.delete(inflightKey)
          throw err
        }
        if (pending && typeof (pending as PromiseLike<unknown>).then === 'function') {
          const clear = () => { inflight.delete(inflightKey) }
          void Promise.resolve(pending).then(clear, clear)
        } else {
          inflight.delete(inflightKey)
        }
      }
      if (!hasLatestDetail) {
        triggerFetch()
      }
      const status = this.latestKnownStatus(id, detail, latestId)
      if (!hasLatestDetail || !status || this.isRunActive(status)) {
        this.setChainTimer(`latest:${id}:${latestId}:active`, 8000, triggerFetch)
      } else if (['failed', 'cancelled', 'incomplete'].includes(status)) {
        this.setChainTimer(`latest:${id}:${latestId}:watch`, 15000, triggerFetch)
      } else {
        this.stopChainTimer()
      }
      return
    }
    if (allowResume && library && ['failed', 'cancelled', 'incomplete'].includes(detail.run.status)) {
      this.setChainTimer(`self:${id}:watch`, 15000, () => {
        void this.pollSelfForSuccessor(id, library, allowResume, openRelated, actions, token)
      })
      return
    }
    this.stopChainTimer()
  }

  private async fetchChainLatest(
    id: string,
    latestId: string,
    library: Library,
    detail: RunDetail,
    allowResume: boolean,
    openRelated: ((related: string, label: string) => HTMLElement) | null,
    actions: HTMLElement,
    token: number,
  ) {
    if (token !== this.runViewToken || this.selected !== id || !this.target) return
    if (!this.sameLibraryIds(library).has(latestId)) return
    if (this.chainInflight.has(latestId)) return
    const now = Date.now()
    if (now - (this.chainLastFetch.get(latestId) ?? 0) < 3000) return
    this.chainInflight.add(latestId)
    this.chainLastFetch.set(latestId, now)
    try {
      const fetched = await this.readDetail(latestId)
      if (token !== this.runViewToken || this.selected !== id || !this.target) return
      if (!this.sameLibraryIds(library).has(latestId)) return
      this.chainDetails.set(latestId, fetched)
      this.chainLastKnown.set(id, fetched)
      const activeLibrary = await this.refreshLibraryIfUnseen(id, latestId, fetched, library, token)
      if (token !== this.runViewToken || this.selected !== id || !this.target || this.host.library()?.library_id !== library.library_id) return
      if (!activeLibrary || !this.sameLibraryIds(activeLibrary).has(latestId)) return
      const currentDetail = this.details.get(id) ?? detail
      const resolved = this.resolveLatestChainRunId(id, currentDetail, activeLibrary, null) ?? latestId
      if (!this.sameLibraryIds(activeLibrary).has(resolved)) return
      this.disableOldSegmentResume(actions)
      this.syncRunHeader(id, currentDetail, resolved)
      this.renderLatestBanner(id, currentDetail, activeLibrary, resolved, openRelated)
      this.renderOverviewSlot(id, currentDetail, resolved)
      this.updateTocProgress(id, currentDetail, resolved)
      this.syncChainMonitor(id, currentDetail, activeLibrary, allowResume, resolved, openRelated, this.activeActions ?? actions)
    } catch {
      // Keep last known status when confirmation fails
    } finally {
      this.chainInflight.delete(latestId)
    }
  }

  private async pollSelfForSuccessor(
    id: string,
    library: Library,
    allowResume: boolean,
    openRelated: ((related: string, label: string) => HTMLElement) | null,
    actions: HTMLElement,
    token: number,
  ) {
    if (token !== this.runViewToken || this.selected !== id || !this.target) return
    if (this.chainInflight.has(id)) return
    const now = Date.now()
    if (now - (this.chainLastFetch.get(id) ?? 0) < 5000) return
    this.chainInflight.add(id)
    this.chainLastFetch.set(id, now)
    try {
      const fresh = await this.readDetail(id)
      if (token !== this.runViewToken || this.selected !== id || !this.target) return
      this.chainPolledSelf.set(id, fresh)
      const activeLibrary = await this.refreshLibraryIfUnseen(id, id, fresh, library, token)
      if (token !== this.runViewToken || this.selected !== id || !this.target || this.host.library()?.library_id !== library.library_id) return
      if (!activeLibrary) return
      const discovered = this.resolveLatestChainRunId(id, fresh, activeLibrary, null)
      if (!discovered || !this.sameLibraryIds(activeLibrary).has(discovered)) return
      const prevDetail = this.details.get(id)
      const prevLatest = prevDetail ? this.resolveLatestChainRunId(id, prevDetail, activeLibrary, null) : null
      const keepPrevEvents = Boolean(prevDetail && !fresh.events.length && prevDetail.events.length)
      const mergedDetail = prevDetail
        ? {
          ...fresh,
          events: keepPrevEvents ? prevDetail.events : fresh.events,
          last_seq: keepPrevEvents ? prevDetail.last_seq : fresh.last_seq,
          ...(fresh.history !== undefined && fresh.history !== null ? { history: fresh.history } : prevDetail.history !== undefined && prevDetail.history !== null ? { history: prevDetail.history } : {}),
        }
        : fresh
      if (!prevLatest || prevLatest !== discovered) {
        this.details.set(id, mergedDetail)
      }
      this.disableOldSegmentResume(actions)
      this.syncRunHeader(id, mergedDetail, discovered)
      this.renderLatestBanner(id, mergedDetail, activeLibrary, discovered, openRelated)
      this.renderOverviewSlot(id, mergedDetail, discovered)
      this.updateTocProgress(id, mergedDetail, discovered)
      this.syncChainMonitor(id, mergedDetail, activeLibrary, allowResume, discovered, openRelated, this.activeActions ?? actions)
    } catch {
      // Ignore transient poll errors on historical detail pages
    } finally {
      this.chainInflight.delete(id)
    }
  }

  private disposeRunExtras() {
    this.runViewToken += 1
    this.activeActions = null
    this.headRow = null
    this.headTitle = null
    this.headUnchecked = null
    this.headFailureBox = null
    this.headFailureTitle = null
    this.headSyncKey = ''
    this.navDispose?.()
    this.navDispose = null
    this.stopChainTimer()
    this.tocNav = null
    this.tocProgress = null
    this.tocButtons.clear()
    this.sectionNodes.clear()
    this.latestBanner = null
    this.overviewSlot = null
  }

  private leaveRun() {
    this.disposeRunExtras()
    this.runView?.progress.dispose()
    this.runView?.trace.dispose()
    this.runView = undefined
  }

  private getRunView(target: HTMLElement, id: string) {
    const previous = this.runView
    if (previous?.progress.runId === id && previous.target === target) return previous
    this.leaveRun()
    const groups = this.eventExpanded.get(id) ?? new Map<string, boolean>()
    const pager = this.materialPages.get(id) ?? new Pager('份', 5)
    this.eventExpanded.set(id, groups)
    this.materialPages.set(id, pager)
    const progress = new BuildProgress(id, groups, doc =>
      this.dialog.show('资料详情', documentReader({ version: id, document: doc })))
    const head = node('div', 'build-run-head')
    const metrics = node('div', 'build-run-metrics')
    const trace = new BuildTrace(id, available => {
      progress.setTraceAvailable(available)





    })
    const report = node('div')
    const materials = new BuildMaterials(pager, doc => progress.selectDocument(doc.doc_id, true))
    this.runView = { target, head, metrics, progress, trace, report, materials }
    report.className = 'build-run-section build-run-report'
    const progressSec = node('section', 'build-run-section build-run-progress-sec', progress.element)
    const traceSec = node('section', 'build-run-section build-run-trace-sec', trace.element)
    const materialsSec = node('section', 'build-run-section build-run-materials-sec', materials.element)
    const toc = this.createRunToc(target)
    this.sectionNodes.clear()
    this.sectionNodes.set('progress', progressSec)
    this.sectionNodes.set('report', report)
    this.sectionNodes.set('trace', traceSec)
    this.sectionNodes.set('materials', materialsSec)
    target.replaceChildren(node('div', 'wrap build-run-wrap', head, toc, metrics, progressSec, report, traceSec, materialsSec))
    this.bindRunScroll(target, toc)
    return this.runView
  }

  private renderRunList(wrap: HTMLElement) {
    const runs = this.host.runs()
    const library = this.host.library?.()
    wrap.append(node('div', 'row', node('h1', '', library?.name ?? '构建记录'),
      node('div', 'libgroup', library && button('添加文档', () => this.upload(), 'primary upload-action'),
        button('刷新', () => void this.host.refresh(), 'chip'))))
    if (!library) {
      wrap.append(node('p', 'muted', '所有版本的构建任务，包含失败、取消和未发布记录。'))
      for (const run of runs) wrap.append(this.runLine(run))
      if (!runs.length) wrap.append(node('div', 'panel muted', '暂无构建记录。'))
      return
    }
    wrap.className = 'lib'
    if (library.description) wrap.append(node('p', 'libintro', library.description))
    const versions = runs.filter(run => run.status === 'ready').length
    const tab = button(`构建记录　${runs.length}`, () => this.mountList(), 'active')
    tab.setAttribute('aria-current', 'page')
    wrap.append(node('nav', 'library-tabs', button(`版本管理　${versions}`, () => this.host.showVersions()), tab))
    const current: RunListFilter = this.runListFilters.get(library.library_id) ?? {
      query: '', status: '', oldest: false, pager: new Pager('条', 5),
    }
    this.runListFilters.set(library.library_id, current)
    const search = node('input')
    search.type = 'search'
    search.placeholder = '搜索构建序号、版本或日期'
    search.setAttribute('aria-label', search.placeholder)
    const status = node('select')
    status.setAttribute('aria-label', '筛选构建状态')
    for (const [value, label] of [['', '全部状态'], ['ready', '已发布'], ['failed', '失败'],
      ['cancelled', '已取消'], ['active', '构建中']] as const) {
      const item = node('option', '', label)
      item.value = value
      status.append(item)
    }
    const order = node('select')
    order.setAttribute('aria-label', '构建排序')
    order.append(node('option', '', '最新优先'), node('option', '', '最早优先'))
    const rows = node('div')
    const draw = () => {
      this.historyToken++
      this.historySlot = null
      const sameLibRuns = new Map(runs.map(item => [item.run_id, item]))
      this.listRuns = sameLibRuns
      if (runs.length > 0) {
        const libIds = new Set(sameLibRuns.keys())
        for (const runId of libIds) this.knownLibRuns.set(runId, libIds)
      }
      search.value = current.query
      status.value = current.status
      order.selectedIndex = current.oldest ? 1 : 0
      const query = current.query.trim().toLocaleLowerCase()
      const matching = runs.map((run, index) => ({ run, number: runs.length - index }))
        .filter(({ run, number }) => {
          return matchesRunFilter(run, number, query, current.status, sameLibRuns, dateTime(run.created_at))
        })
      if (current.oldest) matching.reverse()
      const shown = current.pager.slice(matching)
      rows.replaceChildren(...shown.map(({ run, number }) => this.runLine(run, number)))
      if (!shown.length) rows.append(node('div', 'libempty', runs.length ? '没有匹配记录' : '暂无构建记录。', runs.length > 0 &&
        button('重置筛选', () => { current.query = ''; current.status = ''; current.oldest = false; current.pager.reset(); draw() }, 'chip')))
      rows.append(current.pager.controls(matching.length, draw))
    }
    search.addEventListener('input', () => { current.query = search.value; current.pager.reset(); draw() })
    status.addEventListener('change', () => { current.status = status.value as RunListFilter['status']; current.pager.reset(); draw() })
    order.addEventListener('change', () => { current.oldest = order.selectedIndex === 1; current.pager.reset(); draw() })
    wrap.append(node('div', 'libbar', search, status, order), rows)
    draw()
  }

  private runLine(run: Run, number?: number) {
    const latest = sameLibraryLatestRun(run, this.listRuns)
    if (latest) {
      const latestActive = this.isRunActive(latest.status)
      const mainBtn = button('', () => this.host.showRun(run.run_id),
        latestActive ? 'line line-active build-resumed-main' : 'line build-resumed-main')
      mainBtn.append(
        icon('runs'),
        node('strong', '', number ? `第 ${number} 次构建` : `构建 #${run.run_id}`),
        node('span', '', run.version_name ?? ''),
        node('small', 'line-end', dateTime(run.created_at)),
        node('span', `tag build-resumed-latest ${runBadgeTone(latest)}`.trim(), resumedLatestLabel(latest)),
        node('small', 'muted build-old-status', oldSegmentLabel(run)),
      )
      if (uncheckedRanges(run)) mainBtn.append(node('span', 'tag', uncheckedLabel))
      mainBtn.append('›')
      const latestBtn = button('查看最新进度', () => this.host.showRun(latest.run_id), 'chip build-resumed-jump')
      return node('div', 'row build-resumed-row', mainBtn, latestBtn)
    }
    const active = this.isRunActive(run.status)
    const line = button('', () => this.host.showRun(run.run_id), active ? 'line line-active' : 'line')
    line.append(icon('runs'), node('strong', '', number ? `第 ${number} 次构建` : `构建 #${run.run_id}`),
      node('span', '', run.version_name ?? ''), node('small', 'line-end', dateTime(run.created_at)), runBadge(run))
    if (active) line.append(node('span', 'tag build-active-tag', run.phase ? `进行中 · ${run.phase}` : '进行中'))
    if (uncheckedRanges(run)) line.append(node('span', 'tag', uncheckedLabel))
    line.append('›')
    return line
  }

  /** 按已发布任务编号缓存同版知识页目录，避免构建报告反复拉取且绝不跨版本。 */
  private runPagesCache = new Map<string, readonly PageLink[]>()
  private runPagesInflight = new Map<string, Promise<readonly PageLink[]>>()

  private loadRunPages(runId: string, docs: readonly Doc[]): Promise<readonly PageLink[]> {
    const cached = this.runPagesCache.get(runId)
    if (cached) return Promise.resolve(cached)
    const inflight = this.runPagesInflight.get(runId)
    if (inflight) return inflight
    const docNames = new Map<string, string>()
    for (const doc of docs) {
      const id = doc.doc_id.trim().toLowerCase()
      const clean = typeof reading.cleanDocumentName === 'function' ? reading.cleanDocumentName(doc.name) : doc.name.trim()
      if (id && clean) docNames.set(id, clean)
    }
    const pending = api.pages(runId).then(rawPages => {
      const formatted = typeof reading.formatKnowledgeDirectory === 'function'
        ? reading.formatKnowledgeDirectory(rawPages, docNames)
        : rawPages
      this.runPagesCache.set(runId, formatted)
      return formatted
    }).finally(() => {
      if (this.runPagesInflight.get(runId) === pending) this.runPagesInflight.delete(runId)
    })
    this.runPagesInflight.set(runId, pending)
    return pending
  }

  private render() {
    if (!this.target) return
    const id = this.selected
    const focusedToggle = this.target.querySelector<HTMLButtonElement>('.usage-role-toggle:focus')
    const readError = id ? this.detailErrors.get(id) : undefined
    const denied = readError instanceof ApiError && [403, 404].includes(readError.status)
    const detail = id && !denied ? this.details.get(id) : undefined
    const wrap = node('div', 'wrap')
    if (!id) {
      this.leaveRun()
      this.renderRunList(wrap)
    } else if (detail) {
      const view = this.getRunView(this.target, id)
      const run = detail.run
      const unchecked = uncheckedRanges(run)
      const latest = detail.events.at(-1)
      const actions = node('div', 'row')
      const library = this.host.library?.()
      const allowResume = Boolean(library && !library.archived && library.run_ids.includes(id) &&
        globalThis.document?.querySelector?.<HTMLMetaElement>('meta[name="wiki-resume-extraction"]')?.content === 'true')
      let release: HTMLParagraphElement | undefined
      if (run.status === 'ready' && library?.discarded_run_ids?.includes(id)) {
        release = node('p', 'notice', '候选已放弃。仍可查看本次任务记录。')
      } else if (run.status === 'ready' && (library?.candidate_run_ids?.includes(id)
        || (run.operation === 'append' || run.operation === 'page_change' || run.operation === 'withdraw_source')
          && library?.current_run_id !== id && library?.candidate_run_ids === undefined)) {
        release = node('p', 'notice', '候选待启用，当前版本仍在使用。')
        actions.append(button('预览候选差异', () => this.host.showChanges(id), 'primary'))
      } else if (run.status === 'ready') {
        const current = this.host.library?.()?.current_run_id
        if (current && current !== id) release = node('p', 'notice', '此版本已发布。可手动切换，已有对话仍使用各自绑定的版本。')
        actions.append(button(release ? '切换至此版本' : '查看新版本', () => this.host.showVersion(id), 'primary'),
          button('复用资料清单', () => this.choose(id), 'chip'))
      } else if (activeRun(run)) {
        const cancel = button(run.cancel_requested ? '取消处理中' : '取消构建', () => this.cancel(detail), 'chip')
        cancel.disabled = Boolean(run.cancel_requested || this.stopping.has(id))
        actions.append(cancel)
      } else {
        if (allowResume && library && (run.status === 'failed' || run.status === 'cancelled' || run.status === 'incomplete')) {
          actions.append(this.resumeAction(view, library))
        }
        const retry = button('重新选材构建', () => this.choose(undefined, detail), 'chip')
        retry.disabled = !this.model.ready
        if (allowResume) retry.title = '重新选择构建资料，重新执行提取'
        actions.append(retry)
        if (!this.model.ready) actions.append(node('p', 'notice', modelUnavailable))
      }
      const status = this.streamState.get(id)
      const latestId = this.resolveLatestChainRunId(id, detail, library, view.resume?.preview?.successor_run_id)
      const openRelated = library
        ? (related: string, label: string) => this.relatedRun(view, library.library_id, related, label)
        : null
      const latestBanner = node('div', 'build-latest-slot')
      this.latestBanner = latestBanner
      this.activeActions = actions
      this.renderLatestBanner(id, detail, library, latestId, openRelated)
      const { badge: headBadge, key: headBadgeKey } = this.buildHeadBadge(id, detail, latestId)
      const headTitle = node('h1', '', `构建 #${id}`)
      const headUnchecked = unchecked ? node('span', 'tag', uncheckedLabel) : null
      const headRow = node('div', 'row', headTitle, headBadge,
        latestId ? node('small', 'muted build-old-status', oldSegmentLabel(run)) : false,
        headUnchecked ?? false)
      this.headRow = headRow
      this.headTitle = headTitle
      this.headUnchecked = headUnchecked
      this.headFailureBox = null
      this.headFailureTitle = null
      const heading: HTMLElement[] = [this.back(), headRow,
        node('p', 'muted', [run.version_name, dateTime(run.created_at), run.phase].filter(Boolean).join(' · ')),
        ...(allowResume ? [] : [actions])]
      if (release) heading.push(release)
      heading.push(latestBanner)
      if (this.detailErrors.has(id)) heading.push(problem(readError, () => void this.load(id)))
      if (status) heading.push(node('div', 'row notice', node('span', '', status),
        this.blocked.has(id) && button('重新读取构建状态', () => void this.load(id), 'chip')))
      const failurePhase = ['failed', 'incomplete'].includes(run.status) && latest
        ? ([...detail.events].reverse().find(event => event.phase)?.phase ?? '')
        : ''
      this.headSyncKey = `${id}|${run.status}|${latestId ?? ''}|${headBadgeKey}|${failurePhase}`
      if (['failed', 'incomplete'].includes(run.status) && latest) {
        const phase = failurePhase
        const failureTitle = node('strong', '', latestId
          ? (phase ? `历史分段记录 · ${oldSegmentLabel(run)} · ${phase}` : `历史分段记录 · ${oldSegmentLabel(run)}`)
          : (phase ? `最后记录阶段 · ${phase}` : '构建未发布'))
        const failureBox = node('div', latestId ? 'notice muted build-old-failure' : 'notice error',
          failureTitle,
          node('p', '', latest.message))
        this.headFailureBox = failureBox
        this.headFailureTitle = failureTitle
        heading.push(failureBox)
      }
      if (allowResume && library) {
        heading.push(actions)
        if (run.status === 'failed' || run.status === 'cancelled' || run.status === 'incomplete') {
          heading.push(node('p', 'muted', '重新选材构建会重新执行提取。'))
        }
        const successor = view.resume?.preview?.successor_run_id ?? detail.successor_run_id
        if (successor) heading.push(node('div', 'row', this.relatedRun(view, library.library_id, successor,
          `查看后继任务 #${successor}`)))
        if (detail.resume_run_id) heading.push(node('div', 'row', this.relatedRun(view, library.library_id,
          detail.resume_run_id, `查看原任务 #${detail.resume_run_id}`)))
        if (detail.resume_stage === 'resolver') {
          heading.push(node('section', 'panel', node('h2', '', '本地核对'), resumeCounts(detail),
            node('h2', '', '本次模型执行'),
            node('p', '', '本地复核已交付的结果，实际请求阶段和用量见下方本段记录。')))
        }
      }
      const plan = node('section', 'panel', node('h2', '', '构建计划'))
      if (detail.plan?.steps.length) {
        const steps = node('ol', 'plan')
        for (const step of detail.plan.steps) {
          steps.append(node('li', '', node('strong', '', roleName(step.agent)), node('p', '', step.task),
            step.inputs.length > 0 && node('small', '', `批次分派顺序 · ${step.inputs.join('、')}`),
            step.depends_on.length > 0 && node('small', '', `前置步骤 · ${step.depends_on.map(roleName).join('、')}`)))
        }
        plan.append(steps)
      } else plan.append(node('p', 'muted', activeRun(run) ? '等待服务端生成并校验计划。' : '本次任务没有可展示的计划。'))
      const report = node('section', 'panel', node('h2', '', '构建报告'))
      const reportRanges = run.status === 'ready' ? run.unchecked ?? detail.report?.unchecked : detail.report?.unchecked
      if (reportRanges?.length) report.append(uncheckedNotice(reportRanges, this.dialog))
      if (detail.report) {
        const coverage = reportRanges?.length ? '已核查' : '已覆盖'
        report.append(node('p', '', `${coverage} ${detail.report.covered} / ${detail.report.expected} 个片段`))
        for (const [title, items] of [
          ['未恢复失败', detail.report.failures], ['构建疑问', detail.report.issues], ['检查结果', detail.report.checks],
        ] as const) {
          if (title === '构建疑问') {
            const docs = detail.documents ?? []
            const issueHost = node('div', '')
            let userInteracted = false
            const markInteracted = () => { userInteracted = true }
            issueHost.addEventListener('input', markInteracted)
            issueHost.addEventListener('change', markInteracted)
            const showVerifyNotice = (label: string, message: string) => {
              const box = node('div', '')
              box.setAttribute('style', 'padding:4px 0;line-height:1.7;color:#4a4843')
              const titleEl = node('p', '', label)
              titleEl.setAttribute('style', 'margin:0 0 8px;font-weight:700;color:#2e2d2a')
              const msgEl = node('p', '', message)
              msgEl.setAttribute('style', 'margin:0 0 8px')
              const tipEl = node('p', 'muted', '当前未能核验唯一同文档原文引用，指标页行号不等同于原文行号，未将该项标为已验证。')
              tipEl.setAttribute('style', 'margin:0;font-size:13px;color:#706d66')
              box.append(titleEl, msgEl, tipEl)
              this.dialog.show('来源核验提示', box)
            }
            const openPageLine = async (
              ref: { readonly pageId: string; readonly docId: string; readonly line: number },
              label: string,
            ) => {
              userInteracted = true
              try {
                const detailPage = await api.page(run.run_id, ref.pageId)
                const actualPageId = detailPage?.page?.page_id?.trim()
                if (actualPageId !== ref.pageId) {
                  showVerifyNotice(label, '未能核验原文引用：返回指标页编号与来源引用不一致。')
                  return
                }
                const lines = typeof detailPage.markdown === 'string' ? detailPage.markdown.split(/\r?\n/) : []
                const lineText = Number.isInteger(ref.line) && ref.line >= 1 ? lines[ref.line - 1] : undefined
                if (lineText === undefined) {
                  showVerifyNotice(label, `未能核验原文引用：指标页不存在第${ref.line}行。`)
                  return
                }
                const sameDocCids = new Set<string>()
                const citRe = /\[([A-Za-z0-9_-]+)-c(\d+)\]/g
                let m = citRe.exec(lineText)
                while (m !== null) {
                  const prevCh = m.index > 0 ? lineText[m.index - 1] : ''
                  const nextCh = lineText[m.index + m[0].length] ?? ''
                  const mDocId = m[1]
                  const mChunk = m[2]
                  if (prevCh !== '[' && nextCh !== ']' && mDocId === ref.docId && mChunk) {
                    sameDocCids.add(`${mDocId}-c${mChunk}`)
                  }
                  m = citRe.exec(lineText)
                }
                if (sameDocCids.size === 0) {
                  showVerifyNotice(label, `未能核验原文引用：指标页第${ref.line}行未找到同文档引用编号。`)
                  return
                }
                if (sameDocCids.size > 1) {
                  showVerifyNotice(label, `未能核验原文引用：指标页第${ref.line}行存在多个同文档引用编号，无法唯一确定原文。`)
                  return
                }
                const [cid] = sameDocCids
                const citations = Array.isArray(detailPage.citations) ? detailPage.citations : []
                if (!cid || !citations.includes(cid)) {
                  showVerifyNotice(label, `未能核验原文引用：指标页引用列表未包含 ${cid ?? '对应编号'}。`)
                  return
                }
                if (typeof reading.evidenceReader !== 'function') {
                  showVerifyNotice(label, '当前环境未提供原文高亮查看器，未能打开引用详情。')
                  return
                }
                this.dialog.show('引用详情', reading.evidenceReader(run.run_id, cid))
              } catch {
                showVerifyNotice(label, '加载指标页失败，未能核验对应原文引用。')
              }
            }
            const cachedPages = run.status === 'ready' ? this.runPagesCache.get(run.run_id) : undefined
            issueHost.append(issuePanel(items, docs, cachedPages, openPageLine))
            report.append(issueHost)
            if (run.status === 'ready' && items.length && !cachedPages) {
              this.loadRunPages(run.run_id, docs).then((pages) => {
                if (!pages.length || !issueHost.isConnected || userInteracted) return
                const hasInput = Array.from(issueHost.querySelectorAll('input, textarea')).some(
                  (el) => (el as HTMLInputElement | HTMLTextAreaElement).value.trim().length > 0,
                )
                const hasSelect = Array.from(issueHost.querySelectorAll('select')).some(
                  (el) => (el as HTMLSelectElement).selectedIndex > 0,
                )
                if (hasInput || hasSelect || issueHost.querySelector('details[open]') !== null) return
                issueHost.textContent = ''
                issueHost.append(issuePanel(items, docs, pages, openPageLine))
              }).catch(() => {})
            }
          }
          else if (title === '检查结果' && items.length) {
            const docs = detail.documents ?? []
            const cachedPages = run.status === 'ready' ? this.runPagesCache.get(run.run_id) : undefined
            const checksList = node('ul', '', ...items.map(item => checkListItem(item, docs, cachedPages)))
            report.append(node('h3', '', title), checksList)
            if (run.status === 'ready' && !cachedPages) {
              this.loadRunPages(run.run_id, docs).then((pages) => {
                if (!pages.length || !checksList.isConnected || checksList.querySelector('details[open]') !== null) return
                checksList.replaceChildren(...items.map(item => checkListItem(item, docs, pages)))
              }).catch(() => {})
            }
          } else if (items.length) report.append(node('h3', '', title), node('ul', '', ...items.map(item => node('li', '', item))))
        }
      } else report.append(node('p', 'muted', '暂无报告。'))
      const expanded = this.usageExpanded.get(id) ?? window.matchMedia('(min-width: 721px)').matches
      const usage = modelUsagePanel(run, detail.usage, expanded, next => this.usageExpanded.set(id, next))
      if (latestId) this.disableOldSegmentResume(actions)
      view.head.replaceChildren(...heading)
      const historyToken = ++this.historyToken
      this.historySlot = null
      const fullHistoryInflight = this.fullHistoryInflight ?? (this.fullHistoryInflight = new Map())
      const fullHistoryInflightKeys = this.fullHistoryInflightKeys ?? (this.fullHistoryInflightKeys = new WeakMap())
      const snapshotKey = JSON.stringify([detail.run.run_id, detail.run.status, detail.last_seq, latestId ?? null, detail.history ?? null])
      const inflightKey = JSON.stringify([detail.run.run_id, detail.run.status, latestId ?? null, detail.history ?? null])
      const renderHistory = (items: NonNullable<RunDetail['history']>) => (library
        ? resumeHistory(items, id, status => Object.hasOwn(runLabels, status)
          ? runLabels[status as Run['status']] : '未知状态',
          (related, label) => this.relatedRun(view, library.library_id, related, label))
        : null)
      let history: HTMLElement | null = null
      if (allowResume && library && detail.history_pending) {
        const cachedFull = this.fullHistoryCache.get(id)
        if (cachedFull && cachedFull.key === snapshotKey) {
          fullHistoryInflight.delete(id)
          history = renderHistory(cachedFull.history)
        } else {
          if (cachedFull) this.fullHistoryCache.delete(id)
          const slot = node('div', 'build-history-slot')
          this.historySlot = slot
          const preview = detail.history ? renderHistory(detail.history) : null
          let loadingFull = false
          const renderPending = (errText?: string, busy = false) => {
            const loadBtn = button(busy ? '读取完整核验中…' : '查看完整核验', () => { void loadFullHistory() }, 'chip')
            loadBtn.disabled = busy
            slot.replaceChildren(
              node('section', 'panel build-history-pending',
                node('div', 'row', node('strong', '', '完整历史核验按需读取'), loadBtn),
                node('p', 'muted', errText ?? '当前已展示进度快照与累计用量，模型耗时待核验；点击查看完整核验后才核对模型耗时。')),
              ...(preview ? [preview] : []),
            )
          }
          const attachFullHistory = async (entry: { key: string, promise: Promise<RunDetail> }) => {
            if (loadingFull || this.historyToken !== historyToken || this.historySlot !== slot) return
            loadingFull = true
            renderPending(undefined, true)
            try {
              const full = await entry.promise
              if (this.historyToken !== historyToken || this.historySlot !== slot) return
              if (full.history_pending) {
                loadingFull = false
                renderPending('完整历史核验暂未就绪，请重试。')
                return
              }
              if (typeof full.last_seq === 'number' && typeof detail.last_seq === 'number' && full.last_seq < detail.last_seq) {
                loadingFull = false
                renderPending('完整历史核验滞后于当前进展，请重试。')
                return
              }
              const rendered = full.history ? renderHistory(full.history) : null
              if (full.history) this.fullHistoryCache.set(id, { key: snapshotKey, history: full.history })
              loadingFull = false
              slot.replaceChildren(rendered ?? node('p', 'muted', '暂无历史核验记录。'))
            } catch (err) {
              if (this.historyToken !== historyToken || this.historySlot !== slot) return
              loadingFull = false
              renderPending(err instanceof Error && err.message ? err.message : '读取完整历史核验失败，请重试。')
            }
          }
          const loadFullHistory = async () => {
            if (loadingFull || this.historyToken !== historyToken || this.historySlot !== slot) return
            const existing = fullHistoryInflight.get(id)
            let entry = existing && (existing.key === snapshotKey || fullHistoryInflightKeys.get(existing) === inflightKey) ? existing : null
            if (!entry) {
              let promise: Promise<RunDetail>
              try {
                promise = Promise.resolve(this.readDetail(id, false))
              } catch (err) {
                renderPending(err instanceof Error && err.message ? err.message : '读取完整历史核验失败，请重试。')
                return
              }
              const created = { key: snapshotKey, promise }
              fullHistoryInflightKeys.set(created, inflightKey)
              fullHistoryInflight.set(id, created)
              const cleanup = () => {
                if (fullHistoryInflight.get(id) === created) fullHistoryInflight.delete(id)
              }
              void promise.then(cleanup, cleanup)
              entry = created
            }
            await attachFullHistory(entry)
          }
          const matchedInflight = fullHistoryInflight.get(id)
          const activeInflight = matchedInflight && (matchedInflight.key === snapshotKey || fullHistoryInflightKeys.get(matchedInflight) === inflightKey)
            ? matchedInflight
            : undefined
          if (activeInflight) {
            void attachFullHistory(activeInflight)
          } else {
            if (matchedInflight) fullHistoryInflight.delete(id)
            renderPending()
          }
          history = slot
        }
      } else if (allowResume && library && detail.history) {
        this.fullHistoryCache.delete(id)
        fullHistoryInflight.delete(id)
        history = renderHistory(detail.history)
      }
      const overviewSlot = node('div', 'build-overview-slot')
      this.overviewSlot = overviewSlot
      this.renderOverviewSlot(id, detail, latestId)
      const overviewSec = node('section', 'build-run-section build-run-overview-sec', overviewSlot, ...(history ? [history] : []))
      const usageSec = node('section', 'build-run-section build-run-usage-sec', usage)
      const planSec = node('section', 'build-run-section build-run-plan-sec', plan)
      this.sectionNodes.set('overview', overviewSec)
      this.sectionNodes.set('usage', usageSec)
      this.sectionNodes.set('plan', planSec)
      view.metrics.replaceChildren(overviewSec, usageSec, planSec)
      this.updateTocProgress(id, detail, latestId)
      this.syncChainMonitor(id, detail, library, allowResume, latestId, openRelated, actions)
      view.progress.update(detail)
      view.trace.update(run.status)
      view.report.replaceChildren(report)
      view.materials.update(detail.documents)
      if (focusedToggle?.dataset.runId === id) {
        view.metrics.querySelector<HTMLButtonElement>('.usage-role-toggle')?.focus({ preventScroll: true })
      }
      return
    } else {
      this.leaveRun()
      if (this.detailErrors.has(id)) {
        wrap.append(this.back(), node('h1', '', '构建详情'), problem(readError, () => void this.load(id)))
      } else {
        this.historyToken++
        this.historySlot = null
        const allRuns = this.host.runs?.() ?? []
        const cached = allRuns.find(item => item.run_id === id)
        const latestTarget = cached ? this.resolveCachedLatestRun(cached, allRuns) : null
        wrap.append(
          node('div', 'build-run-head',
            this.back(),
            node('div', 'row',
              node('h1', '', `构建 #${id}`),
              latestTarget
                ? node('span', `tag build-resumed-latest ${runBadgeTone(latestTarget)}`.trim(), resumedLatestLabel(latestTarget))
                : (cached ? runBadge(cached) : node('span', 'tag', '读取中')),
              latestTarget && cached ? node('small', 'muted build-old-status', oldSegmentLabel(cached)) : false),
            node('p', 'muted', cached
              ? [cached.version_name, dateTime(cached.created_at), cached.phase].filter(Boolean).join(' · ')
              : '正在读取构建详情…'),
            latestTarget
              ? node('div', 'build-latest-banner',
                node('div', 'build-latest-row',
                  node('div', 'build-latest-info',
                    node('strong', '', '已续接 · 最新状态'),
                    runBadge(latestTarget),
                    latestTarget.phase ? node('span', 'build-latest-meta', latestTarget.phase) : false),
                  button('查看最新进度', () => this.host.showRun(latestTarget.run_id), 'chip')),
                node('p', 'muted build-latest-note', '正在读取本段进度快照，顶部已优先展示最新状态。'))
              : false),
          node('section', 'build-run-skeleton',
            loading('正在读取构建详情…'),
            node('div', 'build-skel-grid',
              node('div', 'build-skel-card', node('span', 'build-skel-line short'), node('span', 'build-skel-line')),
              node('div', 'build-skel-card', node('span', 'build-skel-line short'), node('span', 'build-skel-line')),
              node('div', 'build-skel-card', node('span', 'build-skel-line short'), node('span', 'build-skel-line')))))
      }
    }
    this.target.replaceChildren(wrap)
  }
}
