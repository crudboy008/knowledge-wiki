import { api, ApiError } from './api/client'
import type { Build, Doc, Library, Run, Sample } from './api/contracts'
import { button, Dialog, loading, node, pressed, problem } from './dom'
import { modelUnavailable, readModelRoute } from './model-route'
import './build-upload.css'

const fileKinds = [['all', '全部'], ['kept', '保留'], ['replaced', '替换'], ['added', '新增'], ['removed', '移除']] as const
type FileKind = Exclude<(typeof fileKinds)[number][0], 'all'>
type Row = {
  /** 本行在本次清单中的状态。 */
  kind: FileKind
  /** 文件名称。 */
  name: string
  /** 恢复或移除该行的操作，内置案例的固定清单不提供操作。 */
  action?: () => void
}

type Replacement = {
  /** 用户本地选中的实际内容。 */
  file: File
  /** 对应的基础版本资料编号，历史版本中可能有多个同名编号。 */
  ids: string[]
}

type Draft = {
  /** 已核对的基础资料，读取完成前为空值。 */
  docs: Doc[] | null
  /** 本次移除的资料编号。 */
  removed: Set<string>
  /** 本次添加且没有同名冲突的文件。 */
  files: File[]
  /** 已由用户确认的同名替换。 */
  replaced: Replacement[]
  /** 正等待用户决定的同名替换。 */
  pending: Replacement[]
  /** 基础资料返回前选中的文件，之后统一核对同名。 */
  waiting: File[]
  /** 选材或加载时的反馈。 */
  warning: string
  error?: unknown
  loading: boolean
  /** 各基础版本独立保留的版本名称及清单浏览位置。 */
  title: string
  filter: FileKind | 'all'
  query: string
  page: number
}

type UploadOptions = {
  /** 弹窗打开时锁定的库及该库可复用的版本，按发布时间由旧到新排列。 */
  library: Library
  versions: Run[]
  base: string
  /** 本次会话中可以直接恢复的提交，或历史任务的原清单提示。 */
  previous: Build | undefined
  original: Doc[] | undefined
  /** 模型外发目的地及同库回执待确认状态。 */
  model: ReturnType<typeof readModelRoute>
  uncertain: boolean
  /** 服务端提交与回执核对入口。 */
  submit: (input: Build, stillOpen: () => boolean) => Promise<void>
  showHistory: () => void
}

const sampleDraft = Symbol('内置案例清单')
const reviewLabels = { kept: '移除', added: '移除', replaced: '撤销替换', removed: '恢复' }
const fileNameKey = (name: string) => name.toLowerCase()

function option(value: string, label: string) {
  const item = node('option', '', label)
  item.value = value
  return item
}

export class BuildUpload {
  private readonly form = node('form', 'build-form build-upload')
  private readonly controls = node('fieldset', 'build-upload-controls')
  private readonly fileInput = node('input')
  private readonly baseSelect = node('select')
  private readonly hint = node('div')
  private readonly fileButton = button('选择文件', () => this.fileInput.click(), 'primary build-upload-pick')
  private readonly sampleButton = button('添加示例资料', () => this.toggleSamples(), 'chip')
  private readonly sources = node('div')
  private readonly filters = node('div', 'build-upload-filters')
  private readonly search = node('input', 'search')
  private readonly list = node('ul', 'plain-list build-upload-list')
  private readonly conflicts = node('div')
  private readonly pagination = node('div', 'build-upload-pages')
  private readonly versionName = node('input')
  private readonly confirm = node('input')
  private readonly acknowledge = node('input')
  private readonly summary = node('p', 'muted')
  private readonly submit = node('button', 'primary', '开始构建')
  private readonly feedback = node('div', 'build-upload-feedback')
  /** 基础版本或独立示例资料的草稿，仅在本弹窗内存活。 */
  private readonly drafts = new Map<string | typeof sampleDraft, Draft>()
  private base: string
  private useSample: boolean
  private sample: string
  private samples: Sample[] | undefined
  private submitting = false
  private receiptPending = false

