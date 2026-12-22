import type { BuildHistory, ResumeCounts, ResumeDownstreamStage, ResumePreview, RunDetail } from './api/contracts'
import { durationText } from './build-usage'
import { button, node } from './dom'

const integer = new Intl.NumberFormat('zh-CN')
const count = (value: number | null | undefined) => value == null ? '未知' : integer.format(value)
const duration = (value: number | null) => value == null ? '未知' : durationText(value)

const downstreamNames: Record<ResumeDownstreamStage, string> = {
  resolver: '集中解疑',
  analyzer: '核查',
  organizer: '全库整理',
}
const downstreamStages = Object.keys(downstreamNames) as ResumeDownstreamStage[]

export function restartStagesKnown(preview: ResumePreview) {
  const { executed_stages, restart_stages, delivery_status } = preview
  if (preview.local_publish !== undefined) {
    return preview.local_publish === true && Array.isArray(restart_stages) && !restart_stages.length &&
      Array.isArray(executed_stages) && executed_stages.includes('organizer') &&
      executed_stages.every(stage => Object.hasOwn(downstreamNames, stage)) &&
      delivery_status === 'confirmed' && preview.pending_checks === 0
  }
  return Array.isArray(executed_stages) && executed_stages.length > 0 &&
    executed_stages.every(stage => Object.hasOwn(downstreamNames, stage)) &&
    Array.isArray(restart_stages) && restart_stages.length > 0 && restart_stages.length <= downstreamStages.length &&
    downstreamStages.slice(-restart_stages.length).every((stage, i) => stage === restart_stages[i]) &&
    (restart_stages.length === downstreamStages.length ||
      (delivery_status === 'confirmed' && executed_stages.includes('resolver') &&
       Number.isInteger(preview.pending_checks) && (preview.pending_checks ?? -1) >= 0 &&
       restart_stages.includes('analyzer') === ((preview.pending_checks ?? 0) > 0))) &&
    (delivery_status === 'confirmed' || delivery_status === 'uncertain')
}

export function resumeCounts(data: Partial<ResumeCounts>) {
  return node('ul', '',
    node('li', '', `原件数 ${count(data.source_documents)}`),
    node('li', '', `复用提取批数 ${count(data.reused_batches)}`),
    node('li', '', `冻结疑问数 ${count(data.frozen_issues)}`),
    node('li', '', `隔离改动数 ${count(data.isolated_changes)}`),
    node('li', '', `重建派生视图数 ${count(data.derived_views)}`),
    node('li', '', `待核查批数 ${count(data.pending_checks)}`))
}

export function restartHeading(preview: ResumePreview) {
  if (preview.local_publish) return '本机复核并登记'
  if (preview.restart_stages[0] === 'analyzer') return '从待核查批次续接'
  if (preview.restart_stages[0] === 'organizer') return '从整理续接'
  return '从原提取汇合点重新开始'
}

export function restartSummary(preview: ResumePreview) {
  if (preview.local_publish) return node('section', '', resumeCounts(preview),
    node('p', '', '整理已交付，保留旧任务。本次只复验候选及登记状态，不发出模型请求。'))
  const stages = (values: ResumeDownstreamStage[]) => values.map(stage => downstreamNames[stage]).join('、')
  return node('section', '', resumeCounts(preview),
    node('p', '', `${preview.successor_run_id ? '最近后继' : '原任务'}已进入 ${stages(preview.executed_stages)}。`),
    node('p', '', `本次将重新执行 ${stages(preview.restart_stages)}，整理与发布按本轮结果判定。`),
    node('p', '', '沿用原计划和成功提取。' + (preview.restart_stages.includes('resolver')
      ? '按原冻结清单继续查证，再核查和整理。'
      : preview.restart_stages.includes('analyzer') ? '保留已核实的解疑和核查结果，只补核待查批次。'
      : '解疑和核查均已完成，只继续整理。') + '新的模型请求会消耗模型额度。'),
    node('p', preview.delivery_status === 'uncertain' ? 'notice' : '', preview.delivery_status === 'uncertain'
      ? '旧请求送达终态未明。需先按原渠道条件核实，旧请求不会补发。'
      : '旧请求送达终态已核实。确认将创建新任务，保留旧任务及其用量记录。'))
}

type HistorySegment = BuildHistory['segments'][number]
type RunEvent = RunDetail['events'][number]

type ResolverProgress = {
  checked: number
  target: number
  quota: number
  pending: number
  total: number
  unselected: number | null
  seq: number
}

const isKnownCount = (value: number | null | undefined): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0

const setAttr = (el: HTMLElement, name: string, value: string) => {
  if (typeof el.setAttribute === 'function') el.setAttribute(name, value)
}

const clearNode = (el: HTMLElement) => {
  if (typeof el.replaceChildren === 'function') {
    el.replaceChildren()
    return
  }
  while (el.firstChild && typeof el.removeChild === 'function') el.removeChild(el.firstChild)
  if (Array.isArray(el.children)) (el.children as unknown[]).length = 0
  el.textContent = ''
}

const compactToken = (value: number): string => {
  const fmt = (n: number, suffix: string) => {
    const text = n >= 100 ? Math.round(n).toString() : n.toFixed(1).replace(/\.0$/, '')
    return `${text}${suffix}`
  }
  if (value >= 999_500_000) return fmt(value / 1_000_000_000, 'B')
  if (value >= 999_500) return fmt(value / 1_000_000, 'M')
  if (value >= 1_000) return fmt(value / 1_000, 'K')
  return integer.format(value)
}

