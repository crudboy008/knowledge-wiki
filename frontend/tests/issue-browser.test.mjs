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
const knowledgeReading = moduleUrl('../src/knowledge-reading.ts', { './dom': dom })
const issueBrowser = await import(moduleUrl('../src/issue-browser.ts', {
  './issue-browser.css': scriptUrl('export {}'),
  './dom': dom,
  './knowledge-reading': knowledgeReading,
}))
const { createKnowledgePageIndex } = await import(knowledgeReading)

class MockElement extends EventTarget {
  children = []
  dataset = {}
  attrs = new Map()
  _open = false
  className = ''
  type = ''
  title = ''

  constructor(tag) {
    super()
    this.tag = tag
  }

  get tagName() { return this.tag.toUpperCase() }
  get childNodes() { return this.children }
  get open() { return this._open }
  set open(val) {
    const next = Boolean(val)
    const changed = next !== this._open
    this._open = next
    if (changed && this.tagName === 'DETAILS') this.dispatchEvent(new Event('toggle'))
  }
  append(...items) {
    for (const item of items) {
      if (item === false || item === null || item === undefined) continue
      this.children.push(item)
    }
  }
  replaceChildren(...items) {
    this.children = []
    this.append(...items)
  }
  setAttribute(k, v) {
    const s = String(v)
    this.attrs.set(k, s)
    if (k === 'class') this.className = s
  }
  getAttribute(k) {
    return this.attrs.get(k) ?? null
  }
  get textContent() {
    return this.children.map(c => (c instanceof MockElement ? c.textContent : String(c))).join('')
  }
  get descendants() {
    return this.children.flatMap(c => (c instanceof MockElement ? [c, ...c.descendants] : []))
  }
}

function withMockDom(context) {
  const prevDoc = globalThis.document
  const prevEl = globalThis.HTMLElement
  globalThis.document = {
    createElement: tag => new MockElement(tag),
    createElementNS: (_ns, tag) => new MockElement(tag),
  }
  globalThis.HTMLElement = MockElement
  context.after(() => {
    if (prevDoc === undefined) delete globalThis.document
    else globalThis.document = prevDoc
    if (prevEl === undefined) delete globalThis.HTMLElement
    else globalThis.HTMLElement = prevEl
  })
}

function findButton(root, matcher) {
  return root.descendants.find(el => el.tagName === 'BUTTON' && (
    typeof matcher === 'string' ? el.textContent.trim() === matcher : matcher(el.textContent.trim())
  ))
}

test('parseRunIssuesPayload 与 fetchRunIssues 保留 null 未知计数与 unknown 状态，不伪造 0 或已解决', async () => {
  const sample = {
    run_id: 'r-1',
    rounds: [{
      run_id: 'r-1',
      label: '首轮构建',
      candidate_count: null,
      selected_count: null,
      checked_count: null,
      items: [{
        issue_id: 'iss-1',
        doc_id: 'd0001',
        question: '是否存在特殊豁免？',
        status: 'weird_future_status',
        selected: true,
        reason: null,
        needed: null,
        page_id: null,
        anchor: null,
        citations: [],
      }],
    }],
    items: [{
      issue_id: 'iss-1',
      doc_id: 'd0001',
      question: '是否存在特殊豁免？',
      status: 'unknown',
      selected: true,
      reason: null,
      needed: null,
      page_id: null,
      anchor: null,
      citations: [],
    }],
    warnings: ['历史快照不完整'],
  }

  let requestedUrl = ''
  const parsed = await issueBrowser.fetchRunIssues('r-1', async url => {
    requestedUrl = String(url)
    return { ok: true, status: 200, json: async () => sample }
  })
  assert.equal(requestedUrl, '/api/v1/runs/r-1/issues')
  assert.equal(parsed.rounds[0].candidate_count, null)
  assert.equal(parsed.rounds[0].selected_count, null)
  assert.equal(parsed.rounds[0].checked_count, null)
  assert.equal(parsed.rounds[0].items[0].status, 'unknown')

  const allSum = issueBrowser.summarizeAllIssues(parsed.items)
  assert.equal(allSum.resolved, 0)
  assert.equal(allSum.pending, 0)
  assert.equal(allSum.unknown, 1)

  await assert.rejects(
    () => issueBrowser.fetchRunIssues('r-other', async () => ({ ok: true, status: 200, json: async () => sample })),
    /与当前知识库版本不一致/,
  )
})

