import { api } from './api/client'
import type { Doc, Evidence, Gap, Page, PageLink, Text } from './api/contracts'
import { button, dateTime, Dialog, externalLink, icon, loading, node, pressed, problem } from './dom'
import { foldKnowledgeSections, groupBuildIssues, pageDescription, pagePreview, separateIndexLinks } from './knowledge-reading'
import { markdown, type Reference } from './markdown'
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

type KnowledgeVersion = {
  /** 当前选择的发布版本编号，用于同版目录、正文和证据查询。 */
  runId: string
  /** 由工作区给出的知识库名称和版本序号，用于阅读页与链接预览。 */
  label: string
}

export function renderKnowledge(
  target: HTMLElement, { runId: version, label: versionLabel }: KnowledgeVersion, dialog: Dialog,
  openChat: (id: string, turn: number, gap: { current: () => boolean, refresh: () => void }) => void,
) {
  const search = node('input', 'search')
  search.type = 'search'
  search.placeholder = '搜索本版知识标题或关键词'
  search.setAttribute('aria-label', '搜索本版知识')
  const tabs = node('nav', 'tabs')
  tabs.setAttribute('aria-label', '知识分类')
  const content = node('div')
  const wrap = node('div', 'wrap knowledge-reader', node('h1', '', '知识页面'), search, tabs, content)
  target.replaceChildren(wrap)
  const preview = pagePreview(wrap, target, versionLabel)
  const pager = new Pager('条')
  let directory: PageLink[] = []
  let category = ''
  let revision = 0
  let debounce: number | undefined
  const history: { nodes: Node[], scroll: number, focus?: HTMLElement }[] = []

  const back = (home: boolean) => {
    const screen = home ? history.shift() : history.pop()
    if (!screen) return
    if (home) history.length = 0
    ++revision
    preview.hide()
    content.replaceChildren(...screen.nodes)
    target.scrollTop = screen.scroll
    screen.focus?.focus({ preventScroll: true })
  }

  const openPage = (id: string, anchor?: string) => {
    window.clearTimeout(debounce)
    const focus = document.activeElement
    history.push({ nodes: Array.from(content.childNodes), scroll: target.scrollTop,
      ...(focus instanceof HTMLElement && content.contains(focus) ? { focus } : {}) })
    void showPage(id, anchor)
  }

  const pageControl = (link: PageLink, label = pageLinkLabel(link.title)) => {
    const control = button(label, () => openPage(link.page_id), 'chip knowledge-related-link')
    control.setAttribute('aria-label', link.title)
    preview.bind(control, link)
    return control
  }

  const cite = (citation: string) => dialog.show('引用详情', evidenceReader(version, citation))

  const references = (page: Page, issue = false): Reference => {
    const pagesById = new Map(page.links.map(link => [link.page_id, link]))
    return {
      pattern: issue
        ? /\[\[[^\[\]\n]+\]\](?: \[定位事实\]\(\.\.\/(?:wiki\/)?(?:entities|relations|metrics|open_questions)\/[a-zA-Z0-9_-]+\.md#fact-[a-f0-9]{32}\))?|\[[^\[\]\n]+\]/g
        : /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
      resolve: marker => {
        if (marker.startsWith('[[')) {
          // 路径只用于识别事实定位标记，跳转使用当前详情登记的同版目标编号。
          try {
            const end = marker.indexOf(']]')
            const link = pagesById.get(decodeURIComponent(marker.slice(2, end)))
            if (!link) return null
            const anchor = issue ? /#(fact-[a-f0-9]{32})\)$/.exec(marker)?.[1] : undefined
            const short = pageLinkLabel(link.title)
            const caption = page.page.category === '知识索引' || short.length <= 30 ? short : `${short.slice(0, 29)}…`
            const label = anchor ? `${caption} · 定位事实` : caption
            return { label, title: `查看${link.title}${anchor ? '并定位事实' : ''}`, pageLink: true,
              preview: control => preview.bind(control, link), open: () => openPage(link.page_id, anchor) }
          } catch {
            return null
          }
        }
        const raw = marker.slice(1, -1)
        const index = /^[1-9]\d*$/.test(raw) ? Number(raw) - 1 : page.citations.indexOf(raw)
        const citation = page.citations[index]
        const label = issue ? `核对原文 [${index + 1}]` : marker
        return citation ? { label, title: `查看引用 ${marker}`, open: () => cite(citation) } : null
      },
    }
  }

  const detailGroup = (label: string, ...children: HTMLElement[]) => node('details', 'knowledge-extra',
    node('summary', '', label), node('div', 'related', ...children))

  const showPage = async (id: string, anchor?: string) => {
    const request = ++revision
    preview.hide()
    const actions = node('div', 'knowledge-actions',
      button(category === '待解决问题' ? '← 返回构建发现' : '← 返回目录', () => back(true), 'link'))
    if (history.length > 1) actions.append(button('返回上一页', () => back(false), 'link'))
    content.replaceChildren(actions, loading('正在读取知识页面…'))
    target.scrollTop = 0
    try {
      const page = await api.page(version, id)
      if (page.page.page_id !== id) throw new Error('收到的页面与当前知识条目不一致。')
      if (request !== revision) return
      const index = page.page.category === '知识索引'
      const body = markdown(page.markdown, references(page, page.page.category === '构建疑问'), true)
      const first = body.firstElementChild
      const title = first?.tagName === 'H1' && first.textContent === page.page.title ? first : node('h1', '', page.page.title)
      if (index) separateIndexLinks(body)
      const sections = foldKnowledgeSections(body, index)
      if (sections.length) {
        const toggle = button('全部收起', () => {
          const open = sections.every(section => !section.open)
          for (const section of sections) section.open = open
          update()
        }, 'chip')
        const update = () => { toggle.textContent = sections.some(section => section.open) ? '全部收起' : '全部展开' }
        for (const section of sections) section.addEventListener('toggle', update)
        update()
        actions.append(toggle)
      }
      const description = pageDescription(page.page)
      const aliases = page.aliases ?? []
      const pageInfo = node('details', 'knowledge-page-info', node('summary', '', '页面信息'),
        node('div', '', node('div', '', `页面编号 · ${id}`),
          aliases.length > 0 && node('div', '', `别名 · ${aliases.join('、')}`)))
      pageInfo.name = 'knowledge-page-meta'
      const meta = node('div', 'knowledge-meta', node('small', '', `${page.page.category} · ${versionLabel}`),
        pageInfo)
      const backlinks = page.backlinks
      const splits = page.split_pages ?? []
      const observation = [backlinks && `引用此页 · ${backlinks.length}`, splits.length && '拆分记录'].filter(Boolean).join(' / ')
      if (observation) {
        const trace = node('details', 'knowledge-observation', node('summary', '', observation),
          splits.length > 0 && node('section', '', node('strong', '', '拆分记录'),
            node('div', 'related', ...splits.map(link => pageControl(link)))),
          backlinks && node('section', '', node('strong', '', '引用此页的知识页面'),
            backlinks.length ? node('div', 'related', ...backlinks.map(link => pageControl(link)))
              : node('p', 'muted', '暂无反向引用。')))
        trace.name = pageInfo.name
        meta.append(trace)
      }
      const article = node('article', 'panel knowledge-article', title,
        description && node('p', 'knowledge-description', description), meta, body)
      if (!index && page.links.length) article.append(detailGroup('关联页面', ...page.links.map(link => pageControl(link))))
      if (page.citations.length) article.append(detailGroup('来源', ...page.citations.map((citation, position) =>
        button(`引用 ${position + 1}`, () => cite(citation), 'chip'))))
      content.replaceChildren(actions, article)
      if (anchor) {
        const fact = body.querySelector<HTMLElement>(`[data-fact="${anchor}"]`)
        if (fact) {
          const section = fact.closest('details')
          if (section) section.open = true
          fact.classList.add('fact-located')
          fact.scrollIntoView({ block: 'center' })
        } else article.prepend(node('p', 'notice', '当前知识页没有登记的事实位置。'))
      }
    } catch (error) {
      if (request === revision) content.replaceChildren(actions, problem(error, () => void showPage(id, anchor)))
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
  const issueGroup = (entry: PageLink, initiallyOpen: boolean) => {
    const body = node('div', 'gap-row')
    const group = node('details', '', node('summary', '', entry.title), body)
    const load = async () => {
      body.replaceChildren(loading('正在读取构建疑问…'))
      try {
        const page = await api.page(version, entry.page_id)
        if (page.page.page_id !== entry.page_id) throw new Error('收到的疑问页与当前知识条目不一致。')
        const format = references(page, true)
        body.replaceChildren(...groupBuildIssues(page.markdown).map(({ label, items }) => {
          const status = node('details', 'knowledge-issue-status', node('summary', '', `${label} · ${items.length}`),
            ...items.map(item => markdown(item, format, true)))
          status.open = label !== '已解决'
          return status
        }))
      } catch (error) {
        body.replaceChildren(problem(error, () => void load()))
      }
    }
    group.addEventListener('toggle', () => {
      if (group.open && !body.hasChildNodes()) void load()
    })
    group.open = initiallyOpen
    return group
  }

  const showGaps = async () => {
    category = '待解决问题'
    search.value = ''
    window.clearTimeout(debounce)
    history.length = 0
    preview.hide()
    drawTabs()
    const request = ++revision
    content.replaceChildren(loading())
    target.scrollTop = 0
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
      const findings = node('section', 'panel knowledge-issues', node('h2', '', '构建发现'),
        ...issues.map((entry, index) => issueGroup(entry, index === 0)))
      if (pending.length) {
        const summary = node('details', 'knowledge-extra', node('summary', '', '构建摘要'),
          ...pending.map(gap => node('p', '', gap.message)))
        summary.open = !issues.length
        findings.append(summary)
      } else if (!issues.length) findings.append(node('p', 'muted', '暂无记录。'))
      content.replaceChildren(gapList('会话发现', chatGaps), findings)
    } catch (error) {
      if (request === revision) content.replaceChildren(problem(error, () => void showGaps()))
    }
  }

  const categoryOrder = ['知识规范', '知识索引', '阅读指南', '风险清单', '实体', '关系', '指标', '构建疑问']

  function drawTabs() {
    const seen = new Set(directory.map(page => page.category))
    seen.delete('待解决问题')
    for (const name of categoryOrder) seen.delete(name)
    const categories = [...categoryOrder, ...seen]
    const selected = search.value.trim() ? '' : category
    tabs.replaceChildren(...categories.map(name => pressed(button(name, () => {
      category = name
      search.value = ''
      window.clearTimeout(debounce)
      pager.reset()
      void showDirectory()
    }, selected === name ? 'current' : ''), selected === name)),
    pressed(button('待解决问题', () => void showGaps(), category === '待解决问题' ? 'current' : ''),
      category === '待解决问题'))
  }

  async function showDirectory() {
    const request = ++revision
    history.length = 0
    preview.hide()
    const query = search.value.trim()
    content.replaceChildren(loading(query ? '正在搜索…' : '正在读取目录…'))
    target.scrollTop = 0
    try {
      const results = query ? await api.pages(version, query) : directory
      if (request !== revision) return
      const pages = query ? results : results.filter(page => !category || page.category === category)
      drawTabs()
      const draw = () => {
        preview.hide()
        const rows = pager.slice(pages).map(page => {
          const row = button('', () => openPage(page.page_id), 'line page-row')
          const description = pageDescription(page)
          const highlight = (value: string) => {
            const index = query ? value.toLowerCase().indexOf(query.toLowerCase()) : -1
            return index < 0 ? [value] : [value.slice(0, index), node('mark', '', value.slice(index, index + query.length)),
              value.slice(index + query.length)]
          }
          const title = node('strong', 'page-row-title', ...highlight(page.title))
          title.title = page.title
          const queryLabel = query.toLowerCase()
          const snippet = query && page.snippet && !page.title.toLowerCase().includes(queryLabel)
            && !description?.toLowerCase().includes(queryLabel) && page.snippet
          row.append(icon('knowledge'), node('span', 'page-row-text', title,
            description && node('small', 'page-row-description', ...highlight(description)),
            snippet && node('small', 'page-row-snippet', ...highlight(snippet))),
          node('small', 'line-end', page.category), '›')
          if (page.title.length > 40 || (description?.length ?? 0) > 85) preview.bind(row, page)
          return row
        })
        content.replaceChildren(...(rows.length ? [pager.controls(pages.length, draw), ...rows, pager.controls(pages.length, draw, true)]
          : [node('div', 'panel muted', query ? '没有匹配的知识页面。' : '暂无知识页面。')]))
      }
      draw()
    } catch (error) {
      if (request === revision) content.replaceChildren(problem(error, () => void showDirectory()))
    }
  }

  const start = async () => {
    content.replaceChildren(loading())
    search.disabled = true
    try {
      directory = await api.pages(version)
      category = directory.find(page => page.category === '知识索引')?.category
        ?? directory.find(page => page.category !== '待解决问题')?.category ?? ''
      search.disabled = false
      void showDirectory()
    } catch (error) {
      content.replaceChildren(problem(error, () => void start()))
    }
  }
  search.addEventListener('input', () => {
    window.clearTimeout(debounce)
    revision += 1
    pager.reset()
    preview.hide()
    if (category === '待解决问题') category = directory.find(page => page.category !== '待解决问题')?.category ?? ''
    debounce = window.setTimeout(() => void showDirectory(), 240)
  })
  void start()
}
