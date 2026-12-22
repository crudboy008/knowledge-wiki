import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const clientPath = resolve(root, 'src', 'api', 'client.ts')
const mainPath = resolve(root, 'src', 'main.ts')
const librariesCssPath = resolve(root, 'src', 'libraries.css')

test('旧段重绘替换actions后轮询发现后继禁用在屏按钮并同步顶部徽标与失败标题', () => {
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  const extractMethod = (sig) => {
    const start = buildsSrc.indexOf(sig)
    assert.ok(start >= 0, `missing ${sig}`)
    const open = buildsSrc.lastIndexOf('{', buildsSrc.indexOf('\n', start))
    let depth = 0
    for (let i = open; i < buildsSrc.length; i += 1) {
      if (buildsSrc[i] === '{') depth += 1
      else if (buildsSrc[i] === '}') {
        depth -= 1
        if (depth === 0) return buildsSrc.slice(start, i + 1)
      }
    }
    throw new Error(`unclosed ${sig}`)
  }
  const classSrc = [
    'class HeaderHarness {',
    '  selected: string | null = null',
    '  activeActions: any = null',
    '  headRow: any = null',
    '  headTitle: any = null',
    '  headUnchecked: any = null',
    '  headFailureBox: any = null',
    '  headFailureTitle: any = null',
    '  headSyncKey = ""',
    '  latestRunMap = new Map<string, any>()',
    '  latestKnownRun(_id: string, latestId: string) { return this.latestRunMap.get(latestId) ?? null }',
    '  latestKnownStatus() { return "running" }',
    '  statusLabel(status: string) { return status === "ready" ? "已发布" : "运行中" }',
    extractMethod('private disableOldSegmentResume('),
    extractMethod('private buildHeadBadge('),
    extractMethod('private syncRunHeader('),
    '}',
  ].join('\n')
  const js = ts.transpileModule(classSrc, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const makeNode = (tag, cls = '', ...children) => ({
    tagName: tag.toUpperCase(),
    className: cls,
    textContent: children.length === 1 && typeof children[0] === 'string' ? children[0] : '',
    children: children.filter(item => item && typeof item === 'object'),
    attrs: {},
    replaceCount: 0,
    setAttribute(k, v) { this.attrs[k] = v },
    replaceChildren(...items) {
      this.replaceCount += 1
      this.children = items
    },
  })
  const Harness = new Function(
    'node',
    'runBadge',
    'runBadgeTone',
    'resumedLatestLabel',
    'oldSegmentLabel',
    `${js}\nreturn HeaderHarness`,
  )(
    makeNode,
    run => makeNode('span', 'tag bad', run.status),
    run => (run.status === 'ready' ? 'ok' : run.status === 'failed' ? 'bad' : ''),
    run => (run.status === 'ready' ? '已续接 · 最新已发布' : '已续接 · 最新运行中'),
    () => '历史段失败',
  )

  const h = new Harness()
  const makeResumeBtn = () => ({
    tagName: 'BUTTON',
    textContent: '续接抽取',
    disabled: false,
    title: '',
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v },
  })
  const staleBtn = makeResumeBtn()
  const liveBtn = makeResumeBtn()
  const staleActions = { children: [staleBtn] }
  const liveActions = { children: [liveBtn] }
  const headTitle = makeNode('h1', '', '构建 #r1')
  const headRow = makeNode('div', 'row', headTitle, makeNode('span', 'tag bad', 'failed'))
  const headFailureTitle = makeNode('strong', '', '最后记录阶段 · extract')
  const headFailureBox = makeNode('div', 'notice error', headFailureTitle, makeNode('p', '', 'timeout'))
  const detail = {
    run: { run_id: 'r1', status: 'failed' },
    events: [{ phase: 'extract', message: 'timeout' }],
  }

  h.selected = 'r1'
  h.activeActions = liveActions
  h.headRow = headRow
  h.headTitle = headTitle
  h.headFailureBox = headFailureBox
  h.headFailureTitle = headFailureTitle
  h.headSyncKey = 'r1|failed||self:failed|extract'

  h.disableOldSegmentResume(staleActions)
  assert.equal(liveBtn.disabled, true)
  assert.equal(liveBtn.attrs['aria-disabled'], 'true')
  assert.equal(liveBtn.title, '已有后继任务，禁止旧段重复续接')
  assert.equal(staleBtn.disabled, true)

  h.syncRunHeader('r1', detail, 'r2')
  assert.equal(headRow.replaceCount, 1)
  assert.match(headRow.children[1].className, /build-resumed-latest/)
  assert.equal(headRow.children[1].textContent, '已续接 · 最新运行中')
  assert.equal(headRow.children[2].className, 'muted build-old-status')
  assert.equal(headFailureBox.className, 'notice muted build-old-failure')
  assert.equal(headFailureTitle.textContent, '历史分段记录 · 历史段失败 · extract')

  h.syncRunHeader('r1', detail, 'r2')
  assert.equal(headRow.replaceCount, 1)

  h.latestRunMap.set('r2', { run_id: 'r2', status: 'ready' })
  h.syncRunHeader('r1', detail, 'r2')
  assert.equal(headRow.replaceCount, 2)
  assert.match(headRow.children[1].className, /\bok\b/)
  assert.equal(headRow.children[1].textContent, '已续接 · 最新已发布')

  h.selected = 'r9'
  h.latestRunMap.set('r2', { run_id: 'r2', status: 'failed' })
  h.syncRunHeader('r1', detail, 'r2')
  assert.equal(headRow.replaceCount, 2)

  assert.match(buildsSrc, /this\.activeActions = actions/)
  assert.match(buildsSrc, /if \(!discovered \|\| !this\.sameLibraryIds\(activeLibrary\)\.has\(discovered\)\) return/)
  assert.match(buildsSrc, /if \(!this\.sameLibraryIds\(activeLibrary\)\.has\(resolved\)\) return/)
  assert.match(buildsSrc, /this\.syncRunHeader\(id, mergedDetail, discovered\)/)
  assert.match(buildsSrc, /this\.syncRunHeader\(id, currentDetail, resolved\)/)
  assert.match(buildsSrc, /this\.activeActions \?\? actions/)
})

