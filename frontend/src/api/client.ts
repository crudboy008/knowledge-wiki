import type {
  Answer, Archives, Ask, Build, Chat, Chats, Evidence, Gaps, Library, LibraryCreate, LibraryUpdate, Page, Pages, Problem, Run,
  ResumePreview, RetrievalEvent, RunDetail, Runs, Samples, Sources, Text, Turn, Turns, WithdrawReceipt,
} from './contracts'
import type { MaintenanceReceipt, ManagedPage, PageChange, PageRevision, PageRevisionDetail, VersionChanges } from './maintenance'
import type { TracePageResult, TraceQuery, TraceView } from './build-trace'

export interface RunOverview {
  run_id: string
  document_count: number
  page_count: number
  documents: RunDetail['documents']
}

export interface RunDocuments {
  run_id: string
  documents: RunDetail['documents']
}

export interface LibraryChats {
  library_id: string
  chats: Chats
  failed_run_ids: string[]
}

export class ApiError extends Error {
  constructor(
    /** HTTP 状态码，未收到响应为零。 */
    readonly status: number,
    /** 服务端返回的结构化错误，无有效报文时为空。 */
    readonly problem: Problem | null,
    /** 写入收到成功状态，但未得到契约规定的可读回执。 */
    private readonly invalidReceipt = false,
  ) {
    super(invalidReceipt ? '提交回执无法读取。' : problem?.message ?? (status === 404
      ? '服务暂未提供此接口，请确认后端已启动后重试。'
      : '暂时无法连接服务，请检查后端后重试。'))
  }

  get receiptUncertain() {
    return this.invalidReceipt || this.status === 0
      || (this.status >= 500 && this.problem?.code !== 'MODEL_UNAVAILABLE')
  }
}

function endpoint(path: string, query: Record<string, string | number> = {}) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) params.set(key, String(value))
  return `/api/v1${path}${params.size ? `?${params}` : ''}`
}

type Receipt<T> = {
  /** 服务端受理或完成该动作的约定状态码。 */
  status: number
  /** 核对后续读取资源所需的回执字段，删除成功时省略。 */
  validate?: (value: unknown) => value is T
}

async function request<T>(url: string, init?: RequestInit, receipt?: Receipt<T>): Promise<T> {
  let response
  try {
    response = await fetch(url, { ...init, cache: 'no-store' })
  } catch {
    throw new ApiError(0, null)
  }
  if (receipt?.status === 204 && response.status === 204) return undefined as T
  const body: unknown = await response.json().catch(() => null)
  if (response.ok && receipt && (response.status !== receipt.status || !receipt.validate?.(body))) {
    throw new ApiError(response.status, null, true)
  }
  if (!response.ok || body === null) {
    const problem = isProblem(body) ? body : null
    throw new ApiError(response.status, problem)
  }
  return body as T
}

const record = (value: unknown): value is Record<string, unknown> =>
  Boolean(value && typeof value === 'object' && !Array.isArray(value))
const text = (value: unknown) => typeof value === 'string'
const identifier = (value: unknown) => typeof value === 'string' && value.length > 0
const positiveInteger = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value > 0
const nullableText = (value: unknown) => value === null || text(value)
const nullableCount = (value: unknown) => value === null || value === 0 || positiveInteger(value)

function isProblem(value: unknown): value is Problem {
  return record(value) && identifier(value.code) && text(value.message) && identifier(value.request_id)
    && typeof value.retryable === 'boolean' && Array.isArray(value.items) && value.items.every(text)
}

function isLibrary(value: unknown): value is Library {
  return record(value) && identifier(value.library_id) && identifier(value.name) && text(value.description)
    && typeof value.favorite === 'boolean' && typeof value.archived === 'boolean'
    && typeof value.evaluation === 'boolean' && Array.isArray(value.run_ids) && value.run_ids.every(identifier)
    && (value.current_run_id === null || value.run_ids.includes(value.current_run_id))
    && [value.candidate_run_ids, value.discarded_run_ids].every(ids => ids === undefined
      || (Array.isArray(ids) && ids.every(id => identifier(id) && (value.run_ids as unknown[]).includes(id))))
}

function isRun(value: unknown): value is Run {
  return record(value) && identifier(value.run_id) && typeof value.status === 'string'
    && ['queued', 'running', 'ready', 'failed', 'incomplete', 'cancelled'].includes(value.status)
    && nullableText(value.version_name) && nullableText(value.phase)
    && identifier(value.created_at) && nullableText(value.finished_at) && typeof value.cancel_requested === 'boolean'
}

function isChat(value: unknown): value is Chat {
  return record(value) && identifier(value.chat_id) && identifier(value.run_id)
    && text(value.title) && identifier(value.updated_at)
}

