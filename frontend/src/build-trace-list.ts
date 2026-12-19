import { api } from './api/client'
import type { TracePageResult, TraceQuery, TraceView } from './api/build-trace'
import { button, loading, node, problem } from './dom'

type ListOptions<View extends TraceView> = {
  /** 默认页大小，批次固定每页六批。 */
  size?: number
  fixedSize?: boolean
  /** 为空时隐藏搜索栏。 */
  search?: string
  /** 清空时可定位到当前选中的批次。 */
  clearQuery?: () => TraceQuery
  unit: string
  empty: string
  /** 页面级处理，如批次首次读取后建立默认选中项。 */
  receive?: (result: TracePageResult<View>) => void
  fail?: (error: unknown) => void
  /** 在新一页出现前由列表设置焦点。 */
  submit?: (result: TracePageResult<View>) => void
  rows: (result: TracePageResult<View>) => Node[]
}

export class TraceList<View extends TraceView> {
  readonly controls = node('div', 'trace-list-controls')
  readonly content = node('div', 'trace-list-content')
  readonly element = node('div', 'trace-list', this.controls, this.content)
  private readonly navigation = node('div', 'trace-pagination')
  private readonly input?: HTMLInputElement
  private readonly clear?: HTMLButtonElement
  private query: TraceQuery
  private pending: AbortController | undefined
  private timer?: number
  private result: TracePageResult<View> | undefined