test('完整历史进行中请求在单纯last_seq增长时复用且不将旧时点结果缓存为新时点', async () => {
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  const start1 = buildsSrc.indexOf('const fullHistoryInflight = this.fullHistoryInflight')
  assert.ok(start1 >= 0, 'missing fullHistoryInflight')
  const inflightKeyPos = buildsSrc.indexOf('const inflightKey =', start1)
  assert.ok(inflightKeyPos >= 0, 'missing inflightKey')
  const end1 = buildsSrc.indexOf('\n', inflightKeyPos)
  const keysCode = buildsSrc.slice(start1, end1).trimEnd()
  assert.match(keysCode, /detail\.last_seq/)

  const start2 = buildsSrc.indexOf('const loadFullHistory = async () => {', end1)
  assert.ok(start2 >= 0, 'missing loadFullHistory')
  const activePos = buildsSrc.indexOf('const activeInflight =', start2)
  assert.ok(activePos >= 0, 'missing activeInflight')
  const undefPos = buildsSrc.indexOf(': undefined', activePos)
  assert.ok(undefPos >= 0, 'missing activeInflight end')
  const inflightCode = buildsSrc.slice(start2, undefPos + ': undefined'.length)

  const fnSrc = `
    function runInflight(detail: any, id: string, latestId: string | null, slot: any, historyToken: number, cache: Map<string, any>) {
      let loadingFull = false
      const attachLog: Array<{ phase: string; key: string }> = []
      const renderPending = () => {}
      const attachFullHistory = async (entry: { key: string; promise: Promise<any> }) => {
        if (loadingFull || this.historyToken !== historyToken || this.historySlot !== slot) return
        loadingFull = true
        slot.busy = true
        const full = await entry.promise
        cache.set(id, { key: entry.key, detail: full })
        attachLog.push({ phase: 'resolved', key: entry.key })
        loadingFull = false
      }
      ${keysCode}
      ${inflightCode}
      if (activeInflight) {
        void attachFullHistory(activeInflight)
      }
      return { loadFullHistory, snapshotKey, inflightKey, attachLog }
    }
  `
  const js = ts.transpileModule(fnSrc, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const runInflight = new Function(`${js}\nreturn runInflight`)()

  let readCalls = 0
  let resolveFirst
  const firstPromise = new Promise(resolve => { resolveFirst = resolve })
  const ctx = {
    historyToken: 1,
    historySlot: null,
    readDetail() {
      readCalls += 1
      return firstPromise
    },
  }
  const cache = new Map()
  const detail1 = { run: { run_id: 'r2', status: 'running' }, last_seq: 1, history: null }
  const slot1 = { busy: false }
  ctx.historySlot = slot1
  const r1 = runInflight.call(ctx, detail1, 'r2', 'r1', slot1, 1, cache)
  const p1 = r1.loadFullHistory()
  assert.equal(readCalls, 1)
  assert.equal(slot1.busy, true)

  const detail2 = { ...detail1, last_seq: 2 }
  const slot2 = { busy: false }
  ctx.historyToken = 2
  ctx.historySlot = slot2
  const r2 = runInflight.call(ctx, detail2, 'r2', 'r1', slot2, 2, cache)
  assert.notEqual(r2.snapshotKey, r1.snapshotKey)
  assert.equal(r2.inflightKey, r1.inflightKey)
  assert.equal(readCalls, 1)
  assert.equal(slot2.busy, true)

  await r2.loadFullHistory()
  assert.equal(readCalls, 1)

  resolveFirst({ ...detail1, history: ['h1'] })
  await p1
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(cache.get('r2')?.key, r1.snapshotKey)
  assert.notEqual(cache.get('r2')?.key, r2.snapshotKey)
  assert.equal(r2.attachLog[0]?.key, r1.snapshotKey)
  assert.equal(buildsSrc.indexOf('set key(_value: string)'), -1, 'unexpected fake setter')
  const attachStart = buildsSrc.indexOf('const attachFullHistory = async (')
  const cacheSetPos = buildsSrc.indexOf('this.fullHistoryCache.set(id,', attachStart)
  const staleSeqPos = buildsSrc.indexOf('full.last_seq < detail.last_seq', attachStart)
  assert.ok(attachStart >= 0 && staleSeqPos > attachStart && staleSeqPos < cacheSetPos, 'missing stale full.last_seq guard')
  const resolveStart = buildsSrc.indexOf('private resolveLatestChainRunIdWithLib(')
  const resolveListPos = buildsSrc.indexOf('const listRuns = this.host.runs?.() ?? []', resolveStart)
  const resolveGapGuardPos = buildsSrc.indexOf("selfGaps.includes('最新续接段待核实')", resolveStart)
  assert.ok(resolveStart >= 0 && resolveListPos > resolveStart, 'missing resolveLatestChainRunIdWithLib')
  assert.ok(resolveGapGuardPos > resolveStart && resolveGapGuardPos < resolveListPos, 'missing early unverified continuation guard')

  let resolveSecond
  const secondPromise = new Promise(resolve => { resolveSecond = resolve })
  ctx.readDetail = () => {
    readCalls += 1
    return secondPromise
  }
  const slot3 = { busy: false }
  ctx.historyToken = 3
  ctx.historySlot = slot3
  const r3 = runInflight.call(ctx, detail1, 'r2', 'r1', slot3, 3, cache)
  const p3 = r3.loadFullHistory()
  assert.equal(readCalls, 2)
  const detailReady = { run: { run_id: 'r2', status: 'ready' }, last_seq: 2, history: null }
  const slot4 = { busy: false }
  ctx.historyToken = 4
  ctx.historySlot = slot4
  const r4 = runInflight.call(ctx, detailReady, 'r2', 'r1', slot4, 4, cache)
  assert.equal(slot4.busy, false)
  const p4 = r4.loadFullHistory()
  assert.equal(readCalls, 3)
  resolveSecond({ ...detailReady, history: ['h3'] })
  await Promise.all([p3, p4])
})

test('api.run 仅在 quick=true 时追加 view=progress 且详情按需读取完整历史', () => {
  const clientSrc = readFileSync(clientPath, 'utf8')
  const runLine = clientSrc.split(/\r?\n/).find(line => line.trim().startsWith('run:'))
  assert.ok(runLine, 'client.ts 应定义 api.run')
  const expr = runLine.replace(/^\s*run:\s*/, '').replace(/,\s*$/, '')
  const js = ts.transpileModule(`const fn = ${expr};`, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const runApi = new Function('request', 'endpoint', 'run', `${js}\nreturn fn;`)(url => url, p => `/api${p}`, id => `/runs/${encodeURIComponent(id)}`)
  assert.equal(runApi('r/1'), '/api/runs/r%2F1')
  assert.equal(runApi('r/1', false), '/api/runs/r%2F1')
  assert.equal(runApi('r/1', true), '/api/runs/r%2F1?view=progress')
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  assert.match(buildsSrc, /private async readDetail\(id: string, quick = true\)/)
  assert.ok(buildsSrc.includes('this.readDetail(id, false)'))
  assert.ok(buildsSrc.includes('完整历史核验按需读取'))
  assert.ok(buildsSrc.includes('查看完整核验'))
  assert.ok(!buildsSrc.includes('链内最新 #${latestId}'))
  assert.ok(!buildsSrc.includes('一键看最新 #${latestId}'))
})

test('待核验首屏保留快照预览、完成后原位替换且缓存键覆盖最新段与快照内容', async () => {
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  const start = buildsSrc.indexOf('const historyToken = ++this.historyToken')
  const end = buildsSrc.indexOf("const overviewSlot = node('div', 'build-overview-slot')")
  assert.ok(start >= 0 && end > start, 'builds.ts 应包含待核验历史渲染逻辑')
  const snippet = buildsSrc.slice(start, end)
  const js = ts.transpileModule(
    `function run(detail, latestId, library, id, allowResume, view, resumeHistory, runLabels, node, button) {\n${snippet}\nreturn history;\n}`,
    { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } },
  ).outputText
  const runBlock = new Function(`${js}\nreturn run;`)()
  const makeNode = (tag, cls = '', ...children) => ({
    tag,
    cls,
    children,
    disabled: false,
    replaceChildren(...next) { this.children = next },
  })
  const makeButton = (label, onClick, cls = '') => ({
    tag: 'button',
    cls,
    label,
    onClick,
    disabled: false,
    children: [label],
  })
  const renderStub = (items, current) => makeNode('section', 'history-view', items, current)
  const flush = () => new Promise(r => setTimeout(r, 0))
  let pendingRead = null
  const ctx = {
    historyToken: 0,
    historySlot: null,
    fullHistoryCache: new Map(),
    relatedRun: () => makeNode('a', 'link'),
    readDetail: () => new Promise((resolveRead, rejectRead) => { pendingRead = { resolve: resolveRead, reject: rejectRead } }),
  }
  const snap1 = { elapsed_ms: 1000, active_ms: 800, gap_ms: 200, model_ms: null, segments: [{ run_id: 'r1', requests: 2 }] }
  const detail1 = { run: { run_id: 'r1', status: 'completed' }, last_seq: 12, history_pending: true, history: snap1 }
  const lib = { library_id: 'lib1' }
  const slot1 = runBlock.call(ctx, detail1, 'r2', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  assert.equal(slot1.cls, 'build-history-slot')
  assert.equal(slot1.children.length, 2)
  assert.equal(slot1.children[0].cls, 'panel build-history-pending')
  assert.match(slot1.children[0].children[1].children[0], /模型耗时/)
  assert.equal(slot1.children[1].cls, 'history-view')
  assert.equal(slot1.children[1].children[0], snap1)
  const previewNode = slot1.children[1]
  slot1.children[0].children[0].children[1].onClick()
  assert.equal(slot1.children.length, 2)
  assert.equal(slot1.children[0].children[0].children[1].disabled, true)
  assert.equal(slot1.children[0].children[0].children[1].label, '读取完整核验中…')
  assert.equal(slot1.children[1], previewNode)
  pendingRead.reject(new Error('核验超时'))
  await flush()
  assert.equal(slot1.children.length, 2)
  assert.equal(slot1.children[0].children[0].children[1].disabled, false)
  assert.equal(slot1.children[0].children[1].children[0], '核验超时')
  assert.equal(slot1.children[1], previewNode)
  slot1.children[0].children[0].children[1].onClick()
  pendingRead.resolve({ history_pending: true })
  await flush()
  assert.equal(slot1.children.length, 2)
  assert.match(slot1.children[0].children[1].children[0], /暂未就绪/)
  assert.equal(slot1.children[1], previewNode)
  const full1 = { ...snap1, model_ms: 450 }
  slot1.children[0].children[0].children[1].onClick()
  pendingRead.resolve({ history_pending: false, history: full1 })
  await flush()
  assert.equal(slot1.children.length, 1)
  assert.equal(slot1.children[0].cls, 'history-view')
  assert.equal(slot1.children[0].children[0], full1)
  const cachedView = runBlock.call(ctx, detail1, 'r2', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  assert.equal(cachedView.cls, 'history-view')
  assert.equal(cachedView.children[0], full1)
  const slotLatestChanged = runBlock.call(ctx, detail1, 'r3', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  assert.equal(slotLatestChanged.cls, 'build-history-slot')
  assert.equal(slotLatestChanged.children.length, 2)
  assert.equal(slotLatestChanged.children[1].children[0], snap1)
  slotLatestChanged.children[0].children[0].children[1].onClick()
  pendingRead.resolve({ history_pending: false, history: full1 })
  await flush()
  const snap2 = { ...snap1, segments: [{ run_id: 'r1', requests: 2 }, { run_id: 'r3', requests: 5 }] }
  const detail2 = { ...detail1, history: snap2 }
  const slotHistoryChanged = runBlock.call(ctx, detail2, 'r3', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  assert.equal(slotHistoryChanged.cls, 'build-history-slot')
  assert.equal(slotHistoryChanged.children.length, 2)
  assert.equal(slotHistoryChanged.children[1].children[0], snap2)
  slotHistoryChanged.children[0].children[0].children[1].onClick()
  ctx.historyToken += 1
  pendingRead.resolve({ history_pending: false, history: { ...snap2, model_ms: 999 } })
  await flush()
  assert.equal(slotHistoryChanged.children.length, 2)
  assert.equal(ctx.fullHistoryCache.has('r1'), false)
})

test('syncChainMonitorWithLib无最新段详情时保持定时重试、inflight防并发并在确认已发布后停止', async () => {
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  const end = buildsSrc.indexOf("if (allowResume && library && ['failed', 'cancelled', 'incomplete'].includes(detail.run.status)) {")
  const start = buildsSrc.lastIndexOf('const token = this.runViewToken', end)
  assert.ok(start >= 0 && end > start, 'builds.ts 应包含 syncChainMonitorWithLib 最新段监控逻辑')
  const snippet = buildsSrc.slice(start, end)
  const js = ts.transpileModule(
    `function run(id, detail, latestId, library, allowResume, openRelated, actions) {\n${snippet}\n}`,
    { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } },
  ).outputText
  const runSync = new Function(`${js}\nreturn run;`)()
  const flush = () => new Promise(r => setTimeout(r, 0))
  const pendingFetches = []
  let activeTimer = null
  let stopCount = 0
  const ctx = {
    runViewToken: 1,
    chainDetails: new Map(),
    latestKnownStatus: () => 'completed',
    isRunActive: status => ['queued', 'running', 'cancelling'].includes(status),
    setChainTimer: (key, ms, fn) => { activeTimer = { key, ms, fn } },
    stopChainTimer: () => { stopCount += 1; activeTimer = null },
    fetchChainLatest: () => new Promise((resolveFetch, rejectFetch) => {
      pendingFetches.push({ resolve: resolveFetch, reject: rejectFetch })
    }),
  }
  const detail = { run: { run_id: 'r1', status: 'failed' } }
  const lib = { library_id: 'lib1' }
  runSync.call(ctx, 'r1', detail, 'r2', lib, true, () => {}, null)
  assert.equal(pendingFetches.length, 1)
  assert.ok(activeTimer)
  assert.equal(activeTimer.key, 'latest:r1:r2:active')
  assert.equal(activeTimer.ms, 8000)
  assert.equal(stopCount, 0)
  runSync.call(ctx, 'r1', detail, 'r2', lib, true, () => {}, null)
  activeTimer.fn()
  assert.equal(pendingFetches.length, 1)
  pendingFetches.shift().reject(new Error('network fail'))
  await flush()
  assert.ok(activeTimer)
  activeTimer.fn()
  assert.equal(pendingFetches.length, 1)
  ctx.chainDetails.set('r2', { run: { run_id: 'r2', status: 'completed' } })
  pendingFetches.shift().resolve()
  await flush()
  runSync.call(ctx, 'r1', detail, 'r2', lib, true, () => {}, null)
  assert.equal(pendingFetches.length, 0)
  assert.equal(stopCount, 1)
  assert.equal(activeTimer, null)
})

test('完整核验同页重绘自动附着在途请求防重复且快照变化不写入旧结果', async () => {
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  const start = buildsSrc.indexOf('const historyToken = ++this.historyToken')
  const end = buildsSrc.indexOf("const overviewSlot = node('div', 'build-overview-slot')")
  assert.ok(start >= 0 && end > start, 'builds.ts 应包含待核验历史渲染逻辑')
  const snippet = buildsSrc.slice(start, end)
  const js = ts.transpileModule(
    `function run(detail, latestId, library, id, allowResume, view, resumeHistory, runLabels, node, button) {\n${snippet}\nreturn history;\n}`,
    { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } },
  ).outputText
  const runBlock = new Function(`${js}\nreturn run;`)()
  const makeNode = (tag, cls = '', ...children) => ({
    tag,
    cls,
    children,
    replaceChildren(...next) { this.children = next },
  })
  const makeButton = (text, onClick, cls = '') => ({ tag: 'button', cls, text, disabled: false, onClick })
  const renderStub = items => makeNode('div', 'history-rendered', items)
  const flush = () => new Promise(r => setTimeout(r, 0))
  const pendingReads = []
  let readCalls = 0
  const ctx = {
    historyToken: 0,
    historySlot: null,
    fullHistoryCache: new Map(),
    relatedRun: () => makeNode('a', 'link'),
    readDetail: () => {
      readCalls += 1
      return new Promise((resolveRead, rejectRead) => {
        pendingReads.push({ resolve: resolveRead, reject: rejectRead })
      })
    },
  }
  const lib = { library_id: 'lib1' }
  const snap1 = { elapsed_ms: 1000, active_ms: 800, gap_ms: 200, model_ms: null, segments: [{ run_id: 'r1', requests: 2 }] }
  const detail1 = { run: { run_id: 'r1', status: 'completed' }, last_seq: 12, history_pending: true, history: snap1 }
  const slot1 = runBlock.call(ctx, detail1, 'r2', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  slot1.children[0].children[0].children[1].onClick()
  assert.equal(readCalls, 1)
  assert.equal(slot1.children[0].children[0].children[1].disabled, true)
  const slot2 = runBlock.call(ctx, detail1, 'r2', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  assert.equal(readCalls, 1)
  assert.equal(slot2.children[0].children[0].children[1].disabled, true)
  assert.equal(slot2.children[0].children[0].children[1].text, '读取完整核验中…')
  slot2.children[0].children[0].children[1].onClick()
  assert.equal(readCalls, 1)
  const full1 = { ...snap1, model_ms: 321 }
  pendingReads.shift().resolve({ history_pending: false, history: full1 })
  await flush()
  assert.equal(slot1.children.length, 2)
  assert.equal(slot2.children.length, 1)
  assert.equal(slot2.children[0].children[0], full1)
  assert.equal(ctx.fullHistoryCache.get('r1').history, full1)
  assert.equal(ctx.fullHistoryInflight.has('r1'), false)
  const detail2 = { ...detail1, last_seq: 13 }
  const slot3 = runBlock.call(ctx, detail2, 'r2', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  slot3.children[0].children[0].children[1].onClick()
  assert.equal(readCalls, 2)
  const slot4 = runBlock.call(ctx, detail2, 'r3', lib, 'r1', true, {}, renderStub, {}, makeNode, makeButton)
  assert.equal(readCalls, 2)
  assert.equal(slot4.children[0].children[0].children[1].disabled, false)
  assert.equal(slot4.children[0].children[0].children[1].text, '查看完整核验')
  pendingReads.shift().resolve({ history_pending: false, history: { ...snap1, model_ms: 111 } })
  await flush()
  assert.equal(slot4.children.length, 2)
  assert.equal(ctx.fullHistoryCache.has('r1'), false)
  slot4.children[0].children[0].children[1].onClick()
  assert.equal(readCalls, 3)
  pendingReads.shift().reject(new Error('timeout'))
  await flush()
  assert.equal(ctx.fullHistoryInflight.has('r1'), false)
  assert.equal(slot4.children[0].children[0].children[1].disabled, false)
  assert.equal(slot4.children[0].children[1].children[0], 'timeout')
  slot4.children[0].children[0].children[1].onClick()
  assert.equal(readCalls, 4)
  const full3 = { ...snap1, model_ms: 654 }
  pendingReads.shift().resolve({ history_pending: false, history: full3 })
  await flush()
  assert.equal(slot4.children.length, 1)
  assert.equal(slot4.children[0].children[0], full3)
  assert.equal(ctx.fullHistoryCache.get('r1').history, full3)
  assert.equal(ctx.fullHistoryInflight.has('r1'), false)
})

test('列表旧段同库续接状态、筛选与搜索逻辑', () => {
  const buildsSrc = readFileSync(resolve(root, 'src', 'builds.ts'), 'utf8')
  const start = buildsSrc.indexOf('export const runLabels')
  const end = buildsSrc.indexOf('export const runName')
  assert.ok(start >= 0 && end > start)
  const js = ts.transpileModule(buildsSrc.slice(start, end).replaceAll('export ', ''), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const { sameLibraryLatestRun, resumedLatestLabel, oldSegmentLabel, matchesRunFilter } = new Function(
    `${js}\nreturn { sameLibraryLatestRun, resumedLatestLabel, oldSegmentLabel, matchesRunFilter }`,
  )()
  const oldFailed = { run_id: 'r1', status: 'failed', latest_run_id: 'r2', created_at: '2026-01-01T00:00:00Z' }
  const latestReady = { run_id: 'r2', status: 'ready', version_name: 'v2', created_at: '2026-01-02T00:00:00Z' }
  const latestRunning = { run_id: 'r3', status: 'running', phase: '抽取知识', created_at: '2026-01-03T00:00:00Z' }
  const resumedRunning = { run_id: 'r4', status: 'failed', latest_run_id: 'r3', created_at: '2026-01-01T00:00:00Z' }
  const crossLib = { run_id: 'r5', status: 'failed', latest_run_id: 'other-lib-run', created_at: '2026-01-01T00:00:00Z' }
  const selfRef = { run_id: 'r6', status: 'failed', latest_run_id: 'r6', created_at: '2026-01-01T00:00:00Z' }
  const sameLib = new Map([oldFailed, latestReady, latestRunning, resumedRunning, crossLib, selfRef].map(r => [r.run_id, r]))
  assert.equal(sameLibraryLatestRun(oldFailed, sameLib)?.run_id, 'r2')
  assert.equal(resumedLatestLabel(latestReady), '已续接 · 最新已发布')
  assert.equal(oldSegmentLabel(oldFailed), '本段失败')
  assert.equal(resumedLatestLabel(latestRunning), '已续接 · 最新构建中 · 抽取知识')
  assert.equal(sameLibraryLatestRun(crossLib, sameLib), null)
  assert.equal(sameLibraryLatestRun(selfRef, sameLib), null)
  assert.equal(matchesRunFilter(oldFailed, 1, '', 'ready', sameLib, '2026-01-01'), true)
  assert.equal(matchesRunFilter(oldFailed, 1, '', 'failed', sameLib, '2026-01-01'), false)
  assert.equal(matchesRunFilter(oldFailed, 1, '已续接', '', sameLib, '2026-01-01'), true)
  assert.equal(matchesRunFilter(resumedRunning, 2, '抽取知识', 'active', sameLib, '2026-01-01'), true)
  assert.equal(matchesRunFilter(crossLib, 3, '', 'failed', sameLib, '2026-01-01'), true)
  assert.equal(matchesRunFilter(crossLib, 3, '已续接', '', sameLib, '2026-01-01'), false)
})

test('desktop sidebar reserves recent chat space and wires scoped all-chats dialog', () => {
  const mainSource = readFileSync(mainPath, 'utf8')
  const cssSource = readFileSync(librariesCssPath, 'utf8')
  assert.ok(mainSource.includes("node('div', 'sidebar-upper')"))
  assert.ok(mainSource.includes("node('div', 'sidebar-chats')"))
  assert.ok(mainSource.includes('全部对话 (${this.chats.length})'))
  assert.ok(mainSource.includes('this.dialog.show('))
  assert.ok(mainSource.includes('this.dialog.close()'))
  assert.ok(mainSource.includes('void this.recoverChat(chat.chat_id)'))
  assert.ok(mainSource.includes('allChatsSearch'))
  assert.ok(mainSource.includes('当前知识库暂无对话'))
  assert.ok(mainSource.includes('未找到匹配的对话'))
  assert.ok(cssSource.includes('.sidebar > .sidebar-upper {'))
  assert.ok(cssSource.includes('flex: 0 1 auto;'))
  assert.ok(cssSource.includes('.sidebar > .sidebar-chats {'))
  assert.ok(cssSource.includes('min-height: 144px;'))
  assert.ok(cssSource.includes('.sidebar > .sidebar-chats > .localHistory {'))
  assert.ok(cssSource.includes('.sidebar .chat-head .all-chats-btn {'))
  assert.ok(cssSource.includes('max-height: min(55vh, 420px);'))
  assert.ok(cssSource.includes('word-break: break-word;'))
})

async function importTsModule(source, fileName) {
  const { outputText } = ts.transpileModule(source, {
    fileName,
    compilerOptions: {
      module: ts.ModuleKind.ESNext,
      target: ts.ScriptTarget.ES2022,
    },
  })
  const url = `data:text/javascript;base64,${Buffer.from(outputText, 'utf8').toString('base64')}`
  return import(url)
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const flush = () => new Promise(resolve => setTimeout(resolve, 0))

async function loadWorkspaceHarnessFactory() {
  const mainSource = readFileSync(mainPath, 'utf8')
  const sourceFile = ts.createSourceFile(mainPath, mainSource, ts.ScriptTarget.ES2022, true)

  let sameValueText = ''
  let workspaceNode = null
  for (const stmt of sourceFile.statements) {
    if (ts.isFunctionDeclaration(stmt) && stmt.name?.text === 'sameValue') {
      sameValueText = stmt.getText(sourceFile)
    }
    if (ts.isClassDeclaration(stmt) && stmt.name?.text === 'Workspace') {
      workspaceNode = stmt
    }
  }
  assert.ok(sameValueText, 'main.ts missing sameValue')
  assert.ok(workspaceNode, 'main.ts missing Workspace')

  const findMethod = name => {
    const method = workspaceNode.members.find(
      member => ts.isMethodDeclaration(member) && ts.isIdentifier(member.name) && member.name.text === name,
    )
    assert.ok(method, `main.ts missing Workspace.${name}`)
    return method
  }

  const refreshChatsNode = findMethod('refreshChats')
  const updateRunNode = findMethod('updateRun')
  const drawOverviewNode = findMethod('drawOverview')
  const drawOverviewText = drawOverviewNode.getText(sourceFile)
  assert.equal(drawOverviewText.includes('api.run('), false)
  assert.equal(drawOverviewText.includes('api.pages('), false)

  const bodyStatements = drawOverviewNode.body.statements
  assert.match(bodyStatements[0].getText(sourceFile), /\+\+this\.overviewRevision/)
  const startIndex = bodyStatements.findIndex(stmt => stmt.getText(sourceFile).includes('const version = selected.run_id'))
  const endIndex = bodyStatements.findIndex(
    (stmt, idx) => idx > startIndex && stmt.getText(sourceFile).includes('api.runOverview(version)'),
  )
  assert.ok(startIndex >= 0 && endIndex >= startIndex, 'drawOverview overview flow not found')
  const overviewSlice = bodyStatements.slice(startIndex, endIndex + 1).map(stmt => stmt.getText(sourceFile)).join('\n')

  const harnessSource = `
${sameValueText}
export function createHarness(deps: any) {
  const { api, documentRow, documentReader, problem } = deps
  class Harness {
    libraries: any[] = []
    runs: any[] = []
    chats: any[] = []
    chatsError = false
    chatRevision = 0
    overviewRevision = 0
    active: string | null = null
    statistics = new Map<string, any>()
    content: any = {}
    dialog = { show: (...args: any[]) => this.dialogCalls.push(args) }
    builds = { refreshList: () => { this.buildListRefreshes += 1 } }
    shellDraws = 0
    refreshes = 0
    savedLibraries: any[] = []
    buildListRefreshes = 0
    dialogCalls: any[] = []
    overviewCalls: any[] = []

    get library() {
      return this.libraries.find((item: any) => item.library_id === this.active && !item.archived) ?? null
    }
    owner(runId: string) {
      return this.libraries.find((library: any) => library.run_ids.includes(runId))
    }
    libraryRuns(id = this.active) {
      const membership = new Set(this.libraries.find((library: any) => library.library_id === id)?.run_ids)
      return this.runs.filter((run: any) => membership.has(run.run_id))
    }
    versions(library = this.library) {
      return library ? this.libraryRuns(library.library_id).filter((run: any) => run.status === 'ready') : []
    }
    current(library = this.library) {
      return this.versions(library).find((run: any) => run.run_id === library?.current_run_id)
    }
    saveLibrary(library: any, ...rest: any[]) {
      this.savedLibraries.push([library, ...rest])
      this.libraries = this.libraries.map((item: any) => item.library_id === library.library_id ? library : item)
    }
    refresh() {
      this.refreshes += 1
      return Promise.resolve()
    }
    drawShell() {
      this.shellDraws += 1
    }
    drawOverview(library: any, selected?: any) {
      this.overviewCalls.push([library, selected])
      this.overviewRevision += 1
    }
    runOverviewFlow(library: any, selected: any, ui: any) {
      const revision = ++this.overviewRevision
      const { wrap, docTotal, pageTotal, meta, documents } = ui
      ${overviewSlice}
    }
    ${refreshChatsNode.getText(sourceFile)}
    ${updateRunNode.getText(sourceFile)}
  }
  return new Harness()
}
`
  const mod = await importTsModule(harnessSource, 'workspace-harness.ts')
  return mod.createHarness
}

function makeUi(content) {
  const wrap = { parentNode: content }
  const docTotal = { textContent: '…' }
  const pageTotal = { textContent: '…' }
  const metaParts = []
  const meta = { append: text => metaParts.push(text), parts: metaParts }
  const documents = {
    children: [],
    replaceChildren(...items) {
      this.children = items
    },
  }
  return { wrap, docTotal, pageTotal, meta, documents }
}

test('client api.runOverview and api.libraryChats encode paths and keep legacy methods', async () => {
  const clientMod = await importTsModule(readFileSync(clientPath, 'utf8'), clientPath)
  assert.equal(typeof clientMod.api.run, 'function')
  assert.equal(typeof clientMod.api.pages, 'function')
  assert.equal(typeof clientMod.api.chats, 'function')

  const calls = []
  const originalFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), method: init?.method ?? 'GET' })
    if (String(url).endsWith('/overview')) {
      return new Response(JSON.stringify({
        run_id: 'run/1 a',
        document_count: 5,
        page_count: 18,
        documents: [{ document_id: 'd1', title: 'Doc 1' }],
      }), { status: 200, headers: { 'content-type': 'application/json' } })
    }
    if (String(url).endsWith('/chats')) {
      return new Response(JSON.stringify({
        library_id: 'lib/1 #a',
        chats: [{ chat_id: 'c1', run_id: 'run/1 a', updated_at: '2026-01-02T00:00:00Z' }],
        failed_run_ids: [],
      }), { status: 200, headers: { 'content-type': 'application/json' } })
    }
    return new Response(JSON.stringify({ detail: 'not found' }), {
      status: 404,
      headers: { 'content-type': 'application/json' },
    })
  }
  try {
    const overview = await clientMod.api.runOverview('run/1 a')
    const chats = await clientMod.api.libraryChats('lib/1 #a')
    assert.equal(calls[0].url, '/api/v1/runs/run%2F1%20a/overview')
    assert.equal(calls[0].method, 'GET')
    assert.equal(overview.document_count, 5)
    assert.equal(overview.page_count, 18)

    assert.equal(calls[1].url, '/api/v1/libraries/lib%2F1%20%23a/chats')
    assert.equal(calls[1].method, 'GET')
    assert.equal(chats.library_id, 'lib/1 #a')
    assert.deepEqual(chats.failed_run_ids, [])

    globalThis.fetch = async () => new Response(JSON.stringify({ detail: 'overview unavailable' }), {
      status: 503,
      headers: { 'content-type': 'application/json' },
    })
    await assert.rejects(() => clientMod.api.runOverview('run-err'))
    await assert.rejects(() => clientMod.api.libraryChats('lib-err'))
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('Workspace.drawOverview validates overview, caps preview to 4, retries, and cancels stale renders', async () => {
  const createHarness = await loadWorkspaceHarnessFactory()
  const libA = { library_id: 'lib-a', name: 'A', archived: false, run_ids: ['r1'], current_run_id: 'r1' }
  const libB = { library_id: 'lib-b', name: 'B', archived: false, run_ids: ['r2'], current_run_id: 'r2' }
  const run1 = { run_id: 'r1', status: 'ready', created_at: '2026-01-01T00:00:00Z' }
  const run2 = { run_id: 'r2', status: 'ready', created_at: '2026-01-02T00:00:00Z' }

  const pending = []
  const harness = createHarness({
    api: {
      runOverview: id => {
        const d = deferred()
        pending.push({ id, ...d })
        return d.promise
      },
    },
    documentRow: (doc, onOpen) => ({ kind: 'doc', doc, onOpen }),
    documentReader: payload => payload,
    problem: (error, retry) => ({ kind: 'problem', error, retry }),
  })
  harness.libraries = [libA, libB]
  harness.runs = [run1, run2]
  harness.active = 'lib-a'

  const ui1 = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, ui1)
  pending[0].resolve({
    run_id: 'r1',
    document_count: 6,
    page_count: 42,
    documents: [{ id: 1 }, { id: 2 }, { id: 3 }, { id: 4 }],
  })
  await flush()
  assert.equal(ui1.docTotal.textContent, '6')
  assert.equal(ui1.pageTotal.textContent, '42')
  assert.deepEqual(harness.statistics.get('r1'), { documents: 6, pages: 42 })
  assert.deepEqual(ui1.meta.parts, [' · 6 份资料'])
  assert.equal(ui1.documents.children.length, 4)

  const uiMismatch = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiMismatch)
  pending[1].resolve({ run_id: 'other', document_count: 1, page_count: 2, documents: [{ id: 1 }] })
  await flush()
  assert.equal(uiMismatch.docTotal.textContent, '—')
  assert.equal(uiMismatch.pageTotal.textContent, '—')
  assert.equal(uiMismatch.documents.children[0].kind, 'problem')
  uiMismatch.documents.children[0].retry()
  assert.equal(harness.overviewCalls.length, 1)
  assert.equal(harness.overviewCalls[0][0].library_id, 'lib-a')

  const uiStale = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiStale)
  harness.active = 'lib-b'
  uiStale.wrap.parentNode = null
  pending[2].resolve({ run_id: 'r1', document_count: 99, page_count: 99, documents: [{ id: 9 }] })
  await flush()
  assert.equal(uiStale.docTotal.textContent, '…')
  assert.equal(uiStale.pageTotal.textContent, '…')
  assert.deepEqual(harness.statistics.get('r1'), { documents: 6, pages: 42 })
})

test('Workspace.drawOverview rejects preview counts not matching min(4, document_count)', async () => {
  const createHarness = await loadWorkspaceHarnessFactory()
  const libA = { library_id: 'lib-a', name: 'A', archived: false, run_ids: ['r1'], current_run_id: 'r1' }
  const run1 = { run_id: 'r1', status: 'ready', created_at: '2026-01-01T00:00:00Z' }
  const pending = []
  const harness = createHarness({
    api: {
      runOverview: id => {
        const d = deferred()
        pending.push({ id, ...d })
        return d.promise
      },
    },
    documentRow: (doc, onOpen) => ({ kind: 'doc', doc, onOpen }),
    documentReader: payload => payload,
    problem: (error, retry) => ({ kind: 'problem', error, retry }),
  })
  harness.libraries = [libA]
  harness.runs = [run1]
  harness.active = 'lib-a'

  const uiEmptyPreview = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiEmptyPreview)
  pending[0].resolve({ run_id: 'r1', document_count: 4, page_count: 10, documents: [] })
  await flush()
  assert.equal(uiEmptyPreview.docTotal.textContent, '—')
  assert.equal(uiEmptyPreview.pageTotal.textContent, '—')
  assert.equal(uiEmptyPreview.documents.children[0].kind, 'problem')
  assert.equal(harness.statistics.has('r1'), false)

  const uiTooFew = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiTooFew)
  pending[1].resolve({ run_id: 'r1', document_count: 6, page_count: 12, documents: [{ id: 1 }, { id: 2 }, { id: 3 }] })
  await flush()
  assert.equal(uiTooFew.docTotal.textContent, '—')
  assert.equal(uiTooFew.documents.children[0].kind, 'problem')

  const uiTooMany = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiTooMany)
  pending[2].resolve({
    run_id: 'r1',
    document_count: 6,
    page_count: 12,
    documents: [{ id: 1 }, { id: 2 }, { id: 3 }, { id: 4 }, { id: 5 }],
  })
  await flush()
  assert.equal(uiTooMany.docTotal.textContent, '—')
  assert.equal(uiTooMany.documents.children[0].kind, 'problem')

  const uiZero = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiZero)
  pending[3].resolve({ run_id: 'r1', document_count: 0, page_count: 0, documents: [] })
  await flush()
  assert.equal(uiZero.docTotal.textContent, '0')
  assert.equal(uiZero.pageTotal.textContent, '0')
  assert.equal(uiZero.documents.children.length, 0)
  assert.deepEqual(harness.statistics.get('r1'), { documents: 0, pages: 0 })

  const uiExactSmall = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiExactSmall)
  pending[4].resolve({ run_id: 'r1', document_count: 2, page_count: 8, documents: [{ id: 1 }, { id: 2 }] })
  await flush()
  assert.equal(uiExactSmall.docTotal.textContent, '2')
  assert.equal(uiExactSmall.pageTotal.textContent, '8')
  assert.equal(uiExactSmall.documents.children.length, 2)
})

