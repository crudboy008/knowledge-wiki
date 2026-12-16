import DOMPurify from 'dompurify'
import { marked } from 'marked'
import { button, node } from './dom'

type Reference = {
  /** 可交互编号或节点名称的匹配规则，由当前版本或回答提供。 */
  pattern: RegExp
  /** 只有已登记编号才创建入口，其他文本按原样保留。 */
  resolve: (marker: string) => { label: string, title: string, open: () => void } | null
}

export function markdown(value: string, reference?: Reference, stripFrontmatter = false) {
  const block = node('div', 'markdown')
  const text = stripFrontmatter ? value.replace(/^\uFEFF?---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, '') : value
  const sourceMarkers: string[] = []
  // 每次渲染独立生成前缀，正文无法通过实体编码合成待还原的标记。
  const markerPrefix = reference ? Array.from(crypto.getRandomValues(new Uint32Array(4)),
    word => word.toString(16).padStart(8, '0')).join('') : ''
  const html = marked.parse(text, {
    async: false,
    gfm: true,
    walkTokens: reference ? token => {
      // 仅登记原始 Markdown 文本中的字面标记，实体解码与转义产生的文本无权生成入口。
      if (token.type !== 'text' || token.tokens || token.text !== token.raw) return
      token.text = token.raw.replace(reference.pattern, marker => {
        const index = sourceMarkers.push(marker) - 1
        return `\uE000${markerPrefix}${index}\uE001`
      })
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
      const target = inCode ? null : reference.resolve(marker)
      parts.append(entry.data.slice(offset, match.index))
      if (target) {
        const control = button(target.label, target.open, 'inline-reference')
        control.title = target.title
        control.setAttribute('aria-label', target.title)
        parts.append(control)
      } else parts.append(marker)
      offset = match.index + match[0].length
    }
    if (offset) {
      parts.append(entry.data.slice(offset))
      entry.replaceWith(parts)
    }
  }
  return block
}