test('文档名解析与文本清理中文化 [[链接]] 且不裸露技术编号', () => {
  const docNames = new Map([
    ['d0001', '20260401a1b2c3d4doc-个人贷款线上办理指南.pdf.md'],
    ['d0002', '个人贷款线上办理指南'],
    ['d0003', '消费券申领与核销指南'],
  ])
  const labels = issueBrowser.buildIssueDocLabelMap(['d0001', 'd0002', 'd0003', 'd0099'], docNames)
  assert.equal(labels.get('d0001'), '个人贷款线上办理指南（同名资料 1）')
  assert.equal(labels.get('d0002'), '个人贷款线上办理指南（同名资料 2）')
  assert.equal(labels.get('d0003'), '消费券申领与核销指南')
  assert.equal(labels.get('d0099'), '来源文档')
  for (const label of labels.values()) {
    assert.doesNotMatch(label, /\bd0\d+\b/i)
    assert.doesNotMatch(label, /20260401/)
  }

  const directoryIndex = createKnowledgePageIndex([
    { page_id: 'loan-progress', title: '贷款申请进度说明' },
  ])
  const cleaned = issueBrowser.sanitizeIssueText(
    '详见 [[loan-progress]]、[[missing-page-id]]，来源 d0003 及 [d0003-c0012] 与 fact-0123456789abcdef0123456789abcdef',
    directoryIndex,
    labels,
  )
  assert.ok(cleaned.includes('贷款申请进度说明'))
  assert.ok(cleaned.includes('相关知识页'))
  assert.ok(cleaned.includes('消费券申领与核销指南'))
  assert.doesNotMatch(cleaned, /\bd0003\b/)
  assert.doesNotMatch(cleaned, /d0003-c0012/)
  assert.doesNotMatch(cleaned, /fact-[a-f0-9]{8,}/)
  assert.doesNotMatch(cleaned, /\[\[missing-page-id\]\]/)
})

