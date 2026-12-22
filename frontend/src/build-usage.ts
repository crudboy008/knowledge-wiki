import type { BuildUsage, RoleUsage, Run } from './api/contracts'
import { button, node } from './dom'

const roleLabels: Record<RoleUsage['agent'], string> = {
  builder: '规划', extractor: '提取', resolver: '解疑', analyzer: '核查', organizer: '整理',
}

const integerFormat = new Intl.NumberFormat('zh-CN')
const secondsFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 })
const tokenUnits = [
  { threshold: 1_000_000_000, divisor: 1_000_000_000, suffix: 'B', cap: false },
  { threshold: 1_000_000, divisor: 1_000_000, suffix: 'M', cap: true },
  { threshold: 1_000, divisor: 1_000, suffix: 'K', cap: true },
] as const

function compactTokenText(value: number) {
  if (!Number.isFinite(value)) return String(value)
  const abs = Math.abs(value)
  const sign = value < 0 ? '-' : ''
  for (const unit of tokenUnits) {
    if (abs < unit.threshold) continue
    const step = unit.divisor / 100
    let hundredths = Math.round(abs / step)
    if (unit.cap && hundredths >= 100_000) hundredths = 99_999
    const whole = Math.floor(hundredths / 100)
    const frac = hundredths % 100
    const fracText = frac === 0 ? '' : `.${String(frac).padStart(2, '0').replace(/0+$/, '')}`
    return `${sign}${whole}${fracText}${unit.suffix}`
  }
  return integerFormat.format(value)
}

function rawDurationText(ms: number) {
  return `${integerFormat.format(ms)} 毫秒`
}

function on(element: HTMLElement, event: string, handler: (event?: Event) => void) {
  if (typeof element.addEventListener === 'function') {
    element.addEventListener(event, handler)
    return
  }
  const prop = `on${event}`
  ;(element as unknown as Record<string, unknown>)[prop] = handler
}

function inspectableValue(display: string, exact: string, rawLabel: string) {
  let hovered = false
  let focused = false
  let pinned = false
  const tip = node('span', 'usage-raw-tip')
  tip.setAttribute('role', 'tooltip')
  tip.hidden = true
  tip.style.display = 'none'
  tip.style.position = 'absolute'
  tip.style.bottom = 'calc(100% + 6px)'
  tip.style.left = '50%'
  tip.style.transform = 'translateX(-50%)'
  tip.style.whiteSpace = 'nowrap'
  tip.style.padding = '3px 8px'
  tip.style.borderRadius = '6px'
  tip.style.border = '1px solid #e2c7a8'
  tip.style.backgroundColor = '#fffaf2'
  tip.style.color = '#8a3d10'
  tip.style.fontSize = '12px'
  tip.style.fontWeight = '500'
  tip.style.lineHeight = '1.4'
  tip.style.boxShadow = '0 4px 12px rgba(74, 46, 20, 0.12)'
  tip.style.pointerEvents = 'none'
  tip.style.zIndex = '20'

  const sync = () => {
    const preview = hovered || focused
    trigger.textContent = pinned ? exact : display
    trigger.setAttribute('aria-pressed', pinned ? 'true' : 'false')
    trigger.style.backgroundColor = pinned ? '#fff3e2' : preview ? '#faf4ea' : 'transparent'
    trigger.style.borderColor = pinned ? '#d96b27' : preview ? '#e3b88f' : 'transparent'
    trigger.style.borderBottomColor = pinned ? '#d96b27' : '#d89b66'
    const showTip = preview && !pinned
    tip.hidden = !showTip
    tip.style.display = showTip ? 'inline-block' : 'none'
    tip.textContent = showTip ? rawLabel : ''
  }

  const trigger = button(display, () => {
    pinned = !pinned
    sync()
  }, 'usage-raw-trigger')
  trigger.title = rawLabel
  trigger.dataset.rawValue = exact
  trigger.dataset.displayValue = display
  trigger.setAttribute('aria-label', `${display}，${rawLabel}`)
  trigger.setAttribute('aria-pressed', 'false')
  trigger.style.backgroundColor = 'transparent'
  trigger.style.border = '1px solid transparent'
  trigger.style.borderBottom = '1px dashed #d89b66'
  trigger.style.borderRadius = '4px'
  trigger.style.color = 'inherit'
  trigger.style.cursor = 'pointer'
  trigger.style.font = 'inherit'
  trigger.style.lineHeight = 'inherit'
  trigger.style.padding = '0 2px'
  trigger.style.margin = '0'
  trigger.style.textAlign = 'inherit'

  on(trigger, 'mouseenter', () => {
    hovered = true
    sync()
  })
  on(trigger, 'mouseleave', () => {
    hovered = false
    sync()
  })
  on(trigger, 'focus', () => {
    focused = true
    sync()
  })
  on(trigger, 'blur', () => {
    focused = false
    sync()
  })
  on(trigger, 'keydown', (event) => {
    if (pinned && event && 'key' in event && (event as KeyboardEvent).key === 'Escape') {
      pinned = false
      sync()
    }
  })

  const wrap = node('span', 'usage-raw-wrap', trigger, tip)
  wrap.style.position = 'relative'
  wrap.style.display = 'inline-flex'
  wrap.style.alignItems = 'center'
  return wrap
}

