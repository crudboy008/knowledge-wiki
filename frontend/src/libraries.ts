import { api } from './api/client'
import type { Library, LibraryUpdate, Run } from './api/contracts'
import { activeRun, runLabels, runName } from './builds'
import { button, dateTime, Dialog, icon, node, problem } from './dom'
import { uncheckedLabel, uncheckedRanges } from './unchecked'

export function libraryVersions(runs: readonly Run[], library?: Library) {
  const unavailable = new Set([...(library?.candidate_run_ids ?? []), ...(library?.discarded_run_ids ?? [])])
  return runs.filter(run => run.status === 'ready' && !unavailable.has(run.run_id)).sort((a, b) =>
    Date.parse(a.finished_at ?? a.created_at) - Date.parse(b.finished_at ?? b.created_at)
    || (a.run_id < b.run_id ? -1 : a.run_id > b.run_id ? 1 : 0))
}

export function versionNumber(versions: readonly Run[], id: string) {
  const index = versions.findIndex(run => run.run_id === id)
  return index < 0 ? '版本' : `V${index + 1}`
}

export function versionTitle(versions: readonly Run[], run: Run) {
  return run.version_name ? `${versionNumber(versions, run.run_id)} · ${runName(run)}` : versionNumber(versions, run.run_id)
}

const paths = {
  star: 'm12 2.5 3 6.2 6.9 1-5 4.8 1.2 6.8-6.1-3.2-6.1 3.2 1.2-6.8-5-4.8 6.9-1Z',
  shelf: 'M4 4h16a2 2 0 0 1 2 2v2H2V6a2 2 0 0 1 2-2Zm0 4v11h16V8m-10 5h4',
  fold: 'M3 4h18v16H3zM9 4v16m-4-11h2m-2 3h2',
} as const

export function libraryIcon(name: keyof typeof paths) {
  const graphic = icon('overview')
  graphic.querySelector('path')?.setAttribute('d', paths[name])
  return graphic
}

export function action(label: string, callback: () => void, className = 'chip') {
  const control = button('', callback, className)
  control.append(icon('plus'), label)
  return control
}

export function libraryMark(tone = 0, symbol = 'knowledge') {
  return node('span', `libicon tone-${tone % 4}`, icon(symbol))
}

const tabs = ['全部知识库', '已收藏', '已下架'] as const
type Tab = typeof tabs[number]

type LibraryHost = {
  libraries: () => Library[]
  runs: (id: string) => Run[]
  recent: (id: string) => number
  select: (id: string, view?: 'versions' | 'runs', run?: string) => void
  save: (library: Library) => void
  upload: (id: string) => void
  chat: (version: string) => Promise<void>
  // 首页上的最近卡片与版本简介可复用已读取的真实统计。
  counts: (version: string) => { documents?: number, pages?: number } | undefined
}

class FixedPages {
  page = 1
  constructor(private readonly size: number) {}
  draw<T>(items: T[], target: HTMLElement, row: (item: T) => HTMLElement,
    redraw: () => void, empty: HTMLElement, always = false) {
    const count = Math.max(1, Math.ceil(items.length / this.size))
    this.page = Math.max(1, Math.min(this.page, count))
    const start = (this.page - 1) * this.size
    const visible = items.slice(start, start + this.size).map(row)
    target.replaceChildren(...(visible.length ? visible : [empty]))
    if (count === 1 && !always) return
    const change = (delta: number) => {
      this.page += delta
      redraw()
      target.querySelector<HTMLButtonElement>(delta < 0 ? '.page-prev:not(:disabled)' : '.page-next:not(:disabled)')
        ?.focus({ preventScroll: true })
    }
    const prev = button('上一页', () => change(-1), 'chip page-prev')
    const next = button('下一页', () => change(1), 'chip page-next')
    prev.disabled = this.page === 1
    next.disabled = this.page === count
    target.append(node('div', 'libpages', node('span', '', `共 ${items.length} 条 · 每页 ${this.size} 条`),
      prev, `${this.page} / ${count}`, next))
  }
}

function selectInput(label: string, options: Array<[string, string]>) {
  const select = node('select')
  select.setAttribute('aria-label', label)
  for (const [value, text] of options) select.add(new Option(text, value))
  return select
}

function searchInput(label: string) {
  const input = node('input')
  input.type = 'search'
  input.placeholder = label
  input.setAttribute('aria-label', label)
  return input
}

function hasText(value: string, query: string) {
  return value.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())
}

export class Libraries {
  private tab: Tab = '全部知识库'
  private status = ''
  private query = ''
  private order = 'new'
  private readonly pager = new FixedPages(5)
  private notice: HTMLElement | undefined