test('① 单轮已选中疑问：指标、筛选、展开详情、已验证跳转与未知计数', context => {
  withMockDom(context)
  const anchor = 'fact-0123456789abcdef0123456789abcdef'
  const directory = [
    { page_id: 'loan-page', title: '个人贷款申请进度', category: '实体', snippet: null },
    { page_id: 'questions-d0001', title: '个人贷款线上办理指南·疑问', category: '构建疑问', snippet: null },
  ]
  const directoryIndex = createKnowledgePageIndex(directory)
  const docNames = new Map([
    ['d0001', '个人贷款线上办理指南'],
    ['d0002', '消费券申领与核销指南'],
  ])
  const payload = issueBrowser.parseRunIssuesPayload({
    run_id: 'run-v1',
    rounds: [{
      run_id: 'run-v1',
      label: 'V1',
      candidate_count: 72,
      selected_count: 2,
      checked_count: 2,
      items: [
        {
          issue_id: 'q1',
          doc_id: 'd0001',
          question: '从哪里查看已提交的贷款申请？',
          status: 'resolved',
          selected: true,
          reason: '在「我的贷款」中打开「申请进度」即可查看，参考 [[loan-page]]。',
          needed: null,
          page_id: 'loan-page',
          anchor,
          citations: ['d0001-c0001'],
        },
        {
          issue_id: 'q2',
          doc_id: 'd0002',
          question: '订单部分退款后，已使用的消费券会退回吗？',
          status: 'unresolvable',
          selected: true,
          reason: '现有指南只说明了整单退款的处理方式。',
          needed: '部分退款时的消费券退还规则',
          page_id: 'non-existent-page',
          anchor: 'invalid-anchor',
          citations: [],
        },
      ],
    }],
    items: [
      {
        issue_id: 'q1',
        doc_id: 'd0001',
        question: '从哪里查看已提交的贷款申请？',
        status: 'resolved',
        selected: true,
        reason: '在「我的贷款」中打开「申请进度」即可查看。',
        needed: null,
        page_id: 'loan-page',
        anchor,
        citations: ['d0001-c0001'],
      },
      {
        issue_id: 'q2',
        doc_id: 'd0002',
        question: '订单部分退款后，已使用的消费券会退回吗？',
        status: 'unresolvable',
        selected: true,
        reason: '现有指南只说明了整单退款的处理方式。',
        needed: '部分退款时的消费券退还规则',
        page_id: null,
        anchor: null,
        citations: [],
      },
      {
        issue_id: 'q3',
        doc_id: 'd0001',
        question: '未入选问题示例',
        status: 'unselected',
        selected: false,
        reason: null,
        needed: null,
        page_id: null,
        anchor: null,
        citations: [],
      },
    ],
    warnings: [],
  }, 'run-v1')

  const openedPages = []
  const openedCitations = []
  let switchedToAll = 0

  const root = issueBrowser.renderSelectedIssuesView({
    payload,
    currentRunId: 'run-v1',
    versionLabel: '测试库 V1',
    directory,
    directoryIndex,
    docNames,
    historicalAccess: {
      publishedRunIds: new Set(['run-v1']),
      pagesByRunId: new Map([['run-v1', new Set(directory.map(d => d.page_id))]]),
      ensurePages: async () => new Set(directory.map(d => d.page_id)),
    },
    callbacks: {
      openPage: (...args) => openedPages.push(args),
      openCitations: (...args) => openedCitations.push(args),
      switchToAll: () => { switchedToAll += 1 },
      switchToSelected: () => {},
      openChatGap: () => {},
    },
  })

  const fullText = root.textContent
  assert.ok(fullText.includes('候选疑问72'))
  assert.ok(fullText.includes('本轮选中2'))
  assert.ok(fullText.includes('已查证2 / 2'))
  assert.ok(fullText.includes('个人贷款线上办理指南'))
  assert.ok(fullText.includes('消费券申领与核销指南'))
  assert.ok(fullText.includes('个人贷款申请进度'))
  assert.ok(fullText.includes('部分退款时的消费券退还规则'))
  assert.doesNotMatch(fullText, /\bd0001\b|\bd0002\b|q1|q2|run-v1|non-existent-page/)

  const pageBtn = findButton(root, text => text.includes('查看答案所在知识页'))
  assert.ok(pageBtn)
  pageBtn.dispatchEvent(new Event('click'))
  assert.deepEqual(openedPages, [['loan-page', anchor, 'run-v1', '测试库 V1']])

  // 未登记在目录中的 non-existent-page 绝不生成跳转按钮
  const relatedBtn = findButton(root, text => text.includes('查看相关知识页'))
  assert.equal(relatedBtn, undefined)

  const citeBtn = findButton(root, text => text.includes('查看原文依据'))
  assert.ok(citeBtn)
  citeBtn.dispatchEvent(new Event('click'))
  assert.deepEqual(openedCitations, [[['d0001-c0001'], 'run-v1']])

  // 状态筛选：切换到材料不足仅显示 q2
  const unresFilter = findButton(root, '材料不足 1')
  assert.ok(unresFilter)
  unresFilter.dispatchEvent(new Event('click'))
  assert.ok(root.textContent.includes('订单部分退款后，已使用的消费券会退回吗？'))
  assert.ok(!root.textContent.includes('从哪里查看已提交的贷款申请？'))

  const allLink = findButton(root, text => text.includes('查看全部 3 条疑问'))
  assert.ok(allLink)
  allLink.dispatchEvent(new Event('click'))
  assert.equal(switchedToAll, 1)
})

