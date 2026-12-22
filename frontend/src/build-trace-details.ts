import { api } from './api/client'
import {
  traceStageName, type TraceCompareType, type TraceItem, type TracePage, type TraceQuery,
} from './api/build-trace'
import { TraceList } from './build-trace-list'
import { button, loading, node, pressed, problem } from './dom'

const compareTypes: Record<TraceCompareType, string> = {
  merged: '已合并', added: '新增引用', lost: '不再引用', kept: '两侧都有',
}
export const batchName = (batch: number) => batch ? `第 ${String(batch).padStart(2, '0')} 批` : '全库'

const pureCodePattern = /^[A-Za-z]{0,12}[-_.]?\d[\dA-Za-z_.-]*$/

type PageHeading = { title: string; code: string | null }
type PageTab = 'overview' | 'history' | 'final'
type OverviewFieldKey =
  | 'name' | 'kind' | 'metric' | 'value' | 'unit' | 'scope' | 'source'
  | 'relation' | 'relLeft' | 'relRight' | 'relType'

const overviewKeyMap: Record<string, OverviewFieldKey> = {
  '名称': 'name', '页面名称': 'name', '实体名称': 'name', '主体名称': 'name', '标题': 'name',
  '类型': 'kind', '页面类型': 'kind', '实体类型': 'kind', '分类': 'kind', '类别': 'kind',
  '指标名称': 'metric', '指标': 'metric', '指标项': 'metric', '财务指标': 'metric', '统计指标': 'metric',
  '原始数值单位': 'value', '原始数值与单位': 'value', '原始数值': 'value', '数值单位': 'value', '数值与单位': 'value',
  '数值': 'value', '指标值': 'value', '原值': 'value', '金额': 'value', '比率': 'value', '占比': 'value',
  '单位': 'unit', '计量单位': 'unit', '原始单位': 'unit',
  '适用范围': 'scope', '适用口径': 'scope', '统计口径': 'scope', '口径': 'scope', '范围': 'scope',
  '适用对象': 'scope', '时间范围': 'scope', '统计周期': 'scope', '报告期': 'scope', '期间': 'scope',
  '出处': 'source', '来源': 'source', '资料来源': 'source', '数据来源': 'source', '原文出处': 'source', '引证': 'source', '依据': 'source',
  '关系双方': 'relation', '关联双方': 'relation', '双方': 'relation', '参与方': 'relation', '关联方': 'relation',
  '主体': 'relLeft', '源实体': 'relLeft', '头实体': 'relLeft', '起点': 'relLeft', '甲方': 'relLeft', '来源实体': 'relLeft',
  '客体': 'relRight', '目标实体': 'relRight', '尾实体': 'relRight', '终点': 'relRight', '乙方': 'relRight',
  '关系类型': 'relType', '关系': 'relType',
}