const tokenSpan = (value: number): HTMLElement => {
  const exact = integer.format(value)
  const el = node('strong', '', compactToken(value))
  el.title = exact
  setAttr(el, 'title', exact)
  return el
}

const dedupeSegments = (segments: HistorySegment[]): HistorySegment[] => {
  const list: HistorySegment[] = []
  const indexById = new Map<string, number>()
  for (const seg of segments) {
    const existingIdx = indexById.get(seg.run_id)
    if (existingIdx === undefined) {
      indexById.set(seg.run_id, list.length)
      list.push(seg)
    } else {
      const prev = list[existingIdx]
      if (prev) {
        list[existingIdx] = {
          ...prev,
          elapsed_ms: seg.elapsed_ms ?? prev.elapsed_ms,
          requests: seg.requests ?? prev.requests,
          input_tokens: seg.input_tokens ?? prev.input_tokens,
          output_tokens: seg.output_tokens ?? prev.output_tokens,
        }
      }
    }
  }
  return list
}

const sumSegmentMetric = (
  segments: HistorySegment[],
  pick: (seg: HistorySegment) => number | null,
): { total: number; known: number; segments: number } => {
  let total = 0
  let known = 0
  for (const seg of segments) {
    const val = pick(seg)
    if (isKnownCount(val)) {
      total += val
      known += 1
    }
  }
  return { total, known, segments: segments.length }
}

const resumeUsageSummary = (
  history: BuildHistory,
  current: string,
  statusLabel: (status: string) => string,
): HTMLElement => {
  const uniqueSegments = dedupeSegments(history.segments)
  const currentSeg = uniqueSegments.find(seg => seg.run_id === current) ?? null
  const historyCount = currentSeg ? uniqueSegments.length - 1 : uniqueSegments.length

  const reqSum = sumSegmentMetric(uniqueSegments, seg => seg.requests)
  const inSum = sumSegmentMetric(uniqueSegments, seg => seg.input_tokens)
  const outSum = sumSegmentMetric(uniqueSegments, seg => seg.output_tokens)

  const partialSuffix = (known: number, total: number) =>
    known < total ? `（仅已知 ${known}/${total} 段）` : ''

  const buildTotalView = (): HTMLElement => {
    const scope = currentSeg
      ? `整次累计 · 共 ${uniqueSegments.length} 段（含已选本段 #${current} 与 ${historyCount} 段历史）`
      : `整次累计 · 共 ${uniqueSegments.length} 段历史`
    const timeChips: HTMLElement[] = []
    if (isKnownCount(history.elapsed_ms)) timeChips.push(node('span', 'chip', `总经过 ${durationText(history.elapsed_ms)}`))
    if (isKnownCount(history.active_ms)) timeChips.push(node('span', 'chip', `总运行 ${durationText(history.active_ms)}`))
    if (isKnownCount(history.model_ms)) timeChips.push(node('span', 'chip', `模型耗时 ${durationText(history.model_ms)}`))

    const usageChips: HTMLElement[] = []
    if (reqSum.known > 0) {
      usageChips.push(node('span', 'chip', `累计请求 ${integer.format(reqSum.total)}${partialSuffix(reqSum.known, reqSum.segments)}`))
    }
    if (inSum.known > 0) {
      usageChips.push(node('span', 'chip', '累计输入词元 ', tokenSpan(inSum.total), partialSuffix(inSum.known, inSum.segments)))
    }
    if (outSum.known > 0) {
      usageChips.push(node('span', 'chip', '累计输出词元 ', tokenSpan(outSum.total), partialSuffix(outSum.known, outSum.segments)))
    }

    return node('div', '',
      node('p', 'muted', scope),
      timeChips.length > 0 && node('div', 'row', ...timeChips),
      usageChips.length > 0
        ? node('div', 'row', ...usageChips)
        : node('p', 'muted', '暂无已知真实用量'))
  }

  const buildCurrentView = (): HTMLElement => {
    const scope = currentSeg
      ? `已选本段 #${currentSeg.run_id} · ${statusLabel(currentSeg.status)}`
      : `已选本段 #${current}（未见于续接历史段）`
    const chips: HTMLElement[] = []
    if (currentSeg && isKnownCount(currentSeg.elapsed_ms)) {
      chips.push(node('span', 'chip', `本段耗时 ${durationText(currentSeg.elapsed_ms)}`))
    }
    if (currentSeg && isKnownCount(currentSeg.requests)) {
      chips.push(node('span', 'chip', `本段请求 ${integer.format(currentSeg.requests)}`))
    }
    if (currentSeg && isKnownCount(currentSeg.input_tokens)) {
      chips.push(node('span', 'chip', '本段输入词元 ', tokenSpan(currentSeg.input_tokens)))
    }
    if (currentSeg && isKnownCount(currentSeg.output_tokens)) {
      chips.push(node('span', 'chip', '本段输出词元 ', tokenSpan(currentSeg.output_tokens)))
    }

    return node('div', '',
      node('p', 'muted', scope),
      chips.length > 0 ? node('div', 'row', ...chips) : node('p', 'muted', '本段暂无已知真实用量'))
  }

  const body = node('div', '')
  let totalBtn: HTMLElement
  let currentBtn: HTMLElement

  const renderMode = (mode: 'total' | 'current') => {
    totalBtn.className = mode === 'total' ? 'tag' : 'chip'
    currentBtn.className = mode === 'current' ? 'tag' : 'chip'
    setAttr(totalBtn, 'aria-pressed', String(mode === 'total'))
    setAttr(currentBtn, 'aria-pressed', String(mode === 'current'))
    clearNode(body)
    body.append(mode === 'total' ? buildTotalView() : buildCurrentView())
  }

  totalBtn = button('整次累计', () => renderMode('total'), 'tag')
  currentBtn = button('本段', () => renderMode('current'), 'chip')
  renderMode('total')

  return node('div', '', node('div', 'row', totalBtn, currentBtn), body)
}