test('② 全部疑问：文档表、展开与本轮已选中标记、原文档疑问页访问、空会话发现彻底隐藏与错误处理', context => {
  withMockDom(context)
  const directory = [
    { page_id: 'questions-d0001', title: '个人贷款线上办理指南·疑问', category: '构建疑问', snippet: null },
    { page_id: 'loan-page', title: '个人贷款申请进度', category: '实体', snippet: null },
  ]
  const directoryIndex = createKnowledgePageIndex(directory)
  const docNames = new Map([
    ['d0001', '个人贷款线上办理指南'],
    ['d0002', '消费券申领与核销指南'],
  ])
  const payload = issueBrowser.parseRunIssuesPayload({
    run_id: 'run-v1',
    rounds: [{
      run_id: 'run-v1',
      label: 'V1',
      candidate_count: 10,
      selected_count: 2,
      checked_count: 2,
      items: [
        { issue_id: 'i1', doc_id: 'd0001', question: '已解决问题', status: 'resolved', selected: true, reason: '已查清', needed: null, page_id: 'loan-page', anchor: null, citations: [] },
        { issue_id: 'i2', doc_id: 'd0002', question: '材料不足问题', status: 'unresolvable', selected: true, reason: '缺细则', needed: '补细则', page_id: null, anchor: null, citations: [] },
      ],
    }],
    items: [
      { issue_id: 'i1', doc_id: 'd0001', question: '已解决问题', status: 'resolved', selected: true, reason: '已查清', needed: null, page_id: 'loan-page', anchor: null, citations: [] },
      { issue_id: 'i3', doc_id: 'd0001', question: '未入选问题', status: 'unselected', selected: false, reason: null, needed: null, page_id: null, anchor: null, citations: [] },
      { issue_id: 'i2', doc_id: 'd0002', question: '材料不足问题', status: 'unresolvable', selected: true, reason: '缺细则', needed: '补细则', page_id: null, anchor: null, citations: [] },
      { issue_id: 'i4', doc_id: 'd0002', question: '核查新增问题', status: 'added', selected: false, reason: '核查反证发现', needed: null, page_id: null, anchor: null, citations: [] },
    ],
    warnings: [],
  }, 'run-v1')

  const openedPages = []
  const openedChats = []
  const makeCallbacks = () => ({
    openPage: (...args) => openedPages.push(args),
    openCitations: () => {},
    switchToAll: () => {},
    switchToSelected: () => {},
    openChatGap: (cid, turn) => openedChats.push([cid, turn]),
  })
  const historicalAccess = {
    publishedRunIds: new Set(['run-v1']),
    pagesByRunId: new Map([['run-v1', new Set(directory.map(d => d.page_id))]]),
    ensurePages: async () => new Set(directory.map(d => d.page_id)),
  }

  // 1) chatGaps 为空时彻底隐藏“会话发现”（绝不显示“会话发现 0”）
  const emptyChatView = issueBrowser.renderAllIssuesView({
    payload,
    currentRunId: 'run-v1',
    versionLabel: '测试库 V1',
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    chatGaps: { status: 'ready', items: [] },
    callbacks: makeCallbacks(),
  })
  assert.ok(!emptyChatView.textContent.includes('会话发现'))
  assert.ok(emptyChatView.textContent.includes('共 2 份文档 · 4 条疑问'))
  assert.ok(!emptyChatView.textContent.includes('构建摘要'))

  // 展开第一份文档：看到逐条问题、“本轮已选中”标记和“查看原文档疑问页 ›”
  const docToggle = findButton(emptyChatView, text => text.includes('个人贷款线上办理指南'))
  assert.ok(docToggle)
  docToggle.dispatchEvent(new Event('click'))
  assert.ok(emptyChatView.textContent.includes('已解决问题'))
  assert.ok(emptyChatView.textContent.includes('未入选问题'))
  assert.ok(emptyChatView.textContent.includes('本轮已选中'))
  const origIssuePageBtn = findButton(emptyChatView, text => text.includes('查看原文档疑问页'))
  assert.ok(origIssuePageBtn)
  origIssuePageBtn.dispatchEvent(new Event('click'))
  assert.deepEqual(openedPages, [['questions-d0001']])

  // 状态过滤：核查新增 1
  const addedFilter = findButton(emptyChatView, '核查新增 1')
  assert.ok(addedFilter)
  addedFilter.dispatchEvent(new Event('click'))
  assert.ok(emptyChatView.textContent.includes('消费券申领与核销指南'))
  assert.ok(!emptyChatView.textContent.includes('个人贷款线上办理指南'))

  // 2) chatGaps 存在时显示“会话发现 N”并可点回原对话，且不重复计入构建疑问总数
  const withChatView = issueBrowser.renderAllIssuesView({
    payload,
    currentRunId: 'run-v1',
    versionLabel: '测试库 V1',
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    chatGaps: {
      status: 'ready',
      items: [{ message: '未说明跨境额度', chat_id: 'chat-9', turn_no: 3, chat_title: '跨境咨询' }],
    },
    callbacks: makeCallbacks(),
  })
  assert.ok(withChatView.textContent.includes('疑问总数4'))
  const chatTab = findButton(withChatView, '会话发现 1')
  assert.ok(chatTab)
  chatTab.dispatchEvent(new Event('click'))
  assert.ok(withChatView.textContent.includes('跨境咨询 · 未说明跨境额度'))
  const jumpChatBtn = findButton(withChatView, '返回原始问题 · 第 3 轮')
  assert.ok(jumpChatBtn)
  jumpChatBtn.dispatchEvent(new Event('click'))
  assert.deepEqual(openedChats, [['chat-9', 3]])

  // 3) chatGaps 失败时显示可重试错误且不影响构建表格展示
  let retried = 0
  const errChatView = issueBrowser.renderAllIssuesView({
    payload,
    currentRunId: 'run-v1',
    versionLabel: '测试库 V1',
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    chatGaps: { status: 'error', error: new Error('会话接口暂时不可用'), retry: () => { retried += 1 } },
    callbacks: makeCallbacks(),
  })
  assert.ok(errChatView.textContent.includes('会话接口暂时不可用'))
  assert.ok(errChatView.textContent.includes('个人贷款线上办理指南'))
  const retryBtn = findButton(errChatView, '重试')
  assert.ok(retryBtn)
  retryBtn.dispatchEvent(new Event('click'))
  assert.equal(retried, 1)
})

