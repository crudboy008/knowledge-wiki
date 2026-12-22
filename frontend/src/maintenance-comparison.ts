import { node } from './dom'

/** 比较保留两侧完整正文，缺失一侧以明确的状态反馈。 */
export function comparePageBodies(before: string | null, after: string | null,
  beforeLabel = '基础版正文', afterLabel = '候选版正文') {
  const panel = (label: string, text: string | null) => node('section', '', node('h4', '', label),
    text === null ? node('p', 'muted', '此处没有可读正文。') : node('pre', '', text))
  return node('div', '',
    before !== null && after !== null && node('p', 'muted', before === after ? '两份正文相同。' : '两份正文有差异。'),
    node('div', 'maintenance-compare', panel(beforeLabel, before), panel(afterLabel, after)))
}