const resolverProgressRe =
  /^解疑进度：已查\s*(\d+)\s*\/\s*(\d+)\s*项，待查名额\s*(\d+)\s*项，未处理\s*(\d+)\s*项（全清单\s*(\d+)\s*项）(?:。(.*)|[，；](.*)。?|（(.*)）。?)?$/
const unselectedRe = /(?:未入选(?:名额|项)?[：:\s]*(\d+)|(\d+)\s*项未入选)/
const isoDateTimeRe =
  /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:(Z)|([+-])(\d{2}):?(\d{2}))?$/i
const issueStatusPrefixRe =
  /^(?:[【\[]\s*(已解决|当前材料不足|材料不足|待复核|未处理|未入选|未进入处理范围|核查新增)\s*[】\]]\s*(?:[:：\-—|·]\s*)?|(已解决|当前材料不足|材料不足|待复核|未处理|未入选|未进入处理范围|核查新增)(?:$|\s*[:：\-—|·]\s*|\s+))/
const resolverCheckSummaryRe =
  /^集中解疑完成时已解决\s*(\d+)\s*项、材料不足\s*(\d+)\s*项、未处理\s*(\d+)\s*项[。.]?$/

type OverviewTone = 'ok' | 'active' | 'warn' | 'reused' | 'neutral' | 'muted'
type IssueBucket = 'resolved' | 'insufficient' | 'pending' | 'unselected' | 'analyzer_added' | 'review' | 'other'
type ResolverBreakdown = {
  resolved: number
  insufficient: number
}

const setDataAttr = (el: HTMLElement, prop: string, attrName: string, value: string) => {
  if (el.dataset) el.dataset[prop] = value
  setAttr(el, attrName, value)
}

const formatLocalDateTime = (raw: unknown): string | null => {
  if (typeof raw !== 'string') return null
  const trimmed = raw.trim()
  const match = trimmed.match(isoDateTimeRe)
  if (!match) return null
  const yearStr = match[1]
  const monthStr = match[2]
  const dayStr = match[3]
  const hourStr = match[4]
  const minuteStr = match[5]
  const secondStr = match[6]
  if (!yearStr || !monthStr || !dayStr || !hourStr || !minuteStr || !secondStr) return null
  const year = Number(yearStr)
  const month = Number(monthStr)
  const day = Number(dayStr)
  const hour = Number(hourStr)
  const minute = Number(minuteStr)
  const second = Number(secondStr)
  if (month < 1 || month > 12 || hour > 23 || minute > 59 || second > 59) return null
  const maxDay = new Date(year, month, 0).getDate()
  if (day < 1 || day > maxDay) return null
  const frac = match[7]
  const zFlag = match[8]
  const tzSign = match[9]
  const tzHourStr = match[10]
  const tzMinStr = match[11]
  let date: Date
  if (zFlag || tzSign) {
    if (tzSign) {
      const tzH = Number(tzHourStr)
      const tzM = Number(tzMinStr)
      if (!Number.isInteger(tzH) || !Number.isInteger(tzM) || tzH > 23 || tzM > 59) return null
    }
    const msPart = frac ? `.${frac.slice(0, 3).padEnd(3, '0')}` : ''
    const tzPart = zFlag ? 'Z' : `${tzSign}${tzHourStr}:${tzMinStr}`
    date = new Date(`${yearStr}-${monthStr}-${dayStr}T${hourStr}:${minuteStr}:${secondStr}${msPart}${tzPart}`)
  } else {
    const ms = frac ? Number(frac.slice(0, 3).padEnd(3, '0')) : 0
    date = new Date(year, month - 1, day, hour, minute, second, ms)
  }
  if (Number.isNaN(date.getTime())) return null
  const pad2 = (n: number) => String(n).padStart(2, '0')
  const pad4 = (n: number) => String(n).padStart(4, '0')
  return `${pad4(date.getFullYear())}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`
}

const parseResolverProgress = (ev: RunEvent): ResolverProgress | null => {
  const text = typeof ev.message === 'string' ? ev.message.trim() : ''
  const match = text.match(resolverProgressRe)
  if (!match) return null
  const [, checkedRaw, targetRaw, quotaRaw, pendingRaw, totalRaw, tailA, tailB, tailC] = match
  if (
    checkedRaw === undefined ||
    targetRaw === undefined ||
    quotaRaw === undefined ||
    pendingRaw === undefined ||
    totalRaw === undefined
  ) return null
  const tail = (tailA ?? tailB ?? tailC ?? '').trim()
  let unselected: number | null = null
  if (tail !== '') {
    const tailMatch = tail.match(unselectedRe)
    if (!tailMatch) return null
    const rawUnselected = tailMatch[1] ?? tailMatch[2]
    if (rawUnselected === undefined) return null
    unselected = Number(rawUnselected)
  }
  return {
    checked: Number(checkedRaw),
    target: Number(targetRaw),
    quota: Number(quotaRaw),
    pending: Number(pendingRaw),
    total: Number(totalRaw),
    unselected,
    seq: ev.seq,
  }
}

