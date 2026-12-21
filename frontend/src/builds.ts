import { actionKey, api, ApiError } from './api/client'
import type { Build, Library, ResumePreview, Run, RunDetail } from './api/contracts'
import { connectStream } from './api/stream'
import { BuildMaterials } from './build-materials'
import { BuildProgress, isBuildEvent, roleName } from './build-progress'
import './build-progress.css'
import { restartHeading, restartStagesKnown, restartSummary, resumeCounts, resumeHistory } from './build-resume'
import { BuildTrace } from './build-trace'
import { BuildUpload } from './build-upload'
import { isBuildUsage, modelUsagePanel } from './build-usage'
import { button, dateTime, Dialog, icon, loading, node, problem } from './dom'
import { modelUnavailable, readModelRoute } from './model-route'
import { Pager } from './pager'
import { documentReader } from './reading'
import { uncheckedLabel, uncheckedNotice, uncheckedRanges } from './unchecked'

export const runLabels: Record<Run['status'], string> = {
  queued: '已排队', running: '构建中', ready: '已发布', failed: '构建失败',
  incomplete: '构建不完整', cancelled: '已取消',
}

export const activeRun = (run: Run) => run.status === 'queued' || run.status === 'running'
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
    if (this.target && this.selected === null) this.render()
  }

  upload(reuse?: string) {
    this.choose(reuse, undefined, true)
  }

  choose(reuse?: string, retry?: RunDetail, pickImmediately = false) {
    if (this.submitting) return
    const library = this.host.library()
    if (!library || library.archived) return
    const id = library.library_id
    const runs = this.host.runs().filter(run => library.run_ids.includes(run.run_id))
    const busy = this.host.allRuns().find(activeRun)
    if (busy) {
      if (runs.some(run => run.run_id === busy.run_id)) this.host.showRun(busy.run_id)
      else this.dialog.show('已有构建正在运行', node('div', '',
        node('p', '', '另一知识库正在构建。完成或取消后可以再上传。'),
        button('查看构建进度', () => { this.dialog.close(); this.host.showRun(busy.run_id) }, 'primary')))
      return
    }
    const versions = runs.filter(run => run.status === 'ready')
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
      submit: async (input, stillOpen) => {
        if (this.submitting || !inTarget()) throw new Error('工作空间已变化，请重新打开上传弹窗。')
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
      },
    }, this.dialog)
    upload.open(pickImmediately && reuse ? '添加文档' : '上传文档', pickImmediately)
  }

  private mountList() {
    this.host.showRun('')
  }

  private async readDetail(id: string) {
    const detail = await api.run(id)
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
        if (!preview.eligible || preview.mode === 'unavailable' ||
          (resolver && (preview.resume_stage !== 'resolver' || !preview.preview_digest)) ||
          (restart && preview.delivery_status !== 'confirmed')) {
          panel.replaceChildren(node('h3', '', heading), node('p', '', sourceDescription),
            node('p', 'notice', '当前无法确认续接。'), ...(restart ? [restartSummary(preview)] : []),
            ...(reasons ? [reasons] : []), actions(...links, button('重新预览', read, 'chip')))
          return
        }
        const local = restart && preview.local_publish === true
        const confirm = button(local ? '确认本机复核并登记' : `确认外发并${heading}`, async () => {
          if (!current() || this.submitting || confirm.disabled) return
          if (!this.model.ready || this.uncertain.has(libraryId) || this.host.allRuns().some(activeRun)) {
            feedback.textContent = '请先核对模型连接与当前构建状态。'
            return
          }
          this.submitting = true
          confirm.disabled = true
          feedback.replaceChildren(loading('正在等待读取受理回执…'))
          const input: Build = { confirmed: true, resume_run_id: source }
          if ((resolver || preview.mode === 'extractor') && preview.preview_digest) {
            input.resume_stage = preview.resume_stage
            input.preview_digest = preview.preview_digest
          }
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
        const feedback = node('div')
        confirm.disabled = !this.model.ready
        if (!this.model.ready) feedback.textContent = modelUnavailable
        panel.replaceChildren(node('h3', '', heading), node('p', '', `${this.host.library()?.name} · ${sourceDescription}`),
          ...(restart ? [restartSummary(preview)] : resolver ? [resumeCounts(preview),
            node('p', '', '沿用已完成的提取批次。本次继续未完成的解疑，查完后按原计划核查。旧任务保留，未交付的改动已隔离。')]
            : [node('p', '', preview.planning_required
              ? '原任务保留。先请求生成计划，再按已核实的分批提取、解疑、核查和整理。'
              : '原任务保留。在本库新建任务，沿用原资料，只补提未完成批次，再统一解疑、核查全部批次和整理。')]),
          node('p', '', local ? '仅在本机处理。核对失败时停止，不自动改为外发。'
            : `确认后将向${this.model.destination}发送建库所需内容并产生新的用量。核对失败时停止。`),
          ...(reasons ? [reasons] : []), ...links, feedback, actions(confirm))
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

  private leaveRun() {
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
      const preceding = available ? trace.element : head
      if (preceding.nextElementSibling === metrics) return
      const focused = metrics.querySelector<HTMLElement>(':focus')
      preceding.after(metrics)
      focused?.focus({ preventScroll: true })
    })
    const report = node('div')
    const materials = new BuildMaterials(pager, doc => progress.selectDocument(doc.doc_id, true))
    this.runView = { target, head, metrics, progress, trace, report, materials }
    target.replaceChildren(node('div', 'wrap build-run-wrap', head, metrics, progress.element, trace.element, report, materials.element))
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
      search.value = current.query
      status.value = current.status
      order.selectedIndex = current.oldest ? 1 : 0
      const query = current.query.trim().toLocaleLowerCase()
      const matching = runs.map((run, index) => ({ run, number: runs.length - index }))
        .filter(({ run, number }) => {
          const text = `第 ${number} 次构建 ${run.run_id} ${run.version_name ?? ''} ${run.created_at} ${dateTime(run.created_at)}`
          return text.toLocaleLowerCase().includes(query) && (!current.status || (current.status === 'active'
            ? activeRun(run) : current.status === run.status || current.status === 'failed' && run.status === 'incomplete'))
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
    const line = button('', () => this.host.showRun(run.run_id), 'line')
    line.append(icon('runs'), node('strong', '', number ? `第 ${number} 次构建` : `构建 #${run.run_id}`),
      node('span', '', run.version_name ?? ''), node('small', 'line-end', dateTime(run.created_at)), runBadge(run))
    if (uncheckedRanges(run)) line.append(node('span', 'tag', uncheckedLabel))
    line.append('›')
    return line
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
      if (run.status === 'ready') {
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
      const heading: HTMLElement[] = [this.back(), node('div', 'row', node('h1', '', `构建 #${id}`), runBadge(run),
        unchecked && node('span', 'tag', uncheckedLabel)),
        node('p', 'muted', [run.version_name, dateTime(run.created_at), run.phase].filter(Boolean).join(' · ')),
        ...(allowResume ? [] : [actions])]
      if (release) heading.push(release)
      if (this.detailErrors.has(id)) heading.push(problem(readError, () => void this.load(id)))
      if (status) heading.push(node('div', 'row notice', node('span', '', status),
        this.blocked.has(id) && button('重新读取构建状态', () => void this.load(id), 'chip')))
      if (['failed', 'incomplete'].includes(run.status) && latest) {
        const phase = [...detail.events].reverse().find(event => event.phase)?.phase
        heading.push(node('div', 'notice error', node('strong', '', phase ? `最后记录阶段 · ${phase}` : '构建未发布'),
          node('p', '', latest.message)))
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
          if (items.length) report.append(node('h3', '', title), node('ul', '', ...items.map(item => node('li', '', item))))
        }
      } else report.append(node('p', 'muted', '暂无报告。'))
      const expanded = this.usageExpanded.get(id) ?? window.matchMedia('(min-width: 721px)').matches
      const usage = modelUsagePanel(run, detail.usage, expanded, next => this.usageExpanded.set(id, next))
      view.head.replaceChildren(...heading)
      const history = allowResume && library && detail.history
        ? resumeHistory(detail.history, id, status => Object.hasOwn(runLabels, status)
          ? runLabels[status as Run['status']] : '未知状态',
          (related, label) => this.relatedRun(view, library.library_id, related, label))
        : null
      view.metrics.replaceChildren(usage, ...(history ? [history] : []), plan)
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
      } else wrap.append(loading('正在读取构建详情…'))
    }
    this.target.replaceChildren(wrap)
  }
}
