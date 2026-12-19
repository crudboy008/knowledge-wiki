import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

const scriptUrl = script => `data:text/javascript;base64,${Buffer.from(script).toString('base64')}`
function moduleUrl(path, imports = {}) {
  let script = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
  for (const [from, to] of Object.entries(imports)) script = script.replaceAll(`'${from}'`, JSON.stringify(to))
  return scriptUrl(script)
}

const client = moduleUrl('../src/api/client.ts')
const dom = moduleUrl('../src/dom.ts', { './api/client': client })
// 复用正式页面传给 Markdown 渲染器的引用规则，浏览器用例另验 Markdown 排版和净化。
const markdown = scriptUrl(`import { button, node } from ${JSON.stringify(dom)}
export function markdown(text, references) {
  return node('div', 'markdown', ...Array.from(text.matchAll(references.pattern), ([marker]) => {
    const reference = references.resolve(marker)
    return reference ? button(reference.label, reference.open, 'inline-reference') : marker
  }))
}`)
const { api } = await import(client)
const { renderKnowledge } = await import(moduleUrl('../src/reading.ts', {
  './api/client': client, './dom': dom, './markdown': markdown, './pager': moduleUrl('../src/pager.ts'),
  './knowledge-reading': moduleUrl('../src/knowledge-reading.ts', { './dom': dom }),
}))

class Element extends EventTarget {
  children = []
  dataset = {}
  offsetTop = 0
  value = ''

  constructor(tag) { super(); this.tag = tag }
  append(...children) { this.children.push(...children) }
  prepend(...children) { this.children.unshift(...children) }
  replaceChildren(...children) { this.children = children }
  hasChildNodes() { return this.children.length > 0 }
  setAttribute() {}
  get childNodes() { return this.children }
  get firstElementChild() { return this.children.find(child => child instanceof Element) }
  get tagName() { return this.tag.toUpperCase() }
  get scrollTop() { return this.scroll ?? 0 }
  set scrollTop(value) { this.scroll = value }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join('') }
  get descendants() { return this.children.flatMap(child => child instanceof Element ? [child, ...child.descendants] : []) }
  querySelector(selector) {
    assert.equal(selector, '[data-locator]')
    return this.descendants.find(child => child.dataset.locator)
  }
}

const settle = () => new Promise(resolve => setImmediate(resolve))
function click(root, label, className) {
  const control = root.descendants.find(child => child.tag === 'button' && child.textContent === label
    && (!className || child.className.includes(className)))
  assert.ok(control, `找不到可点击的 ${label}`)
  control.dispatchEvent(new Event('click'))
}

