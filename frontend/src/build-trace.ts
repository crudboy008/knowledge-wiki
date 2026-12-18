import { traceStages, type TraceItem, type TraceQuery } from './api/build-trace'
import type { Run } from './api/contracts'
import { batchName, traceChoice, TraceDetails } from './build-trace-details'
import { TraceList } from './build-trace-list'
import { button, node, pressed } from './dom'
import './build-trace.css'

const stageNotes = [
  '按实际写入路径统计，含新写和更新。相同页面可由多个批次更新。',
  '集中解疑按提出问题的资料归批。可展开查证结论。',
  '核查记录展示实际变更与已归档异常。没有写入的资料仍可能经过核查。',
  '整理为全库操作。关联本批按写过的页面或发布引用匹配。',
]

const nameSeparator = /^[\s_\-‐‑–—－·:：]+/

function shortDocumentName(name: string, code: string) {
  const title = name.trim()
  const suffix = title.slice(code.length)
  return title.slice(0, code.length).toUpperCase() === code.toUpperCase() && (!suffix || nameSeparator.test(suffix))
    ? suffix.replace(nameSeparator, '')
    : title
}

type Batch = TraceItem<'batches'>
type StageMemory = {
  /** 批次、节点与范围组合下的页码、搜索、类型和辅组位置。 */
  query: TraceQuery
  auxiliary?: TraceQuery
  auxiliaryOpen?: boolean
}

export class BuildTrace {
  private readonly body = node('div', 'trace-workspace')
  private readonly browser = node('aside', 'trace-batches')
  private readonly stage = node('article', 'trace-stage')
  private readonly total = node('small', 'muted')
  private readonly batchTitle = node('div', 'trace-batch-title')
  private readonly shortcuts = node('div', 'trace-quickbar')
  private readonly stages = node('nav', 'trace-tabs trace-stages')
  private readonly stageContent = node('div', 'trace-stage-content')
  private readonly global = button('全库汇总', () => this.select(null), 'trace-global')
  private readonly published = button('查看发布页 ↗', () => this.details.published(), 'chip')
  private readonly refresh = button('刷新档案', () => this.refreshTrace(), 'chip')
  readonly element = node('section', 'panel build-trace')
  private readonly details: TraceDetails
  private readonly batches: TraceList<'batches'>
  private readonly records = new Map<string, StageMemory>()
  private readonly summaries = new Map<number, Batch>()
  /** 空值表示选中全库汇总；未选中时为 undefined。 */
  private selected: Batch | null | undefined
  private stageNumber = 1
  private readonly globalStages = new Set<number>()
  private readStage?: () => void
  private leaveStage?: () => void
  private status?: Run['status']
  private available = false

  constructor(private readonly run: string, private readonly onAvailability: (available: boolean) => void) {
    this.details = new TraceDetails(run)
    this.batches = new TraceList(run, 'batches', {
      size: 6, fixedSize: true, search: '批次号或文档编号', unit: '批', empty: '未找到批次或文档。',
      clearQuery: () => this.selected ? { batch: this.selected.batch } : {},
      rows: result => result.items.map(batch => this.batchCard(batch)),
      receive: result => {
        this.setAvailable(result.available)
        this.total.textContent = result.available ? `${result.total} 批` : ''
        if (!result.available) return
        for (const batch of result.items) {
          this.summaries.set(batch.batch, batch)
          if (this.selected?.batch === batch.batch) this.selected = batch
        }
        if (this.selected === undefined) this.select(result.items[0] ?? null, false, false)
        if (this.selected === null && result.summary) {
          this.batchTitle.querySelector('small')!.textContent = `${result.summary.documents} 份文档 · 跨批解疑与全局整理`
        }
      },
      fail: () => this.setAvailable(false),
      submit: result => {
        const batch = result.items[0]
        if (batch) this.select(batch, true, true, this.matchedDocument(batch))
      },
    })
    this.global.append(node('small', 'muted', '跨批解疑与全局整理'))
    this.browser.append(node('div', 'trace-batch-heading', node('h3', '', '输入批次'), this.total),
      this.batches.element, this.global)
    this.stages.setAttribute('aria-label', '构建节点')
    this.stage.append(this.batchTitle, this.shortcuts, this.stages, this.stageContent)
    this.stage.hidden = this.global.hidden = this.published.hidden = true
    this.body.append(this.browser, this.stage)
    this.element.append(node('div', 'trace-title', node('h2', '', '构建全程追溯'),
      node('div', 'trace-actions', this.refresh, this.published)), this.body)
  }

  update(status: Run['status']) {
    if (this.status === status) return
    // 运行中仅在状态切换或用户主动刷新时读档，状态流仍由加工过程组件处理。
    const previouslyLive = this.status === 'queued' || this.status === 'running'
    this.status = status
    this.published.hidden = !this.available || status !== 'ready'
    if (previouslyLive && status === 'running') return
    this.refreshTrace()
  }

  dispose() {
    this.batches.dispose()
    this.leaveStage?.()
    this.details.dispose()
  }