  constructor(private readonly options: UploadOptions, private readonly dialog: Dialog) {
    this.base = options.base
    this.useSample = Boolean(options.previous?.sample_id)
    this.sample = options.previous?.sample_id ?? ''
    const initial = this.draft()
    initial.title = options.previous?.version_name ?? ''
    if (!this.useSample) {
      const saved = options.previous?.files ?? []
      if (this.base) initial.waiting.push(...saved)
      else initial.files.push(...saved)
    }

    const target = node('select', 'build-upload-target', option(options.library.library_id, options.library.name))
    target.disabled = true
    this.baseSelect.append(...options.versions.map((run, index) => option(run.run_id, this.versionLabel(run, index))),
      option('', '不复用资料'))
    this.baseSelect.value = this.base
    this.baseSelect.addEventListener('change', () => {
      this.base = this.baseSelect.value
      this.useSample = false
      this.changeSource()
    })
    this.fileInput.type = 'file'
    this.fileInput.hidden = true
    this.fileInput.multiple = true
    this.fileInput.accept = '.txt,.md,.csv'
    this.fileInput.addEventListener('change', () => {
      const files = Array.from(this.fileInput.files ?? [])
      this.fileInput.value = ''
      if (!files.length || this.submitting || this.receiptPending || !this.isOpen()) return
      const draft = this.draft()
      if (draft.docs === null) draft.waiting.push(...files)
      else this.include(draft, files)
      this.changed()
      this.fileButton.focus({ preventScroll: true })
    })
    this.search.type = 'search'
    this.search.placeholder = '搜索文件名'
    this.search.setAttribute('aria-label', '搜索文件名')
    this.search.addEventListener('input', () => {
      Object.assign(this.draft(), { query: this.search.value, page: 1 })
      this.renderList()
    })
    this.versionName.placeholder = '选填，例如：补充开户规则'
    this.versionName.maxLength = 48
    this.versionName.addEventListener('input', () => { this.draft().title = this.versionName.value })
    this.confirm.type = 'checkbox'
    this.confirm.addEventListener('change', () => this.review())
    this.acknowledge.type = 'checkbox'
    this.acknowledge.addEventListener('change', () => this.review())
    this.submit.type = 'submit'
    this.submit.disabled = true
    this.form.addEventListener('submit', event => { event.preventDefault(); return this.send() })

    const outbound = node('div', 'outbound', node('strong', '', '核对外发资料'),
      node('p', options.model.ready ? 'muted' : 'notice', options.model.ready
        ? `公开或合成资料的正文将发送至${options.model.destination}。` : modelUnavailable),
      this.summary, node('label', 'check', this.confirm, '我已核对目标知识库和本次全量资料，确认均可外发。'))
    this.controls.append(this.fileInput,
      node('div', 'build-upload-targets', node('label', 'field', '目标知识库', target),
        node('label', 'field', '基础版本', this.baseSelect)),
      this.hint,
      node('div', 'row build-upload-picker', node('div', 'row', this.fileButton, this.sampleButton),
        node('small', 'muted', '支持 TXT、Markdown、CSV')),
      this.sources,
      node('div', 'build-upload-materials', node('div', 'build-upload-tools', this.filters, this.search),
        this.conflicts, this.list, this.pagination),
      node('label', 'field build-upload-name', '版本名称', this.versionName), outbound)
    if (options.original?.length) {
      const prior = node('details', 'notice', node('summary', '', '原任务资料清单'),
        node('ul', 'plain-list build-upload-list', ...options.original.map(doc => node('li', '', doc.name))))
      this.form.append(node('p', 'notice', '原任务未发布，无法自动带入原文件。请重新选择全部所需资料，核对后再构建。'), prior)
    }
    if (options.uncertain) this.form.append(node('div', 'notice',
      node('p', '', '上次提交未取得回执。请先核对构建记录，再决定是否发起新任务。'),
      node('label', 'check', this.acknowledge, '我已核对构建记录，确认发起新任务')))
    this.form.append(this.controls, this.feedback, node('div', 'row end',
      button('取消', () => this.dialog.close(), 'chip'), this.submit))
  }

  open(title: string, _pickImmediately: boolean) {
    this.dialog.show(title, this.form)
    this.changeSource()
  }

  private isOpen = () => this.form.isConnected && (this.dialog.element?.open ?? true)

  private versionLabel(run: Run, index: number) {
    return run.version_name ? `V${index + 1} · ${run.version_name}` : `V${index + 1}`
  }

  private draft() {
    const key = this.useSample ? sampleDraft : this.base
    const current = this.drafts.get(key)
    if (current) return current
    const draft: Draft = { docs: key === '' ? [] : null, removed: new Set(), files: [], replaced: [], pending: [],
      waiting: [], warning: '', loading: false, title: '', filter: 'all', query: '', page: 1 }
    this.drafts.set(key, draft)
    return draft
  }

