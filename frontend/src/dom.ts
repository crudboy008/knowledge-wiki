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

export interface KnowledgePageEntry {
  readonly page_id: string
  readonly title: string
}

export type KnowledgePageLookupResult<T extends KnowledgePageEntry> =
  | { readonly status: 'found'; readonly page: T }
  | { readonly status: 'ambiguous' }
  | { readonly status: 'missing' }

export interface KnowledgePageIndex<T extends KnowledgePageEntry> {
  readonly size: number
  readonly resolve: (targetRef: string) => KnowledgePageLookupResult<T>
}

export interface KnowledgeLinkDisplayOptions {
  readonly fallbackLabel?: string | undefined
  readonly formatTitle?: ((title: string, pageId: string) => string) | undefined
}

export const WIKI_LINK_RE = /[\[［]\s*[\[［]\s*([^\[\]［］\n]+?)\s*[\]］]\s*[\]］]/g
export const WIKI_LINK_START_RE = /^[\[［]\s*[\[［]/
const KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE = /^(?:https?:|mailto:|javascript:|data:|vbscript:|cit:|citation:|evidence:)/i
const KNOWLEDGE_LINK_CJK_RE = /[\u4e00-\u9fff]/
const KNOWLEDGE_LINK_UNSAFE_ALIAS_RE =
  /(?:^|[\s（(【\[])(?:pages?|sources?|batches|wiki|entities|relations|metrics|open_questions)[/\\]|(?:\.\.\/)|(?:\b(?:page|cit|citation|evidence):)|(?:\d{8}[0-9a-f]+(?:doc-|-@[a-z]))|(?:\.(?:md|markdown|html?|pdf|docx?|xlsx?|pptx?|txt|csv|json)(?![a-z0-9]))|(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})|(?<![a-z0-9_])(?:fact-[a-f0-9]{8,}|d0\d{2,}|d\d{3,}-c\d+|(?:page|doc|chunk|metric|metrics|relation|relations|question|questions|entity|entities|node|edge|run|gap|issue|batch|src|source)[-_][a-z0-9_-]{2,})(?![a-z0-9_])/i
const KNOWLEDGE_TEXT_PROTECT_RE =
  /(?:^|\n)[ \t]{0,3}(`{3,}|~{3,})[^\n]*(?:\n[\s\S]*?(?:\n[ \t]{0,3}\1[ \t]*(?=\n|$)|$))|(`+)[^`\n]+?\2|\\?(?:[a-zA-Z][a-zA-Z0-9+.-]*:\/\/|www\.)(?=[^\s<>。！？；，、])[^\s<>。！？；，、?#]*(?:[?#][^\s<>]*)?|\\(?:[\[［]{2,}[^\[\]［］\n]*[\]］]{2,}|[\[［]{2,}|.)|![\[［]\s*[\[［]\s*[^\[\]［］\n]+?\s*[\]］]\s*[\]］]|[\[［]\s*[\[［]\s*[^\[\]［］\n]+?\s*[\]］]\s*[\]］](?=\s*\()|[\[［]\s*[\[［]\s*([^\[\]［］\n]+?)\s*[\]］]\s*[\]］]/g

export function toHalfwidthAscii(value: string): string {
  let out = ''
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i)
    if (code === 0x3000) out += ' '
    else if (code >= 0xff01 && code <= 0xff5e) out += String.fromCharCode(code - 0xfee0)
    else if (code === 0x2212) out += '-'
    else out += value[i] ?? ''
  }
  return out
}

export function decodeKnowledgeLinkTarget(raw: string): string {
  const trimmed = raw.trim()
  if (!trimmed || !trimmed.includes('%')) return trimmed
  try {
    return decodeURIComponent(trimmed)
  } catch {
    return trimmed
  }
}

export function parseKnowledgeLinkInner(inner: string): { target: string; alias: string } {
  const pipeIdx = inner.search(/[|｜]/)
  const target = (pipeIdx >= 0 ? inner.slice(0, pipeIdx) : inner).trim()
  const alias = pipeIdx >= 0 ? inner.slice(pipeIdx + 1).trim() : ''
  return { target, alias }
}

export function parseKnowledgeLinkMarker(marker: string): { target: string; alias: string } | null {
  const match = /^[\[［]\s*[\[［]\s*([^\[\]［］\n]+?)\s*[\]］]\s*[\]］]$/.exec(marker.trim())
  const inner = match?.[1]
  if (!inner) return null
  return parseKnowledgeLinkInner(inner)
}

export function stripKnowledgePageIdWrapper(raw: string): string {
  const decoded = decodeKnowledgeLinkTarget(raw)
  const withoutHash = decoded.trim().replace(/^#/, '').split('#')[0] ?? ''
  if (!withoutHash || KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE.test(withoutHash)) return ''
  return withoutHash
    .trim()
    .replace(/^(?:\.\.\/(?:wiki\/)?(?:entities|relations|metrics|open_questions)\/|\.?\/)/i, '')
    .replace(/^(?:page:|pages\/)/i, '')
    .replace(/\.md$/i, '')
    .trim()
}

function stripRawKnowledgePageIdWrapper(raw: string): string {
  const withoutHash = raw.trim().replace(/^#/, '').split('#')[0] ?? ''
  if (!withoutHash || KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE.test(withoutHash)) return ''
  return withoutHash
    .trim()
    .replace(/^(?:\.\.\/(?:wiki\/)?(?:entities|relations|metrics|open_questions)\/|\.?\/)/i, '')
    .replace(/^(?:page:|pages\/)/i, '')
    .replace(/\.md$/i, '')
    .trim()
}

function canonicalKnowledgePageKey(value: string): string {
  return toHalfwidthAscii(value)
    .trim()
    .toLowerCase()
    .replace(/\s*([-_/:.])\s*/g, '$1')
    .replace(/\s+/g, ' ')
}

function compactKnowledgePageKey(value: string): string {
  return toHalfwidthAscii(value)
    .trim()
    .toLowerCase()
    .replace(/\s+/g, '')
}

function isMachineOrSlugTitle(title: string, pageId: string): boolean {
  const t = title.trim()
  if (!t) return true
  if (KNOWLEDGE_LINK_CJK_RE.test(t)) return false
  const lowerT = toHalfwidthAscii(t).toLowerCase()
  const lowerId = toHalfwidthAscii(pageId.trim()).toLowerCase()
  if (lowerT === lowerId) return true
  return /^(?:(?:pages?|sources?|batches)\/|page:|\d{8}[0-9a-f]+(?:doc-|-@)|(?:metrics|relations|questions|entities|doc|page|node|edge|gap|issue|run)[-_][a-z0-9_.-]+|d\d{3,}(?:-c\d+)?|[0-9a-f]{12,}|[a-z0-9]+(?:[-_/][a-z0-9]+)+)$/i.test(lowerT)
}

export function isSafeChineseKnowledgeAlias(value: string, rawTarget?: string): boolean {
  const trimmed = value.trim()
  if (!trimmed || !KNOWLEDGE_LINK_CJK_RE.test(trimmed)) return false
  const half = toHalfwidthAscii(trimmed)
  if (KNOWLEDGE_LINK_UNSAFE_ALIAS_RE.test(half)) return false
  if (rawTarget) {
    const cleanTarget = toHalfwidthAscii(decodeKnowledgeLinkTarget(rawTarget)).trim().toLowerCase()
    if (cleanTarget.length >= 3 && !KNOWLEDGE_LINK_CJK_RE.test(cleanTarget) && /^[a-z0-9][a-z0-9._/: -]*$/i.test(cleanTarget)) {
      const compactTarget = cleanTarget.replace(/\s+/g, '')
      const halfLower = half.toLowerCase()
      if (halfLower.includes(cleanTarget) || (compactTarget.length >= 4 && halfLower.replace(/\s+/g, '').includes(compactTarget))) {
        return false
      }
    }
  }
  return true
}

export function createKnowledgePageIndex<T extends KnowledgePageEntry>(
  pages: readonly T[],
  mapEntry?: (entry: T) => T,
): KnowledgePageIndex<T> {
  const exactMap = new Map<string, T | null>()
  const canonicalMap = new Map<string, T | null>()
  const compactMap = new Map<string, T | null>()

  const registerUnique = (map: Map<string, T | null>, key: string, value: T) => {
    if (!key) return
    const existing = map.get(key)
    if (existing === undefined) {
      map.set(key, value)
    } else if (existing !== null && existing.page_id !== value.page_id) {
      map.set(key, null)
    }
  }

  for (const rawPage of pages) {
    const pid = rawPage.page_id.trim()
    if (!pid) continue
    const resolved = mapEntry ? mapEntry(rawPage) : rawPage
    registerUnique(exactMap, pid, resolved)
    const strippedPid = stripKnowledgePageIdWrapper(pid)
    if (strippedPid && strippedPid !== pid) registerUnique(exactMap, strippedPid, resolved)
    registerUnique(canonicalMap, canonicalKnowledgePageKey(pid), resolved)
    if (strippedPid && strippedPid !== pid) registerUnique(canonicalMap, canonicalKnowledgePageKey(strippedPid), resolved)
    registerUnique(compactMap, compactKnowledgePageKey(pid), resolved)
    if (strippedPid && strippedPid !== pid) registerUnique(compactMap, compactKnowledgePageKey(strippedPid), resolved)
  }

  const resolve = (targetRef: string): KnowledgePageLookupResult<T> => {
    const rawTrimmed = targetRef.trim()
    if (!rawTrimmed || KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE.test(rawTrimmed)) return { status: 'missing' }
    const decodedRaw = decodeKnowledgeLinkTarget(rawTrimmed)
    if (KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE.test(decodedRaw)) return { status: 'missing' }

    // 仅原始精确 ID（未经过半角化/大小写折叠/去空格）才享有精确优先；
    // 半角化、空格规范化或编码还原等非原样输入必须在全目录规范/紧凑索引中严格无歧义。
    const rawExactNoDecode = !rawTrimmed.includes('%') && toHalfwidthAscii(rawTrimmed) === rawTrimmed
    if (exactMap.has(rawTrimmed)) {
      const hit = exactMap.get(rawTrimmed)
      return hit ? { status: 'found', page: hit } : { status: 'ambiguous' }
    }
    if (rawExactNoDecode) {
      const rawStripped = stripRawKnowledgePageIdWrapper(rawTrimmed)
      if (rawStripped && rawStripped !== rawTrimmed && exactMap.has(rawStripped)) {
        const hit = exactMap.get(rawStripped)
        return hit ? { status: 'found', page: hit } : { status: 'ambiguous' }
      }
    }

    const halfRaw = toHalfwidthAscii(decodedRaw).trim()
    const stripped = stripKnowledgePageIdWrapper(rawTrimmed)
    const halfStripped = stripKnowledgePageIdWrapper(halfRaw)
    if (!stripped && !halfStripped) return { status: 'missing' }

    for (const candidate of [stripped, halfStripped]) {
      if (!candidate) continue
      const key = canonicalKnowledgePageKey(candidate)
      if (canonicalMap.has(key)) {
        const hit = canonicalMap.get(key)
        return hit ? { status: 'found', page: hit } : { status: 'ambiguous' }
      }
    }

    for (const candidate of [stripped, halfStripped]) {
      if (!candidate) continue
      const key = compactKnowledgePageKey(candidate)
      if (compactMap.has(key)) {
        const hit = compactMap.get(key)
        return hit ? { status: 'found', page: hit } : { status: 'ambiguous' }
      }
    }

    return { status: 'missing' }
  }

  return { size: exactMap.size, resolve }
}

export function resolveClickableKnowledgeLink<T extends KnowledgePageEntry>(
  targetRef: string,
  registeredLinks: readonly T[],
  fullDirectoryIndex?: KnowledgePageIndex<T> | null,
  mapRegistered?: (entry: T) => T,
): T | null {
  if (!registeredLinks.length) return null
  const registeredById = new Map<string, T>()
  for (const item of registeredLinks) {
    const pid = item.page_id.trim()
    if (!pid) continue
    const mapped = mapRegistered ? mapRegistered(item) : item
    if (!registeredById.has(pid)) registeredById.set(pid, mapped)
  }
  if (fullDirectoryIndex && fullDirectoryIndex.size > 0) {
    const dirLookup = fullDirectoryIndex.resolve(targetRef)
    if (dirLookup.status !== 'found') return null
    return registeredById.get(dirLookup.page.page_id.trim()) ?? null
  }
  const subsetIndex = createKnowledgePageIndex(registeredLinks, mapRegistered)
  const hit = subsetIndex.resolve(targetRef)
  return hit.status === 'found' ? hit.page : null
}

function resolveKnowledgeLinkDisplayInternal<T extends KnowledgePageEntry>(
  markerOrInner: string,
  index: KnowledgePageIndex<T>,
  options: KnowledgeLinkDisplayOptions | undefined,
  visited: ReadonlySet<string>,
  depth: number,
): string {
  const parsed = parseKnowledgeLinkMarker(markerOrInner) ?? parseKnowledgeLinkInner(markerOrInner)
  const fallback = options?.fallbackLabel ?? '相关知识页'
  const { target, alias } = parsed
  if (!target) return isSafeChineseKnowledgeAlias(alias) ? alias : fallback
  if (KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE.test(target)) return target
  const lookup = index.resolve(target)
  if (lookup.status === 'found') {
    const pid = lookup.page.page_id.trim()
    if (visited.has(pid) || depth >= 4) {
      return isSafeChineseKnowledgeAlias(alias, target) ? alias : fallback
    }
    const rawTitle = options?.formatTitle
      ? options.formatTitle(lookup.page.title, lookup.page.page_id).trim()
      : lookup.page.title.trim()
    const nextVisited = new Set(visited)
    nextVisited.add(pid)
    const cleanTitle = (rawTitle.includes('[') || rawTitle.includes('［'))
      ? replaceKnowledgeLinksInternal(rawTitle, index, options, nextVisited, depth + 1).trim()
      : rawTitle
    if (cleanTitle && !isMachineOrSlugTitle(cleanTitle, lookup.page.page_id)) return cleanTitle
    if (isSafeChineseKnowledgeAlias(alias, target)) return alias
    return fallback
  }
  if (isSafeChineseKnowledgeAlias(alias, target)) return alias
  if (lookup.status === 'missing' && isSafeChineseKnowledgeAlias(target)) return target
  return fallback
}

function replaceKnowledgeLinksInternal<T extends KnowledgePageEntry>(
  text: string,
  index: KnowledgePageIndex<T>,
  options: KnowledgeLinkDisplayOptions | undefined,
  visited: ReadonlySet<string>,
  depth: number,
): string {
  if (!text || (!text.includes('[') && !text.includes('［'))) return text
  return text.replace(KNOWLEDGE_TEXT_PROTECT_RE, (full, _fence: string | undefined, _ticks: string | undefined, inner: string | undefined) => {
    if (inner === undefined) return full
    const parsed = parseKnowledgeLinkInner(inner)
    if (!parsed.target) return full
    if (KNOWLEDGE_LINK_NON_PAGE_SCHEME_RE.test(parsed.target)) return full
    return resolveKnowledgeLinkDisplayInternal(inner, index, options, visited, depth)
  })
}

export function resolveKnowledgeLinkDisplay<T extends KnowledgePageEntry>(
  markerOrInner: string,
  index: KnowledgePageIndex<T>,
  options?: KnowledgeLinkDisplayOptions,
): string {
  return resolveKnowledgeLinkDisplayInternal(markerOrInner, index, options, new Set<string>(), 0)
}

export function replaceKnowledgeLinksInText<T extends KnowledgePageEntry>(
  text: string,
  index: KnowledgePageIndex<T>,
  options?: KnowledgeLinkDisplayOptions,
): string {
  return replaceKnowledgeLinksInternal(text, index, options, new Set<string>(), 0)
}

function findStreamingSafePrefixLength(text: string): number {
  let inFence: string | null = null
  const lines = text.split('\n')
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? ''
    const trimmed = line.replace(/^\s{0,3}/, '')
    if (!inFence) {
      const open = /^(`{3,}|~{3,})/.exec(trimmed)
      if (open?.[1]) inFence = open[1][0]!.repeat(open[1].length)
    } else {
      const ch = inFence[0]!
      const close = new RegExp(`^${ch === '`' ? '`' : '~'}{${inFence.length},}[ \\t]*$`)
      if (close.test(trimmed)) inFence = null
    }
  }
  if (inFence) return text.length

  const lastNewline = text.lastIndexOf('\n')
  const tailLineStart = lastNewline + 1
  const tailLine = text.slice(tailLineStart)
  // 统计当前行是否处于未闭合行内反引号代码中；若在代码中则不截断。
  let openTicks = 0
  let i = 0
  while (i < tailLine.length) {
    if (tailLine[i] === '`') {
      let run = 1
      while (i + run < tailLine.length && tailLine[i + run] === '`') run += 1
      if (openTicks === 0) openTicks = run
      else if (openTicks === run) openTicks = 0
      i += run
      continue
    }
    i += 1
  }
  if (openTicks > 0) return text.length

  // 若末尾处于 URL 中则保持原样，不截断。
  const urlTail = /(?:[a-zA-Z][a-zA-Z0-9+.-]*:\/\/|www\.)[^\s<>。！？；，、]*$/.exec(tailLine)
  if (urlTail && urlTail.index + urlTail[0].length === tailLine.length) return text.length

  // 隐藏末尾未闭合的双括号片段（含单个悬尾 [ / ［），避免流式分片闪出 [[item-1，同时绝不阻塞普通文字及已闭合的 [1]。
  const pendingMatch = /(?:[\[［]\s*[\[［][^\[\]［］\n]*|[\[［])$/.exec(tailLine)
  if (!pendingMatch) return text.length
  const idx = pendingMatch.index
  const prev = idx > 0 ? tailLine[idx - 1] : ''
  if (prev === '\\' || prev === '!') return text.length
  return tailLineStart + idx
}

export function formatStreamingKnowledgeText<T extends KnowledgePageEntry>(
  text: string,
  index: KnowledgePageIndex<T>,
  options?: KnowledgeLinkDisplayOptions,
): string {
  if (!text || (!text.includes('[') && !text.includes('［'))) return text
  const safeLen = findStreamingSafePrefixLength(text)
  const head = safeLen < text.length ? text.slice(0, safeLen) : text
  return replaceKnowledgeLinksInText(head, index, options)
}
