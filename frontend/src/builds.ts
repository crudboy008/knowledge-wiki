import { actionKey, api, ApiError } from './api/client'
import type { Build, Doc, Run, RunDetail, Sample } from './api/contracts'
import { connectStream } from './api/stream'
import { buildProgress, isBuildEvent, roleName } from './build-progress'
import { isBuildUsage, modelUsagePanel } from './build-usage'
import { button, dateTime, Dialog, icon, loading, node, problem } from './dom'
import { modelUnavailable, readModelRoute } from './model-route'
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
  /** 全部任务，包括未发布的历史。 */
  runs: () => Run[]
  /** 重新读取服务端任务列表。 */
  refresh: () => Promise<void>
  /** 更新某次任务摘要与左侧状态。 */
  update: (run: Run) => void
  /** 打开指定构建记录。 */
  showRun: (id: string) => void
  /** 切换到已经发布的版本。 */
  showVersion: (id: string) => void
}

type Origin = 'sample' | 'upload' | 'reuse'
type Selection = {
  /** 互斥的资料选择来源。 */
  origin: Origin
  /** 已选择的内置样例编号。 */
  sample: string
  /** 可复用的旧版编号。 */
  base: string
  /** 本版候选资料，成功读取后按此清单复用。 */
  documents: Doc[]
  /** 保留的旧版资料编号。 */
  kept: Set<string>
  /** 新选取的本机文件。 */
  files: File[]
}

function controlSelect(label: string, options: Array<[string, string]>, value: string, change: (v: string) => void) {
  const select = node('select')
  for (const [id, title] of options) {
    const option = node('option', '', title)
    option.value = id
    select.append(option)
  }
  select.value = value
  select.addEventListener('change', () => change(select.value))
  return node('label', 'field', label, select)
}

function documentList(documents: Doc[]) {
  return node('ul', 'plain-list', ...documents.map(doc =>
    node('li', '', node('span', '', doc.name), doc.synthetic && node('span', 'tag', '模拟材料')),
  ))
}

export class Builds {
  /** 当前页面公布的模型外发渠道与配置状态。 */
  private readonly model = readModelRoute()
  /** 本次浏览器页面已知的构建来源，仅内存保留。 */
  private inputs = new Map<string, Build>()
  /** 已读取的构建快照。 */
  private details = new Map<string, RunDetail>()
  /** 按任务记住本页内角色用量的展开状态。 */
  private usageExpanded = new Map<string, boolean>()
  /** 保留用户对各任务批次与完整时间线的开合选择。 */
  private eventExpanded = new Map<string, Map<string, boolean>>()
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
  /** 已发出且未收到回执，查阅任务历史后由用户确认下一次新动作。 */
  private uncertain = false

  constructor(private readonly host: BuildHost, private readonly dialog: Dialog) {}

  mount(target: HTMLElement, id: string | null) {
    this.rememberEventGroups()
    this.target = target
    this.selected = id
    if (!id) {
      this.render()
      return
    }
    if (this.details.has(id)) this.render()
    else target.replaceChildren(node('div', 'wrap', loading('正在读取构建详情…')))
    if (!this.streams.has(id)) void this.load(id)
  }

  unmount() {
    this.rememberEventGroups()
    this.target = null
  }

  refreshList() {
    if (this.target && this.selected === null) this.render()
  }