  constructor(private readonly host: LibraryHost, private readonly dialog: Dialog) {}

  mount(target: HTMLElement) {
    const view = node('div', 'lib lobby', node('div', 'row',
      node('h1', '', '我的知识库'), action('新建知识库', () => this.edit(), 'primary upload-action')),
    this.notice)
    const recent = this.recent()
    if (this.tab !== '已下架' && recent.length) {
      const cards = recent.slice(0, 3).map(library => {
        const current = this.current(library)
        const label = current ? this.scopeLabel(library, current) : '暂无已发布版本'
        const card = button('', () => this.host.select(library.library_id), 'recentBook')
        card.append(libraryMark(this.tone(library)), node('span', '', node('b', '', library.name), node('small', '', label)),
          node('i', '', '↗'))
        return card
      })
      view.append(node('h2', '', '最近访问'), node('div', 'recentGrid', ...cards))
    }
    const nav = node('nav', 'library-tabs')
    nav.setAttribute('aria-label', '知识库分类')
    for (const [index, tab] of tabs.entries()) {
      const item = button('', () => {
        this.tab = tab
        this.query = this.status = ''
        this.pager.page = 1
        this.mount(target)
        target.querySelector<HTMLButtonElement>('[aria-current="page"]')?.focus()
      }, tab === this.tab ? 'active' : '')
      item.append(index === 0 ? icon('overview') : libraryIcon(index === 1 ? 'star' : 'shelf'), tab)
      if (tab === this.tab) item.setAttribute('aria-current', 'page')
      nav.append(item)
    }
    view.append(nav)
    if (this.tab === '已下架') view.append(node('p', 'libintro', '下架仅暂停使用，原有资料和版本保留。重新上架无需再次构建。'))
    const search = searchInput('搜索知识库名称或简介')
    const filter = selectInput('筛选状态', [
      ['', '全部状态'], ['ready', '已发布'], ['building', '构建中'], ['failed', '构建失败'], ['cancelled', '已取消'],
    ])
    const order = selectInput('排序', [['new', '最新优先'], ['old', '最早优先']])
    search.value = this.query
    filter.value = this.status
    order.value = this.order
    const rows = node('div')
    const draw = () => {
      const libraries = this.host.libraries().filter(library => {
        if ((this.tab === '已下架') !== library.archived || (this.tab === '已收藏' && !library.favorite)
          || !hasText(`${library.name} ${library.description}`, this.query)) return false
        if (!this.status) return true
        const latest = this.host.runs(library.library_id)[0]
        if (!latest) return false
        if (this.status === 'building') return activeRun(latest)
        if (this.status === 'failed') return latest.status === 'failed' || latest.status === 'incomplete'
        return latest.status === this.status
      })
      // 没有构建的库沿用接口顺序，已构建库以最近任务时间排序。
      const stamp = (library: Library) => Date.parse(this.host.runs(library.library_id)[0]?.created_at ?? '') || 0
      libraries.sort((a, b) => this.order === 'new' ? stamp(b) - stamp(a) : stamp(a) - stamp(b))
      const reset = button('重置筛选', () => {
        this.query = this.status = ''
        this.order = 'new'
        this.pager.page = 1
        this.mount(target)
      }, 'chip')
      this.pager.draw(libraries, rows, library => this.summary(library), draw,
        node('div', 'libempty', '没有匹配记录　', reset), true)
    }
    search.addEventListener('input', () => { this.query = search.value; this.pager.page = 1; draw() })
    filter.addEventListener('change', () => { this.status = filter.value; this.pager.page = 1; draw() })
    order.addEventListener('change', () => { this.order = order.value; this.pager.page = 1; draw() })
    view.append(node('div', 'libbar', search, filter, order), rows)
    target.replaceChildren(view)
    draw()
  }

  private tone(library: Library) {
    return this.host.libraries().findIndex(item => item.library_id === library.library_id)
  }

  private recent() {
    return this.host.libraries().filter(library => !library.archived && this.host.recent(library.library_id) > 0)
      .sort((a, b) => this.host.recent(b.library_id) - this.host.recent(a.library_id))
  }

  private current(library: Library) {
    return this.versions(library).find(run => run.run_id === library.current_run_id)
  }

  private versions(library: Library) {
    return libraryVersions(this.host.runs(library.library_id), library)
  }

  private scopeLabel(library: Library, run: Run) {
    const count = this.host.counts(run.run_id)?.documents
    return versionNumber(this.versions(library), run.run_id) + (count === undefined ? '' : ` · ${count} 份资料`)
  }

