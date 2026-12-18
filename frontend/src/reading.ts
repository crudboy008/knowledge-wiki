import { api } from './api/client'
import type { Doc, Evidence, Gap, PageLink, Text } from './api/contracts'
import { button, dateTime, Dialog, externalLink, icon, loading, node, pressed, problem } from './dom'
import { markdown } from './markdown'
import { Pager } from './pager'

export function documentRow(doc: Doc, open: () => void) {
  const row = button('', open, 'line')
  row.append(icon('documents'), node('strong', '', doc.name))
  if (doc.synthetic) row.append(node('span', 'tag', '模拟材料'))
  row.append(node('small', 'line-end', doc.date ?? ''), '›')
  return row
}

type Reader = {
  /** 版本编号，确保语言和定位均在同一范围内。 */
  version: string
  /** 当前材料及语种可用性。 */
  document: Doc
  /** 引用的中英文定位，整份资料阅读时为空。 */
  evidence?: Evidence
}

export function documentReader(options: Reader) {
  const { version, document: doc, evidence } = options
  const reader = node('section', 'document-reader')
  const controls = node('div', 'row')
  const information = node('div')
  const content = node('div')
  let revision = 0
  let lang: Text['lang'] = 'zh'
  const select = async (language: Text['lang']) => {
    lang = language
    const request = ++revision
    const locator = language === 'zh' ? evidence?.zh : evidence?.original
    controls.replaceChildren(node('span', 'tag', language === 'zh' ? '中文正文' : '英文正文'))
    if (doc.has_original) {
      controls.append(button(language === 'zh' ? '查看英文正文' : '查看中文正文', () =>
        void select(lang === 'zh' ? 'en' : 'zh'), 'chip'))
    }
    information.replaceChildren()
    if (evidence?.as_of) information.append(node('p', 'muted', `事实截至日期 · ${evidence.as_of}`))
    if (evidence?.basis) information.append(node('p', 'muted', `统计口径 · ${evidence.basis}`))
    if (locator) {
      information.append(node('blockquote', 'notice', node('small', '', `第 ${locator.start}–${locator.end} 行`),
        node('p', '', locator.excerpt)))
    } else if (evidence && language === 'en') {
      information.append(node('p', 'notice', '此引用没有已核验的英文行段。下方可阅读英文全文。'))
    }
    content.replaceChildren(loading('正在读取资料正文…'))
    try {
      const text = await api.text(version, doc.doc_id, language)
      if (request !== revision) return
      if (text.doc_id !== doc.doc_id || text.lang !== language) throw new Error('资料正文与当前选中的资料或语种不一致。')
      if (text.url) {
        const link = externalLink(text.url, '打开登记的原件 ↗')
        if (link) controls.append(link)
      }
      const lines = node('ol', 'source-lines')
      text.lines.forEach((line, index) => {
        const selected = locator && index + 1 >= locator.start && index + 1 <= locator.end
        const row = node('li', selected ? 'located' : '', node('span', '', line))
        if (selected && index + 1 === locator.start) row.dataset.locator = 'start'
        lines.append(row)
      })
      content.replaceChildren(lines)
      if (locator) {
        // 保留上方引用信息，仅在正文范围内滚动到行段。
        const start = lines.querySelector<HTMLElement>('[data-locator]')
        if (start) lines.scrollTop = Math.max(0, start.offsetTop - lines.offsetTop - 45)
      }
    } catch (error) {
      if (revision === request) content.replaceChildren(problem(error, () => void select(language)))
    }
  }
  reader.append(node('h2', '', doc.name), controls, information, content)
  void select('zh')
  return reader
}

export function evidenceReader(version: string, citation: string) {
  const body = node('div')
  const load = async () => {
    body.replaceChildren(loading('正在定位引用…'))
    try {
      const [evidence, detail] = await Promise.all([api.citation(version, citation), api.run(version)])
      const doc = detail.documents.find(item => item.doc_id === evidence.doc_id)
      if (detail.run.run_id !== version || evidence.cid !== citation || !doc) {
        throw new Error('当前版本中无法核对该引用的资料归属。')
      }
      body.replaceChildren(documentReader({ version, document: doc, evidence }))
    } catch (error) {
      body.replaceChildren(problem(error, () => void load()))
    }
  }
  void load()
  return body
}

