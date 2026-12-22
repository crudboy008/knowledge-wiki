import DOMPurify from 'dompurify'
import { marked } from 'marked'
import { button, node } from './dom'

export type Reference = {
  /** 可交互编号或节点名称的匹配规则，由当前版本或回答提供。 */
  pattern: RegExp
  /** 只有已登记编号才创建入口，其他文本按原样保留。 */
  resolve: (marker: string) => {
    label: string, title: string, pageLink?: boolean, open: () => void, preview?: (control: HTMLElement) => void
  } | null
  /** 未登记内部知识页编号只展示不可点击中文，绝不虚构跳转或关系。 */
  plainText?: (marker: string) => string | null
}

const factMarker = /^<a id="(fact-[a-f0-9]{32})"><\/a>[ \t]*(?:\r?\n)*$/

// 中文句读分隔普通网址与正文。查询参数和片段里的句读及方括号仍属于网址。
const currentUrl = /\\?\b(?:[a-zA-Z][a-zA-Z0-9+.-]*:\/\/|www\.)(?=[^\s<>。！？；，、])[^\s<>。！？；，、?#]*(?:[?#][^\s<>]*)?/
const legacyUrl = /\\?\b(?:[a-zA-Z][a-zA-Z0-9+.-]*:\/\/|www\.)[^\s<>]+/
const literalPart = /\\(?:[\[［]{2,}[^\[\]［］\n]*[\]］]{2,}|[\[［]{2,}|.)|[\\`<>&\[\]]/

function protectKnowledgeLine(text: string, reference: Reference, mark: (text: string, interactive: boolean) => string, plainUrl: RegExp) {
  const registered = new Set<string>()
  const prose = text.replace(reference.pattern, marker => {
    if (!reference.resolve(marker) && !reference.plainText?.(marker)) return marker
    registered.add(marker)
    return ''
  })
  // 历史同版事实定位含 Markdown 链接写法，需在普通 Markdown 链接分词前整段保留。
  if (!/[<>\\`\[\]]/.test(prose) && !(registered.size > 0 && /["']/.test(prose))
    && !plainUrl.test(text) && ![...registered].some(marker => marker.includes(']('))) return

  // 优先保留完整网址、行内代码和反斜杠转义序列，只从未经解码的正文登记标记。
  const parts = new RegExp(`${plainUrl.source}|\`[^\`\\n]+\`|${reference.pattern.source}|${literalPart.source}`, 'g')
  return text.replace(parts, (part: string, index: number) => {
    if (part.startsWith('`') && part.endsWith('`') && part.length >= 2) {
      return mark(part, false)
    }
    if (!part.startsWith('[') && !part.startsWith('［') && plainUrl.test(part)) {
      // 将网址整体作为文字。末尾的强调定界符交给原有排版识别。
      const end = part.search(/[*_~]*$/)
      return mark(part.slice(0, end), false) + part.slice(end)
    }
    const before = text[index - 1]
    const after = text[index + part.length]
    const isDoubleBracket = /^[\[［]\s*[\[［]/.test(part)
    const interactive = registered.has(part) && before !== '!' && after !== '('
      && (isDoubleBracket || (before !== '[' && after !== ']'))
    return mark(part, interactive)
  })
}

export function markdown(value: string, reference?: Reference, knowledgePage = false) {
  const block = node('div', 'markdown')
  // 旧档案同页的其他行可能登记了相同编号，旧网址内的编号仍须保持字面文字。
  const plainUrl = /^\uFEFF?---[ \t]*\r?\nurl_markers: legacy\r?\n/.test(value) ? legacyUrl : currentUrl
  const text = knowledgePage ? value.replace(/^\uFEFF?---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, '') : value
  const sourceMarkers: { text: string, interactive: boolean, fact?: boolean }[] = []
  // 每次渲染独立生成前缀，正文无法通过实体编码合成待还原的标记。
  const markerPrefix = reference ? Array.from(crypto.getRandomValues(new Uint32Array(4)),
    word => word.toString(16).padStart(8, '0')).join('') : ''
  const mark = (text: string, interactive: boolean, fact = false) => {
    const index = sourceMarkers.push({ text, interactive, fact }) - 1
    return `\uE000${markerPrefix}${index}\uE001`
  }
  const html = marked.parse(text, {
    async: false,
    gfm: true,
    walkTokens: reference ? token => {
      if (knowledgePage && (token.type === 'html' || token.type === 'paragraph')) {
        // 旧知识页由构建工具登记的空事实锚点，仅转成无链接的本页定位点。
        const anchor = factMarker.exec(token.raw)?.[1]
        if (anchor) {
          const text = mark(anchor, false, true)
          if (token.type === 'html') token.text = text
          else if (token.type === 'paragraph') token.tokens = [{ type: 'text', raw: '', text }]
          return
        }
      }
      if (knowledgePage && (token.type === 'heading' || token.type === 'paragraph'
        || (token.type === 'text' && token.tokens) || token.type === 'list_item')) {
        const line = token.type === 'list_item' ? /^- (.+)\n*$/.exec(token.raw)?.[1] : token.text
        const protectedText = line && protectKnowledgeLine(line, reference, mark, plainUrl)
        if (protectedText) {
          const tokens = marked.Lexer.lexInline(protectedText, { gfm: true })
          if (token.type !== 'list_item') token.tokens = tokens
          else if (token.type === 'list_item') {
            token.task = false
            token.tokens = [{ type: token.loose ? 'paragraph' : 'text', raw: token.raw, text: protectedText, tokens }]
          }
        }
      }
      // 仅登记原始 Markdown 文本中的字面标记，实体解码与转义产生的文本无权生成入口。
      if (token.type !== 'text' || token.tokens || token.text !== token.raw) return
      if (!knowledgePage && plainUrl.test(token.raw)) {
        const parts = new RegExp(`${plainUrl.source}|${reference.pattern.source}`, 'g')
        token.text = token.raw.replace(parts, part => (!part.startsWith('[') && !part.startsWith('［') && plainUrl.test(part)) ? part : mark(part, true))
        return
      }
      token.text = token.raw.replace(reference.pattern, marker => mark(marker, true))
    } : null,
  })
  // 内容区允许常见排版。只通过资料详情打开后端登记的外部链接。
  const safe = DOMPurify.sanitize(html, {
    RETURN_DOM_FRAGMENT: true,
    ALLOWED_TAGS: [
      'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'br', 'hr', 'blockquote',
      'ul', 'ol', 'li', 'pre', 'code', 'em', 'strong', 'del', 's',
      'table', 'thead', 'tbody', 'tr', 'th', 'td',
    ],
    ALLOWED_ATTR: [],
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
  })
  if (safe) block.append(safe)
  if (!reference || !sourceMarkers.length) return block
  const markedReference = new RegExp(`\uE000${markerPrefix}(\\d+)\uE001`, 'g')
  const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT)
  const texts: Text[] = []
  for (let entry = walker.nextNode(); entry; entry = walker.nextNode()) texts.push(entry as Text)
  for (const entry of texts) {
    const parts = document.createDocumentFragment()
    const inCode = entry.parentElement?.closest('pre, code')
    let offset = 0
    for (const match of entry.data.matchAll(markedReference)) {
      const marker = sourceMarkers[Number(match[1])]
      if (marker === undefined) continue
      const target = marker.interactive && !inCode ? reference.resolve(marker.text) : null
      const plain = !target && marker.interactive && !inCode ? (reference.plainText?.(marker.text) ?? null) : null
      parts.append(entry.data.slice(offset, match.index))
      if (marker.fact && !inCode) {
        const point = node('span', 'fact-location')
        point.dataset.fact = marker.text
        parts.append(point)
      } else if (target) {
        const control = target.pageLink
          ? node('span', 'inline-reference page-reference', target.label)
          : button(target.label, target.open, 'inline-reference')
        if (target.pageLink) {
          // 正文链接需要跨行排版，保持鼠标、键盘和读屏入口一致。
          control.tabIndex = 0
          control.setAttribute('role', 'link')
          control.addEventListener('click', target.open)
          control.addEventListener('keydown', event => {
            if (event.key === 'Enter' && !event.repeat) target.open()
          })
        }
        if (target.preview) target.preview(control)
        else control.title = target.title
        control.setAttribute('aria-label', target.title)
        parts.append(control)
      } else if (plain !== null) {
        parts.append(plain)
      } else parts.append(marker.text)
      offset = match.index + match[0].length
    }
    if (offset) {
      parts.append(entry.data.slice(offset))
      entry.replaceWith(parts)
    }
  }
  return block
}