const overviewKvPattern = /^(?:\*\*|__|`)?([^:：\n|`]{1,16})(?:\*\*|__|`)?\s*[:：]\s*(.+)$/

function headingFromText(raw: string): PageHeading {
  const text = raw.trim()
  if (!text) return { title: '名称待核', code: null }
  if (pureCodePattern.test(text)) return { title: '名称待核', code: text }
  return { title: text, code: null }
}

function pageHeading(page: TracePage): PageHeading {
  return headingFromText(page.title || '')
}

function pageRowMain(page: TracePage) {
  const info = pageHeading(page)
  const pathText = info.code ? `编号 ${info.code} · ${page.path}` : page.path
  return node('span', 'trace-record-main',
    node('strong', '', info.title),
    node('small', 'muted trace-record-path', pathText))
}

function pageHeaderMeta(page: TracePage, heading: PageHeading) {
  return node('div', 'trace-page-meta',
    node('div', 'trace-page-tags',
      page.kind ? node('span', 'tag', page.kind) : null,
      heading.code ? node('span', 'tag trace-code-tag', `编号 ${heading.code}`) : null),
    node('small', 'muted trace-page-path', page.path))
}

function splitTableRow(text: string): string[] | null {
  const trimmed = text.trim()
  if (!trimmed.includes('|')) return null
  const parts: string[] = []
  let buf = ''
  let escaped = false
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i]
    if (ch === undefined) continue
    if (escaped) {
      buf += ch === '|' ? '|' : `\\${ch}`
      escaped = false
      continue
    }
    if (ch === '\\') {
      escaped = true
      continue
    }
    if (ch === '|') {
      parts.push(buf)
      buf = ''
      continue
    }
    buf += ch
  }
  if (escaped) buf += '\\'
  parts.push(buf)
  if (parts.length < 2) return null
  if (parts[0] === '') parts.shift()
  if (parts.length > 0 && parts[parts.length - 1] === '') parts.pop()
  const cells = parts.map(cell => cell.trim())
  return cells.length >= 2 ? cells : null
}

function isDividerRow(cells: string[]) {
  return cells.every(cell => /^:?-{2,}:?$/.test(cell))
}

function unwrapInline(raw: string) {
  const text = raw.trim()
  if ((text.startsWith('**') && text.endsWith('**')) || (text.startsWith('__') && text.endsWith('__'))) {
    return text.slice(2, -2).trim()
  }
  if (text.startsWith('`') && text.endsWith('`') && text.length >= 2) {
    return text.slice(1, -1).trim()
  }
  return text
}

function extractOverviewFields(lines: Array<{ line: number; text: string }>) {
  const bucket = new Map<OverviewFieldKey, string[]>()
  const record = (rawKey: string, rawVal: string) => {
    const mapped = overviewKeyMap[unwrapInline(rawKey)]
    const value = unwrapInline(rawVal)
    if (!mapped || !value || /^-{2,}$/.test(value)) return
    const list = bucket.get(mapped) ?? []
    if (!list.includes(value)) list.push(value)
    bucket.set(mapped, list)
  }
  let tableHeaders: string[] | null = null
  for (let i = 0; i < lines.length; i++) {
    const entry = lines[i]
    if (!entry) continue
    const cells = splitTableRow(entry.text)
    if (cells) {
      if (isDividerRow(cells)) continue
      const next = lines[i + 1]
      const nextCells = next ? splitTableRow(next.text) : null
      if (nextCells && isDividerRow(nextCells)) {
        tableHeaders = cells.map(unwrapInline)
        i++
        continue
      }
      if (tableHeaders) {
        for (let c = 0; c < tableHeaders.length; c++) {
          const head = tableHeaders[c]
          const cell = cells[c]
          if (head && cell) record(head, cell)
        }
        continue
      }
      const keyCell = cells[0]
      const valCell = cells[1]
      if (cells.length === 2 && keyCell && valCell) record(keyCell, valCell)
      continue
    }
    tableHeaders = null
    const cleaned = entry.text.trim().replace(/^(?:[-*+•]|\d+[.)]|>+)\s+/, '').trim()
    const match = overviewKvPattern.exec(cleaned)
    const rawKey = match?.[1]?.trim()
    const rawVal = match?.[2]?.trim()
    if (rawKey && rawVal && !/^https?$/i.test(rawKey)) record(rawKey, rawVal)
  }
  return (key: OverviewFieldKey) => bucket.get(key)?.join('；') ?? ''
}

function hasAttachedUnit(rawValue: string, rawUnit: string): boolean {
  const unit = rawUnit.trim()
  if (!unit) return false
  const escapedUnit = unit.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const attachedPattern = new RegExp(`(?:^|[^\\d])\\d+(?:,\\d{3})*(?:\\.\\d+)?\\s*${escapedUnit}$`)
  const segments = rawValue.split(/[;；]/).map(part => part.trim()).filter(Boolean)
  if (segments.length === 0) return false
  return segments.every(segment => {
    const withoutDates = segment
      .replace(/\d{4}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?/g, ' ')
      .replace(/\d{1,2}\s*月\s*\d{1,2}\s*[日号]/g, ' ')
      .replace(/(?:截至|截止|自|至|于)\s*\d{1,2}\s*[月日号]/g, ' ')
      .replace(/\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?/g, ' ')
      .trim()
    return attachedPattern.test(withoutDates)
  })
}

function latestAddedChange(items: TraceItem<'history'>[]) {
  for (let i = items.length - 1; i >= 0; i--) {
    const item = items[i]
    if (!item) continue
    const lines = item.diff
      .filter(([sign, , text]) => sign > 0 && text.trim().length > 0)
      .map(([, line, text]) => ({ line, text }))
    if (lines.length > 0) return { item, lines }
  }
  return null
}

type OverviewResult = {
  items: TraceItem<'history'>[]
  summary?: { title?: string | undefined; published: boolean; destination?: TracePage | null | undefined } | undefined
}

type OverviewActions = {
  cite: (text: string, codes?: string[] | undefined) => readonly (Node | string | false | null | undefined)[]
  openDestination: (destination: TracePage) => Node
  showHistory: () => void
  showFinal: () => void
}

function renderPageOverview(container: HTMLElement, page: TracePage, result: OverviewResult, actions: OverviewActions) {
  const summary = result.summary
  const latest = latestAddedChange(result.items)
  const get = latest ? extractOverviewFields(latest.lines) : () => ''
  const summaryHeading = summary?.title ? headingFromText(summary.title) : null
  const pageInfo = pageHeading(page)
  const extractedName = get('name')
  const code = pageInfo.code ?? summaryHeading?.code ?? null
  const displayName = summaryHeading && !summaryHeading.code && summaryHeading.title !== '名称待核'
    ? summaryHeading.title
    : !pageInfo.code && pageInfo.title !== '名称待核'
      ? pageInfo.title
      : extractedName || (code ? `名称待核（编号 ${code}）` : '名称待核')
  const metaNameUsed = Boolean(
    (summaryHeading && !summaryHeading.code && summaryHeading.title !== '名称待核') ||
    (!pageInfo.code && pageInfo.title !== '名称待核')
  )
  const nameFromChange = !metaNameUsed && Boolean(extractedName)
  const metaKind = (page.kind || '').trim()
  const extractedKind = get('kind')
  const kindFromChange = !metaKind && Boolean(extractedKind)
  const displayKind = metaKind || extractedKind
  const metric = get('metric')
  const rawValue = get('value')
  const rawUnit = get('unit')
  const valueUnit = rawValue && rawUnit
    ? (hasAttachedUnit(rawValue, rawUnit) ? rawValue : `${rawValue}（单位：${rawUnit}）`)
    : rawValue || (rawUnit ? `单位：${rawUnit}` : '')
  const scope = get('scope')
  const source = get('source') || (latest?.item.codes?.length ? latest.item.codes.join(' · ') : '')
  const relDirect = get('relation')
  const relLeft = get('relLeft')
  const relRight = get('relRight')
  const relType = get('relType')
  const relation = relDirect
    ? (relType && !relDirect.includes(relType) ? `${relDirect} · 关系：${relType}` : relDirect)
    : (relLeft || relRight)
      ? [relLeft && `主体：${relLeft}`, relRight && `客体：${relRight}`, relType && `关系：${relType}`].filter(Boolean).join(' · ')
      : ''

  const fields: Array<[string, string]> = [['名称', displayName]]
  if (displayKind) fields.push(['类型', displayKind])
  if (metric) fields.push(['指标名称', metric])
  if (valueUnit) fields.push(['原始数值单位', valueUnit])
  if (scope) fields.push(['适用范围', scope])
  if (source) fields.push(['出处', source])
  if (relation) fields.push(['关系双方', relation])

  const statusText = summary?.published ? '已发布' : summary?.destination ? '已合并' : '未发布'
  const noteText = latest
    ? (nameFromChange || kindFromChange || metric || valueUnit || scope || source || relation
      ? `名称或类型可能来自档案元数据，其余摘自最近新增变更片段（${traceStageName(latest.item.stage)} · ${batchName(latest.item.batch)} · 第 ${latest.item.seq} 条）中实际可辨识变更，非页面最终发布值。`
      : `基于当前档案元数据展示；最近新增变更片段（${traceStageName(latest.item.stage)} · ${batchName(latest.item.batch)} · 第 ${latest.item.seq} 条）未辨识出可摘录字段，非页面最终发布值。`)
    : '基于当前档案元数据展示；未发现可摘录的新增变更片段，非页面最终发布值。'

  const banner = node('div', 'trace-overview-banner',
    node('span', 'tag', statusText),
    node('span', 'muted trace-overview-note', noteText),
    node('span', 'trace-overview-actions',
      summary?.published ? button('查看发布正文', actions.showFinal, 'trace-inline-btn') : null,
      button('查看变更轨迹', actions.showHistory, 'trace-inline-btn')))

  const card = node('dl', 'trace-overview-card',
    ...fields.map(([label, val]) => node('div', 'trace-overview-field',
      node('dt', 'muted', label),
      node('dd', 'trace-overview-val', ...actions.cite(val, latest?.item.codes)))))

  const destinationSection = !summary?.published && summary?.destination
    ? node('div', 'trace-overview-section',
      node('p', 'muted trace-overview-title', '合并去向'),
      actions.openDestination(summary.destination))
    : null

  const excerptSection = latest
    ? node('div', 'trace-overview-section',
      node('p', 'muted trace-overview-title', `最近新增片段原文（第 ${latest.item.seq} 条变更 · 非最终值）`),
      node('div', 'trace-overview-excerpt',
        ...latest.lines.map(({ line, text }) => node('div', 'trace-overview-line',
          node('span', 'muted trace-overview-lineno', String(line)),
          node('span', 'trace-overview-text', ...actions.cite(text, latest.item.codes))))),
      latest.item.diff_truncated === true && node('p', 'muted', '此条变更仅显示部分差异。'))
    : null

  const parts: Node[] = [banner, card]
  if (destinationSection) parts.push(destinationSection)
  if (excerptSection) parts.push(excerptSection)
  container.replaceChildren(...parts)
}
export const docCounts = (doc: TraceItem<'documents'>) => [
  doc.extracted !== undefined && `提取 ${doc.extracted} 页`,
  doc.published !== undefined && `发布引用 ${doc.published} 页`,
].filter(Boolean).join(' · ')

export function traceChoice(label: string, active: boolean, action: () => void) {
  return pressed(button(label, action, 'trace-choice'), active)
}

type Frame = {
  /** 当前弹窗层的标题区和内容，进入子层时原样保留。 */
  root: HTMLElement
  /** 此层所有分页读取的撤销操作。 */
  dispose: (() => void)[]
  /** 进入子层前的窗口、目录位置和操作焦点。 */
  scroll: number
  innerScroll: Array<[HTMLElement, number]>
  focus: HTMLElement | null
}

type DirectoryMemory = {
  /** 此范围的搜索、分页和所选资料。 */
  query: TraceQuery
  selected?: TraceItem<'documents'>
}

export class TraceDetails {
  private readonly dialog = node('dialog', 'trace-dialog')
  private readonly frames: Frame[] = []
  private readonly directories = new Map<number, DirectoryMemory>()
  private opener: HTMLElement | null = null

  constructor(private readonly run: string) {
    this.dialog.setAttribute('aria-label', '构建档案详情')
    this.dialog.addEventListener('cancel', event => {
      event.preventDefault()
      this.back()
    })
  }

  dispose() { this.close() }

  private open(title: string) {
    const current = this.frames.at(-1)
    const focus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    if (current) {
      current.scroll = this.dialog.scrollTop
      current.innerScroll = [...current.root.querySelectorAll<HTMLElement>('*')]
        .filter(item => item.scrollTop).map(item => [item, item.scrollTop])
      current.focus = focus
    } else this.opener = focus
    const heading = node('h2', '', title)
    heading.tabIndex = -1
    const toolbar = node('div', 'trace-dialog-toolbar',
      current ? button('‹ 返回上一层', () => this.back(), 'link') : node('small', '', '构建档案'),
      button('关闭', () => this.close(), 'chip'))
    const body = node('div', 'trace-dialog-body')
    const frame: Frame = {
      root: node('div', 'trace-dialog-frame', node('header', 'trace-dialog-header', toolbar, heading), body),
      dispose: [], scroll: 0, innerScroll: [], focus: null,
    }
    this.frames.push(frame)
    this.dialog.replaceChildren(frame.root)
    if (!this.dialog.open) {
      document.body.append(this.dialog)
      this.dialog.showModal()
    }
    this.dialog.scrollTop = 0
    heading.focus({ preventScroll: true })
    return { body, onClose: (dispose: () => void) => frame.dispose.push(dispose) }
  }

  private back() {
    const previous = this.frames.at(-2)
    if (!previous) {
      this.close()
      return
    }
    this.frames.pop()?.dispose.forEach(dispose => dispose())
    this.dialog.replaceChildren(previous.root)
    this.dialog.scrollTop = previous.scroll
    for (const [node, top] of previous.innerScroll) node.scrollTop = top
    previous.focus?.focus({ preventScroll: true })
  }

  private close() {
    for (const frame of this.frames.splice(0)) frame.dispose.forEach(dispose => dispose())
    if (this.dialog.open) this.dialog.close()
    this.dialog.remove()
    this.dialog.replaceChildren()
    if (this.opener?.isConnected) this.opener.focus({ preventScroll: true })
    this.opener = null
  }

  files(batch: number, parts: boolean) {
    const { body, onClose } = this.open(`${batchName(batch)} · ${parts ? '文档分片' : '全部文档'}`)
    const rows = <View extends 'documents' | 'segments'>(view: View, search: string, unit: string) => {
      const list = new TraceList(this.run, view, {
        search, unit, empty: '未找到匹配资料。',
        rows: result => result.items.map(doc => {
          const metadata = 'segment' in doc
            ? [doc.fragment_id, doc.segment, `原文第 ${doc.start}–${doc.end} 行`].filter(Boolean).join(' · ')
            : docCounts(doc)
          const row = button('', () => this.documents(batch, doc), 'trace-file-row')
          row.append(node('span', '', node('strong', '', doc.name),
            node('small', '', [doc.code, batchName(doc.batch), metadata].filter(Boolean).join(' · '))),
          node('small', 'rust', '查看对照 ↗'))
          return row
        }),
      }, { batch })
      body.append(list.element)
      onClose(() => list.dispose())
      list.update()
    }
    if (parts) rows('segments', '搜索编号、文件名或分片', '个分片')
    else rows('documents', '搜索编号或文件名', '份文档')
  }

  documents(batch: number, target?: TraceItem<'documents'>) {
    const { body, onClose } = this.open(`${batchName(batch)} · 按文档查看`)
    const memory = this.directories.get(batch) ?? { query: {} }
    this.directories.set(batch, memory)
    const heading = node('h3', '', '文档目录')
    const count = node('small', 'muted')
    const locator = node('div')
    const facts = node('section', 'trace-doc-facts')
    const title = node('div', 'trace-doc-title')
    const tabs = node('div', 'trace-tabs')
    const panel = node('div', 'trace-facts-panel')
    facts.append(title, tabs, panel)
    const workspace = node('div', 'trace-doc-workspace')
    body.append(workspace)
    let cancelFacts: (() => void) | undefined
    let active = '对照'
    let scope = ''
    let filterCounts: Record<string, number> = {}
    const showTabs = () => {
      const doc = memory.selected
      if (!doc) return
      const categories = Object.entries(filterCounts).filter(([key]) => key !== '全部' && key !== '发布')
      tabs.replaceChildren(
        traceChoice('提取与发布对照', active === '对照', () => openFacts('对照')),
        traceChoice(doc.extracted === undefined ? '提取全部' : `提取全部 ${doc.extracted} 页`,
          active === '', () => openFacts('')),
        ...categories.map(([name, total]) =>
          traceChoice(`${name} ${total} 页`, active === name, () => openFacts(name))),
        traceChoice(doc.published === undefined ? '发布引用' : `发布引用 ${doc.published} 页`,
          active === '发布', () => openFacts('发布')),
      )
    }
    const openFacts = (tab: string) => {
      const doc = memory.selected
      if (!doc) return
      cancelFacts?.()
      active = tab
      scope = ''
      showTabs()
      if (tab === '对照') {
        const counts = node('div', 'trace-compare-summary')
        const filters = node('div', 'trace-tabs')
        const columns = node('div', 'trace-pair trace-pair-labels',
          node('span', '', '提取时的页面'), node('span', '', '变化'), node('span', '', '发布后的页面'))
        const list = new TraceList(this.run, 'compare', {
          unit: '条对照', empty: '没有匹配的页面对照记录。',
          rows: result => result.items.map(item => this.pair(item, doc.id)),
          receive: result => {
            if (!result.available || !result.summary) return
            const sum = result.summary
            counts.replaceChildren(node('strong', '', [
              `提取 ${sum.extracted} 页`, sum.merged && `− 合并 ${sum.merged} 页`,
              sum.lost && `− 不再引用 ${sum.lost} 页`, sum.added && `＋ 新增引用 ${sum.added} 页`,
              `＝ 发布引用 ${sum.published} 页`,
            ].filter(Boolean).join(' ')),
            node('small', 'muted', `${sum.kept} 页两侧都有。新增指提取后开始引用本文，不一定是新建页面。`))
            filters.replaceChildren(
              traceChoice(`全部对照 ${sum.extracted + sum.added}`, scope === '', () => setScope('')),
              ...(Object.entries(compareTypes) as Array<[TraceCompareType, string]>)
                .filter(([type]) => sum[type] > 0)
                .map(([type, label]) => traceChoice(`${label} ${sum[type]}`, scope === type, () => setScope(type))),
            )
          },
        }, { doc: doc.id })
        const setScope = (next: string) => {
          scope = next
          list.update({ page: 1, filter: next })
        }
        panel.replaceChildren(counts, filters, columns, list.element)
        cancelFacts = () => list.dispose()
        list.update()
      } else {
        const list = new TraceList(this.run, 'facts', {
          unit: '页', empty: '没有匹配的引用记录。可切换到其他视角核对。',
          rows: result => result.items.map(item => this.factPage(item, tab === '发布', doc.id)),
          receive: result => {
            if (result.summary && tab !== '发布') {
              filterCounts = result.summary.counts
              showTabs()
            }
          },
        }, { doc: doc.id, filter: tab })
        panel.replaceChildren(node('p', 'muted', tab === '发布'
          ? '按发布正文中引用本文的证据编号归集。' : '汇总提取时写入且引用本文的内容，可能来自多个批次。'), list.element)
        cancelFacts = () => list.dispose()
        list.update()
      }
    }
    const paintTitle = (doc: TraceItem<'documents'>) => {
      title.replaceChildren(node('div', 'trace-doc-heading', node('h3', '', doc.name),
        button('查看原文 ↗', () => this.source(doc.id), 'link')),
      node('small', 'muted', [doc.code, batchName(doc.batch), docCounts(doc)].filter(Boolean).join(' · ')))
    }
    const select = (doc: TraceItem<'documents'>, scroll = false) => {
      memory.selected = doc
      filterCounts = {}
      paintTitle(doc)
      openFacts('对照')
      // 类型数取该资料的全部提取视图，切换对照无须等待此请求。
      const inspect = new AbortController()
      const cancel = cancelFacts
      void api.trace(this.run, 'facts', { doc: doc.id, size: 1 }, inspect.signal).then(result => {
        if (!inspect.signal.aborted && memory.selected?.id === doc.id && result.summary) {
          filterCounts = result.summary.counts
          showTabs()
        }
      }).catch(() => { /* 提取列表可由用户打开并独立重读。 */ })
      cancelFacts = () => { inspect.abort(); cancel?.() }
      if (scroll && window.matchMedia('(max-width: 809px)').matches) facts.scrollIntoView({ block: 'start' })
    }
    const list = new TraceList(this.run, 'documents', {
      search: '输入文件名或编号', unit: '份', empty: '未找到匹配文档。',
      rows: result => result.items.map(doc => {
        const pick = button('', () => {
          select(doc, true)
          list.repaint()
          list.content.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus({ preventScroll: true })
        }, 'trace-doc-pick')
        pick.append(node('span', '', doc.name),
          node('small', 'muted', [doc.code, batchName(doc.batch), docCounts(doc)].filter(Boolean).join(' · ')))
        return pressed(pick, doc.id === memory.selected?.id)
      }),
      receive: result => {
        count.textContent = result.available ? `${result.total} / ${result.summary?.documents ?? result.total} 份` : ''
        if (!memory.selected && result.items[0]) select(result.items[0])
        const selected = memory.selected
        const detailed = result.items.find(doc => doc.id === selected?.id)
        if (selected && detailed && (selected.extracted !== detailed.extracted || selected.published !== detailed.published)) {
          // 快捷入口只回传简要资料。目录补齐数字时保留当前标签及分页。
          memory.selected = detailed
          paintTitle(detailed)
          showTabs()
        }
        locator.replaceChildren(...(selected && !result.items.some(doc => doc.id === selected.id)
          ? [button('定位当前文档', () => list.update({ q: '', focus: selected.id }), 'link')] : []))
      },
    }, { batch, ...memory.query })
    workspace.append(node('section', 'trace-directory', node('div', 'trace-doc-heading', heading, count),
      list.element, locator), facts)
    onClose(() => {
      memory.query = list.state
      list.dispose()
      cancelFacts?.()
    })
    if (target) select(target)
    else if (memory.selected) select(memory.selected)
    list.update(target ? { q: '', focus: target.id } : {})
  }

  private pair(item: TraceItem<'compare'>, doc: string) {
    const title = (page: TracePage | null, fallback: string, final: boolean) => page
      ? node('div', '', button(page.title + (final ? ' ↗' : ''), () => this.page(page, final, final ? undefined : item.extract_seq, doc), 'trace-page-link'),
        node('small', 'muted', page.path))
      : node('div', '', node('small', 'muted', fallback))
    const evidence = item.evidence.length || item.evidence_truncated ? node('details', '',
      node('summary', '', `核对本文证据 · ${item.evidence.length} 条`),
      ...item.evidence.map(line => this.evidence(line)),
      item.evidence_truncated === true && node('p', 'muted', '更多证据见页面正文或变更记录。')) : null
    const merged = item.receipt !== undefined ? `整理 · 合并回执 ${item.receipt}`
      : item.marker !== undefined ? `整理 · 迁移标记记录 ${item.marker}` : '整理阶段记录合并'
    const reasons = item.type === 'merged' ? merged
      : item.type === 'added' ? (item.seq ? `${traceStageName(item.stage ?? 0)} · 首次见引用 ${item.seq}` : '发布正文新增本文引用')
        : item.type === 'kept' ? '提取与发布均引用本文' : '发布正文中未查询到本文引用'
    const linked = item.type === 'added' || item.type === 'merged' ? item.after : item.before
    const migration = item.type === 'merged' && item.seq === undefined && item.marker !== undefined
    const history = migration ? item.before : linked ?? item.before
    const sequence = migration ? item.marker : linked ? item.seq : undefined
    const action = migration ? '查看迁移标记' : item.type === 'merged' && sequence !== undefined ? '查看合并变更'
      : item.type === 'added' && sequence !== undefined ? '查看首次引用' : '查看变更'
    return node('section', 'trace-pair-row',
      node('div', 'trace-pair', title(item.before, '提取时未引用本文', false),
        node('span', `trace-pair-badge ${item.type}`, compareTypes[item.type]), title(item.after, '无直接引用', true)),
      item.via?.length ? node('small', 'muted', `经 ${item.via.join(' → ')}`) : null,
      node('div', 'trace-evidence-actions', node('small', 'muted', reasons),
        history && button(action, () => this.page(history, false, sequence ?? (history === item.before ? item.extract_seq : undefined), doc), 'link')), evidence)
  }

  private factPage(page: TraceItem<'facts'>, published: boolean, doc: string) {
    const [first, ...other] = page.evidence
    return node('section', 'trace-fact-card',
      node('div', 'trace-evidence-actions', node('span', 'tag', page.kind), node('strong', '', page.title)),
      node('small', 'muted trace-record-path', page.path),
      first && this.evidence(first, published ? 'published' : 'archive'),
      other.length > 0 && node('details', '', node('summary', '', `展开其余 ${other.length} 条证据`),
        ...other.map(line => this.evidence(line, published ? 'published' : 'archive'))),
      page.evidence_truncated === true && node('p', 'muted', '更多证据见页面正文或变更记录。'),
      node('div', 'trace-evidence-actions', button('变更轨迹', () => this.page(page, false, published ? undefined : first?.line, doc), 'link'),
        button('发布正文或去向 ↗', () => this.page(page, true, undefined, doc), 'link')))
  }

  private evidence(line: TraceItem<'facts'>['evidence'][number], fallback?: 'archive' | 'published') {
    const origin = line.origin ?? fallback
    const location = origin === 'published' ? '发布页第' : origin === 'archive' ? '变更档案第' : '记录第'
    return node('div', 'trace-evidence',
      node('div', '', line.text),
      node('div', 'trace-evidence-actions', ...line.codes.map(code => this.citation(code, line.ranges?.[code])),
        node('small', 'muted', `${location} ${line.line} 行`)))
  }

  citation(code: string, range?: readonly [number, number]) {
    const doc = /^([^-]+)-c\d+$/.exec(code)?.[1]
    if (!doc) return node('code', '', code)
    const label = range ? `原文 ${range[0]}${range[0] === range[1] ? '' : `–${range[1]}`} 行 ↗` : code
    const link = button(label, () => this.source(doc, code, range), 'trace-citation')
    if (range) {
      link.title = code
      link.setAttribute('aria-label', `${label} · ${code}`)
    }
    return link
  }

  private citedText(text: string, known: string[] = []) {
    if (!known.length) return [text]
    const result: Array<Node | string> = []
    let end = 0
    for (const match of text.matchAll(/(?<!\\)\[(d\d+-c\d+)\]/g)) {
      if (!known.includes(match[1]!)) continue
      result.push(text.slice(end, match.index), this.citation(match[1]!))
      end = match.index + match[0].length
    }
    result.push(text.slice(end))
    return result
  }

  published() {
    const { body, onClose } = this.open('发布版本 · 知识页面')
    const list = new TraceList(this.run, 'published', {
      search: '搜索页面名称或类型', unit: '页', empty: '没有匹配的发布页。',
      rows: result => result.items.map(page => this.pageRow(page, '发布正文', () => this.page(page, true))),
    })
    body.append(list.element)
    onClose(() => list.dispose())
    list.update()
  }

  pageRow(page: TracePage, description: string, action: () => void) {
    const row = button('', action, 'trace-record')
    row.append(node('span', 'tag', page.kind),
      pageRowMain(page),
      node('small', 'muted', description), node('span', 'trace-record-arrow', '›'))
    return row
  }

  page(page: TracePage, published = false, seq?: number, doc?: string) {
    const heading = pageHeading(page)
    const { body, onClose } = this.open(heading.title)
    const overview = node('section', 'trace-overview')
    let activeTab: PageTab = published ? 'final' : seq !== undefined ? 'history' : 'overview'
    const tabs = node('div', 'trace-tabs')
    const history = node('section')
    const final = node('section')
    let count: number | undefined
    let finalLabel = '发布正文或去向'
    let finalLoaded = false
    const redrawTabs = () => tabs.replaceChildren(
      traceChoice('内容概览', activeTab === 'overview', () => show('overview')),
      traceChoice(count === undefined ? '变更轨迹' : `变更轨迹 · ${count}`, activeTab === 'history', () => show('history')),
      traceChoice(finalLabel, activeTab === 'final', () => show('final')),
    )
    const show = (tab: PageTab) => {
      activeTab = tab
      overview.hidden = tab !== 'overview'
      history.hidden = tab !== 'history'
      final.hidden = tab !== 'final'
      redrawTabs()
      if (tab === 'final' && !finalLoaded && listData) {
        finalLoaded = true
        if (listData.published) {
          const lines = this.lines('page', { path: page.path })
          final.replaceChildren(lines.element)
          onClose(() => lines.dispose())
        } else if (listData.destination) {
          const destination = listData.destination
          final.replaceChildren(this.pageRow(destination, '查看保留页', () => this.page(destination, true, undefined, doc)))
        } else final.replaceChildren(node('p', 'muted', '本次档案中没有此页面的发布正文或明确合并去向。'))
      }
    }
    let listData: { published: boolean; destination?: TracePage | null } | undefined
    const list = new TraceList(this.run, 'history', {
      unit: '次变更', empty: '本次档案没有可展示的页面变更记录。',
      rows: result => result.items.map(item => this.change(page, item, item.seq === seq, doc)),
      receive: result => {
        count = result.total
        listData = result.summary
        finalLabel = listData?.published ? '发布正文' : listData?.destination ? '合并去向' : '发布正文或去向'
        if (!result.available) {
          const reason = result.reason || '没有可用档案。'
          final.replaceChildren(node('p', 'muted', reason))
          overview.replaceChildren(node('p', 'muted', reason))
        } else renderPageOverview(overview, page, result, {
          cite: (text, codes) => this.citedText(text, codes),
          openDestination: destination => this.pageRow(destination, '查看保留页', () => this.page(destination, true, undefined, doc)),
          showHistory: () => show('history'),
          showFinal: () => show('final'),
        })
        show(activeTab)
      },
      fail: error => {
        const retry = () => list.update(seq === undefined ? {} : { focus: String(seq) })
        final.replaceChildren(problem(error, retry))
        overview.replaceChildren(problem(error, retry))
      },
    }, { path: page.path, doc: doc ?? '' })
    history.append(node('p', 'muted', '按档案顺序展示。绿色为写入，红色为移除。'), list.element)
    overview.append(loading('正在读取页面概览…'))
    final.append(loading('正在读取页面发布状态…'))
    body.append(pageHeaderMeta(page, heading), tabs, overview, history, final)
    onClose(() => list.dispose())
    // 即使直接打开发布面板，也先从档案核对页面去向。
    show(activeTab)
    list.update(seq === undefined ? {} : { focus: String(seq) }, () => {
      if (!history.hidden) history.querySelector<HTMLElement>('details[open]')?.scrollIntoView({ block: 'nearest' })
    })
  }

  private change(page: TracePage, change: TraceItem<'history'>, open: boolean, doc?: string) {
    const added = change.diff.filter(([sign]) => sign > 0).length
    const detail = node('details', 'trace-change', node('summary', '',
      node('strong', '', traceStageName(change.stage)),
      ` · ${batchName(change.batch)} · ${change.op} · ＋${added} −${change.diff.length - added}`),
    node('p', 'muted', `变更档案第 ${change.seq} 行 · 非空行差异`),
    ...change.diff.map(([sign, line, text]) => node('div', sign > 0 ? 'trace-added' : 'trace-removed',
      `${sign > 0 ? '＋' : '−'}${line}　`, ...this.citedText(text, change.codes))),
    !change.diff.length && node('p', 'muted', '未发现非空行差异。'),
    change.diff_truncated === true && node('p', 'muted', '此条变更仅显示部分差异。'))
    detail.open = open
    const snapshot = node('div', 'trace-snapshots')
    const paint = (data: TraceItem<'history'>) => {
      const expanded = [data.before, data.after].flatMap((value, index) => typeof value === 'string'
        ? [node('details', '', node('summary', '', index ? '修改后正文' : '修改前正文'),
          node('div', 'trace-text', ...this.citedText(value, data.codes)))] : [])
      snapshot.replaceChildren(...expanded, ...(data.snapshot_truncated
        ? [node('p', 'muted', '此处仅显示部分正文。')] : []))
      if (!snapshot.childNodes.length) snapshot.append(node('p', 'muted', '此条记录没有可查看的修改前后正文。'))
    }
    const load = async () => {
      snapshot.replaceChildren(loading('正在读取修改前后正文…'))
      try {
        const result = await api.trace(this.run, 'history', { path: page.path, doc: doc ?? '', focus: String(change.seq), size: 1 })
        const chosen = result.items.find(item => item.seq === change.seq)
        if (!chosen) throw new Error('档案中没有找到这次变更。')
        paint(chosen)
      } catch (error) {
        snapshot.replaceChildren(problem(error, () => void load()))
      }
    }
    if (change.before !== undefined || change.after !== undefined) paint(change)
    else snapshot.append(button('查看修改前后正文', () => void load(), 'link'))
    detail.append(snapshot)
    return detail
  }

  private lines(view: 'source' | 'page', query: TraceQuery, source?: {
    title: HTMLElement
    range?: readonly [number, number]
    locate: HTMLElement
  }) {
    const { focus, ...params } = query
    const describeRange = () => {
      if (source?.range) {
        const [start, end] = source.range
        source.locate.textContent = [focus, `原文第 ${start}${start === end ? '' : `–${end}`} 行`].filter(Boolean).join(' · ')
      }
    }
    describeRange()
    const list = new TraceList(this.run, view, {
      size: 50, unit: '行', empty: '没有可展示的正文。',
      receive: result => {
        if (source && result.summary?.title) source.title.textContent = result.summary.title
        if (source && result.summary && 'range' in result.summary && result.summary.range) {
          source.range = result.summary.range
          describeRange()
        }
      },
      rows: result => result.items.map(line => {
        const highlighted = line.hit || (source?.range && line.line >= source.range[0] && line.line <= source.range[1])
        return node('div', `trace-text-row${highlighted ? ' located' : ''}`,
          node('small', 'muted', String(line.line)), node('span', '',
            ...(view === 'page' ? this.citedText(line.text, line.codes) : [line.text])))
      }),
    }, params)
    list.update(focus ? { focus } : {}, () => {
      if (focus) list.content.querySelector('.located')?.scrollIntoView({ block: 'nearest' })
    })
    return list
  }

  private source(doc: string, code?: string, range?: readonly [number, number]) {
    const { body, onClose } = this.open('资料原文')
    const title = node('h3', '', doc)
    const locate = node('p', 'muted', code)
    const list = this.lines('source', { doc, ...(code ? { focus: code } : {}) },
      { title, locate, ...(range ? { range } : {}) })
    body.append(title, ...(code ? [locate] : []), list.element)
    onClose(() => list.dispose())
  }
}