async function markdownFixture(context) {
  const { markdown: render } = await import(moduleUrl('../src/markdown.ts', {
    'dompurify': scriptUrl('export default { sanitize: html => html }'),
    'marked': import.meta.resolve('marked'),
    './dom': dom,
  }))
  // 模拟单块内容的净化结果，Markdown 分词及引用按钮由正式代码执行。
  const rendered = []
  const globals = {
    NodeFilter: { SHOW_TEXT: 4 },
    document: {
      createElement: tag => new Element(tag),
      createDocumentFragment: () => new Element('fragment'),
      createTreeWalker(block) {
        const html = block.children[0].trim()
        rendered.push(html)
        const data = (/<li>([^\n]*)<\/li>/.exec(html)?.[1] ?? html.replace(/^<(?:p|h[1-6])>|<\/(?:p|h[1-6])>$/g, ''))
          .replaceAll(/<\/?strong>/g, '')
          .replaceAll('&#91;', '[').replaceAll('&#93;', ']').replaceAll('&lt;', '<')
          .replaceAll('&gt;', '>').replaceAll('&quot;', '"').replaceAll('&amp;', '&')
        const entry = { data, replaceWith: parts => block.replaceChildren(...parts.children) }
        const nodes = [entry]
        block.replaceChildren(data)
        return { nextNode: () => nodes.shift() }
      },
    },
  }
  for (const [name, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    context.after(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  return { render, rendered }
}

test('引证按钮只能来自字面标记，实体和转义解码后的相同文字保持纯文本', async context => {
  const { render } = await markdownFixture(context)
  const opened = []
  const block = render(String.raw`实体&#91;1&#93;，转义\[1\]，正文引证[1]。`, {
    pattern: /\[\d+\]/g,
    resolve: label => ({ label, title: label, open: () => opened.push(label) }),
  })
  assert.equal(block.textContent, '实体[1]，转义[1]，正文引证[1]。')
  assert.equal(block.children[0], '实体[1]，转义[1]，正文引证')
  assert.deepEqual(block.descendants.map(element => element.textContent), ['[1]'])
  click(block, '[1]', 'inline-reference')
  assert.deepEqual(opened, ['[1]'])
})

test('知识页事实按原文显示字面字符和网址，只允许原始引证和登记的页面链接', async context => {
  const { render, rendered } = await markdownFixture(context)
  const opened = []
  const labels = new Map([['[1]', '[1]'], ['[related]', '[related]'], ['[[related]]', '关联页']])
  const references = {
    pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
    resolve: marker => labels.has(marker)
      ? { label: labels.get(marker), title: marker, open: () => opened.push(marker) } : null,
  }
  const fact = '金额<100万元 [注：不含上限] `编号` ' + String.raw`说明\*`
  const url = 'https://example.invalid/a?[1]'
  const literalMarkers = String.raw`\[1] \[\[related\]\] \[[related]] &#91;1&#93; [[未登记]]`
  const unsafeMarkup = '<img src="https://example.invalid/a.png">'
  const source = '[来源：合成材料 | 截至：2024-05]'
  const block = render(`- **既有排版** ${fact} **${url}** ${literalMarkers} ${unsafeMarkup} [1] [[related]] ${source}`,
    references, true)
  assert.equal(block.textContent, `既有排版 ${fact} ${url} ${literalMarkers} ${unsafeMarkup} [1] 关联页 ${source}`)
  assert.match(rendered[0], /^<ul>\n<li>/)
  assert.match(rendered[0], /<strong>既有排版<\/strong>/)
  assert.equal(rendered[0].match(/<strong>/g).length, 2)
  assert.doesNotMatch(rendered[0], /<(?:a|img|code)\b/)
  assert.deepEqual(block.descendants.map(element => element.textContent), ['[1]', '关联页'])
  click(block, '[1]', 'inline-reference')
  click(block, '关联页', 'inline-reference')
  assert.deepEqual(opened, ['[1]', '[[related]]'])

  render('- **既有排版** [1]', references, true)
  render('- `问答排版` [1]', references)
  assert.match(rendered[1], /<strong>既有排版<\/strong>/)
  assert.match(rendered[2], /<code>问答排版<\/code>/)
})

test('知识页标题和无引证导航保留字面文字、正常排版和已登记入口', async context => {
  const { render, rendered } = await markdownFixture(context)
  const opened = []
  const references = {
    pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
    resolve: marker => marker === '[[target]]'
      ? { label: '查看目录', title: '查看目录', open: () => opened.push(marker) } : null,
  }
  const literal = '`编号` ' + String.raw`路径\* \[[target]]`
  const url = 'https://example.invalid/a?`[[target]]'

  const heading = render(`## **主题** ${literal} ${url}`, references, true)
  assert.equal(heading.textContent, `主题 ${literal} ${url}`)
  assert.match(rendered[0], /^<h2><strong>主题<\/strong> /)
  assert.deepEqual(heading.descendants, [])

  const navigation = render(`- **入口** ${literal} ${url} [[target]]`, references, true)
  assert.equal(navigation.textContent, `入口 ${literal} ${url} 查看目录`)
  assert.match(rendered[1], /^<ul>\n<li><strong>入口<\/strong> /)
  assert.doesNotMatch(rendered.join('\n'), /<(?:a|code)\b/)
  assert.deepEqual(navigation.descendants.map(element => element.textContent), ['查看目录'])
  click(navigation, '查看目录', 'inline-reference')
  assert.deepEqual(opened, ['[[target]]'])
})

test('知识页网址后的中文句读将正文入口与网址内的伪标记分开', async context => {
  const { render, rendered } = await markdownFixture(context)
  const citation = '[d0001-c0001]'
  const link = '[[related]]'
  const opened = []
  const references = {
    pattern: /\[\[[^\[\]\n]+\]\]|\[[^\[\]\n]+\]/g,
    resolve: marker => marker === citation || marker === link
      ? { label: marker, title: marker, open: () => opened.push(marker) } : null,
  }
  const url = 'https://example.invalid/资料'
  const parameter = `${url}?cite=样例。${citation}&page=${link}`
  const fragment = `${url}#样例。${link}`
  const path = `${url}/${citation}`
  const escaped = String.raw`\[d0001-c0001]`
  for (const raw of [`\\${parameter}`, `\\[[${citation}`]) {
    const literal = render(`- 地址 ${raw}`, references, true)
    assert.equal(literal.textContent, `地址 ${raw}`)
    assert.equal(literal.descendants.length, 0)
  }
  const old = render(`---\nurl_markers: legacy\n---\n- 网址 ${url}。${citation}。${link} 事实 ${citation}`, references, true)
  assert.ok(old.textContent.includes(`${url}。${citation}。${link}`))
  assert.deepEqual(old.descendants.map(element => element.textContent), [citation])
  for (const punctuation of '。！？；，、') {
    const text = `地址 ${path}、${parameter}。 ${fragment} ${url}。${escaped}。${url}${punctuation}${citation}。`
    const fact = render(`- ${text}`, references, true)
    assert.equal(fact.textContent, text)
    assert.deepEqual(fact.descendants.map(element => element.textContent), [citation], punctuation)
  }

  const fact = render(`- 地址 ${parameter}。 ${citation}`, references, true)
  assert.equal(fact.textContent, `地址 ${parameter}。 ${citation}`)
  assert.deepEqual(fact.descendants.map(element => element.textContent), [citation])
  click(fact, citation, 'inline-reference')

  const heading = render(`## 导航 ${url}。${link}`, references, true)
  assert.equal(heading.textContent, `导航 ${url}。${link}`)
  assert.deepEqual(heading.descendants.map(element => element.textContent), [link])
  click(heading, link, 'inline-reference')
  assert.deepEqual(opened, [citation, link])
  assert.doesNotMatch(rendered.join('\n'), /<a\b/)
})

function readingDom(context) {
  const globals = {
    document: { createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag) },
    window: { clearTimeout }, HTMLElement: Element, MutationObserver: class {},
  }
  for (const [name, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    context.after(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
}

test('同版知识页按各自证据编号定位同一资料的不同中英文行段，兼容旧版直接引用', async context => {
  readingDom(context)
  const version = 'selected-version'
  const doc = { doc_id: 'document', name: '合成条款资料', has_original: true }
  const main = { page_id: 'main', title: '条款事实', category: '交易条款' }
  const related = { ...main, page_id: 'related%25', title: '原始条款' }
  const directoryOnly = { ...main, page_id: 'directory-only', title: '其它条款' }
  const source = {
    page: main, links: [related], citations: ['earlier', 'amended'],
    markdown: '## 原条款\n旧条款生效。[1]\n## 修订条款\n修订内容生效。[2] 见 [[related%2525]]。另有 [[directory-only]]。',
  }
  const history = { page: related, links: [], citations: ['earlier'], markdown: '旧条款生效。[earlier]' }
  const route = context.mock.method(api, 'page', async (run, page) => {
    assert.equal(run, version)
    assert.ok(page === main.page_id || page === related.page_id)
    return page === main.page_id ? source : history
  })
  context.mock.method(api, 'pages', async () => [main, related, directoryOnly])
  context.mock.method(api, 'run', async () => ({ run: { run_id: version }, documents: [doc] }))
  const texts = {
    zh: ['旧条款生效。', '合同日期。', '修订内容生效。', '交割条件已更新。'],
    en: ['Deal terms.', 'Earlier agreement.', 'Effective date.', 'Amended terms.', 'Applies to the new deal.'],
  }
  const text = context.mock.method(api, 'text', async (_version, doc_id, lang) => ({ doc_id, lang, lines: texts[lang] }))
  const citations = {
    earlier: { doc_id: doc.doc_id, zh: { start: 1, end: 1, excerpt: texts.zh[0] },
      original: { start: 2, end: 2, excerpt: texts.en[1] } },
    amended: { doc_id: doc.doc_id, zh: { start: 3, end: 4, excerpt: texts.zh.slice(2).join('\n') },
      original: { start: 4, end: 5, excerpt: texts.en.slice(3).join('\n') } },
  }
  const citation = context.mock.method(api, 'citation', async (_version, cid) => ({ cid, ...citations[cid] }))
  const target = new Element('main')
  let reader
  renderKnowledge(target, { runId: version, label: '合成知识库 V2' }, { show: (_title, body) => { reader = body } }, () => {})
  await settle()
  click(target, '条款事实交易条款›')
  await settle()
  assert.match(target.textContent, /\[\[directory-only\]\]/)
  const highlighted = () => reader.descendants.filter(child => child.className === 'located').map(child => child.textContent)
  for (const [marker, cid] of [['[1]', 'earlier'], ['[2]', 'amended']]) {
    click(target, marker)
    await settle()
    assert.deepEqual(citation.mock.calls.at(-1).arguments, [version, cid])
    assert.deepEqual(text.mock.calls.at(-1).arguments, [version, doc.doc_id, 'zh'])
    const { zh, original } = citations[cid]
    assert.match(reader.textContent, new RegExp(`第 ${zh.start}–${zh.end} 行`))
    assert.deepEqual(highlighted(), texts.zh.slice(zh.start - 1, zh.end))
    click(reader, '查看英文正文')
    await settle()
    assert.deepEqual(text.mock.calls.at(-1).arguments, [version, doc.doc_id, 'en'])
    assert.match(reader.textContent, new RegExp(`第 ${original.start}–${original.end} 行`))
    assert.deepEqual(highlighted(), texts.en.slice(original.start - 1, original.end))
  }
  click(target, '原始条款', 'inline-reference')
  await settle()
  assert.deepEqual(route.mock.calls.map(call => call.arguments), [[version, main.page_id], [version, related.page_id]])
  click(target, '[earlier]')
  await settle()
  assert.deepEqual(citation.mock.calls.at(-1).arguments, [version, 'earlier'])
  assert.deepEqual(highlighted(), [texts.zh[0]])
})

test('构建疑问使用同版登记页定位历史事实，兼容两种相对路径格式', async context => {
  readingDom(context)
  const version = 'selected-version'
  const issues = { page_id: 'questions-d0001', title: '制度疑问', category: '构建疑问' }
  const rule = { page_id: 'rule', title: '现行条款', category: '实体' }
  const earlier = { ...rule, page_id: 'earlier', title: '历史条款' }
  const unregistered = { ...rule, page_id: 'unregistered', title: '目录条款' }
  const anchor = 'fact-01234567012345670123456701234567'
  const missing = 'fact-11234567012345670123456701234567'
  const markdown = [
    '## 已查清例外',
    '- 已解决：已有依据。',
    `- 处置依据定位：[[rule]] [定位事实](../entities/rule.md#${anchor})`,
    `- 处置依据定位：[[earlier]] [定位事实](../wiki/entities/earlier.md#${missing})`,
    `- 未登记目标：[[unregistered]] [定位事实](../entities/unregistered.md#${anchor})`,
    `- 未知目录：[[rule]] [定位事实](../documents/rule.md#${anchor})`,
    `- 越级路径：[[rule]] [定位事实](../../entities/rule.md#${anchor})`,
    `- 外部地址：[[rule]] [定位事实](https://example.invalid/entities/rule.md#${anchor})`,
    '- 非法锚点：[[rule]] [定位事实](../entities/rule.md#fact-1234)',
    `- 缺少双括号： [定位事实](../entities/rule.md#${anchor})`,
  ].join('\n')
  context.mock.method(api, 'pages', async () => [issues, rule, earlier, unregistered])
  context.mock.method(api, 'gaps', async () => [])
  context.mock.method(api, 'chats', async () => [])
  const route = context.mock.method(api, 'page', async (run, page) => {
    assert.equal(run, version)
    if (page === issues.page_id) return { page: issues, links: [rule, earlier], citations: [], markdown }
    assert.ok(page === rule.page_id || page === earlier.page_id)
    return { page: page === rule.page_id ? rule : earlier, links: [], citations: [], markdown: '' }
  })
  const located = []
  const findFact = context.mock.method(Element.prototype, 'querySelector', selector => selector === `[data-fact="${anchor}"]`
    ? { closest: () => null, classList: { add: name => located.push(name) }, scrollIntoView() {} }
    : null)
  const target = new Element('main')
  renderKnowledge(target, { runId: version, label: '合成知识库 V2' }, {}, () => {})
  await settle()
  click(target, '待解决问题')
  await settle()
  const group = target.descendants.find(child => child.tag === 'details' && child.textContent === issues.title)
  assert.ok(group)
  group.dispatchEvent(new Event('toggle'))
  await settle()

  const labels = target.descendants.filter(child => child.className === 'inline-reference').map(child => child.textContent)
  assert.deepEqual(labels.filter(label => label.includes('定位事实')), ['现行条款 · 定位事实', '历史条款 · 定位事实'])
  assert.ok(!labels.includes('目录条款'))
  click(target, '现行条款 · 定位事实', 'inline-reference')
  await settle()
  assert.deepEqual(findFact.mock.calls.at(-1).arguments, [`[data-fact="${anchor}"]`])
  assert.deepEqual(located, ['fact-located'])
  click(target, '← 返回构建发现')
  click(target, '历史条款 · 定位事实', 'inline-reference')
  await settle()
  assert.deepEqual(findFact.mock.calls.at(-1).arguments, [`[data-fact="${missing}"]`])
  assert.match(target.textContent, /当前知识页没有登记的事实位置。/)
  assert.deepEqual(route.mock.calls.map(call => call.arguments), [[version, issues.page_id], [version, rule.page_id], [version, earlier.page_id]])
})
