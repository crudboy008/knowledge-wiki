import { node } from './dom'

/** 计时字段的单位均为毫秒。null 表示未采集。 */
type Readings = { first: number | 'no-text' | null, total: number | null }

export type ClockView = {
  row: HTMLElement
  first: HTMLElement
  total: HTMLElement
  /** 正文与终态的可见性各自取对应元素。 */
  body: HTMLElement | null
  end: HTMLElement | null
}

const empty: Readings = { first: null, total: null }
const valid = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0
const seconds = (value: number | null) => value === null ? '未采集' : (value / 1000).toFixed(2) + ' 秒'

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
        first: valid(value?.first) || value?.first === 'no-text' ? value.first : null,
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
    const first = this.first === 'no-text' ? '无正文' : this.first === null && active && this.startedAt !== null ? '等待正文' : seconds(this.first)
    const elapsed = active && this.startedAt !== null ? performance.now() - this.startedAt : this.total
    if (view.first.textContent !== first) view.first.textContent = first
    const total = seconds(elapsed)
    if (view.total.textContent !== total) view.total.textContent = total
  }
}

export function clockView(timing: AnswerTiming, active: boolean, tokens: number | null, body: HTMLElement | null, end: HTMLElement | null) {
  const first = node('b')
  const total = node('b')
  const usage = active ? '词元待返回' : tokens === null ? '词元未返回' : tokens.toLocaleString('zh-CN') + ' 词元'
  const row = node('p', 'muted answer-metrics answer-clock',
    node('span', '', '首段响应 ', first), node('span', '', '总耗时 ', total), node('span', 'answer-usage', usage))
  row.title = '从本次操作到正文或结束状态可见的浏览器耗时。词元为本次执行返回的总量。'
  const view = { row, first, total, body, end }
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