test('Workspace.drawOverview retries only the selected published version and ignores stale retries', async () => {
  const createHarness = await loadWorkspaceHarnessFactory()
  const libA = { library_id: 'lib-a', name: 'A', archived: false, run_ids: ['r1', 'r2'], current_run_id: 'r2' }
  const libB = { library_id: 'lib-b', name: 'B', archived: false, run_ids: ['r3'], current_run_id: 'r3' }
  const run1 = { run_id: 'r1', status: 'ready', created_at: '2026-01-01T00:00:00Z' }
  const run2 = { run_id: 'r2', status: 'ready', created_at: '2026-01-02T00:00:00Z' }
  const run3 = { run_id: 'r3', status: 'ready', created_at: '2026-01-03T00:00:00Z' }
  const run4 = { run_id: 'r4', status: 'ready', created_at: '2026-01-04T00:00:00Z' }
  const pending = []
  const harness = createHarness({
    api: {
      runOverview: id => new Promise((resolve, reject) => {
        pending.push({ id, resolve, reject })
      }),
    },
    documentRow: (doc, onOpen) => ({ kind: 'doc', doc, onOpen }),
    documentReader: payload => payload,
    problem: (error, retry) => ({ kind: 'problem', error, retry }),
  })
  harness.libraries = [libA, libB]
  harness.runs = [run1, run2, run3, run4]
  harness.active = 'lib-a'

  const uiHist = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiHist)
  pending[0].reject(new Error('network'))
  await flush()
  assert.equal(uiHist.documents.children[0].kind, 'problem')
  uiHist.documents.children[0].retry()
  assert.equal(harness.overviewCalls.length, 1)
  assert.equal(harness.overviewCalls[0][0].library_id, 'lib-a')
  assert.equal(harness.overviewCalls[0][1].run_id, 'r1')
  uiHist.documents.children[0].retry()
  assert.equal(harness.overviewCalls.length, 1)

  const uiSwitch = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiSwitch)
  pending[1].reject(new Error('network'))
  await flush()
  assert.equal(uiSwitch.documents.children[0].kind, 'problem')
  harness.active = 'lib-b'
  uiSwitch.documents.children[0].retry()
  assert.equal(harness.overviewCalls.length, 1)

  harness.active = 'lib-a'
  const uiUnpublished = makeUi(harness.content)
  harness.runOverviewFlow(libA, run1, uiUnpublished)
  pending[2].reject(new Error('network'))
  await flush()
  assert.equal(uiUnpublished.documents.children[0].kind, 'problem')
  run1.status = 'failed'
  uiUnpublished.documents.children[0].retry()
  assert.equal(harness.overviewCalls.length, 1)

  const uiCurrentMoved = makeUi(harness.content)
  harness.runOverviewFlow(libA, run2, uiCurrentMoved)
  pending[3].reject(new Error('network'))
  await flush()
  assert.equal(uiCurrentMoved.documents.children[0].kind, 'problem')
  libA.run_ids = ['r2', 'r4']
  libA.current_run_id = 'r4'
  uiCurrentMoved.documents.children[0].retry()
  assert.equal(harness.overviewCalls.length, 1)
})