  choose(reuse?: string, retry?: RunDetail) {
    if (this.submitting) return
    const busy = this.host.runs().find(activeRun)
    if (busy) {
      this.host.showRun(busy.run_id)
      return
    }
    const previous = retry ? this.inputs.get(retry.run.run_id) : undefined
    const base = previous?.base_run_id ?? reuse ?? ''
    const selection: Selection = {
      origin: base ? 'reuse' : previous?.files?.length ? 'upload' : 'sample',
      sample: previous?.sample_id ?? '', base, documents: [],
      kept: new Set(previous?.keep_ids), files: [...(previous?.files ?? [])],
    }
    const form = node('form', 'build-form')
    const origin = node('div', 'form-main')
    const outbound = node('div', 'outbound')
    const feedback = node('div')
    const confirm = node('input')
    confirm.type = 'checkbox'
    confirm.disabled = !this.model.ready
    const title = node('input')
    title.placeholder = '输入版本名称（可选）'
    title.value = previous?.version_name ?? ''
    const submit = node('button', 'primary', '开始构建')
    submit.type = 'submit'
    submit.disabled = true
    const versions = this.host.runs().filter(run => run.status === 'ready')
    let samples: Sample[] | null = null
    let revision = 0
    let validFiles = true
    let baseReady = false
    let acknowledge: HTMLInputElement | undefined

    const review = () => {
      if (form.isConnected) {
        const docs = selection.origin === 'sample' ? samples?.find(sample => sample.sample_id === selection.sample)?.documents ?? []
          : selection.origin === 'reuse' ? selection.documents.filter(doc => selection.kept.has(doc.doc_id)) : []
        const files = selection.origin === 'sample' ? [] : selection.files
        const names = [...docs.map(doc => doc.name), ...files.map(file => file.name)]
        outbound.replaceChildren(node('strong', '', '核对外发资料'),
          node('p', this.model.ready ? 'muted' : 'notice', this.model.ready
            ? `公开或合成资料的正文将发送至${this.model.destination}。` : modelUnavailable),
          names.length ? node('ul', 'plain-list', ...names.map(name => node('li', '', name))) : node('p', 'muted', '请先选择资料。'),
          node('label', 'check', confirm, '我确认清单内资料均可外发'),
        )
        submit.disabled = !this.model.ready || this.submitting || !confirm.checked || !names.length || !validFiles
          || (selection.origin === 'reuse' && !baseReady) || Boolean(acknowledge && !acknowledge.checked)
      }
    }

    const chooseFiles = () => {
      const file = node('input')
      file.type = 'file'
      file.multiple = true
      file.accept = '.txt,.md,.csv'
      file.addEventListener('change', () => {
        selection.files.push(...Array.from(file.files ?? []))
        confirm.checked = false
        paint()
      })
      validFiles = selection.files.every(file => /\.(txt|md|csv)$/i.test(file.name))
      return node('div', '', node('label', 'field', '添加中文资料', file), node('p', 'muted', '支持 TXT、Markdown 和 CSV。'),
        ...selection.files.map((file, index) => {
          const line = node('div', 'row file-row', node('span', '', file.name),
            button('移除', () => {
              selection.files.splice(index, 1)
              confirm.checked = false
              paint()
            }, 'link'))
          if (!/\.(txt|md|csv)$/i.test(file.name)) line.append(node('small', 'rust', '不支持此格式'))
          return line
        }),
      )
    }

    const paint = (error?: unknown) => {
      validFiles = true
      const tabs = node('div', 'tabs')
      for (const [id, label] of [['sample', '内置案例'], ['upload', '上传文件'], ['reuse', '复用版本']] as const) {
        const tab = button(label, () => {
          selection.origin = id
          confirm.checked = false
          void load()
        }, selection.origin === id ? 'current' : '')
        tab.setAttribute('aria-pressed', String(selection.origin === id))
        tabs.append(tab)
      }
      origin.replaceChildren(tabs)
      if (error) origin.append(problem(error, () => void load()))
      if (selection.origin === 'sample' && samples) {
        if (samples.length) {
          origin.append(controlSelect('案例资料', [['', '请选择案例'], ...samples.map(sample => [sample.sample_id, sample.name] as [string, string])],
            selection.sample, value => {
              selection.sample = value
              confirm.checked = false
              review()
            },
          ))
        } else origin.append(node('p', 'muted', '暂无已登记的内置案例。'))
      }
      if (selection.origin === 'reuse') {
        origin.append(controlSelect('原版本', [['', '请选择原版本'], ...versions.map(run => [run.run_id, runName(run)] as [string, string])],
          selection.base, value => {
            selection.base = value
            selection.kept.clear()
            selection.documents = []
            confirm.checked = false
            void load(true)
          },
        ))
        for (const doc of selection.documents) {
          const keep = node('input')
          keep.type = 'checkbox'
          keep.checked = selection.kept.has(doc.doc_id)
          keep.addEventListener('change', () => {
            if (keep.checked) selection.kept.add(doc.doc_id)
            else selection.kept.delete(doc.doc_id)
            confirm.checked = false
            review()
          })
          origin.append(node('label', 'check', keep, doc.name))
        }
      }
      if (selection.origin !== 'sample') origin.append(chooseFiles())
      review()
    }

    const load = async (replaceKept = false) => {
      const request = ++revision
      baseReady = selection.origin === 'reuse' && selection.documents.length > 0 && !replaceKept
      paint()
      try {
        if (selection.origin === 'sample' && !samples) {
          origin.append(loading('正在读取内置案例…'))
          samples = await api.samples()
        } else if (selection.origin === 'reuse' && selection.base && !baseReady) {
          origin.append(loading('正在读取原版资料…'))
          const data = await api.run(selection.base)
          if (revision !== request) return
          selection.documents = data.documents
          if (replaceKept || !previous) selection.kept = new Set(data.documents.map(doc => doc.doc_id))
          baseReady = data.run.status === 'ready'
        }
        if (revision === request) paint()
      } catch (error) {
        if (revision === request) paint(error)
      }
    }

    if (retry && !previous && !reuse) {
      form.append(node('div', 'notice', node('p', '', '请按原任务清单重新选择资料。'), documentList(retry.documents)))
    }
    if (this.uncertain) {
      acknowledge = node('input')
      acknowledge.type = 'checkbox'
      acknowledge.addEventListener('change', review)
      form.append(node('div', 'notice',
        node('p', '', '上次提交未取得回执。请先核对构建记录，再决定是否发起新任务。'),
        node('label', 'check', acknowledge, '我已核对构建记录，确认发起新任务'),
      ))
    }
    form.append(origin, node('label', 'field', '版本名称', title), outbound, feedback,
      node('div', 'row end', button('取消', () => this.dialog.close()), submit))
    confirm.addEventListener('change', () => {
      submit.disabled = !this.model.ready || this.submitting || !confirm.checked || !validFiles
        || Boolean(acknowledge && !acknowledge.checked)
        || (selection.origin === 'sample' && !samples?.some(sample => sample.sample_id === selection.sample))
        || (selection.origin === 'upload' && !selection.files.length)
        || (selection.origin === 'reuse' && (!baseReady || !(selection.kept.size || selection.files.length)))
    })
    form.addEventListener('submit', async event => {
      event.preventDefault()
      if (!this.model.ready || submit.disabled || this.submitting || !confirm.checked) return
      const input: Build = { confirmed: true }
      if (title.value.trim()) input.version_name = title.value.trim()
      if (selection.origin === 'sample') input.sample_id = selection.sample
      else {
        if (selection.files.length) input.files = [...selection.files]
        if (selection.origin === 'reuse') {
          input.base_run_id = selection.base
          input.keep_ids = [...selection.kept]
        }
      }
      this.submitting = true
      submit.disabled = true
      feedback.replaceChildren(loading('正在提交构建任务…'))
      try {
        const response = await api.build(input, actionKey())
        this.uncertain = false
        this.inputs.set(response.run_id, input)
        this.host.update(response)
        if (form.isConnected) this.dialog.close()
        this.host.showRun(response.run_id)
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) void this.host.refresh()
        if (error instanceof ApiError && error.receiptUncertain) {
          this.uncertain = true
          void this.host.refresh()
          feedback.replaceChildren(problem(error), node('p', 'notice', '回执待核实。请查看构建记录。'),
            button('查看构建记录', () => {
              this.dialog.close()
              this.mountList()
            }, 'chip'),
          )
        } else {
          feedback.replaceChildren(problem(error))
          this.submitting = false
          review()
        }
      } finally {
        this.submitting = false
      }
    })
    this.dialog.show('新建构建任务', form)
    void load()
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
      if (known && (known.last_seq > detail.last_seq || (!activeRun(known.run) && activeRun(detail.run)))) return
      this.details.set(id, detail)
      if (!this.streams.has(id)) {
        this.blocked.delete(id)
        this.streamState.delete(id)
      }
      this.host.update(detail.run)
      this.renderIf(id)
      if (activeRun(detail.run) && !this.streams.has(id)) this.watch(id, detail.last_seq)
    } catch (error) {
      if (!this.terminalReloads.has(id) && this.target && this.selected === id) {
        this.target.replaceChildren(node('div', 'wrap', this.back(), node('h1', '', '构建详情'),
          problem(error, () => void this.load(id))))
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
        const known = this.details.get(id)
        // 普通断线不回退。服务端拒绝订阅时，允许按权威详情复位越界游标。
        if (!rejected && detail.last_seq < Math.max(cursor, known?.last_seq ?? 0)) {
          throw new Error('恢复时读到的构建详情较旧，正在等待最新状态。')
        }
        this.details.set(id, detail)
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
    }, 'primary')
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

  private rememberEventGroups() {
    for (const group of this.target?.querySelectorAll<HTMLDetailsElement>('.build-event-group') ?? []) {
      const { eventGroup, runId } = group.dataset
      if (eventGroup === undefined || runId === undefined) continue
      const choices = this.eventExpanded.get(runId) ?? new Map<string, boolean>()
      choices.set(eventGroup, group.open)
      this.eventExpanded.set(runId, choices)
    }
  }

  private render() {
    if (!this.target) return
    this.rememberEventGroups()
    const id = this.selected
    const focusedToggle = this.target.querySelector<HTMLButtonElement>('.usage-role-toggle:focus')
    const focusedGroup = this.target.querySelector<HTMLElement>('.build-event-group > summary:focus')?.parentElement?.dataset
    const detail = id ? this.details.get(id) : undefined
    const wrap = node('div', 'wrap')
    if (!id) {
      wrap.append(node('div', 'row', node('h1', '', '构建记录'), button('刷新', () => void this.host.refresh(), 'chip')),
        node('p', 'muted', '所有版本的构建任务，包含失败、取消和未发布记录。'))
      for (const run of this.host.runs()) {
        const line = button('', () => this.host.showRun(run.run_id), 'line')
        line.append(icon('runs'), node('strong', '', `构建 #${run.run_id}`),
          node('span', '', run.version_name ?? ''), node('small', 'line-end', dateTime(run.created_at)), runBadge(run))
        if (uncheckedRanges(run)) line.append(node('span', 'tag', uncheckedLabel))
        line.append('›')
        wrap.append(line)
      }
      if (!this.host.runs().length) wrap.append(node('div', 'panel muted', '暂无构建记录。'))
    } else if (detail) {
      const run = detail.run
      const unchecked = uncheckedRanges(run)
      const latest = detail.events.at(-1)
      const actions = node('div', 'row')
      if (run.status === 'ready') {
        actions.append(button('查看新版本', () => this.host.showVersion(id), 'primary'),
          button('复用资料清单', () => this.choose(id), 'chip'))
      } else if (activeRun(run)) {
        const cancel = button(run.cancel_requested ? '取消处理中' : '取消构建', () => this.cancel(detail), 'chip')
        cancel.disabled = Boolean(run.cancel_requested || this.stopping.has(id))
        actions.append(cancel)
      } else {
        const retry = button('重新选材构建', () => this.choose(undefined, detail), 'chip')
        retry.disabled = !this.model.ready
        actions.append(retry)
        if (!this.model.ready) actions.append(node('p', 'notice', modelUnavailable))
      }
      const status = this.streamState.get(id)
      wrap.append(this.back(), node('div', 'row', node('h1', '', `构建 #${id}`), runBadge(run),
        unchecked && node('span', 'tag', uncheckedLabel)),
        node('p', 'muted', [run.version_name, dateTime(run.created_at), run.phase].filter(Boolean).join(' · ')),
        actions)
      if (status) wrap.append(node('div', 'row notice', node('span', '', status),
        this.blocked.has(id) && button('重新读取构建状态', () => void this.load(id), 'chip')))
      if (['failed', 'incomplete'].includes(run.status) && latest) {
        const phase = [...detail.events].reverse().find(event => event.phase)?.phase
        wrap.append(node('div', 'notice error', node('strong', '', phase ? `失败阶段 · ${phase}` : '构建未发布'),
          node('p', '', latest.message)))
      }
      const plan = node('section', 'panel', node('h2', '', '构建计划'))
      if (detail.plan?.steps.length) {
        const steps = node('ol', 'plan')
        for (const step of detail.plan.steps) {
          steps.append(node('li', '', node('strong', '', roleName(step.agent)), node('p', '', step.task),
            step.inputs.length > 0 && node('small', '', `批次分派顺序 · ${step.inputs.join('、')}`),
            step.depends_on.length > 0 && node('small', '', `前置步骤 · ${step.depends_on.join('、')}`)))
        }
        plan.append(steps)
      } else plan.append(node('p', 'muted', activeRun(run) ? '等待服务端生成并校验计划。' : '本次任务没有可展示的计划。'))
      const progress = buildProgress(detail, key => this.eventExpanded.get(id)?.get(key))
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
      const docs = node('details', 'panel', node('summary', '', `输入资料 · ${detail.documents.length} 份`),
        documentList(detail.documents))
      const expanded = this.usageExpanded.get(id) ?? window.matchMedia('(min-width: 721px)').matches
      const usage = modelUsagePanel(run, detail.usage, expanded, next => this.usageExpanded.set(id, next))
      wrap.append(usage, plan, progress, report, docs)
    }
    this.target.replaceChildren(wrap)
    if (focusedToggle?.dataset.runId === id) {
      wrap.querySelector<HTMLButtonElement>('.usage-role-toggle')?.focus({ preventScroll: true })
    }
    if (focusedGroup?.eventGroup !== undefined && focusedGroup.runId === id) {
      const group = [...wrap.querySelectorAll<HTMLDetailsElement>('.build-event-group')]
        .find(item => item.dataset.eventGroup === focusedGroup.eventGroup)
      group?.querySelector('summary')?.focus({ preventScroll: true })
    }
  }
}