function tokenValue(value: number | null): string | Node {
  const display = tokenText(value)
  if (value === null) return display
  const exact = integerFormat.format(value)
  return display === exact ? display : inspectableValue(display, exact, `原始值：${exact} 词元`)
}

function durationValue(ms: number): string | Node {
  const display = durationText(ms)
  if (ms <= 0 || ms < 1000) return display
  const exact = rawDurationText(ms)
  return display === exact ? display : inspectableValue(display, exact, `原始值：${exact}`)
}

function budgetAmount(display: string, exact: string | null, rawUnit: string): string | Node {
  if (exact === null || display === exact) return display
  return inspectableValue(display, exact, `原始值：${exact}${rawUnit}`)
}
const percentFormat = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 })
const precisePercentFormat = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 14 })
const microCnyPerYuan = 1_000_000
type UsageValues = Omit<RoleUsage, 'agent'>

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function count(value: unknown, minimum = 0): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= minimum
}

function reportedCount(value: unknown) {
  return value === null || count(value)
}

export function isBuildUsage(value: unknown): value is BuildUsage {
  if (!record(value) || (value.request_limit !== null && !count(value.request_limit, 1))
    || (value.token_limit !== null && !count(value.token_limit, 1))
    || !count(value.time_limit_ms, 1) || !count(value.elapsed_ms)
    || !Array.isArray(value.roles) || value.roles.length !== Object.keys(roleLabels).length) return false
  const { cost_limit_micro_cny: limit, cost_used_micro_cny: used, cost_reserved_micro_cny: reserved } = value
  if ((limit != null || used != null || reserved != null)
    && (!count(limit, 1) || !count(used) || !count(reserved))) return false

  const seen = new Set<string>()
  for (const role of value.roles as unknown[]) {
    if (!record(role) || typeof role.agent !== 'string' || !Object.hasOwn(roleLabels, role.agent)
      || seen.has(role.agent) || !count(role.requests) || !count(role.reported_requests)
      || role.reported_requests > role.requests || !reportedCount(role.input_tokens)
      || !reportedCount(role.output_tokens) || !reportedCount(role.reasoning_tokens)
      || !count(role.estimated_tokens) || !count(role.elapsed_ms)) return false
    if (role.reported_requests > 0 && (role.input_tokens === null || role.output_tokens === null)) return false
    seen.add(role.agent)
  }
  return true
}