  constructor(
    private readonly run: string,
    private readonly view: View,
    private readonly options: ListOptions<View>,
    query: TraceQuery = {},
  ) {
    this.query = { page: 1, size: options.size ?? 5, ...query }
    if (options.search) {
      const input = node('input')
      input.type = 'search'
      input.placeholder = options.search
      input.setAttribute('aria-label', options.search)
      input.maxLength = 200
      input.value = this.query.q ?? ''
      this.input = input
      this.clear = button('清空', () => {
        input.value = ''
        this.update({ q: '', page: 1, ...this.options.clearQuery?.() })
        input.focus()
      }, 'chip')
      this.clear.disabled = !input.value
      const change = () => {
        this.clear!.disabled = !input.value
        // 新输入立即作废前一个请求，等输入停顿后再查询。
        this.pending?.abort()
        window.clearTimeout(this.timer)
        this.timer = window.setTimeout(() => this.update({ q: input.value.trim(), page: 1 }), 180)
      }
      input.addEventListener('input', event => {
        if (!(event as InputEvent).isComposing) change()
      })
      input.addEventListener('compositionend', change)
      input.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.isComposing) return
        event.preventDefault()
        const q = input.value.trim()
        if (q === (this.query.q ?? '') && this.result && !this.pending) this.options.submit?.(this.result)
        else this.update({ q, page: 1 }, this.options.submit)
      })
      this.controls.append(node('div', 'trace-search', input, this.clear))
    } else this.controls.hidden = true
    this.element.append(this.navigation)
  }

  get state(): TraceQuery {
    const { focus: _focus, ...query } = this.query
    return { ...query, q: this.input?.value.trim() ?? query.q ?? '' }
  }

  refresh() { this.update({ q: this.input?.value.trim() ?? this.query.q ?? '' }) }

  repaint() {
    if (this.result) this.paint(this.result)
  }

  dispose() {
    window.clearTimeout(this.timer)
    this.pending?.abort()
  }

  update(query: TraceQuery = {}, after?: (result: TracePageResult<View>) => void) {
    window.clearTimeout(this.timer)
    this.pending?.abort()
    const { focus: _focus, ...previous } = this.query
    if (this.view === 'batches') delete previous.batch
    this.query = { ...previous, ...query }
    if (this.input && query.q !== undefined && this.input.value.trim() !== query.q) this.input.value = query.q
    if (this.clear && this.input) this.clear.disabled = !this.input.value
    this.result = undefined
    const controller = new AbortController()
    this.pending = controller
    this.content.replaceChildren(loading('正在读取档案…'))
    this.navigation.replaceChildren()
    void api.trace(this.run, this.view, this.query, controller.signal).then(result => {
      if (controller.signal.aborted) return
      if (typeof result?.available !== 'boolean' || !Array.isArray(result.items)
        || !Number.isSafeInteger(result.page) || result.page < 1
        || !Number.isSafeInteger(result.size) || result.size < 1
        || !Number.isSafeInteger(result.total) || result.total < 0) {
        throw new Error('读取到的档案分页无法核对。')
      }
      this.pending = undefined
      this.result = result
      this.query = { ...this.query, page: result.page, size: result.size }
      this.options.receive?.(result)
      this.paint(result)
      after?.(result)
    }).catch(error => {
      if (controller.signal.aborted) return
      this.pending = undefined
      this.result = undefined
      this.options.fail?.(error)
      if (this.view === 'batches' && error?.status === 404) {
        this.content.replaceChildren(node('p', 'muted', '当前服务没有构建追溯档案接口。可查看上方的构建过程。'))
      } else this.content.replaceChildren(problem(error, () => this.update(this.query, after)))
    })
  }

  private paint(result: TracePageResult<View>) {
    if (!result.available) {
      this.content.replaceChildren(node('p', 'muted', result.reason || '本次构建无可用的追溯档案。'))
      return
    }
    const rows = this.options.rows(result)
    this.content.replaceChildren(...(rows.length ? rows : [node('p', 'muted', this.options.empty)]))
    this.navigation.replaceChildren(this.pager(result))
  }

  private pager({ page, size, total }: TracePageResult<View>) {
    const pager = node('div')
    pager.dataset.pager = this.options.unit
    pager.tabIndex = -1
    const last = Math.max(1, Math.ceil(total / size))
    pager.hidden = !total || (last === 1 && this.options.fixedSize === true)
    const unit = this.options.unit
    const start = (page - 1) * size
    const move = (to: number, nextSize = size) => {
      this.update({ page: Math.min(Math.ceil(total / nextSize), Math.max(1, Math.trunc(to))), size: nextSize }, () => {
        this.content.scrollTop = 0
        this.navigation.firstElementChild?.scrollIntoView({ block: 'nearest' })
        this.navigation.querySelector<HTMLElement>('[data-pager]')?.focus({ preventScroll: true })
      })
    }
    pager.append(node('span', 'pg-stat', `第 ${start + 1}–${Math.min(total, start + size)} ${unit}，共 ${total} ${unit}`))
    if (!this.options.fixedSize) {
      const select = node('select')
      select.setAttribute('aria-label', '每页数量')
      for (const count of [5, 10, 20, 50]) select.add(new Option(`每页 ${count} ${unit}`, String(count), false, count === size))
      select.onchange = () => move(1 + Math.floor(start / Number(select.value)), Number(select.value))
      pager.append(select)
    }
    if (last === 1) return pager
    const previous = button('‹', () => move(page - 1))
    previous.setAttribute('aria-label', '上一页')
    previous.disabled = page === 1
    const next = button('›', () => move(page + 1))
    next.setAttribute('aria-label', '下一页')
    next.disabled = page === last
    const number = button(String(page), () => move(page))
    number.setAttribute('aria-current', 'page')
    const jump = node('input')
    jump.type = 'number'
    jump.inputMode = 'numeric'
    jump.min = '1'
    jump.max = String(last)
    jump.value = String(page)
    jump.setAttribute('aria-label', '跳至页码')
    const go = () => { if (Number.isFinite(jump.valueAsNumber)) move(jump.valueAsNumber) }
    jump.onkeydown = event => {
      if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); go() }
    }
    const jumpButton = button('跳转', go)
    jumpButton.dataset.jump = ''
    pager.append(node('span', 'pg-actions', previous, node('span', 'pg-numbers', number),
      node('span', 'trace-page-denominator', `/ ${last}`), next), node('span', 'pg-jump', jump, jumpButton))
    return pager
  }
}