const batchStage = (ev: RunEvent): 'extractor' | 'analyzer' | null => {
  const tags = [ev.agent, ev.phase]
    .filter((v): v is string => typeof v === 'string' && v.trim() !== '')
    .map(v => v.trim().toLowerCase())
  const isExtractor = tags.some(t => t === 'extractor' || t === 'extract' || t === 'extraction' || t === '提取')
  const isAnalyzer = tags.some(t => t === 'analyzer' || t === 'analyze' || t === 'analysis' || t === '核查')
  if (isExtractor && !isAnalyzer) return 'extractor'
  if (isAnalyzer && !isExtractor) return 'analyzer'
  return null
}

const isOrganizerEvent = (ev: RunEvent): boolean => {
  const agent = typeof ev.agent === 'string' ? ev.agent.trim().toLowerCase() : ''
  const phase = typeof ev.phase === 'string' ? ev.phase.trim().toLowerCase() : ''
  return agent === 'organizer' || phase === '整理' || phase === '全库整理' || phase === '全局整理' || phase === '知识整理'
}

const collectPlannedBatches = (plan: RunDetail['plan'], role: 'extractor' | 'analyzer'): Set<string> => {
  const ids = new Set<string>()
  if (!plan || !Array.isArray(plan.steps)) return ids
  for (const step of plan.steps) {
    if (step && step.agent === role && Array.isArray(step.inputs)) {
      for (const input of step.inputs) {
        if (typeof input === 'string') {
          const id = input.trim()
          if (id) ids.add(id)
        }
      }
    }
  }
  return ids
}

const sameBatchSet = (a: ReadonlySet<string>, b: ReadonlySet<string>): boolean => {
  if (a.size !== b.size) return false
  for (const id of a) if (!b.has(id)) return false
  return true
}

const allInBatchSet = (subset: ReadonlySet<string>, superset: ReadonlySet<string>): boolean => {
  for (const id of subset) if (!superset.has(id)) return false
  return true
}

const classifyReportIssueLine = (raw: unknown): IssueBucket => {
  if (typeof raw !== 'string') return 'other'
  const trimmed = raw.trim()
  if (!trimmed) return 'other'
  const parts = trimmed.split(' · ').map(part => part.trim())
  if (parts.some(part => part === '核查新增')) return 'analyzer_added'
  const head = parts[0] ?? ''
  const match = head.match(issueStatusPrefixRe)
  const hit = match?.[1] ?? match?.[2]
  if (hit === '已解决') return 'resolved'
  if (hit === '当前材料不足' || hit === '材料不足') return 'insufficient'
  if (hit === '未入选' || hit === '未进入处理范围') return 'unselected'
  if (hit === '未处理') return 'pending'
  if (hit === '核查新增') return 'analyzer_added'
  if (hit === '待复核') return 'review'
  return 'other'
}

type ChecksBreakdownResult =
  | { kind: 'matched'; breakdown: ResolverBreakdown }
  | { kind: 'conflict' }
  | { kind: 'absent' }

const parseResolverCheckBreakdown = (
  report: RunDetail['report'],
  progress: ResolverProgress,
): ChecksBreakdownResult => {
  if (!report || !Array.isArray(report.checks) || report.checks.length === 0) return { kind: 'absent' }
  let found: { resolved: number; insufficient: number; openIssues: number } | null = null
  for (const entry of report.checks) {
    if (typeof entry !== 'string') continue
    const match = entry.trim().match(resolverCheckSummaryRe)
    if (!match) continue
    const resolvedRaw = match[1]
    const insufficientRaw = match[2]
    const openRaw = match[3]
    if (resolvedRaw === undefined || insufficientRaw === undefined || openRaw === undefined) {
      return { kind: 'conflict' }
    }
    const resolved = Number(resolvedRaw)
    const insufficient = Number(insufficientRaw)
    const openIssues = Number(openRaw)
    if (
      !Number.isSafeInteger(resolved) ||
      !Number.isSafeInteger(insufficient) ||
      !Number.isSafeInteger(openIssues) ||
      resolved < 0 ||
      insufficient < 0 ||
      openIssues < 0
    ) {
      return { kind: 'conflict' }
    }
    if (found) {
      if (found.resolved !== resolved || found.insufficient !== insufficient || found.openIssues !== openIssues) {
        return { kind: 'conflict' }
      }
    } else {
      found = { resolved, insufficient, openIssues }
    }
  }
  if (!found) return { kind: 'absent' }
  const { resolved, insufficient, openIssues } = found
  if (resolved + insufficient !== progress.checked) return { kind: 'conflict' }
  if (openIssues !== progress.pending) return { kind: 'conflict' }
  if (resolved + insufficient + openIssues !== progress.total) return { kind: 'conflict' }
  if (progress.unselected !== null && openIssues !== progress.unselected) return { kind: 'conflict' }
  return { kind: 'matched', breakdown: { resolved, insufficient } }
}

