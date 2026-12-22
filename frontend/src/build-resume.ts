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
  /^解疑进度：已查\s*(\d+)\s*\/\s*(\d+)\s*项，待查名额\s*(\d+)\s*项，未处理\s*(\d+)\s*项（全清单\s*(\d+)\s*项）(?:。(.*)|[，；](.*)。?|（(.*)）。?)$/
const unselectedRe = /(?:未入选(?:名额|项)?[：:\s]*(\d+)|(\d+)\s*项未入选)/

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

export function runOverview(detail: RunDetail): HTMLElement {
  let latestProgress: ResolverProgress | null = null
  let latestEventAt = ''
  let latestEventSeq = -Infinity
  const extractorBatches = new Set<string>()
  const analyzerBatches = new Set<string>()

  for (const ev of detail.events) {
    const at = typeof ev.at === 'string' ? ev.at.trim() : ''
    if (at && ev.seq >= latestEventSeq) {
      latestEventSeq = ev.seq
      latestEventAt = at
    }
    const parsed = parseResolverProgress(ev)
    if (parsed && (!latestProgress || parsed.seq >= latestProgress.seq)) {
      latestProgress = parsed
    }
    if (ev.batch_state === 'succeeded' && typeof ev.batch === 'string') {
      const batchId = ev.batch.trim()
      if (batchId) {
        const stage = batchStage(ev)
        if (stage === 'extractor') extractorBatches.add(batchId)
        else if (stage === 'analyzer') analyzerBatches.add(batchId)
      }
    }
  }

  const reusedRaw: unknown = detail.reused_batches
  let reusedCount = 0
  if (typeof reusedRaw === 'number' && Number.isFinite(reusedRaw) && reusedRaw > 0) {
    reusedCount = Math.floor(reusedRaw)
  } else if (Array.isArray(reusedRaw)) {
    const reusedIds = new Set<string>()
    for (const item of reusedRaw) {
      if (typeof item === 'string') {
        const id = item.trim()
        if (id && !extractorBatches.has(id) && !analyzerBatches.has(id)) reusedIds.add(id)
      }
    }
    reusedCount = reusedIds.size
  }

  const hasBatchCounts = extractorBatches.size > 0 || analyzerBatches.size > 0 || reusedCount > 0
  const panel = node('section', 'panel')
  if (!latestProgress && !hasBatchCounts) {
    panel.hidden = true
    setAttr(panel, 'hidden', '')
    return panel
  }

  const updatedAt = latestEventAt || (detail.run.finished_at ? detail.run.finished_at.trim() : '')
  panel.append(node('div', 'row',
    node('h2', '', '执行概览'),
    updatedAt !== '' && node('span', 'muted', `更新时间 ${updatedAt}`)))

  if (latestProgress) {
    panel.append(node('div', 'row',
      node('span', 'tag', `解疑已查 ${integer.format(latestProgress.checked)} / ${integer.format(latestProgress.target)} 项`),
      node('span', 'chip', `待查名额 ${integer.format(latestProgress.quota)} 项`),
      node('span', 'chip', `未处理 ${integer.format(latestProgress.pending)} 项`),
      node('span', 'chip', `全清单 ${integer.format(latestProgress.total)} 项`),
      latestProgress.unselected !== null && node('span', 'chip', `未入选 ${integer.format(latestProgress.unselected)} 项`)))
  }

  if (hasBatchCounts) {
    panel.append(node('div', 'row',
      extractorBatches.size > 0 && node('span', 'chip', `提取已完成 ${integer.format(extractorBatches.size)} 批`),
      analyzerBatches.size > 0 && node('span', 'chip', `核查已完成 ${integer.format(analyzerBatches.size)} 批`),
      reusedCount > 0 && node('span', 'chip', `复用批次 ${integer.format(reusedCount)} 批`)))
    if (reusedCount > 0 && (extractorBatches.size > 0 || analyzerBatches.size > 0)) {
      panel.append(node('p', 'muted', '复用批次与本段已完成批次分开统计，避免重复计算。'))
    }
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
