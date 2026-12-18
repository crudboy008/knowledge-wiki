/** 在已经筛选的完整快照上分页。页码从 1 开始，定位下标从 0 开始。 */
export class Pager {
  private page = 1
  private top?: HTMLElement
  constructor(private readonly unit = '题', private size = 10) {}

  reset() { this.page = 1 }
  locate(index: number) { this.page = Math.floor(Math.max(index, 0) / this.size) + 1 }
  get offset() { return (this.page - 1) * this.size }
  private pages(total: number) { return Math.max(1, Math.ceil(total / this.size)) }
  slice<T>(items: readonly T[]) {
    this.page = Math.min(this.page, this.pages(items.length))
    return items.slice(this.offset, this.offset + this.size)
  }

  controls(total: number, redraw: () => void, bottom = false) {
    const bar = document.createElement('div')
    bar.dataset.pager = this.unit
    bar.tabIndex = -1
    if (!bottom) this.top = bar
    const last = this.pages(total)
    this.page = Math.min(last, this.page)
    if (total <= 5 || (bottom && last === 1)) { bar.hidden = true; return bar }
    const move = (page: number) => {
      this.page = Math.max(1, Math.min(this.pages(total), Math.trunc(page)))
      redraw()
      this.top?.scrollIntoView({ block: 'nearest' })
      this.top?.focus({ preventScroll: true })
    }
    function action(label: string, title: string, callback: () => void) {
      const b = document.createElement('button')
      b.type = 'button'
      b.textContent = label
      b.setAttribute('aria-label', title)
      b.onclick = callback
      return b
    }
    function span(className: string, text = '') {
      const item = document.createElement('span')
      item.className = className
      item.textContent = text
      return item
    }
    const select = document.createElement('select')
    select.setAttribute('aria-label', '每页数量')
    for (const n of [5,10,20,50]) select.add(new Option(`每页 ${n} ${this.unit}`, String(n), false, n === this.size))
    select.onchange = () => {
      const start = this.offset
      this.size = Number(select.value)
      move(1 + Math.floor(start / this.size))
    }
    bar.append(span('pg-stat', `第 ${this.offset + 1}–${Math.min(this.offset + this.size,total)} ${this.unit}，共 ${total} ${this.unit}`), select)
    if (last === 1) return bar
    const actions = span('pg-actions'), numbers = span('pg-numbers')
    const prev = action('‹', '上一页', () => move(this.page - 1)), next = action('›', '下一页', () => move(this.page + 1))
    prev.disabled = this.page === 1
    next.disabled = this.page === last
    let shown = 0
    for (let n = 1; n <= last; n++) {
      if (n !== 1 && n !== last && Math.abs(this.page - n) > 1) continue
      if (shown + 1 < n) numbers.append(span('dots-gap', '…'))
      const b = action(String(n), `第 ${n} 页`, () => move(n))
      if (n === this.page) b.setAttribute('aria-current','page')
      numbers.append(b)
      shown = n
    }
    actions.append(prev, numbers, span('pg-short', `${this.page} / ${last} 页`), next)
    bar.append(actions)
    if (last > 2) {
      const box = span('pg-jump'), input = document.createElement('input')
      input.type = 'number'
      input.inputMode = 'numeric'
      input.min = '1'
      input.max = String(last)
      input.value = String(this.page)
      input.setAttribute('aria-label', '跳至页码')
      const jump = () => { if (Number.isFinite(input.valueAsNumber)) move(input.valueAsNumber) }
      input.onkeydown = event => {
        if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); jump() }
      }
      const go = action('跳转','跳转',jump)
      go.dataset.jump = ''
      box.append('跳至',input,'页',go)
      bar.append(box)
    }
    return bar
  }
}