  private summary(library: Library) {
    const id = library.library_id
    const runs = this.host.runs(id)
    const current = this.current(library)
    const latest = runs[0]
    const counts = current ? this.host.counts(current.run_id) : undefined
    const name = library.archived ? node('strong', 'libname', library.name)
      : button(library.name, () => this.host.select(id), 'libname')
    const row = node('article', 'librow', libraryMark(this.tone(library)),
      node('div', '', node('div', 'libgroup', name,
        library.favorite && node('span', 'favorite-mark', '★'),
        library.archived && node('span', 'miniTag quiet', '已下架'),
        !library.archived && this.host.recent(id) > 0 && node('span', 'miniTag quiet', '最近访问'),
        latest && latest.status !== 'ready' && node('span',
          `miniTag ${['failed', 'incomplete'].includes(latest.status) ? 'bad' : 'quiet'}`, runLabels[latest.status]),
        !latest && node('span', 'miniTag quiet', '待添加文档')),
      node('p', '', library.description || '尚未填写简介'),
      node('div', 'libmeta', current ? node('b', '', `当前 ${versionNumber(this.versions(library), current.run_id)}`)
        : node('span', '', '尚无已发布版本'),
      counts?.documents !== undefined && node('span', '', `${counts.documents} 份文档`),
      counts?.pages !== undefined && node('span', '', `${counts.pages} 个知识页面`),
      node('span', '', `${this.versions(library).length} 个版本`), node('span', '', `${runs.length} 次构建`),
      latest && node('span', '', dateTime(latest.finished_at ?? latest.created_at)))))
    if (library.archived) {
      row.append(node('div', 'libgroup', button('重新上架', () => this.archive(library), 'primary upload-action')))
    } else {
      const more = button('···', () => this.more(library), 'more')
      more.setAttribute('aria-label', `${library.name}更多操作`)
      const running = latest && activeRun(latest)
      row.append(node('div', 'libgroup',
        button('构建记录', () => this.host.select(id, 'runs'), 'plain'),
        running ? button('查看进度', () => this.host.select(id, 'runs', latest.run_id), 'chip')
          : button('进入工作空间　→', () => this.host.select(id), 'chip'), more))
    }
    return row
  }

  showSwitch(current: Library) {
    const search = searchInput('搜索知识库名称')
    const list = node('div')
    const samples = this.host.libraries().filter(library => !library.archived)
      .sort((a, b) => this.host.recent(b.library_id) - this.host.recent(a.library_id))
    const pager = new FixedPages(6)
    const draw = () => pager.draw(samples.filter(library => hasText(library.name, search.value)), list, library => {
      const version = this.current(library)
      const row = button('', () => {
        this.dialog.close()
        this.host.select(library.library_id)
      }, 'line')
      row.append((current.library_id === library.library_id ? '✓　' : '') + library.name,
        node('small', '', version ? this.scopeLabel(library, version) : '暂无版本'))
      return row
    }, draw, node('p', 'muted', '无匹配知识库'))
    search.addEventListener('input', () => { pager.page = 1; draw() })
    this.dialog.show('切换知识库', node('div', 'libDialog', search, list))
    draw()
    search.focus()
  }

  pickChat() {
    const search = searchInput('搜索知识库名称')
    const list = node('div', 'scope-list')
    const version = selectInput('查询版本', [])
    const versionField = node('label', 'field', '查询版本', version)
    const pager = new FixedPages(4)
    let selection: Library | undefined
    const start = button('开始对话', () => {
      if (!version.value) return
      this.dialog.close()
      void this.host.chat(version.value)
    }, 'primary upload-action')
    const available = () => this.host.libraries().filter(item => !item.archived && hasText(item.name, search.value))
    const configure = () => {
      version.replaceChildren()
      if (selection) {
        for (const run of this.versions(selection).reverse()) {
          const current = run.run_id === selection.current_run_id
          const label = versionTitle(this.versions(selection), run) + (current ? '（当前）' : '')
            + (uncheckedRanges(run) ? ` · ${uncheckedLabel}` : '')
          version.add(new Option(label, run.run_id, false, current))
        }
      }
      versionField.hidden = !selection
      start.disabled = !selection || !version.value
    }
    const draw = () => pager.draw(available(), list, item => {
      const current = this.current(item)
      const row = button('', () => {
        selection = item
        draw()
        configure()
        list.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus()
      }, 'scopeRow')
      row.setAttribute('aria-pressed', String(selection?.library_id === item.library_id))
      row.disabled = !current
      row.append(libraryMark(this.tone(item)), node('span', '', item.name,
        node('small', '', current ? `当前 ${this.scopeLabel(item, current)}` : '暂无已发布版本')), node('i'))
      return row
    }, draw, node('p', 'muted', '没有匹配的知识库'))
    search.addEventListener('input', () => {
      pager.page = 1
      selection = undefined
      draw()
      configure()
    })
    this.dialog.show('新建对话', node('div', 'libDialog scopePicker',
      node('p', '', '选择一个知识库和版本。开始后，本对话固定查询该版本。'), search, list, versionField,
      node('div', 'libgroup', button('取消', () => this.dialog.close(), 'chip'), start)))
    draw()
    configure()
    search.focus()
  }

