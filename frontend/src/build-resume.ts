import type { BuildHistory, ResumeCounts, ResumeDownstreamStage, ResumePreview } from './api/contracts'
import { durationText } from './build-usage'
import { node } from './dom'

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

export function resumeHistory(history: BuildHistory, current: string,
  statusLabel: (status: string) => string, runLink: (id: string, label: string) => HTMLElement) {
  const panel = node('section', 'panel', node('h2', '', '整条续接链'),
    node('ul', '',
      node('li', '', `经过时间 ${duration(history.elapsed_ms)}`),
      node('li', '', `运行时间（各段区间并集）${duration(history.active_ms)}`),
      node('li', '', `段间间隔 ${duration(history.gap_ms)}`),
      node('li', '', `模型请求时间（实际请求区间并集）${duration(history.model_ms)}`)))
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