test('Workspace.refreshChats refetches when library versions change and stops boundedly without spinning', async () => {
  const createHarness = await loadWorkspaceHarnessFactory()
  const libA = { library_id: 'lib-a', name: 'A', archived: false, run_ids: ['a1'], current_run_id: 'a1' }
  const libB = { library_id: 'lib-b', name: 'B', archived: false, run_ids: ['b1'], current_run_id: 'b1' }
  const calls = []
  const queue = []
  const harness = createHarness({
    api: {
      libraryChats: libraryId => {
        calls.push(libraryId)
        const d = deferred()
        queue.push({ libraryId, ...d })
        return d.promise
      },
    },
  })
  harness.libraries = [libA, libB]
  harness.runs = [
    { run_id: 'a1', status: 'ready', created_at: '2026-01-01T00:00:00Z' },
    { run_id: 'a2', status: 'ready', created_at: '2026-01-02T00:00:00Z' },
    { run_id: 'b1', status: 'ready', created_at: '2026-01-03T00:00:00Z' },
  ]

  harness.active = 'lib-a'
  harness.chats = [{ chat_id: 'old-a1', run_id: 'a1', updated_at: '2026-01-01T00:00:00Z' }]
  const p1 = harness.refreshChats()
  assert.equal(calls.length, 1)
  libA.run_ids = ['a1', 'a2']
  libA.current_run_id = 'a2'
  queue[0].resolve({
    library_id: 'lib-a',
    chats: [{ chat_id: 'stale-a1', run_id: 'a1', updated_at: '2026-01-02T00:00:00Z' }],
    failed_run_ids: [],
  })
  await flush()
  assert.equal(calls.length, 2)
  assert.deepEqual(harness.chats.map(chat => chat.chat_id), ['old-a1'])
  queue[1].resolve({
    library_id: 'lib-a',
    chats: [
      { chat_id: 'fresh-a2', run_id: 'a2', updated_at: '2026-01-03T00:00:00Z' },
      { chat_id: 'foreign-b1', run_id: 'b1', updated_at: '2026-01-04T00:00:00Z' },
    ],
    failed_run_ids: ['a1', 'b1'],
  })
  const ok1 = await p1
  assert.equal(ok1, false)
  assert.equal(harness.chatsError, true)
  assert.deepEqual(harness.chats.map(chat => chat.chat_id), ['fresh-a2', 'old-a1'])

  const p2 = harness.refreshChats()
  assert.equal(calls.length, 3)
  libA.run_ids = []
  libA.current_run_id = null
  queue[2].resolve({
    library_id: 'lib-a',
    chats: [{ chat_id: 'ghost-a1', run_id: 'a1', updated_at: '2026-01-05T00:00:00Z' }],
    failed_run_ids: [],
  })
  const ok2 = await p2
  assert.equal(ok2, false)
  assert.equal(calls.length, 3)
  assert.equal(harness.chatsError, false)
  assert.deepEqual(harness.chats, [])

  libA.run_ids = ['a1']
  libA.current_run_id = 'a1'
  const p3 = harness.refreshChats()
  assert.equal(calls.length, 4)
  libA.run_ids = ['a1', 'a2']
  libA.current_run_id = 'a2'
  harness.active = 'lib-b'
  queue[3].resolve({
    library_id: 'lib-a',
    chats: [{ chat_id: 'late-a1', run_id: 'a1', updated_at: '2026-01-06T00:00:00Z' }],
    failed_run_ids: [],
  })
  const ok3 = await p3
  assert.equal(ok3, false)
  assert.equal(calls.length, 4)
  assert.deepEqual(harness.chats, [])

  let churnCount = 0
  const churnLib = { library_id: 'lib-churn', name: 'Churn', archived: false, run_ids: ['v0'], current_run_id: 'v0' }
  const churnHarness = createHarness({
    api: {
      libraryChats: async libraryId => {
        churnCount += 1
        const prev = `v${churnCount - 1}`
        const next = `v${churnCount}`
        churnHarness.runs.push({ run_id: next, status: 'ready', created_at: `2026-01-0${churnCount + 1}T00:00:00Z` })
        churnLib.run_ids = [next]
        churnLib.current_run_id = next
        return {
          library_id: libraryId,
          chats: [{ chat_id: `stale-${prev}`, run_id: prev, updated_at: '2026-01-01T00:00:00Z' }],
          failed_run_ids: [],
        }
      },
    },
  })
  churnHarness.libraries = [churnLib]
  churnHarness.runs = [{ run_id: 'v0', status: 'ready', created_at: '2026-01-01T00:00:00Z' }]
  churnHarness.active = 'lib-churn'
  const okChurn = await churnHarness.refreshChats()
  assert.equal(okChurn, false)
  assert.equal(churnCount, 3)
  assert.equal(churnHarness.chatsError, true)
  assert.deepEqual(churnHarness.chats, [])
})