function isLocator(value: unknown) {
  return record(value) && positiveInteger(value.start) && positiveInteger(value.end)
    && value.start <= value.end && text(value.excerpt)
}

function isEvidence(value: unknown): value is Evidence {
  return record(value) && identifier(value.cid) && identifier(value.doc_id)
    && isLocator(value.zh) && (value.original === null || isLocator(value.original))
    && nullableText(value.as_of) && nullableText(value.basis)
}

export function isRetrievalEvent(value: unknown): value is RetrievalEvent {
  return record(value) && identifier(value.title) && identifier(value.detail)
    && (value.call_id === undefined || identifier(value.call_id))
}

function isPreviousRetrieval(value: unknown) {
  return record(value) && identifier(value.stream_id) && (value.status === 'failed' || value.status === 'stopped')
    && (value.elapsed_ms === undefined || nullableCount(value.elapsed_ms))
    && Array.isArray(value.retrieval_events) && value.retrieval_events.every(isRetrievalEvent)
}

export function isAnswer(value: unknown, mode: Answer['mode']): value is Answer {
  if (!record(value) || value.mode !== mode || !identifier(value.stream_id)
    || typeof value.status !== 'string' || !['queued', 'running', 'done', 'failed', 'stopped'].includes(value.status)
    || !Array.isArray(value.citations) || !value.citations.every(isEvidence)
    || !nullableCount(value.elapsed_ms) || !nullableCount(value.tokens)
    || !Array.isArray(value.trace) || !value.trace.every(identifier)
    || (value.retrieval_events !== undefined &&
      (!Array.isArray(value.retrieval_events) || !value.retrieval_events.every(isRetrievalEvent)))) return false
  const previous = value.previous_retrievals
  if (previous !== undefined) {
    if (!Array.isArray(previous) || (mode === 'wiki' && previous.length) || !previous.every(isPreviousRetrieval)) return false
    const streams = new Set(previous.map(item => item.stream_id))
    if (streams.has(value.stream_id) || streams.size !== previous.length) return false
  }
  if (value.status !== 'done') {
    return value.answer === null && value.evidence === null && value.citations.length === 0
      && (value.status === 'failed' ? isProblem(value.error) : value.error === null)
  }
  if (!identifier(value.answer) || value.error !== null) return false
  const count = value.citations.length
  if (new Set(value.citations.map(citation => citation.cid)).size !== count) return false
  switch (value.evidence) {
    case 'unverified': return true // 无引用或有部分未核验，已核验的部分仍可查看。
    case 'cited':
    case 'supported':
    case 'partial':
    case 'conflict': return count > 0
    case 'missing':
    case 'clarify': return count === 0
    default: return false
  }
}

function isTurn(value: unknown): value is Turn {
  if (!record(value) || !identifier(value.chat_id) || !positiveInteger(value.turn_no) || !identifier(value.question)
    || (value.resolved_question !== null && !identifier(value.resolved_question)) || !isAnswer(value.wiki, 'wiki')) return false
  const hasGap = value.wiki.status === 'done' && (value.wiki.evidence === 'partial' || value.wiki.evidence === 'missing')
  if (hasGap ? !identifier(value.gap) : value.gap !== null) return false
  return value.raw === null || (['done', 'failed', 'stopped'].includes(value.wiki.status)
    && isAnswer(value.raw, 'raw') && value.wiki.stream_id !== value.raw.stream_id)
}

/** 读取当前页面加载时固定的实例号，无 DOM 环境安全返回空串。 */
function readPageInstance(): string {
  if (typeof document === 'undefined' || typeof document.querySelector !== 'function') return ''
  const meta = document.querySelector('meta[name="wiki-instance"]') as HTMLMetaElement | null
  if (!meta) return ''
  const raw = typeof meta.getAttribute === 'function' ? meta.getAttribute('content') : meta.content
  return typeof raw === 'string' ? raw.trim() : ''
}

/** 固定到当前页面加载时的实例号，禁止旧提交自动刷新或换号重交。 */
const pageInstance = readPageInstance()

/** 构造桌面问答 POST 请求，保留动作号并附带当前页面固定实例号。 */
function chatPost(body?: object, key?: string): RequestInit {
  const init = json('POST', body, key)
  const headers = new Headers(init.headers)
  if (pageInstance) headers.set('X-Wiki-Instance', pageInstance)
  return { ...init, headers }
}

function json(method: 'POST' | 'PATCH', body?: object, key?: string): RequestInit {
  const headers = new Headers()
  if (key) headers.set('Idempotency-Key', key)
  if (!body) return { method, headers }
  headers.set('Content-Type', 'application/json')
  return { method, headers, body: JSON.stringify(body) }
}

export function actionKey() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), value => value.toString(16).padStart(8, '0')).join('')
}