  private refreshTrace() {
    this.batches.refresh()
    this.readStage?.()
  }

  private setAvailable(available: boolean) {
    this.available = available
    this.stage.hidden = !available
    this.published.hidden = !available || this.status !== 'ready'
    this.global.hidden = !available
    this.batches.controls.hidden = !available
    this.body.classList.toggle('trace-no-stage', !available)
    this.onAvailability(available)
  }

  private matchedDocument(batch: Batch) {
    const search = this.batches.state.q?.trim().toLowerCase()
    if (!search || /^(?:第\s*|b)?\d+(?:\s*批)?$/.test(search)) return
    const normalize = (value: string) => value.toLowerCase().replace(/\s/g, '')
    const term = normalize(search)
    return batch.docs.find(doc => [doc.code, doc.id].some(value => normalize(value) === term))
      ?? batch.docs.find(doc => [doc.code, doc.id, doc.name].some(value => normalize(value).includes(term)))
  }

  private batchCard(batch: Batch) {
    const open = () => this.select(batch, true, true, this.matchedDocument(batch))
    const card = node('div', 'trace-batch-card')
    const selected = this.selected?.batch === batch.batch
    card.classList.toggle('chosen', selected)
    const header = pressed(button('', open, 'trace-batch-select'), selected)
    header.setAttribute('aria-label', batchName(batch.batch))
    header.append(node('strong', '', batchName(batch.batch)), node('small', 'muted', `${batch.count} 份 · ${batch.pages} 页`))
    const match = this.matchedDocument(batch)
    const docs = batch.docs.map(doc => {
      const shortcut = button(doc.code || doc.id, () => this.select(batch, true, false, doc),
        `trace-batch-code${match?.id === doc.id ? ' hit' : ''}`)
      shortcut.title = doc.name
      shortcut.setAttribute('aria-label', `${doc.code || doc.id} · ${doc.name}`)
      return shortcut
    })
    if (batch.count > batch.docs.length) docs.push(button(`+${batch.count - batch.docs.length} 份 ›`, () => {
      this.select(batch, true, false)
      this.details.files(batch.batch, false)
    }, 'trace-batch-code more'))
    card.addEventListener('click', event => {
      if (event.target instanceof Element && !event.target.closest('button')) open()
    })
    card.append(header, node('div', 'trace-batch-codes', ...docs))
    return card
  }

  private select(batch: Batch | null, repaint = true, scroll = true, doc?: TraceItem<'documents'>) {
    const changed = this.selected?.batch !== batch?.batch || this.selected === undefined
    this.selected = batch
    pressed(this.global, !batch)
    if (repaint) this.batches.repaint()
    if (repaint) {
      const card = this.batches.content.querySelector<HTMLElement>('.chosen [aria-pressed="true"]')
      const destination = card ?? this.global
      destination.focus({ preventScroll: true })
    }
    if (changed) this.renderStage()
    if (doc) this.details.documents(batch?.batch ?? 0, doc)
    else if (scroll && window.matchMedia('(max-width: 809px)').matches) this.batchTitle.scrollIntoView({ block: 'start' })
  }

  private renderStage() {
    this.leaveStage?.()
    const batch = this.selected
    const number = batch?.batch ?? 0
    const align = node('div', 'trace-actions',
      button('按文档对照', () => this.details.documents(number), 'chip'),
      button('查看分片 ↗', () => this.details.files(number, true), 'link'))
    const heading = node('h3', '', batch ? batchName(number) : '全库汇总')
    const meta = node('small', 'muted', batch ? `${batch.count} 份文档 · 提取涉及 ${batch.pages} 页` : '跨批解疑与全局整理')
    this.batchTitle.replaceChildren(heading, meta, align)
    const preview = batch?.docs ?? [...this.summaries.values()].sort((a, b) => a.batch - b.batch).flatMap(item => item.docs)
    const seen = new Set<string>()
    const distinct = preview.filter(doc => {
      // 同一资料可跨批，文件名里的显示编号则可能重名。
      const key = doc.id
      if (seen.has(key)) return false
      seen.add(key)
      return true
    })
    const quick = distinct.slice(0, 3).map(doc => {
      const code = doc.code || doc.id
      const item = button('', () => this.details.documents(number, doc), 'trace-quick')
      item.append(node('b', '', code), node('span', '', shortDocumentName(doc.name, code)))
      item.title = doc.name
      item.setAttribute('aria-label', `对照 ${doc.name}`)
      return item
    })
    this.shortcuts.replaceChildren(...quick, button(batch ? `全部 ${batch.count} 份 ›` : '全部文档 ›',
      () => this.details.files(number, false), 'trace-all-files'))
    this.stages.replaceChildren(...traceStages.map((label, index) => traceChoice(label, index + 1 === this.stageNumber, () => {
      if (this.stageNumber === index + 1) return
      this.stageNumber = index + 1
      this.renderStage()
      this.stages.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus({ preventScroll: true })
    })))
    this.loadStage(number)
  }