  private changeSource() {
    this.confirm.checked = false
    this.versionName.value = this.draft().title
    this.search.value = this.draft().query
    this.baseSelect.disabled = this.useSample
    this.fileButton.hidden = this.useSample
    this.sampleButton.textContent = this.useSample ? '返回上传文档' : '添加示例资料'
    const { library, versions } = this.options
    const historical = !this.useSample && this.base && this.base !== versions.at(-1)?.run_id
    const version = versions.findIndex(run => run.run_id === this.base) + 1
    const forecast = node('p', 'build-upload-hint', '将在 ', node('strong', '', library.name), ' 创建 ',
      node('strong', '', `V${versions.length + 1}`), versions.length ? ' · 完成后可手动切换' : ' · 首次发布后可使用')
    this.hint.replaceChildren(forecast)
    if (historical) this.hint.append(node('p', 'rust build-upload-history',
      `基于历史版本 V${version} 构建，之后版本的资料变更不会自动带入。`))
    this.feedback.replaceChildren()
    void this.load()
  }

  private toggleSamples() {
    this.useSample = !this.useSample
    this.changeSource()
  }

  private async load() {
    const draft = this.draft()
    const base = this.base
    const useSample = this.useSample
    const needed = useSample ? !this.samples : draft.docs === null
    if (!needed || draft.loading) { this.renderSource(); return }
    draft.loading = true
    delete draft.error
    this.renderSource()
    try {
      if (useSample) this.samples = await api.samples()
      else {
        const data = await api.runDocuments(base)
        if (data.run_id !== base) throw new Error('资料清单与所选发布版本不一致。')
        draft.docs = data.documents
        const previous = this.options.previous
        if (previous?.base_run_id === base) {
          const kept = new Set(previous.keep_ids)
          draft.removed = new Set(data.documents.filter(doc => !kept.has(doc.doc_id)).map(doc => doc.doc_id))
          for (const file of previous.files ?? []) {
            const ids = data.documents.filter(doc => draft.removed.has(doc.doc_id)
              && fileNameKey(doc.name) === fileNameKey(file.name)).map(doc => doc.doc_id)
            if (ids.length) {
              draft.replaced.push({ file, ids })
              for (const id of ids) draft.removed.delete(id)
            } else draft.files.push(file)
          }
          draft.waiting.splice(0, previous.files?.length ?? 0)
        }
        this.include(draft, draft.waiting.splice(0))
      }
    } catch (error) {
      draft.error = error
    } finally {
      draft.loading = false
      if (this.isOpen() && draft === this.draft()) this.renderSource()
    }
  }

  private include(draft: Draft, files: File[]) {
    if (!files.length) return
    const old = new Map<string, string[]>()
    for (const doc of draft.docs ?? []) {
      const key = fileNameKey(doc.name)
      const ids = old.get(key) ?? []
      ids.push(doc.doc_id)
      old.set(key, ids)
    }
    const added = new Set([...draft.files, ...draft.pending.map(entry => entry.file),
      ...draft.replaced.map(entry => entry.file)].map(file => fileNameKey(file.name)))
    const rejected: string[] = []
    for (const file of files) {
      const key = fileNameKey(file.name)
      const ids = old.get(key)
      if (!/\.(txt|md|csv)$/i.test(file.name)) rejected.push(`${file.name} 格式不支持`)
      else if (added.has(key)) rejected.push(`${file.name} 已在新增清单中`)
      else {
        if (ids) draft.pending.push({ file, ids })
        else draft.files.unshift(file)
        added.add(key)
      }
    }
    draft.warning = rejected.length ? `${rejected.length} 项未加入：${rejected.join('；')}` : ''
    Object.assign(draft, { page: 1, query: '', filter: 'all' })
  }

  private currentSample() { return this.samples?.find(item => item.sample_id === this.sample) }

  private renderSource() {
    const draft = this.draft()
    this.sources.replaceChildren()
    if (draft.error) this.sources.append(problem(draft.error, () => void this.load()))
    if (draft.loading) this.sources.append(loading(this.useSample ? '正在读取内置案例…' : '正在读取原版资料…'))
    if (this.useSample && this.samples) {
      const select = node('select', '', option('', '请选择案例'),
        ...this.samples.map(sample => option(sample.sample_id, sample.name)))
      select.value = this.sample
      select.addEventListener('change', () => {
        this.sample = select.value
        this.draft().page = 1
        this.changed()
      })
      this.sources.append(node('p', 'muted', '示例资料单独构建，上传与复用清单仍保留在本弹窗。'),
        this.samples.length ? node('label', 'field', '案例资料', select) : node('p', 'muted', '暂无已登记的内置案例。'))
    }
    this.renderList()
    this.review()
  }