const documentPages = new Map<string, Pager>()

export function renderDocuments(target: HTMLElement, version: string, dialog: Dialog, add: () => void) {
  const content = node('div')
  target.replaceChildren(node('div', 'wrap',
    node('div', 'row documents-heading', node('h1', '', '原始资料'), button('添加文档', add, 'chip documents-add')),
    content))
  const load = async () => {
    content.replaceChildren(loading())
    try {
      const detail = await api.run(version)
      if (detail.run.run_id !== version) throw new Error('资料清单与当前版本不一致。')
      const pager = documentPages.get(version) ?? new Pager('份', 5)
      documentPages.set(version, pager)
      const draw = () => {
        content.replaceChildren(node('p', 'muted', `当前版本的全部 ${detail.documents.length} 份输入资料。`),
          pager.controls(detail.documents.length, draw),
          ...pager.slice(detail.documents).map(doc => documentRow(doc, () =>
            dialog.show('资料详情', documentReader({ version, document: doc })))),
          pager.controls(detail.documents.length, draw, true))
      }
      draw()
    } catch (error) {
      content.replaceChildren(problem(error, () => void load()))
    }
  }
  void load()
}

export function renderArchives(target: HTMLElement, dialog: Dialog) {
  const content = node('div')
  target.replaceChildren(node('div', 'wrap', node('h1', '', '历史演示材料'),
    node('p', 'muted', '单独准备的历史记录 · 离线阅读'), content))
  const load = async () => {
    content.replaceChildren(loading())
    try {
      const archives = await api.archives()
      if (!archives.length) content.replaceChildren(node('div', 'panel muted', '暂无已登记的历史演示材料。'))
      else content.replaceChildren(...archives.map(archive => {
        const item = button('', () => dialog.show(archive.title,
          node('section', '', node('p', 'tag', '历史演示材料'), markdown(archive.markdown))), 'line')
        item.append(node('strong', '', archive.title), node('small', 'line-end', dateTime(archive.recorded_at)),
          node('span', 'tag', '历史材料'), '›')
        return item
      }))
    } catch (error) {
      content.replaceChildren(problem(error, () => void load()))
    }
  }
  void load()
}