  more(library: Library) {
    const menu = node('div', 'libDialog',
      button('修改名称与简介', () => this.edit(library), 'line'),
      button(library.favorite ? '取消收藏' : '收藏知识库', () => {
        this.change(library, { favorite: !library.favorite }, menu)
      }, 'line'),
      this.host.runs(library.library_id).some(activeRun)
        ? node('p', 'muted', '构建结束后可下架此知识库。')
        : button('下架知识库', () => this.archive(library), 'line rust'))
    this.dialog.show(library.name, menu)
  }

  private edit(library?: Library) {
    const name = node('input')
    name.required = true
    name.maxLength = 48
    name.value = library?.name ?? ''
    name.placeholder = '如：对公业务制度'
    const description = node('input')
    description.maxLength = 100
    description.value = library?.description ?? ''
    description.placeholder = '这个知识库包含哪些资料？'
    const save = node('button', 'primary upload-action', library ? '保存' : '创建并添加文档')
    save.type = 'submit'
    const error = node('div')
    const form = node('form', 'libDialog', node('label', '', '知识库名称', name),
      node('label', '', '简介（可选）', description), error,
      node('div', 'libgroup', button('取消', () => this.dialog.close(), 'chip'), save))
    form.addEventListener('submit', async event => {
      event.preventDefault()
      if (save.disabled || !name.value.trim()) return
      save.disabled = true
      const input = { name: name.value.trim(), description: description.value.trim() }
      try {
        const saved = library ? await api.updateLibrary(library.library_id, input) : await api.createLibrary(input)
        this.host.save(saved)
        if (form.isConnected && this.dialog.element.open) {
          this.dialog.close()
          if (!library) {
            this.host.select(saved.library_id, 'versions')
            this.host.upload(saved.library_id)
          }
        }
      } catch (failure) { error.replaceChildren(problem(failure)) }
      finally { save.disabled = false }
    })
    this.dialog.show(library ? '编辑知识库' : '新建知识库', form)
    name.focus()
  }

  private archive(library: Library) {
    const archive = !library.archived
    const body = node('div', 'libDialog',
      node('h2', '', library.name),
      node('p', 'muted', `${this.versions(library).length} 个已发布版本 · ${this.host.runs(library.library_id).length} 次构建`),
      node('p', '', archive
        ? '下架后暂停使用本库，资料、历史版本、构建记录和评测结果都会保留。'
        : '重新上架后可继续使用原有版本和资料，无需重新构建。'),
      archive && node('p', 'muted', '随时可在首页「已下架」中重新上架。'))
    body.append(node('div', 'libgroup', button('取消', () => this.dialog.close(), 'chip'),
      button(archive ? '确认下架' : '确认重新上架', () => this.change(library, { archived: archive }, body),
        'primary upload-action')))
    this.dialog.show(archive ? '下架知识库？' : '重新上架知识库？', body)
  }

  private async change(library: Library, patch: LibraryUpdate, panel: HTMLElement) {
    const editing = Array.from(panel.querySelectorAll<HTMLButtonElement>('button'))
    if (editing.some(control => control.disabled)) return
    editing.forEach(control => { control.disabled = true })
    try {
      const saved = await api.updateLibrary(library.library_id, patch)
      if (patch.archived !== undefined) {
        this.tab = '全部知识库'
        this.query = this.status = ''
        this.pager.page = 1
        const go = button(saved.archived ? '查看已下架' : '进入工作空间 →', () => {
          if (saved.archived) document.querySelector<HTMLButtonElement>('.lobby nav button:last-child')?.click()
          else this.host.select(saved.library_id)
        }, 'plain')
        this.notice = node('div', 'row shelfNote', node('span', '',
          `「${saved.name}」已${saved.archived ? '下架，资料已保留' : '重新上架'}`), go)
        this.notice.setAttribute('role', 'status')
      }
      this.host.save(saved)
      if (panel.isConnected) this.dialog.close()
    } catch (error) {
      panel.querySelector('.error')?.remove()
      panel.append(problem(error))
    } finally { editing.forEach(control => { control.disabled = false }) }
  }
}