  private changed() {
    this.confirm.checked = false
    this.search.value = this.draft().query
    this.feedback.replaceChildren()
    this.renderList()
    this.review()
  }

  private rows(draft: Draft): Row[] {
    if (this.useSample) return (this.currentSample()?.documents ?? []).map(doc => ({ kind: 'added', name: doc.name }))
    const replacement = new Set(draft.replaced.flatMap(item => item.ids))
    return [
      ...draft.files.map((file): Row => ({ kind: 'added', name: file.name, action: () => {
        draft.files = draft.files.filter(item => item !== file)
      } })),
      ...draft.replaced.map((item): Row => ({ kind: 'replaced', name: item.file.name, action: () => {
        draft.replaced = draft.replaced.filter(entry => entry !== item)
      } })),
      ...(draft.docs ?? []).filter(doc => !replacement.has(doc.doc_id)).map((doc): Row => ({
        kind: draft.removed.has(doc.doc_id) ? 'removed' : 'kept', name: doc.name, action: () => {
          if (!draft.removed.delete(doc.doc_id)) draft.removed.add(doc.doc_id)
        },
      })),
    ]
  }

  private renderList() {
    const draft = this.draft()
    const rows = this.rows(draft)
    const counts = { kept: 0, added: 0, replaced: 0, removed: 0 }
    for (const row of rows) counts[row.kind]++
    const query = fileNameKey(draft.query.trim())
    const subset = rows.filter(row => (draft.filter === 'all' ? row.kind !== 'removed' : row.kind === draft.filter)
      && fileNameKey(row.name).includes(query))
    this.filters.replaceChildren(...fileKinds.map(([key, label]) => {
      const filter = button(`${label} ${key === 'all' ? rows.length - counts.removed : counts[key]}`, () => {
        Object.assign(draft, { filter: key, query: '', page: 1 })
        this.search.value = ''
        this.renderList()
        this.filters.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus({ preventScroll: true })
      }, 'chip')
      pressed(filter, draft.filter === key)
      return filter
    }))
    const display = draft.pending.length || draft.warning
    this.conflicts.replaceChildren(...(display ? [
      ...(draft.pending.length ? [this.pendingDialog(draft)] : []),
      ...(draft.warning ? [node('p', 'rust', draft.warning)] : []),
    ] : []))
    const size = 4
    const waitingFiles = !this.useSample && draft.docs === null ? draft.waiting : []
    const waitingQuery = draft.query.trim().toLowerCase()
    const waitingShown = waitingQuery ? waitingFiles.filter(file => file.name.toLowerCase().includes(waitingQuery)) : waitingFiles
    const totalCount = waitingFiles.length ? waitingShown.length : subset.length
    const pages = Math.max(1, Math.ceil(totalCount / size))
    draft.page = Math.min(Math.max(1, draft.page), pages)
    if (waitingFiles.length) {
      const shown = waitingShown.slice((draft.page - 1) * size, draft.page * size)
      this.list.replaceChildren(...shown.map(file => node('li', 'row',
        node('span', '', node('span', 'tag', '待核对'), file.name),
        node('span', 'muted', draft.loading ? '正在核对资料' : '待加载清单'))))
      if (!shown.length) this.list.append(node('li', 'muted', '无匹配文件。'))
    } else {
      const shown = subset.slice((draft.page - 1) * size, draft.page * size)
      this.list.replaceChildren(...shown.map(row => {
        const label = reviewLabels[row.kind]
        const control = row.action && button(label, () => { row.action?.(); draft.warning = ''; this.changed() }, 'link')
        if (control) control.setAttribute('aria-label', `${label} ${row.name}`)
        const tag = row.kind === 'added' ? '新增' : row.kind === 'replaced' ? '替换' : ''
        return node('li', 'row', node('span', '', tag && node('span', 'tag', tag), row.name), control)
      }))
      if (!shown.length) this.list.append(node('li', 'muted', draft.loading ? '正在核对资料。'
        : rows.length ? '无匹配文件。' : this.useSample ? '请选择内置案例。' : '请选择文件，或添加示例资料。'))
    }
    this.pagination.replaceChildren()
    if (pages > 1) {
      const start = (draft.page - 1) * size + 1
      const end = Math.min(totalCount, draft.page * size)
      const goto = (target: number) => {
        const clamped = Math.min(pages, Math.max(1, target))
        if (clamped === draft.page) return
        draft.page = clamped
        this.renderList()
      }
      const prev = button('上一页', () => goto(draft.page - 1), 'chip')
      const next = button('下一页', () => goto(draft.page + 1), 'chip')
      prev.disabled = draft.page <= 1
      next.disabled = draft.page >= pages
      const pageInput = node('input', 'build-upload-page')
      pageInput.type = 'text'
      pageInput.size = 3
      pageInput.value = String(draft.page)
      pageInput.setAttribute('inputmode', 'numeric')
      pageInput.setAttribute('aria-label', '页码')
      const jump = () => {
        const raw = pageInput.value.trim()
        const target = /^\d+$/.test(raw) ? Number(raw) : NaN
        if (!Number.isInteger(target) || target < 1 || target > pages) {
          pageInput.value = String(draft.page)
          return
        }
        if (target === draft.page) {
          pageInput.value = String(draft.page)
          return
        }
        goto(target)
      }
      pageInput.addEventListener('keydown', event => {
        if (event.key !== 'Enter') return
        event.preventDefault()
        jump()
      })
      const go = button('跳转', jump, 'chip')
      this.pagination.append(
        node('span', 'muted', `第 ${start}–${end} 份，共 ${totalCount} 份`),
        prev,
        `${draft.page} / ${pages}`,
        next,
        pageInput,
        go,
      )
    }
  }