test('Workspace.refreshChats skips empty versions, handles partial failure, and isolates concurrent switches', async () => {
  const createHarness = await loadWorkspaceHarnessFactory()
  const libEmpty = { library_id: 'lib-empty', name: 'Empty', archived: false, run_ids: [], current_run_id: null }
  const libA = { library_id: 'lib-a', name: 'A', archived: false, run_ids: ['a1', 'a2'], current_run_id: 'a2' }
  const libB = { library_id: 'lib-b', name: 'B', archived: false, run_ids: ['b1'], current_run_id: 'b1' }

  const calls = []
  const queue = []
  const harness = createHarness({
    api: {
      libraryChats: libraryId => {
        calls.push(libraryId)
        const d = deferred()
        queue.push({ libraryId, ...d })
        return d.promise
      },
      chats: () => {
        throw new Error('legacy per-run chats should not be called')
      },
    },
  })
  harness.libraries = [libEmpty, libA, libB]
  harness.runs = [
    { run_id: 'a1', status: 'ready', created_at: '2026-01-01T00:00:00Z' },
    { run_id: 'a2', status: 'ready', created_at: '2026-01-02T00:00:00Z' },
    { run_id: 'b1', status: 'ready', created_at: '2026-01-03T00:00:00Z' },
  ]

  harness.active = 'lib-empty'
  harness.chats = [{ chat_id: 'stale', run_id: 'a1', updated_at: '2026-01-01T00:00:00Z' }]
  const emptyOk = await harness.refreshChats()
  assert.equal(emptyOk, false)
  assert.equal(calls.length, 0)
  assert.deepEqual(harness.chats, [])
  assert.equal(harness.chatsError, false)

  harness.active = 'lib-a'
  harness.chats = [
    { chat_id: 'old-a2', run_id: 'a2', updated_at: '2026-01-02T00:00:00Z' },
    { chat_id: 'foreign', run_id: 'b1', updated_at: '2026-01-05T00:00:00Z' },
  ]
  const partialPromise = harness.refreshChats()
  queue.shift().resolve({
    library_id: 'lib-a',
    chats: [
      { chat_id: 'fresh-a1', run_id: 'a1', updated_at: '2026-01-04T00:00:00Z' },
      { chat_id: 'leak-b1', run_id: 'b1', updated_at: '2026-01-09T00:00:00Z' },
    ],
    failed_run_ids: ['a2'],
  })
  const partialOk = await partialPromise
  assert.equal(partialOk, false)
  assert.equal(harness.chatsError, true)
  assert.deepEqual(harness.chats.map(c => c.chat_id), ['fresh-a1', 'old-a2'])

  const reqA = harness.refreshChats()
  const deferredA = queue.shift()
  harness.active = 'lib-b'
  const reqB = harness.refreshChats()
  const deferredB = queue.shift()

  deferredB.resolve({
    library_id: 'lib-b',
    chats: [{ chat_id: 'b-chat', run_id: 'b1', updated_at: '2026-01-06T00:00:00Z' }],
    failed_run_ids: [],
  })
  assert.equal(await reqB, true)
  deferredA.resolve({
    library_id: 'lib-a',
    chats: [{ chat_id: 'late-a', run_id: 'a1', updated_at: '2026-01-10T00:00:00Z' }],
    failed_run_ids: [],
  })
  assert.equal(await reqA, false)
  assert.deepEqual(harness.chats.map(c => c.chat_id), ['b-chat'])

  harness.active = 'lib-a'
  const errReq = harness.refreshChats()
  queue.shift().reject(new Error('503'))
  assert.equal(await errReq, false)
  assert.equal(harness.chatsError, true)
  assert.deepEqual(harness.chats, [])
})