function reportedTokens(role: UsageValues) {
  // 输出已包含推理。缺报与网关返回零有不同含义。
  if (role.input_tokens === null && role.output_tokens === null) return null
  return (role.input_tokens ?? 0) + (role.output_tokens ?? 0)
}

export function summarizeBuildUsage(usage: BuildUsage) {
  const sum = (metric: 'requests' | 'reported_requests' | 'estimated_tokens' | 'elapsed_ms') =>
    usage.roles.reduce((total, role) => total + role[metric], 0)
  const sumAvailable = (metric: 'input_tokens' | 'output_tokens') => {
    const values = usage.roles.map(role => role[metric]).filter(value => value !== null)
    return values.length ? values.reduce((total, value) => total + value, 0) : null
  }
  const reasoning = usage.roles.filter(role => role.requests > 0).map(role => role.reasoning_tokens)
  const roleTotal = {
    requests: sum('requests'),
    reported_requests: sum('reported_requests'),
    input_tokens: sumAvailable('input_tokens'),
    output_tokens: sumAvailable('output_tokens'),
    reasoning_tokens: reasoning.length && reasoning.every(value => value !== null)
      ? reasoning.reduce((total, value) => total + value, 0) : null,
    estimated_tokens: sum('estimated_tokens'),
    elapsed_ms: sum('elapsed_ms'),
  }
  const reported = reportedTokens(roleTotal)
  return { roleTotal, reported, budgetTokens: (reported ?? 0) + roleTotal.estimated_tokens }
}

export function budgetRatio(current: number, limit: number) {
  const ratio = current / limit
  const roundedAcrossThreshold = (ratio > 0 && ratio < 0.00005) || (ratio > 1 && ratio < 1.00005)
  return {
    text: (roundedAcrossThreshold ? precisePercentFormat : percentFormat).format(ratio),
    bar: Math.min(100, ratio * 100),
    exceeded: current > limit,
  }
}

function tokenText(value: number | null) {
  return value === null ? '—' : compactTokenText(value)
}

export function durationText(ms: number) {
  if (ms > 0 && ms < 1000) return `${integerFormat.format(ms)} 毫秒`
  if (ms < 60_000) return `${secondsFormat.format(ms / 1000)} 秒`
  const totalSeconds = Math.round(ms / 1000)
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  if (hours > 0) {
    const parts = [`${integerFormat.format(hours)} 小时`]
    if (minutes > 0 || seconds > 0) parts.push(`${minutes} 分`)
    if (seconds > 0) parts.push(`${seconds} 秒`)
    return parts.join(' ')
  }
  return seconds > 0 ? `${minutes} 分 ${seconds} 秒` : `${minutes} 分`
}

function budgetLine(id: string, label: string, current: number, limit: number | null, format: (value: number) => string, rawFormat?: (value: number) => string, rawUnit = '') {
  if (limit === null) {
    const line = node('div', 'usage-budget-line usage-count-line',
      node('span', 'usage-budget-label', label),
      node('span', 'usage-budget-amount', budgetAmount(format(current), rawFormat ? rawFormat(current) : null, rawUnit)))
    line.dataset.usageBudget = id
    return line
  }
  const ratio = budgetRatio(current, limit)
  const fill = node('span', 'usage-budget-fill')
  fill.style.inlineSize = `${ratio.bar}%`
  const track = node('div', 'usage-budget-track', fill)
  track.setAttribute('aria-hidden', 'true')
  const line = node('div', `usage-budget-line${ratio.exceeded ? ' usage-budget-exceeded' : ''}`,
    node('span', 'usage-budget-label', label), track,
    node('span', 'usage-budget-amount', budgetAmount(`${format(current)} / ${format(limit)}`, rawFormat ? `${rawFormat(current)} / ${rawFormat(limit)}` : null, rawUnit)),
    node('span', 'usage-budget-percent', ratio.text))
  line.dataset.usageBudget = id
  return line
}