const verifyResolverBreakdown = (
  detail: RunDetail,
  progress: ResolverProgress,
  isResumedRun: boolean,
  resolverDone: boolean,
): ResolverBreakdown | null => {
  if (!resolverDone) return null
  const fromChecks = parseResolverCheckBreakdown(detail.report, progress)
  if (fromChecks.kind === 'matched') return fromChecks.breakdown
  if (fromChecks.kind === 'conflict') return null

  if (progress.checked <= 0 || isResumedRun) return null
  const op = detail.run.operation
  if (op !== undefined && op !== 'build') return null
  const report = detail.report
  if (!report || !Array.isArray(report.issues) || report.issues.length === 0) return null
  if (report.append || report.withdrawal) return null

  let resolved = 0
  let insufficient = 0
  let pending = 0
  let unselected = 0
  let analyzerAdded = 0
  let review = 0
  let other = 0

  for (const line of report.issues) {
    const bucket = classifyReportIssueLine(line)
    if (bucket === 'resolved') resolved += 1
    else if (bucket === 'insufficient') insufficient += 1
    else if (bucket === 'pending') pending += 1
    else if (bucket === 'unselected') unselected += 1
    else if (bucket === 'analyzer_added') analyzerAdded += 1
    else if (bucket === 'review') review += 1
    else other += 1
  }

  if (analyzerAdded > 0 || review > 0 || other > 0) return null
  if (resolved + insufficient !== progress.checked) return null

  const remainingRows = pending + unselected
  const fullRoundMatches =
    progress.checked + progress.pending === progress.total &&
    remainingRows === progress.pending
  if (remainingRows !== 0 && !fullRoundMatches) return null

  return { resolved, insufficient }
}

const buildStageItem = (
  key: 'extractor' | 'resolver' | 'analyzer' | 'organizer',
  label: string,
  tone: OverviewTone,
  ...valueParts: Array<Node | string | false>
): HTMLElement => {
  const valueEl = node('span', 'build-overview-stage-value', ...valueParts)
  const item = node('div', 'build-overview-stage',
    node('span', 'build-overview-stage-label', label),
    valueEl)
  setAttr(item, 'role', 'listitem')
  setDataAttr(item, 'overviewStage', 'data-overview-stage', key)
  setDataAttr(item, 'overviewTone', 'data-overview-tone', tone)
  return item
}

const buildResolverMetric = (
  key: string,
  label: string,
  numText: string,
  unit = '项',
): HTMLElement => {
  const item = node('span', 'build-overview-metric',
    node('span', 'build-overview-metric-label', label),
    ' ',
    node('strong', 'build-overview-metric-num', numText),
    ' ',
    node('span', 'build-overview-metric-unit', unit))
  setDataAttr(item, 'overviewMetric', 'data-overview-metric', key)
  return item
}