export function buildForm(input: Build) {
  if (input.confirmed !== true) throw new Error('提交构建前必须确认资料可以外发。')
  const form = new FormData()
  form.append('confirmed', 'true')
  if (input.sample_id !== undefined) form.append('sample_id', input.sample_id)
  if (input.resume_run_id !== undefined) form.append('resume_run_id', input.resume_run_id)
  if (input.resume_stage !== undefined) form.append('resume_stage', input.resume_stage)
  if (input.preview_digest !== undefined) form.append('preview_digest', input.preview_digest)
  // 仅续跑携带预览摘要时附带额外授权轮次多值字段。
  if (input.preview_digest && input.resume_run_id && input.extra_rounds) {
    for (const round of input.extra_rounds) form.append('extra_rounds', round)
  }
  if (input.operation === 'append') form.append('operation', input.operation)
  if (input.allow_same_name === true) form.append('allow_same_name', 'true')
  if (input.base_run_id !== undefined) {
    form.append('base_run_id', input.base_run_id)
    if (input.operation !== 'append') {
      for (const id of input.keep_ids?.length ? input.keep_ids : ['']) form.append('keep_ids', id)
    }
  }
  for (const file of input.files ?? []) form.append('files', file, file.name)
  if (input.version_name) form.append('version_name', input.version_name)
  return form
}

const library = (id: string) => `/libraries/${encodeURIComponent(id)}`
const managedPage = (id: string, page: string) => `${library(id)}/pages/${encodeURIComponent(page)}`
const isMaintenanceReceipt = (v: unknown): v is MaintenanceReceipt => record(v) && identifier(v.run_id)
const run = (id: string) => `/runs/${encodeURIComponent(id)}`
const chat = (id: string) => `/chats/${encodeURIComponent(id)}`
const turn = (id: string, no: number) => `${chat(id)}/turns/${no}`