function summaryItem(label: string, value: string | Node, note?: string | null) {
  return node('div', 'usage-summary-item', node('dt', '', label),
    node('dd', '', value, note && node('small', 'muted', note)))
}

function yuanText(microCny: number) {
  // 先分离整数元与余下微元，保留整数金额的全部有效位。
  const remainder = microCny % microCnyPerYuan
  const yuan = (microCny - remainder) / microCnyPerYuan
  const fraction = String(remainder).padStart(6, '0').replace(/0+$/, '').padEnd(2, '0')
  return `${integerFormat.format(yuan)}.${fraction} 元`
}

function cumulativeCost(usage: BuildUsage) {
  const { cost_limit_micro_cny: limit, cost_used_micro_cny: used, cost_reserved_micro_cny: reserved } = usage
  if (limit == null || used == null || reserved == null) return null
  // 逐项扣减并在零处截断，避免相加超过安全整数范围。
  const available = Math.max(0, Math.max(0, limit - used) - reserved)
  return node('div', 'usage-cost',
    node('h3', 'usage-cost-title', '累计构建费用'),
    node('dl', 'usage-cost-values',
      summaryItem('总预算', yuanText(limit)),
      summaryItem('累计预估费用', yuanText(used)),
      summaryItem('累计预留', yuanText(reserved)),
      summaryItem('可用余量', yuanText(available))),
    node('p', 'usage-legend', '截至本次记录的金额跨构建累计，按高峰价保守估算，输入按缓存未命中计价。实际扣费以官方账单为准。预留包含在途和缺失回执的请求。'))
}

const roleColumns = [
  { label: '请求', format: (role: UsageValues) => integerFormat.format(role.requests) },
  { label: '已报输入', format: (role: UsageValues) => tokenValue(role.input_tokens) },
  { label: '已报输出', format: (role: UsageValues) => tokenValue(role.output_tokens) },
  { label: '其中推理', format: (role: UsageValues) => tokenValue(role.reasoning_tokens) },
  { label: '已报合计', format: (role: UsageValues) => tokenValue(reportedTokens(role)) },
  { label: '估算及预留', format: (role: UsageValues) => tokenValue(role.estimated_tokens) },
  { label: '模型等待', format: (role: UsageValues) => durationValue(role.elapsed_ms) },
]

function usageCell(label: string, value: string | Node, secondary?: string) {
  const mobileLabel = node('span', 'usage-mobile-label', label)
  mobileLabel.setAttribute('aria-hidden', 'true')
  const missingSpan = typeof value === 'string' ? node('span', value === '—' ? 'muted' : '', value) : null
  if (value === '—' && missingSpan) missingSpan.title = '未返回'
  const text = missingSpan ?? (typeof value === 'string' ? node('span', '', value) : value)
  return node('td', '', mobileLabel, node('span', 'usage-cell-value', text,
    secondary && node('small', 'muted', secondary)))
}

function roleRow(key: string, title: string, role: UsageValues) {
  const label = node('th', '', title, key !== 'total' && role.requests === 0 && node('small', 'muted', '未调用'))
  label.scope = 'row'
  const row = node('tr', key === 'total' ? 'usage-role-total' : '', label, ...roleColumns.map((column, index) => {
    const receipt = index === 0 && role.reported_requests < role.requests
      ? `完整 ${integerFormat.format(role.reported_requests)} / ${integerFormat.format(role.requests)}` : undefined
    return usageCell(column.label, column.format(role), receipt)
  }))
  row.dataset.usageRole = key
  return row
}