test('③ 多轮入选：按轮次分组且默认展开最新、区分累计与去重数、历史轮仅用可用已发布版本跳转、全部疑问展示历次入选', async context => {
  withMockDom(context)
  const directory = [
    { page_id: 'p-v2', title: '现行条款说明', category: '实体', snippet: null },
  ]
  const directoryIndex = createKnowledgePageIndex(directory)
  const docNames = new Map([['d0001', '业务操作手册']])

  const payload = issueBrowser.parseRunIssuesPayload({
    run_id: 'run-v2',
    rounds: [
      {
        run_id: 'raw-unpublished-task',
        label: '早期任务轮',
        candidate_count: null,
        selected_count: 1,
        checked_count: null,
        items: [{
          issue_id: 'iss-shared',
          doc_id: 'd0001',
          question: '跨轮复查问题',
          status: 'unresolvable',
          selected: true,
          reason: '早期轮材料不足',
          needed: '补齐历史审批表',
          page_id: 'p-raw',
          anchor: null,
          citations: ['d0001-c0001'],
        }],
      },
      {
        run_id: 'run-v1',
        label: '第一版已发布',
        candidate_count: 10,
        selected_count: 2,
        checked_count: 2,
        items: [
          {
            issue_id: 'iss-shared',
            doc_id: 'd0001',
            question: '跨轮复查问题',
            status: 'still_open',
            selected: true,
            reason: '仍需二次核对',
            needed: null,
            page_id: 'p-v1',
            anchor: null,
            citations: ['d0001-c0002'],
          },
          {
            issue_id: 'iss-old',
            doc_id: 'd0001',
            question: '首轮已解决问题',
            status: 'resolved',
            selected: true,
            reason: '首轮已查清',
            needed: null,
            page_id: 'p-v1',
            anchor: null,
            citations: ['d0001-c0003'],
          },
        ],
      },
      {
        run_id: 'run-v2',
        label: '第二版当前',
        candidate_count: 8,
        selected_count: 1,
        checked_count: 1,
        items: [{
          issue_id: 'iss-shared',
          doc_id: 'd0001',
          question: '跨轮复查问题',
          status: 'resolved',
          selected: true,
          reason: '本轮已最终查清',
          needed: null,
          page_id: 'p-v2',
          anchor: null,
          citations: ['d0001-c0009'],
        }],
      },
    ],
    items: [
      {
        issue_id: 'iss-shared',
        doc_id: 'd0001',
        question: '跨轮复查问题',
        status: 'resolved',
        selected: true,
        reason: '本轮已最终查清',
        needed: null,
        page_id: 'p-v2',
        anchor: null,
        citations: ['d0001-c0009'],
      },
      {
        issue_id: 'iss-old',
        doc_id: 'd0001',
        question: '首轮已解决问题',
        status: 'resolved',
        selected: false,
        reason: '首轮已查清',
        needed: null,
        page_id: null,
        anchor: null,
        citations: [],
      },
    ],
    warnings: [],
  }, 'run-v2')

  const ensuredRuns = []
  const openedPages = []
  const pagesByRunId = new Map([['run-v2', new Set(['p-v2'])]])
  const historicalAccess = {
    publishedRunIds: new Set(['run-v1', 'run-v2']), // raw-unpublished-task 不在已发布集合中！
    pagesByRunId,
    ensurePages: async runId => {
      ensuredRuns.push(runId)
      if (runId === 'run-v1') {
        const set = new Set(['p-v1'])
        pagesByRunId.set('run-v1', set)
        return set
      }
      return null
    },
  }

  const selectedView = issueBrowser.renderSelectedIssuesView({
    payload,
    currentRunId: 'run-v2',
    versionLabel: '业务库 V2',
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    callbacks: {
      openPage: (...args) => openedPages.push(args),
      openCitations: () => {},
      switchToAll: () => {},
      switchToSelected: () => {},
      openChatGap: () => {},
    },
  })

  // 区分累计入选次数(1+2+1=4)与去重后实际疑问数(2)
  assert.ok(selectedView.textContent.includes('累计入选次数4 次'))
  assert.ok(selectedView.textContent.includes('实际入选疑问数（去重）2 条'))

  const roundGroups = selectedView.descendants.filter(el => el.className === 'ib-round-group')
  assert.equal(roundGroups.length, 3)
  // 倒序排列：最新轮次在最前且默认展开，历史轮次默认收起
  assert.equal(roundGroups[0].open, true)
  assert.ok(roundGroups[0].textContent.includes('第二版当前'))
  assert.equal(roundGroups[1].open, false)
  assert.ok(roundGroups[1].textContent.includes('第一版已发布'))
  assert.equal(roundGroups[2].open, false)
  assert.ok(roundGroups[2].textContent.includes('早期任务轮'))
  assert.ok(roundGroups[2].textContent.includes('候选 未知'))
  assert.ok(roundGroups[2].textContent.includes('已查证 未知'))

  // 展开未发布任务轮：绝不调用 ensurePages，不生成跳转按钮
  roundGroups[2].open = true
  await new Promise(r => setImmediate(r))
  assert.equal(ensuredRuns.includes('raw-unpublished-task'), false)
  assert.equal(findButton(roundGroups[2], text => text.includes('查看')), undefined)
  assert.ok(roundGroups[2].textContent.includes('未对应可用已发布版本'))

  // 展开已发布历史轮 run-v1：按需拉取该轮页面并允许跳到该轮的 p-v1
  roundGroups[1].open = true
  await new Promise(r => setImmediate(r))
  assert.deepEqual(ensuredRuns, ['run-v1'])
  const v1Jump = findButton(roundGroups[1], text => text.includes('查看答案所在知识页'))
  assert.ok(v1Jump)
  v1Jump.dispatchEvent(new Event('click'))
  assert.deepEqual(openedPages, [['p-v1', undefined, 'run-v1', '第一版已发布']])

  // 全部疑问：展示去重结果，且展开单题能看历次入选记录
  const allView = issueBrowser.renderAllIssuesView({
    payload,
    currentRunId: 'run-v2',
    versionLabel: '业务库 V2',
    directory,
    directoryIndex,
    docNames,
    historicalAccess,
    chatGaps: { status: 'ready', items: [] },
    callbacks: {
      openPage: (...args) => openedPages.push(args),
      openCitations: () => {},
      switchToAll: () => {},
      switchToSelected: () => {},
      openChatGap: () => {},
    },
  })
  assert.ok(allView.textContent.includes('疑问总数2'))
  const docBtn = findButton(allView, text => text.includes('业务操作手册'))
  assert.ok(docBtn)
  docBtn.dispatchEvent(new Event('click'))
  assert.ok(allView.textContent.includes('历次入选 3 轮'))
  assert.ok(allView.textContent.includes('历次入选记录'))
  assert.ok(allView.textContent.includes('早期任务轮'))
  assert.ok(allView.textContent.includes('第一版已发布'))
  assert.ok(allView.textContent.includes('第二版当前'))
})