export const api = {
  libraries: () => request<Library[]>(endpoint('/libraries'), undefined,
    { status: 200, validate: (v): v is Library[] => Array.isArray(v) && v.every(isLibrary) }),
  createLibrary: (input: LibraryCreate) => request<Library>(endpoint('/libraries'), json('POST', input),
    { status: 201, validate: isLibrary }),
  updateLibrary: (id: string, input: LibraryUpdate, key?: string) => request<Library>(
    endpoint(library(id)), json('PATCH', input, key),
    { status: 200, validate: (v): v is Library => isLibrary(v) && v.library_id === id }),
  samples: () => request<Samples>(endpoint('/samples')),
  runs: () => request<Runs>(endpoint('/runs')),
  run: (id: string, quick = false) => request<RunDetail>(endpoint(`${run(id)}${quick ? '?view=progress' : ''}`)),
  runOverview: (id: string) => request<RunOverview>(endpoint(`/runs/${encodeURIComponent(id)}/overview`)),
  runDocuments: (id: string) => request<RunDocuments>(endpoint(`/runs/${encodeURIComponent(id)}/documents`)),
  withdrawSource: (id: string, input: { base_run_id: string; doc_id: string; confirmed: boolean }, key: string) =>
    request<WithdrawReceipt>(endpoint(`${library(id)}/source-withdrawals`), json('POST', input, key), {
      status: 202,
      validate: (v): v is WithdrawReceipt => record(v) && identifier(v.run_id) && v.operation === 'withdraw_source'
        && v.base_run_id === input.base_run_id && v.doc_id === input.doc_id,
    }),
  versionChanges: (id: string) => request<VersionChanges>(endpoint(`${run(id)}/changes`)),
  discardVersion: (id: string, key: string) => request<MaintenanceReceipt>(
    endpoint(`${run(id)}/discard`), json('POST', undefined, key), {
      status: 200,
      validate: (v): v is MaintenanceReceipt => isMaintenanceReceipt(v) && v.run_id === id,
    }),
  managedPages: (id: string, version: string, includeDeleted = false) => request<ManagedPage[]>(
    endpoint(`${library(id)}/pages`, { run_id: version, ...(includeDeleted ? { include_deleted: 'true' } : {}) })),
  pageRevisions: (id: string, version: string, page: string) => request<PageRevision[]>(
    endpoint(`${managedPage(id, page)}/revisions`, { run_id: version })),
  pageRevision: (id: string, version: string, page: string, revision: string) => request<PageRevisionDetail>(
    endpoint(`${managedPage(id, page)}/revisions/${encodeURIComponent(revision)}`, { run_id: version })),
  changePage: (id: string, page: string, input: PageChange, key: string) => request<MaintenanceReceipt>(
    endpoint(`${managedPage(id, page)}/changes`), json('POST', input, key),
    { status: 202, validate: isMaintenanceReceipt }),
  resumePreview: (id: string, libraryId: string) => request<ResumePreview>(endpoint(`${run(id)}/resume-preview`), {
    headers: { 'X-Library-Id': libraryId },
  }),
  trace: <View extends TraceView>(id: string, view: View, query: TraceQuery, signal?: AbortSignal) =>
    request<TracePageResult<View>>(endpoint(`${run(id)}/trace`, { view, ...query }), signal ? { signal } : undefined),
  build: (input: Build, key: string, libraryId?: string) => request<Run>(endpoint('/runs'), {
    method: 'POST', headers: { 'Idempotency-Key': key, ...(libraryId ? { 'X-Library-Id': libraryId } : {}) }, body: buildForm(input),
  }, { status: 202, validate: isRun }),
  renameVersion: (id: string, name: string) => request<Run>(endpoint(run(id)), json('PATCH', { name }),
    { status: 200, validate: (value): value is Run => isRun(value) && value.run_id === id }),
  cancel: (id: string, key: string) => request<Run>(endpoint(`${run(id)}/cancel`), json('POST', undefined, key),
    { status: 202, validate: (value): value is Run => isRun(value) && value.run_id === id }),
  runEvents: (id: string, after: number) => endpoint(`${run(id)}/events`, { after }),
  text: (id: string, doc: string, lang: Text['lang']) =>
    request<Text>(endpoint(`${run(id)}/documents/${encodeURIComponent(doc)}`, { lang })),
  citation: (id: string, citation: string) => request<Evidence>(endpoint(`${run(id)}/citations/${encodeURIComponent(citation)}`)),
  pages: (id: string, q = '') => request<Pages>(endpoint(`${run(id)}/pages`, q ? { q } : {})),
  page: (id: string, page: string) => request<Page>(endpoint(`${run(id)}/pages/${encodeURIComponent(page)}`)),
  gaps: (id: string) => request<Gaps>(endpoint(`${run(id)}/gaps`)),
  chats: (id: string) => request<Chats>(endpoint('/chats', { run_id: id })),
  libraryChats: (libraryId: string) => request<LibraryChats>(endpoint(`/libraries/${encodeURIComponent(libraryId)}/chats`)),
  chat: (id: string) => request<Chat>(endpoint(chat(id))),
  newChat: (id: string, key: string) => request<Chat>(endpoint('/chats'), chatPost({ run_id: id }, key),
    { status: 201, validate: (value): value is Chat => isChat(value) && value.run_id === id }),
  renameChat: (id: string, name: string) => request<Chat>(endpoint(chat(id)), json('PATCH', { name }),
    { status: 200, validate: (value): value is Chat => isChat(value) && value.chat_id === id }),
  deleteChat: (id: string) => request<void>(endpoint(chat(id)), { method: 'DELETE' }, { status: 204 }),
  sources: (id: string) => request<Sources>(endpoint(`${chat(id)}/sources`)),
  turns: async (id: string): Promise<Turns> => {
    const value: unknown = await request(endpoint(`${chat(id)}/turns`))
    if (!Array.isArray(value) || !value.every(item => isTurn(item) && item.chat_id === id)) {
      throw new Error('会话轮次无法核对。')
    }
    return value
  },
  turn: async (id: string, no: number): Promise<Turn> => {
    const value: unknown = await request(endpoint(turn(id, no)))
    if (!isTurn(value) || value.chat_id !== id || value.turn_no !== no) throw new Error('轮次详情无法核对。')
    return value
  },
  ask: (id: string, input: Ask, key: string) => request<Turn>(endpoint(`${chat(id)}/turns`), chatPost(input, key),
    { status: 202, validate: (value): value is Turn => isTurn(value) && value.chat_id === id }),
  compare: (id: string, no: number, key: string, previousStream?: string) => {
    const init = chatPost(undefined, key)
    const retryStream = previousStream?.trim()
    if (retryStream) {
      const headers = new Headers(init.headers)
      headers.set('X-Wiki-Retry-Stream', retryStream)
      init.headers = headers
    }
    return request<Turn>(endpoint(`${turn(id, no)}/compare`), init, {
      status: 202,
      validate: (value): value is Turn => isTurn(value) && value.chat_id === id && value.turn_no === no && value.raw !== null,
    })
  },
  stop: (id: string, no: number, stream: string, key: string) =>
    request<Turn>(endpoint(`${turn(id, no)}/stop`, { stream_id: stream }), chatPost(undefined, key), {
      status: 202,
      validate: (value): value is Turn => isTurn(value) && value.chat_id === id && value.turn_no === no
        && (value.wiki.stream_id === stream || value.raw?.stream_id === stream),
    }),
  answerEvents: (id: string, no: number, stream: string, after: number) =>
    endpoint(`${turn(id, no)}/events`, { stream_id: stream, after }),
  archives: () => request<Archives>(endpoint('/archives')),
}