function roleTable(roles: RoleUsage[], total: UsageValues) {
  const th = (title: string) => {
    const header = node('th', '', title)
    header.scope = 'col'
    return header
  }
  const body = node('tbody')
  for (const [key, title] of Object.entries(roleLabels)) {
    body.append(roleRow(key, title, roles.find(item => item.agent === key)!))
  }
  const table = node('table', 'usage-role-table',
    node('thead', '', node('tr', '', th('角色'), ...roleColumns.map(column => th(column.label)))), body,
    node('tfoot', '', roleRow('total', '合计', total)))
  table.setAttribute('aria-label', '各角色模型用量')
  // 窄屏采用卡片布局，显式保留表格结构，供按表格浏览的辅助技术使用。
  table.setAttribute('role', 'table')
  for (const [tag, role] of [['thead, tbody, tfoot', 'rowgroup'], ['tr', 'row'], ['td', 'cell'],
    ['th[scope="col"]', 'columnheader'], ['th[scope="row"]', 'rowheader']] as const) {
    table.querySelectorAll(tag).forEach(element => element.setAttribute('role', role))
  }
  return table
}

export function modelUsagePanel(run: Run, usage: unknown, expanded: boolean, rememberExpanded: (next: boolean) => void) {
  const title = node('h2', '', '模型消耗统计')
  title.id = 'build-usage-title'
  const panel = node('section', 'panel build-usage', title)
  panel.setAttribute('aria-labelledby', title.id)
  if (!isBuildUsage(usage)) {
    const message = usage != null ? '用量记录暂不可用。'
      : run.status === 'queued' ? '任务正在排队，开始构建后可查看模型用量。'
        : run.status === 'running' ? '正在等待模型用量记录。' : '这次构建没有可展示的模型用量记录。'
    panel.append(node('p', 'muted', message))
    return panel
  }

  const totals = summarizeBuildUsage(usage)
  const { requests, reported_requests: completeReceipts, estimated_tokens: estimated } = totals.roleTotal
  const receipts = `${integerFormat.format(completeReceipts)} / ${integerFormat.format(requests)}`
  const receiptNote = completeReceipts === requests ? null
    : completeReceipts === 0 ? '尚无完整回执' : '部分回执不完整'
  const cost = cumulativeCost(usage)
  const requestsUncapped = usage.request_limit === null
  const tokensUncapped = usage.token_limit === null

  const table = roleTable(usage.roles, totals.roleTotal)
  const rolePanel = node('div', 'usage-roles-content', table)
  rolePanel.id = 'build-usage-roles'
  rolePanel.hidden = !expanded
  const toggle = button('按角色查看', () => {
    rolePanel.hidden = !rolePanel.hidden
    toggle.setAttribute('aria-expanded', String(!rolePanel.hidden))
    rememberExpanded(!rolePanel.hidden)
  }, 'usage-role-toggle')
  toggle.dataset.runId = run.run_id
  toggle.setAttribute('aria-controls', rolePanel.id)
  toggle.setAttribute('aria-expanded', String(expanded))

  panel.append(
    ...(cost ? [cost, node('h3', '', '本次构建用量')] : []),
    node('div', 'usage-budgets',
      budgetLine('requests', requestsUncapped ? '累计模型请求' : '模型请求', requests, usage.request_limit, integerFormat.format),
      budgetLine('tokens', tokensUncapped ? '累计词元' : '词元预算', totals.budgetTokens, usage.token_limit, compactTokenText, integerFormat.format, ' 词元'),
      budgetLine('time', '构建耗时', usage.elapsed_ms, usage.time_limit_ms, durationText, rawDurationText)),
    node('dl', 'usage-summary',
      summaryItem('网关已报 Token（词元）', tokenValue(totals.reported)),
      summaryItem('估算及预留词元', tokenValue(estimated)),
      summaryItem('完整回执 / 总请求', receipts, receiptNote)),
    node('p', 'usage-legend muted', tokensUncapped
      ? '累计词元包含已报输入、输出及估算预留。推理已计入输出。「—」表示用量未返回。'
      : '已报用量为输入与输出之和，推理已计入输出。估算和预留只用于控制预算，实际扣费以账单为准。「—」表示用量未返回。'),
    node('div', 'usage-roles', toggle, rolePanel),
  )
  return panel
}