// 仅缩短显示文字。跳转仍按本页已登记的编号，完整标题保留在提示中。
export function pageLinkLabel(title: string) {
  if (title.length <= 30) return title
  const number = title.match(/(?:制度编号[：:\s]*|^本行制度\s+)([A-Z]+\d+)\b/)?.[1]
  const name = title.match(/《([^《》]{2,36})》/)?.[1]
    ?? title.match(/制定的([^，。；（(]{2,36})[（(]制度编号/)?.[1]
  if (name && number) return number + ' ' + name
  return title
}

export function renderKnowledge(
  target: HTMLElement, version: string, dialog: Dialog,
  openChat: (id: string, turn: number, gap: { current: () => boolean, refresh: () => void }) => void,
) {
  const search = node('input', 'search')
  search.type = 'search'
  search.placeholder = '搜索本版知识标题或关键词'
  search.setAttribute('aria-label', '搜索本版知识')
  const tabs = node('nav', 'tabs')
  tabs.setAttribute('aria-label', '知识分类')
  const content = node('div')
  const wrap = node('div', 'wrap', node('h1', '', '知识页面'), search, tabs, content)
  target.replaceChildren(wrap)
  let directory: PageLink[] = []
  let category = ''
  let revision = 0
  let debounce: number | undefined

  const showPage = async (id: string, fromIssues = false) => {
    const request = ++revision
    content.replaceChildren(loading('正在读取知识页面…'))
    try {
      const page = await api.page(version, id)
      if (page.page.page_id !== id) throw new Error('收到的页面与当前知识条目不一致。')
      if (request !== revision) return
      const pagesById = new Map(page.links.map(link => [link.page_id, link]))
      const citations = new Set(page.citations)
      const cite = (citation: string) => dialog.show('引用详情', evidenceReader(version, citation))
      const body = markdown(page.markdown, {
        pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
        resolve: marker => {
          if (marker.startsWith('[[')) {
            // 交付正文的目标只解码一次。目录中出现的页面不等于本页已登记的关联。
            try {
              const link = pagesById.get(decodeURIComponent(marker.slice(2, -2)))
              return link ? { label: pageLinkLabel(link.title), title: `查看${link.title}`, pageLink: true, open: () => void showPage(link.page_id) } : null
            } catch {
              return null
            }
          }
          const reference = marker.slice(1, -1)
          // 新正文按位置编号，历史页仍可能直接登记证据编号。
          const citation = /^[1-9]\d*$/.test(reference)
            ? page.citations[Number(reference) - 1]
            : citations.has(reference) ? reference : undefined
          return citation ? { label: marker, title: `查看引用 ${marker}`, open: () => cite(citation) } : null
        },
      }, true)
      const title = body.firstElementChild?.nodeName === 'H1' && body.firstElementChild.textContent === page.page.title
        ? null : node('h2', '', page.page.title)
      const article = node('article', 'panel knowledge-article', title, body)
      if (page.links.length) article.append(node('h3', '', '关联页面'),
        node('div', 'related', ...page.links.map(link => {
          const entry = button(pageLinkLabel(link.title), () => void showPage(link.page_id), 'chip')
          entry.title = link.title
          return entry
        })))
      if (page.citations.length) article.append(node('h3', '', '来源'),
        node('div', 'related', ...page.citations.map((citation, index) =>
          button(`引用 ${index + 1}`, () => cite(citation), 'chip'))))
      content.replaceChildren(fromIssues
        ? button('← 返回构建发现', () => void showGaps(), 'link')
        : button('← 返回目录', () => void showDirectory(), 'link'), article)
    } catch (error) {
      if (request === revision) content.replaceChildren(problem(error, () => void showPage(id, fromIssues)))
    }
  }

  const gapList = (title: string, items: Gap[]) => node('section', 'panel',
    node('h2', '', title),
    ...(items.length ? items.map(gap => node('div', 'gap-row', node('p', '', gap.message),
      gap.chat_id !== null && gap.turn_no !== null && button(`返回原始问题 · 第 ${gap.turn_no} 轮`, () => {
        const request = revision
        if (gap.chat_id !== null && gap.turn_no !== null) openChat(gap.chat_id, gap.turn_no, {
          current: () => wrap.isConnected && request === revision && category === '待解决问题',
          refresh: () => void showGaps(),
        })
      }, 'link'),
    )) : [node('p', 'muted', '暂无记录。')]),
  )

  // 从同版的已发布疑问页读取允许跳转的目标。报告摘要和临时缺口仅显示文字。
  const issueGroup = (entry: PageLink, request: number, initiallyOpen: boolean) => {
    const body = node('div', 'gap-row')
    const group = node('details', '', node('summary', '', entry.title), body)
    const load = async () => {
      body.replaceChildren(loading('正在读取构建疑问…'))
      try {
        const page = await api.page(version, entry.page_id)
        if (request !== revision) return
        if (page.page.page_id !== entry.page_id) throw new Error('收到的疑问页与当前知识条目不一致。')
        const links = new Map(page.links.map(item => [item.page_id, item.title]))
        body.replaceChildren(markdown(page.markdown, {
          pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
          resolve: marker => {
            if (marker.startsWith('[[')) {
              try {
                const id = decodeURIComponent(marker.slice(2, -2))
                const title = links.get(id)
                return title ? { label: pageLinkLabel(title), title: '查看' + title, pageLink: true, open: () => void showPage(id, true) } : null
              } catch {
                return null
              }
            }
            const raw = marker.slice(1, -1)
            const index = /^[1-9]\d*$/.test(raw) ? Number(raw) - 1 : page.citations.indexOf(raw)
            const id = page.citations[index]
            const label = '核对原文 [' + (index + 1) + ']'
            return id ? { label, title: label, open: () => dialog.show('引用详情', evidenceReader(version, id)) } : null
          },
        }, true))
      } catch (error) {
        if (request === revision) body.replaceChildren(problem(error, () => void load()))
      }
    }
    group.addEventListener('toggle', () => {
      if (group.open && !body.hasChildNodes() && request === revision) void load()
    })
    group.open = initiallyOpen
    return group
  }

  const showGaps = async () => {
    category = '待解决问题'
    search.value = ''
    window.clearTimeout(debounce)
    drawTabs()
    const request = ++revision
    content.replaceChildren(loading())
    try {
      const [gaps, chats] = await Promise.all([api.gaps(version), api.chats(version)])
      if (request !== revision) return
      const names = new Map(chats.map(chat => [chat.chat_id, chat.title]))
      const chatGaps = gaps.filter(gap => gap.origin === 'chat').map(gap => ({
        ...gap,
        message: gap.chat_id && names.get(gap.chat_id)
          ? `${names.get(gap.chat_id)} · ${gap.message}` : gap.message,
      }))
      const issues = directory.filter(item => item.category === '构建疑问')
      const pending = gaps.filter(gap => gap.origin === 'build')
      const findings = gapList('构建发现', pending)
      if (issues.length && !pending.length) findings.querySelector('p.muted')?.remove()
      findings.append(...issues.map((entry, index) => issueGroup(entry, request, index === 0)))
      content.replaceChildren(gapList('会话发现', chatGaps), findings)
    } catch (error) {
      if (request === revision) content.replaceChildren(problem(error, () => void showGaps()))
    }
  }

  function drawTabs() {
    const categories = [...new Set(directory.map(page => page.category))].filter(name => name !== '待解决问题')
    tabs.replaceChildren(...categories.map(name => pressed(button(name, () => {
      category = name
      search.value = ''
      window.clearTimeout(debounce)
      void showDirectory()
    }, category === name ? 'current' : ''), category === name)),
    pressed(button('待解决问题', () => void showGaps(), category === '待解决问题' ? 'current' : ''),
      category === '待解决问题'))
  }

  async function showDirectory() {
    const request = ++revision
    const query = search.value.trim()
    content.replaceChildren(loading(query ? '正在搜索…' : '正在读取目录…'))
    try {
      const results = query ? await api.pages(version, query) : directory
      if (request !== revision) return
      const pages = query ? results : results.filter(page => !category || page.category === category)
      drawTabs()
      content.replaceChildren(...(pages.length ? pages.map(page => {
        const row = button('', () => void showPage(page.page_id), 'line page-row')
        row.append(icon('knowledge'), node('strong', '', page.title), node('small', 'line-end', page.category), '›')
        if (page.snippet) row.append(node('small', 'snippet', page.snippet))
        return row
      }) : [node('div', 'panel muted', query ? '没有匹配的知识页面。' : '暂无知识页面。')]))
    } catch (error) {
      if (request === revision) content.replaceChildren(problem(error, () => void showDirectory()))
    }
  }

  const start = async () => {
    content.replaceChildren(loading())
    search.disabled = true
    try {
      directory = await api.pages(version)
      category = directory.find(page => page.category !== '待解决问题')?.category ?? ''
      search.disabled = false
      void showDirectory()
    } catch (error) {
      content.replaceChildren(problem(error, () => void start()))
    }
  }
  search.addEventListener('input', () => {
    window.clearTimeout(debounce)
    revision += 1
    if (category === '待解决问题') category = directory.find(page => page.category !== '待解决问题')?.category ?? ''
    debounce = window.setTimeout(() => void showDirectory(), 240)
  })
  void start()
}
