import { node } from './dom'

/** 计时字段的单位均为毫秒。null 表示未采集。 */
type Readings = { first: number | 'no-text' | null, total: number | null }

export type ClockView = {
  row: HTMLElement
  first: HTMLElement
  total: HTMLElement
  firstItem?: HTMLElement
  firstLabel?: HTMLElement
  totalItem?: HTMLElement
  totalLabel?: HTMLElement
  serverElapsed?: number | null
  /** 正文与终态的可见性各自取对应元素。 */
  body: HTMLElement | null
  end: HTMLElement | null
}

const empty: Readings = { first: null, total: null }
const valid = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0
const seconds = (value: number) => (value / 1000).toFixed(2) + ' 秒'
const setMetric = (item: HTMLElement | undefined, labelEl: HTMLElement | undefined, valueEl: HTMLElement, label: string, value: string | null) => {
  const show = value !== null
  if (item) { item.hidden = !show; if (item.style) item.style.display = show ? '' : 'none' }
  const p = show ? label : '', t = show ? value : ''
  if (labelEl && labelEl.textContent !== p) labelEl.textContent = p
  if (valueEl.textContent !== t) valueEl.textContent = t
}

export class AnswerTiming {
  private first: Readings['first']
  private total: Readings['total']
  private key: string | null = null
  private produced = false
  terminal = false
  finished = false

  constructor(readonly startedAt: number | null, saved = empty) {
    this.first = saved.first
    this.total = saved.total
  }

  private static key(chat: string, stream: string) {
    return 'wiki.answer.timing.' + JSON.stringify([chat, stream])
  }

  static restore(chat: string, stream: string) {
    try {
      const stored = sessionStorage.getItem(AnswerTiming.key(chat, stream))
      const value = stored ? JSON.parse(stored) as Partial<Readings> | null : null
      return new AnswerTiming(null, {
        first: valid(value?.first) ? value.first : null,
        total: valid(value?.total) ? value.total : null,
      })
    } catch {
      return new AnswerTiming(null)
    }
  }

  bind(chat: string, stream: string) {
    this.key = AnswerTiming.key(chat, stream)
  }

  sawBody(value: string | null) {
    if (value?.trim()) this.produced = true
  }

  private save() {
    if (!this.key) return
    try {
      sessionStorage.setItem(this.key, JSON.stringify({ first: this.first, total: this.total }))
    } catch {
      // 存储不可用时仍可在当前页面显示测量结果。
    }
  }

  capture(views: ClockView[], visible: (element: HTMLElement | null) => boolean) {
    if (this.startedAt === null || this.finished) return
    const now = performance.now() - this.startedAt
    if (this.first === null && views.some(view => view.body?.textContent?.trim() && visible(view.body))) {
      this.first = now
      this.save()
    }
    if (this.terminal) {
      if (views.some(view => visible(view.end))) this.total = now
      if (this.first === null && !this.produced) this.first = 'no-text'
      this.finished = true
      this.save()
    }
  }

  update(view: ClockView, active: boolean) {
    const first = this.first === 'no-text' ? '无正文' : this.first !== null ? seconds(this.first) : active && this.startedAt !== null ? '等待正文' : null
    setMetric(view.firstItem, view.firstLabel, view.first, '首段响应 ', first)
    const server = valid(view.serverElapsed) ? view.serverElapsed : null
    let label = '总耗时 ', total: string | null = null
    if (active) total = this.startedAt !== null ? seconds(performance.now() - this.startedAt) : '计时中'
    else if (this.total !== null) total = seconds(this.total)
    else if (server !== null) { label = '后端耗时 '; total = seconds(server) }
    setMetric(view.totalItem, view.totalLabel, view.total, label, total)
  }
}

export function clockView(timing: AnswerTiming, active: boolean, tokens: number | null, body: HTMLElement | null, end: HTMLElement | null, serverElapsed: number | null | undefined = null) {
  const firstLabel = node('bdi'), first = node('b'), firstItem = node('span', '', firstLabel, first)
  const totalLabel = node('bdi'), total = node('b'), totalItem = node('span', '', totalLabel, total)
  const usage = active ? '词元待返回' : tokens === null ? '词元未返回' : tokens.toLocaleString('zh-CN') + ' 词元'
  const row = node('p', 'muted answer-metrics answer-clock', firstItem, totalItem, node('span', 'answer-usage', usage))
  row.title = '浏览器可见耗时；无浏览器总耗时时标注后端耗时。词元为本次执行返回的总量。'
  const view: ClockView = { row, first, total, firstItem, firstLabel, totalItem, totalLabel, serverElapsed: valid(serverElapsed) ? serverElapsed : null, body, end }
  timing.update(view, active)
  return view
}

export function visibleAnswerFrame(element: HTMLElement | null) {
  if (!element?.isConnected || document.hidden || document.querySelector('dialog[open]')) return false
  const panel = element.closest<HTMLElement>('.talk, .side')
  if (!panel || (panel.classList.contains('talk') && window.innerWidth <= 900 && panel.closest('.chatgrid:not(.solo)'))) return false
  const box = element.getBoundingClientRect()
  const bounds = panel.getBoundingClientRect()
  return box.width > 0 && box.height > 0
    && box.bottom > Math.max(0, bounds.top) && box.top < Math.min(window.innerHeight, bounds.bottom)
    && box.right > Math.max(0, bounds.left) && box.left < Math.min(window.innerWidth, bounds.right)
}