  private loadStage(batch: number) {
    const stage = this.stageNumber
    const group = stage === 2 ? '共享页面' : stage === 3 ? '核查异常' : stage === 4 ? '实体合并' : ''
    const global = !batch || this.globalStages.has(stage)
    const scope = global ? 0 : batch
    const key = `${batch}/${stage}/${scope}`
    const saved = this.records.get(key)
    const switchScope = (all: boolean) => {
      if (all === global) return
      if (all) this.globalStages.add(stage)
      else this.globalStages.delete(stage)
      this.leaveStage?.()
      this.loadStage(batch)
      this.stageContent.querySelector<HTMLElement>('.trace-scopes [aria-pressed="true"]')?.focus({ preventScroll: true })
    }
    const scopeTabs = batch > 0 && (stage === 2 || stage === 4)
      ? node('div', 'trace-tabs trace-scopes', traceChoice(stage === 2 ? '本批提出' : '关联本批', !global, () => switchScope(false)),
        traceChoice('全库记录', global, () => switchScope(true))) : null
    const categories = node('div', 'trace-tabs trace-stage-categories')
    const stageNote = node('p', 'muted trace-stage-note', stageNotes[stage - 1])
    const list = new TraceList(this.run, 'stage', {
      search: stage === 2 ? '搜索问题、文档或结论' : '搜索页面名称或类型',
      unit: stage === 2 ? '条处置' : '个页面',
      empty: stage === 2 ? '没有匹配的解疑处置。' : '没有匹配的文件变更记录。',
      rows: result => result.items.map(item => this.stageRow(item, stage === 2)),
      receive: result => {
        if (stage === 3 && result.summary?.checked_batches?.length) {
          stageNote.textContent = `${stageNotes[stage - 1]}构建档案记录 ${result.summary.checked_batches.length} 批核查完成。`
        }
        if (stage !== 1 || !result.summary) return
        const counts = Object.entries(result.summary.counts).filter(([name]) => name !== '全部')
        const filter = list.state.filter ?? ''
        const choose = (next: string) => {
          if (next !== filter) list.update({ filter: next, page: 1 })
        }
        categories.replaceChildren(traceChoice(`全部 ${counts.reduce((sum, [, count]) => sum + count, 0)}`, !filter, () => choose('')),
          ...counts.map(([name, count]) => traceChoice(`${name} ${count}`, filter === name, () => choose(name))))
      },
    }, { batch: scope, stage, ...saved?.query })
    const extraSummary = node('summary', '', group)
    const extra = node('details', 'trace-extra-group', extraSummary)
    const auxiliary = group ? new TraceList(this.run, 'stage', {
      search: `搜索${group}`, unit: stage === 4 ? '组' : '条', empty: `没有匹配的${group}记录。`,
      rows: result => result.items.map(item => this.stageRow(item, false)),
      receive: result => {
        extraSummary.textContent = `${stage === 2 ? '全库目录与疑问页变更' : group} · ${result.total} ${stage === 4 ? '组' : '条'}`
        extra.hidden = !result.available || (result.total === 0 && !auxiliary?.state.q)
      },
    }, { batch: stage === 2 ? 0 : scope, stage, filter: group, ...saved?.auxiliary }) : undefined
    if (auxiliary) extra.append(auxiliary.element)
    extra.open = saved?.auxiliaryOpen ?? false
    this.stageContent.replaceChildren(...(scopeTabs ? [scopeTabs] : []), categories, stageNote,
      ...(auxiliary ? [extra] : []), list.element)
    this.readStage = () => { list.refresh(); auxiliary?.refresh() }
    this.leaveStage = () => {
      this.records.set(key, { query: list.state, ...(auxiliary ? { auxiliary: auxiliary.state } : {}), auxiliaryOpen: extra.open })
      list.dispose()
      auxiliary?.dispose()
    }
    this.readStage()
  }

  private stageRow(item: TraceItem<'stage'>, issue: boolean) {
    const action = () => this.details.page(item, false, issue ? undefined : item.seq)
    if (issue || item.detail || !item.path) {
      const status = item.published ? '已发布' : '未发布'
      const row = node('details', 'trace-stage-record', node('summary', '',
        node('span', 'tag', item.kind), node('strong', '', item.title)),
      item.description && node('p', '', item.description),
      item.detail && node('p', 'trace-stage-answer', item.detail),
      item.codes?.length ? node('div', 'trace-evidence-actions', ...item.codes.map(code => this.details.citation(code))) : null,
      item.path && button(item.kind === '实体合并' && item.seq !== undefined ? '查看合并变更' : '查看关联页面', action, 'link'),
      item.receipt !== undefined ? node('small', 'muted', `合并回执 ${item.receipt}`)
        : item.marker !== undefined ? node('small', 'muted', `迁移标记记录 ${item.marker}`)
          : item.seq !== undefined && node('small', 'muted', `记录 ${item.seq}`))
      if (!item.detail && !item.description && !item.path) row.append(node('p', 'muted', status))
      return row
    }
    return this.details.pageRow(item, `${item.changes} 次变更 · ${item.published ? '已发布' : '未见发布正文'}`, action)
  }
}
