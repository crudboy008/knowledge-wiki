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
  './api/client': client, './dom': dom, './markdown': markdown,
}))

class Element extends EventTarget {
  children = []
  dataset = {}
  offsetTop = 0
  value = ''

  constructor(tag) { super(); this.tag = tag }
  append(...children) { this.children.push(...children) }
  replaceChildren(...children) { this.children = children }
  setAttribute() {}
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

test('引证按钮只能来自字面标记，实体和转义解码后的相同文字保持纯文本', async context => {
  const { markdown: render } = await import(moduleUrl('../src/markdown.ts', {
    'dompurify': scriptUrl('export default { sanitize: html => html }'),
    'marked': import.meta.resolve('marked'),
    './dom': dom,
  }))
  // 模拟单段净化结果中的实体解码，Markdown 分词及引用按钮由正式代码执行。
  const globals = {
    NodeFilter: { SHOW_TEXT: 4 },
    document: {
      createElement: tag => new Element(tag),
      createDocumentFragment: () => new Element('fragment'),
      createTreeWalker(block) {
        const data = block.children[0].trim().replace(/^<p>|<\/p>$/g, '')
          .replaceAll('&#91;', '[').replaceAll('&#93;', ']')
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

test('同版知识页按各自证据编号定位同一资料的不同中英文行段，兼容旧版直接引用', async context => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'document', { configurable: true, value: {
    createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag),
  } })
  context.after(() => {
    if (original) Object.defineProperty(globalThis, 'document', original)
    else delete globalThis.document
  })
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
  renderKnowledge(target, version, { show: (_title, body) => { reader = body } }, () => {})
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