test('Workspace.updateRun skips identical owned summary but keeps status and ownership changes', async () => {
  const createHarness = await loadWorkspaceHarnessFactory()
  const harness = createHarness({ api: {} })
  const baseRun = {
    run_id: 'r1',
    status: 'running',
    created_at: '2026-01-01T00:00:00Z',
    summary: { pages: 10 },
  }
  harness.libraries = [
    { library_id: 'lib-a', name: 'A', archived: false, run_ids: ['r1'], current_run_id: null },
    { library_id: 'lib-b', name: 'B', archived: false, run_ids: [], current_run_id: null },
  ]
  harness.runs = [baseRun]
  const runsRef = harness.runs

  harness.updateRun({
    run_id: 'r1',
    status: 'running',
    created_at: '2026-01-01T00:00:00Z',
    summary: { pages: 10 },
  })
  assert.equal(harness.runs, runsRef)
  assert.equal(harness.shellDraws, 0)
  assert.equal(harness.buildListRefreshes, 0)
  assert.equal(harness.refreshes, 0)

  harness.updateRun({ ...baseRun, summary: { pages: 10 } }, 'lib-b')
  assert.equal(harness.savedLibraries.length, 1)
  assert.equal(harness.shellDraws, 1)
  assert.equal(harness.buildListRefreshes, 1)

  harness.updateRun({ ...baseRun, status: 'ready' })
  assert.equal(harness.refreshes, 1)
  assert.equal(harness.shellDraws, 2)
  assert.equal(harness.buildListRefreshes, 2)
})
