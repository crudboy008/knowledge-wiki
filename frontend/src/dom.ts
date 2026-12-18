import { ApiError } from './api/client'

type Child = Node | string | false | null | undefined

export function node<K extends keyof HTMLElementTagNameMap>(tag: K, className = '', ...children: Child[]) {
  const element = document.createElement(tag)
  element.className = className
  for (const child of children) if (child || child === '') element.append(child)
  return element
}

export function button(label: string, fn: () => void, className = '') {
  const element = node('button', className, label)
  element.type = 'button'
  element.addEventListener('click', fn)
  return element
}

export function pressed(element: HTMLElement, active: boolean) {
  element.setAttribute('aria-pressed', String(active))
  return element
}

export function icon(name: string) {
  const paths: Record<string, string> = {
    overview: 'M4 4h6v6H4zm10 0h6v6h-6zM4 14h6v6H4zm10 0h6v6h-6z',
    documents: 'M6 3h8l4 4v14H6zm8 0v5h4M9 12h6m-6 4h6',
    runs: 'M4 5h16v14H4zm3 8h3l2-4 2 6 2-3h1',
    knowledge: 'M12 6C9 4 6 4 3 5v14c3-1 6-1 9 1 3-2 6-2 9-1V5c-3-1-6-1-9 1zm0 0v14',
    chat: 'M4 5h16v11H10l-6 4zm4 4h8m-8 3h5',
    evaluation: 'M4 4h16v16H4z M8 16v-4m4 4V8m4 8v-6',
    archives: 'M4 4h16v4H4zm2 4v12h12V8m-8 4h4',
    plus: 'M12 5v14M5 12h14',
    send: 'M12 19V6m-5 5 5-5 5 5',
    menu: 'M4 6h16M4 12h16M4 18h16',
    close: 'm6 6 12 12M6 18 18 6',
  }
  const ns = 'http://www.w3.org/2000/svg'
  const svg = document.createElementNS(ns, 'svg')
  svg.setAttribute('viewBox', '0 0 24 24')
  svg.setAttribute('width', '18')
  svg.setAttribute('height', '18')
  svg.setAttribute('aria-hidden', 'true')
  const path = document.createElementNS(ns, 'path')
  path.setAttribute('d', paths[name] ?? '')
  path.setAttribute('fill', 'none')
  path.setAttribute('stroke', 'currentColor')
  path.setAttribute('stroke-width', '1.6')
  path.setAttribute('stroke-linecap', 'round')
  path.setAttribute('stroke-linejoin', 'round')
  svg.append(path)
  return svg
}

export function loading(text = '正在读取…') {
  const element = node('p', 'muted', text)
  element.setAttribute('role', 'status')
  return element
}

export function problem(error: unknown, retry?: () => void) {
  const box = node('div', 'notice error')
  box.setAttribute('role', 'alert')
  const details = error instanceof ApiError ? error.problem : null
  box.append(node('p', '', error instanceof Error ? error.message : '无法读取，请重试。'))
  if (details?.items?.length) box.append(node('ul', '', ...details.items.map(item => node('li', '', item))))
  if (details?.request_id) box.append(node('p', 'muted', `请求追踪号 ${details.request_id}`))
  if (retry) box.append(button('重试', retry, 'chip'))
  return box
}

export function dateTime(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { hour12: false })
}

export function safeUrl(raw: string) {
  if (!/^https?:\/\//i.test(raw)) return null
  try {
    const url = new URL(raw)
    return url.username || url.password ? null : url.href
  } catch {
    return null
  }
}

export function externalLink(raw: string, label: string) {
  const url = safeUrl(raw)
  if (!url) return null
  const link = node('a', 'link', label)
  link.href = url
  link.target = '_blank'
  link.rel = 'noopener noreferrer'
  return link
}

export class Dialog {
  /** 当前模态容器，关闭时撤销所有未提交的界面操作。 */
  readonly element = node('dialog')
  /** 可由当前操作追加的页面区域。 */
  readonly body = node('div', 'dialog-body')

  constructor() {
    this.element.setAttribute('aria-labelledby', 'dialog-title')
    document.body.append(this.element)
    this.element.addEventListener('click', event => {
      if (event.target === this.element) this.close()
    })
  }

  show(title: string, content?: Node) {
    const heading = node('h2', '', title)
    heading.id = 'dialog-title'
    const close = button('关闭', () => this.close())
    close.setAttribute('aria-label', '关闭弹窗')
    this.body.replaceChildren(...(content ? [content] : []))
    this.element.replaceChildren(node('div', 'row dialog-heading', heading, close), this.body)
    if (!this.element.open) this.element.showModal()
    return this.body
  }

  close() {
    this.element.close()
  }
}
