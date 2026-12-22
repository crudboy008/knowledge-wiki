import type { PageLink } from './api/contracts'
import { node } from './dom'

export {
  WIKI_LINK_RE,
  WIKI_LINK_START_RE,
  toHalfwidthAscii,
  decodeKnowledgeLinkTarget,
  parseKnowledgeLinkInner,
  parseKnowledgeLinkMarker,
  isSafeChineseKnowledgeAlias,
  createKnowledgePageIndex,
  resolveKnowledgeLinkDisplay,
  replaceKnowledgeLinksInText,
} from './dom'
export type {
  KnowledgeLinkDisplayOptions,
  KnowledgePageEntry,
  KnowledgePageIndex,
  KnowledgePageLookupResult,
} from './dom'

export function pageDescription(page: PageLink) {
  const description = page.description?.trim()
  return description && description !== page.title.trim() ? description : undefined
}

export function pagePreview(host: HTMLElement, scrollArea: HTMLElement, versionLabel: string) {
  const popup = node('div', 'knowledge-preview')
  popup.id = 'knowledge-page-preview'
  popup.setAttribute('role', 'tooltip')
  popup.hidden = true
  host.append(popup)
  let active: HTMLElement | undefined
  let delay: number | undefined
  const hide = () => {
    window.clearTimeout(delay)
    active?.removeAttribute('aria-describedby')
    active = undefined
    popup.hidden = true
  }
  scrollArea.addEventListener('scroll', hide, { passive: true, signal: previewLifetime(host) })

  return {
    hide,
    bind(control: HTMLElement, page: PageLink) {
      const show = () => {
        if (!control.isConnected) return
        const description = pageDescription(page)
        popup.replaceChildren(node('small', '', `${page.category} · ${versionLabel}`), node('strong', '', page.title))
        if (description) popup.append(node('p', '', description))
        popup.hidden = false
        const bounds = control.getBoundingClientRect()
        const left = Math.max(8, Math.min(bounds.left, window.innerWidth - popup.offsetWidth - 8))
        const below = bounds.bottom + 6
        const top = below + popup.offsetHeight + 8 <= window.innerHeight
          ? below : Math.max(8, bounds.top - popup.offsetHeight - 6)
        popup.style.left = `${left}px`
        popup.style.top = `${top}px`
        control.setAttribute('aria-describedby', popup.id)
      }
      const start = (wait: boolean) => {
        hide()
        active = control
        if (wait) delay = window.setTimeout(show, 280)
        else show()
      }
      const stop = () => { if (active === control) hide() }
      control.addEventListener('mouseenter', () => start(true))
      control.addEventListener('mouseleave', stop)
      control.addEventListener('focus', () => { if (control.matches(':focus-visible')) start(false) })
      control.addEventListener('blur', stop)
      control.addEventListener('keydown', event => { if (event.key === 'Escape') stop() })
    },
  }
}

function previewLifetime(host: HTMLElement) {
  const lifetime = new AbortController()
  const observer = new MutationObserver(() => {
    if (host.isConnected) return
    lifetime.abort()
    observer.disconnect()
  })
  if (host.parentNode) observer.observe(host.parentNode, { childList: true })
  return lifetime.signal
}

// 只将标题之后的同级正文移入原生折叠区，保留嵌套小节、表格和列表。
export function foldKnowledgeSections(body: HTMLElement, index: boolean) {
  const sections: HTMLDetailsElement[] = []
  let first = true
  let current: HTMLDetailsElement | undefined
  for (const block of Array.from(body.children)) {
    if (block.tagName === 'H2') {
      current = node('details', 'knowledge-section')
      current.open = !index || first
      first = false
      block.before(current)
      current.append(node('summary', '', block))
      sections.push(current)
    } else if (current) current.append(block)
  }
  return sections
}

// 仅给“标签：[[甲]]、[[乙]]”这类纯链接导航分行，混有事实和其他正文时保留原布局。
export function separateIndexLinks(body: HTMLElement) {
  for (const line of body.querySelectorAll('li, p')) {
    const children = Array.from(line.childNodes)
    const firstLink = children.findIndex(child => child instanceof HTMLElement && child.classList.contains('page-reference'))
    if (firstLink < 0) continue
    const prefix = children.slice(0, firstLink)
    const tail = children.slice(firstLink)
    if (prefix.length && !/[：:]\s*$/.test(prefix.map(child => child.textContent).join(''))) continue
    if (!tail.every(child => child instanceof HTMLElement ? child.classList.contains('page-reference')
      : /^[\s、，,]*$/.test(child.textContent ?? ''))) continue
    const links = tail.filter(child => child instanceof HTMLElement)
    if (links.length < 2) continue
    for (const child of tail) line.removeChild(child)
    line.append(node('span', 'knowledge-index-links', ...links))
  }
}

// 已发布构建疑问页按二级标题分项，状态、发现阶段和关联反证均取自原始记录。
export function groupBuildIssues(markdown: string) {
  const header = /^\uFEFF?---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/.exec(markdown)?.[0] ?? ''
  const sections = markdown.slice(header.length).split(/(?=^## [^\n]+$)/m)
  const groups = new Map<string, string[]>()
  for (const section of sections) {
    if (!section.trim() || (sections.length > 1 && /^# [^\n]+\s*$/.test(section))) continue
    const status = /^- (当前材料不足|待复核|待人工核对|未处理|已解决)：/m.exec(section)?.[1]
    const verifiedLater = /^- (?:发现于核查|核查反证关联疑问：|未处理：原结论已被质疑)/m.test(section)
    let label: string
    if (status === '已解决') label = '已解决'
    else if (verifiedLater) label = '核查发现与反证'
    else if (status === '未处理') label = '未处理'
    else if (status) label = '待人工核对'
    else label = '构建疑问记录'
    const items = groups.get(label) ?? []
    items.push(header + section)
    groups.set(label, items)
  }
  const order = ['待人工核对', '未处理', '核查发现与反证', '构建疑问记录', '已解决']
  return order.flatMap(label => {
    const items = groups.get(label)
    return items ? [{ label, items }] : []
  })
}