  private pendingDialog(draft: Draft) {
    const decide = (replace: boolean) => {
      if (replace) for (const item of draft.pending) {
        for (const id of item.ids) draft.removed.delete(id)
        draft.replaced.push(item)
      }
      draft.pending = []
      this.changed()
    }
    const pending = node('div', 'build-upload-hint', `与基础版本同名的文件共 ${draft.pending.length} 份，替换仅影响新版本。`,
      node('ul', 'plain-list build-upload-matches', ...draft.pending.map(item => node('li', '', item.file.name,
        item.ids.length > 1 && `（替换基础版本内全部 ${item.ids.length} 份同名原资料）`))),
      node('div', 'row', button('跳过', () => decide(false), 'chip'),
        button('确认替换', () => decide(true), 'primary')))
    pending.setAttribute('role', 'status')
    return pending
  }

  private review() {
    const draft = this.draft()
    const rows = this.rows(draft)
    const kept = rows.filter(row => row.kind === 'kept').length
    const added = rows.filter(row => row.kind === 'added').length
    const replaced = rows.filter(row => row.kind === 'replaced').length
    const count = kept + added + replaced
    this.summary.textContent = draft.loading ? '资料清单读取后方可确认。' : !count ? '请先选择资料。'
      : this.useSample ? `上方列出的 ${count} 份案例资料。`
        : this.base ? `本次共 ${count} 份资料 · 保留 ${kept} 份 · 新增 ${added} 份 · 替换 ${replaced} 份。`
          : `上方列出的 ${count} 份新增文件。`
    this.controls.disabled = this.submitting || this.receiptPending
    this.confirm.disabled = this.controls.disabled || !this.options.model.ready || !count || draft.pending.length > 0
      || (this.useSample ? !this.currentSample() : !draft.docs)
    if (this.confirm.disabled) this.confirm.checked = false
    this.submit.disabled = this.confirm.disabled || !this.confirm.checked
      || (this.options.uncertain && !this.acknowledge.checked)
  }

  private async send() {
    if (this.submit.disabled || !this.isOpen()) return
    const draft = this.draft()
    const input: Build = { confirmed: true }
    if (draft.title.trim()) input.version_name = draft.title.trim()
    if (this.useSample) input.sample_id = this.sample
    else {
      const files = [...draft.files, ...draft.replaced.map(item => item.file)]
      if (files.length) input.files = files
      if (this.base) {
        const replaced = new Set(draft.replaced.flatMap(item => item.ids))
        input.base_run_id = this.base
        input.keep_ids = (draft.docs ?? []).filter(doc => !draft.removed.has(doc.doc_id) && !replaced.has(doc.doc_id))
          .map(doc => doc.doc_id)
      }
    }
    this.submitting = true
    this.review()
    this.feedback.replaceChildren(loading('正在提交构建任务…'))
    try {
      await this.options.submit(input, this.isOpen)
    } catch (error) {
      this.receiptPending = error instanceof ApiError && error.receiptUncertain
      if (!this.isOpen()) return
      this.feedback.replaceChildren(problem(error))
      if (this.receiptPending) this.feedback.append(node('div', 'notice',
        node('p', '', '回执待核实。请查看构建记录。'), button('查看构建记录', () => {
          this.dialog.close()
          this.options.showHistory()
        }, 'chip')))
    } finally {
      this.submitting = false
      if (this.isOpen()) this.review()
    }
  }
}