export function runOverview(detail: RunDetail): HTMLElement {
  const events = Array.isArray(detail.events) ? detail.events : []
  let latestProgress: ResolverProgress | null = null
  let latestEventAtRaw = ''
  let latestEventSeq = -Infinity
  let latestPhase = ''
  let latestPhaseSeq = -Infinity
  let hasOrganizerEvent = false
  const extractorSucceeded = new Set<string>()
  const analyzerSucceeded = new Set<string>()
  const extractorTouched = new Set<string>()
  const analyzerTouched = new Set<string>()

  for (const ev of events) {
    const at = typeof ev.at === 'string' ? ev.at.trim() : ''
    if (at && ev.seq >= latestEventSeq) {
      latestEventSeq = ev.seq
      latestEventAtRaw = at
    }
    const phase = typeof ev.phase === 'string' ? ev.phase.trim() : ''
    if (phase && ev.seq >= latestPhaseSeq) {
      latestPhaseSeq = ev.seq
      latestPhase = phase
    }
    if (isOrganizerEvent(ev)) hasOrganizerEvent = true
    const parsed = parseResolverProgress(ev)
    if (parsed && (!latestProgress || parsed.seq >= latestProgress.seq)) {
      latestProgress = parsed
    }
    if (typeof ev.batch === 'string' && ev.batch_state !== undefined) {
      const batchId = ev.batch.trim()
      if (batchId) {
        const stage = batchStage(ev)
        if (stage === 'extractor') {
          extractorTouched.add(batchId)
          if (ev.batch_state === 'succeeded') extractorSucceeded.add(batchId)
        } else if (stage === 'analyzer') {
          analyzerTouched.add(batchId)
          if (ev.batch_state === 'succeeded') analyzerSucceeded.add(batchId)
        }
      }
    }
  }

  const reusedRaw: unknown = detail.reused_batches
  let reusedCount = 0
  if (typeof reusedRaw === 'number' && Number.isFinite(reusedRaw) && reusedRaw > 0) {
    reusedCount = Math.floor(reusedRaw)
  } else if (Array.isArray(reusedRaw)) {
    const allReusedIds = new Set<string>()
    const nonOverlappingReusedIds = new Set<string>()
    for (const item of reusedRaw) {
      if (typeof item === 'string') {
        const id = item.trim()
        if (id) {
          allReusedIds.add(id)
          if (!extractorSucceeded.has(id)) nonOverlappingReusedIds.add(id)
        }
      }
    }
    reusedCount =
      detail.resume_stage === 'resolver' && allReusedIds.size > 0 && sameBatchSet(allReusedIds, extractorSucceeded)
        ? allReusedIds.size
        : nonOverlappingReusedIds.size
  }

  const hasEvidence = Boolean(
    latestProgress ||
    extractorSucceeded.size > 0 ||
    analyzerSucceeded.size > 0 ||
    reusedCount > 0 ||
    hasOrganizerEvent,
  )
  const panel = node('section', 'panel build-overview')
  if (!hasEvidence) {
    panel.hidden = true
    setAttr(panel, 'hidden', '')
    return panel
  }

  const runStatus = detail.run.status
  const activePhase = (typeof detail.run.phase === 'string' && detail.run.phase.trim()) || latestPhase
  const isActiveStatus = runStatus === 'running' || runStatus === 'queued'
  const isTerminalProblem = runStatus === 'failed' || runStatus === 'incomplete' || runStatus === 'cancelled'
  const isResumedRun = reusedCount > 0 || Boolean(detail.resume_run_id) || Boolean(detail.resume_stage)

  const runUnchecked = Array.isArray(detail.run.unchecked) ? detail.run.unchecked : undefined
  const reportUnchecked = Array.isArray(detail.report?.unchecked) ? detail.report.unchecked : undefined
  const hasUnchecked = (runUnchecked?.length ?? 0) > 0 || (reportUnchecked?.length ?? 0) > 0
  const hasPendingChecks = typeof detail.pending_checks === 'number' && Number.isFinite(detail.pending_checks) && detail.pending_checks > 0
  const report = detail.report
  const hasReportFailures = Boolean(report && Array.isArray(report.failures) && report.failures.length > 0)
  const hasPartialCoverage = Boolean(
    report &&
    isKnownCount(report.expected) &&
    isKnownCount(report.covered) &&
    report.covered < report.expected,
  )
  const hasReportFullCoverage = Boolean(
    report &&
    isKnownCount(report.expected) &&
    isKnownCount(report.covered) &&
    report.expected > 0 &&
    report.covered === report.expected &&
    !hasReportFailures,
  )

  const hasUnfinishedExtractor = [...extractorTouched].some(id => !extractorSucceeded.has(id))
  const hasUnfinishedAnalyzer = [...analyzerTouched].some(id => !analyzerSucceeded.has(id))
  const plannedExtractorIds = collectPlannedBatches(detail.plan, 'extractor')
  const plannedAnalyzerIds = collectPlannedBatches(detail.plan, 'analyzer')
  const allExtractorInPlan = plannedExtractorIds.size > 0 && allInBatchSet(extractorSucceeded, plannedExtractorIds)
  const allAnalyzerInPlan = plannedAnalyzerIds.size > 0 && allInBatchSet(analyzerSucceeded, plannedAnalyzerIds)

  const isInheritedOperation = Boolean(
    (detail.run.operation !== undefined && detail.run.operation !== 'build') ||
    report?.append ||
    report?.withdrawal,
  )

  const isFullyPublishedUnreused = Boolean(
    runStatus === 'ready' &&
    !isResumedRun &&
    !isInheritedOperation &&
    !hasUnchecked &&
    !hasPendingChecks &&
    hasReportFullCoverage &&
    detail.plan !== null &&
    !hasUnfinishedExtractor &&
    !hasUnfinishedAnalyzer &&
    extractorSucceeded.size > 0 &&
    analyzerSucceeded.size > 0,
  )

  const batchesMatchEachOther = sameBatchSet(extractorSucceeded, analyzerSucceeded)
  const extractorFullTotal = isFullyPublishedUnreused
    ? (allExtractorInPlan && extractorSucceeded.size === plannedExtractorIds.size
      ? plannedExtractorIds.size
      : (plannedExtractorIds.size === 0 && batchesMatchEachOther ? extractorSucceeded.size : null))
    : null
  const analyzerFullTotal = isFullyPublishedUnreused
    ? (allAnalyzerInPlan && analyzerSucceeded.size === plannedAnalyzerIds.size
      ? plannedAnalyzerIds.size
      : (plannedAnalyzerIds.size === 0 && batchesMatchEachOther ? analyzerSucceeded.size : null))
    : null

  // 1. 文档提取
  const allExtractorReusedInResolverResume =
    detail.resume_stage === 'resolver' &&
    reusedCount > 0 &&
    reusedCount === extractorSucceeded.size
  let extractorStage: HTMLElement
  if ((reusedCount > 0 && extractorSucceeded.size === 0) || allExtractorReusedInResolverResume) {
    extractorStage = buildStageItem('extractor', '文档提取', 'reused',
      node('span', 'build-overview-unit', '复用'), ' ',
      node('span', 'build-overview-num', integer.format(reusedCount)), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (reusedCount > 0 && extractorSucceeded.size > 0) {
    extractorStage = buildStageItem('extractor', '文档提取', 'reused',
      node('span', 'build-overview-unit', '本段'), ' ',
      node('span', 'build-overview-num', integer.format(extractorSucceeded.size)), ' ',
      node('span', 'build-overview-unit', '批 · 复用'), ' ',
      node('span', 'build-overview-num', integer.format(reusedCount)), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (extractorFullTotal !== null) {
    extractorStage = buildStageItem('extractor', '文档提取', 'ok',
      node('span', 'build-overview-mark', '✓'), ' ',
      node('span', 'build-overview-num', `${integer.format(extractorSucceeded.size)}/${integer.format(extractorFullTotal)}`), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (!isResumedRun && extractorSucceeded.size > 0 && allExtractorInPlan && plannedExtractorIds.size > extractorSucceeded.size) {
    extractorStage = buildStageItem('extractor', '文档提取', runStatus === 'running' ? 'active' : 'warn',
      node('span', 'build-overview-unit', '已完成'), ' ',
      node('span', 'build-overview-num', `${integer.format(extractorSucceeded.size)}/${integer.format(plannedExtractorIds.size)}`), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (extractorSucceeded.size > 0) {
    const tone: OverviewTone = runStatus === 'running' && activePhase === '提取'
      ? 'active'
      : (hasUnfinishedExtractor || isTerminalProblem) ? 'warn' : 'neutral'
    extractorStage = buildStageItem('extractor', '文档提取', tone,
      node('span', 'build-overview-unit', '已完成'), ' ',
      node('span', 'build-overview-num', integer.format(extractorSucceeded.size)), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (runStatus === 'running' && activePhase === '提取') {
    extractorStage = buildStageItem('extractor', '文档提取', 'active', node('span', 'build-overview-text', '进行中'))
  } else if (runStatus === 'queued') {
    extractorStage = buildStageItem('extractor', '文档提取', 'muted', node('span', 'build-overview-text', '待开始'))
  } else if (extractorTouched.size > 0) {
    extractorStage = buildStageItem('extractor', '文档提取', 'warn', node('span', 'build-overview-text', '未完成'))
  } else {
    extractorStage = buildStageItem('extractor', '文档提取', 'muted', node('span', 'build-overview-text', '未记录'))
  }

  // 2. 集中解疑
  const resolverCountsDone = Boolean(
    latestProgress &&
    latestProgress.quota === 0 &&
    latestProgress.checked === latestProgress.target &&
    latestProgress.checked >= 0,
  )
  const resolverDone = Boolean(
    resolverCountsDone &&
    !(runStatus === 'running' && activePhase === '解疑'),
  )
  let resolverStage: HTMLElement
  if (latestProgress && resolverDone) {
    resolverStage = buildStageItem('resolver', '集中解疑', 'ok',
      node('span', 'build-overview-mark', '✓'), ' ',
      node('span', 'build-overview-num', `${integer.format(latestProgress.checked)}/${integer.format(latestProgress.target)}`), ' ',
      node('span', 'build-overview-unit', '项'))
  } else if (latestProgress) {
    resolverStage = buildStageItem('resolver', '集中解疑', isActiveStatus ? 'active' : 'warn',
      node('span', 'build-overview-unit', '已查'), ' ',
      node('span', 'build-overview-num', `${integer.format(latestProgress.checked)}/${integer.format(latestProgress.target)}`), ' ',
      node('span', 'build-overview-unit', '项'))
  } else if (runStatus === 'running' && activePhase === '解疑') {
    resolverStage = buildStageItem('resolver', '集中解疑', 'active', node('span', 'build-overview-text', '进行中'))
  } else if (isActiveStatus) {
    resolverStage = buildStageItem('resolver', '集中解疑', 'muted', node('span', 'build-overview-text', '待开始'))
  } else {
    resolverStage = buildStageItem('resolver', '集中解疑', 'muted', node('span', 'build-overview-text', '未记录'))
  }

  // 3. 内容核查
  let analyzerStage: HTMLElement
  if (analyzerFullTotal !== null) {
    analyzerStage = buildStageItem('analyzer', '内容核查', 'ok',
      node('span', 'build-overview-mark', '✓'), ' ',
      node('span', 'build-overview-num', `${integer.format(analyzerSucceeded.size)}/${integer.format(analyzerFullTotal)}`), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (!isResumedRun && analyzerSucceeded.size > 0 && allAnalyzerInPlan && plannedAnalyzerIds.size > analyzerSucceeded.size) {
    analyzerStage = buildStageItem('analyzer', '内容核查', runStatus === 'running' ? 'active' : 'warn',
      node('span', 'build-overview-unit', '已完成'), ' ',
      node('span', 'build-overview-num', `${integer.format(analyzerSucceeded.size)}/${integer.format(plannedAnalyzerIds.size)}`), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (analyzerSucceeded.size > 0) {
    const tone: OverviewTone = runStatus === 'running' && activePhase === '核查'
      ? 'active'
      : (hasUnchecked || hasPartialCoverage || hasUnfinishedAnalyzer || isTerminalProblem) ? 'warn' : 'neutral'
    analyzerStage = buildStageItem('analyzer', '内容核查', tone,
      node('span', 'build-overview-unit', '已完成'), ' ',
      node('span', 'build-overview-num', integer.format(analyzerSucceeded.size)), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (runStatus === 'running' && activePhase === '核查') {
    analyzerStage = buildStageItem('analyzer', '内容核查', 'active', node('span', 'build-overview-text', '进行中'))
  } else if (isActiveStatus) {
    analyzerStage = buildStageItem('analyzer', '内容核查', 'muted', node('span', 'build-overview-text', '待开始'))
  } else if (hasPendingChecks) {
    analyzerStage = buildStageItem('analyzer', '内容核查', 'warn',
      node('span', 'build-overview-unit', '待核查'), ' ',
      node('span', 'build-overview-num', integer.format(detail.pending_checks ?? 0)), ' ',
      node('span', 'build-overview-unit', '批'))
  } else if (analyzerTouched.size > 0) {
    analyzerStage = buildStageItem('analyzer', '内容核查', 'warn', node('span', 'build-overview-text', '未完成'))
  } else {
    analyzerStage = buildStageItem('analyzer', '内容核查', 'muted', node('span', 'build-overview-text', '未记录'))
  }

  // 4. 知识整理
  let organizerStage: HTMLElement
  if (runStatus === 'ready' && hasOrganizerEvent) {
    organizerStage = buildStageItem('organizer', '知识整理', 'ok',
      node('span', 'build-overview-mark', '✓'), ' ',
      node('span', 'build-overview-text', '已完成'))
  } else if (runStatus === 'running' && (activePhase === '整理' || activePhase === '发布检查' || hasOrganizerEvent)) {
    organizerStage = buildStageItem('organizer', '知识整理', 'active', node('span', 'build-overview-text', '进行中'))
  } else if (isActiveStatus) {
    organizerStage = buildStageItem('organizer', '知识整理', 'muted', node('span', 'build-overview-text', '待开始'))
  } else if (hasOrganizerEvent) {
    organizerStage = buildStageItem('organizer', '知识整理', 'warn', node('span', 'build-overview-text', '未完成'))
  } else {
    organizerStage = buildStageItem('organizer', '知识整理', 'muted', node('span', 'build-overview-text', '未记录'))
  }

  // 标题与本地更新时间（禁止 ISO 原文；非法时间不展示）
  const updatedAtFormatted =
    (latestEventAtRaw ? formatLocalDateTime(latestEventAtRaw) : null) ??
    formatLocalDateTime(detail.run.finished_at)

  panel.append(node('div', 'build-overview-head',
    node('h2', 'build-overview-title', '执行概览'),
    updatedAtFormatted !== null && node('span', 'build-overview-updated', `更新时间 ${updatedAtFormatted}`)))

  const stageGrid = node('div', 'build-overview-stages',
    extractorStage, resolverStage, analyzerStage, organizerStage)
  setAttr(stageGrid, 'role', 'list')
  panel.append(stageGrid)

  if (!allExtractorReusedInResolverResume && reusedCount > 0 && (extractorSucceeded.size > 0 || analyzerSucceeded.size > 0)) {
    panel.append(node('p', 'build-overview-note', '复用批次与本段已完成批次分开统计，避免重复计算。'))
  }

  if (latestProgress) {
    const metrics: HTMLElement[] = [
      buildResolverMetric('candidates', '候选疑问', integer.format(latestProgress.total)),
    ]
    if (resolverDone) {
      const breakdown = verifyResolverBreakdown(detail, latestProgress, isResumedRun, resolverDone)
      if (breakdown) {
        metrics.push(
          buildResolverMetric('resolved', '已解决', integer.format(breakdown.resolved)),
          buildResolverMetric('insufficient', '材料不足', integer.format(breakdown.insufficient)),
        )
      } else {
        metrics.push(
          buildResolverMetric('checked', '已查', `${integer.format(latestProgress.checked)}/${integer.format(latestProgress.target)}`),
        )
      }
      const unselectedCount = latestProgress.unselected !== null
        ? (latestProgress.checked + latestProgress.unselected === latestProgress.total ? latestProgress.unselected : null)
        : (latestProgress.checked + latestProgress.pending === latestProgress.total ? latestProgress.pending : null)
      if (unselectedCount !== null) {
        metrics.push(buildResolverMetric('unselected', '未入选', integer.format(unselectedCount)))
      } else {
        metrics.push(buildResolverMetric('pending', '未处理', integer.format(latestProgress.pending)))
      }
    } else {
      metrics.push(
        buildResolverMetric('checked', '已查', `${integer.format(latestProgress.checked)}/${integer.format(latestProgress.target)}`),
        buildResolverMetric('quota', '待查名额', integer.format(latestProgress.quota)),
        buildResolverMetric('pending', '未处理', integer.format(latestProgress.pending)),
      )
      if (latestProgress.unselected !== null && latestProgress.unselected !== latestProgress.pending) {
        metrics.push(buildResolverMetric('unselected', '未入选', integer.format(latestProgress.unselected)))
      }
    }
    panel.append(node('div', 'build-overview-resolver',
      node('span', 'build-overview-resolver-label', '本轮集中解疑'),
      node('div', 'build-overview-metrics', ...metrics)))
  }

  return panel
}

export function resumeHistory(history: BuildHistory, current: string,
  statusLabel: (status: string) => string, runLink: (id: string, label: string) => HTMLElement) {
  const panel = node('section', 'panel', node('h2', '', '整条续接链'),
    node('ul', '',
      node('li', '', `经过时间 ${duration(history.elapsed_ms)}`),
      node('li', '', `运行时间（各段区间并集）${duration(history.active_ms)}`),
      node('li', '', `段间间隔 ${duration(history.gap_ms)}`),
      node('li', '', `模型请求时间（实际请求区间并集）${duration(history.model_ms)}`))
  )
  panel.append(resumeUsageSummary(history, current, statusLabel))
  if (history.segments.length) {
    panel.append(node('h3', '', '各段实际用量'), node('ol', '', ...history.segments.map(segment => {
      const isCurrent = segment.run_id === current
      const title = `${isCurrent ? '本段' : '构建'} #${segment.run_id}`
      return node('li', '',
        isCurrent ? node('strong', '', title) : runLink(segment.run_id, title),
        node('span', '', ` · ${statusLabel(segment.status)} · ${duration(segment.elapsed_ms)}`),
        node('p', '', `实发请求 ${count(segment.requests)} · 输入词元 ${count(segment.input_tokens)} · 输出词元 ${count(segment.output_tokens)}`))
    })))
  }
  if (history.gaps.length) panel.append(node('h3', '', '历史记录缺口'),
    node('ul', '', ...history.gaps.map(gap => node('li', '', gap))))
  return panel
}
