import type { Run, UncheckedRange } from './api/contracts'
import { button, node, type Dialog } from './dom'

export const uncheckedLabel = '部分资料未核查'

export function uncheckedRanges(run?: Run) {
  return run?.status === 'ready' && run.unchecked?.length ? run.unchecked : undefined
}

export function uncheckedNotice(ranges: UncheckedRange[], dialog: Dialog) {
  const open = button('查看未核查片段', () => {
    const list = node('ul', 'unchecked-list')
    for (const { doc_id, name, batch_id, fragment_id, start, end } of ranges) {
      const lines = start === end ? String(start) : `${start}–${end}`
      list.append(node('li', '', node('strong', '', name),
        node('div', 'muted', `批次 ${batch_id} · 片段 ${fragment_id} · 中文第 ${lines} 行 · 资料编号 ${doc_id}`)))
    }
    dialog.show(uncheckedLabel, node('div', '',
      node('p', 'muted', '以下片段在构建阶段未完成核查。行号对应标准中文文本，范围含首尾。'), list))
  }, 'chip')
  open.setAttribute('aria-haspopup', 'dialog')
  return node('div', 'row notice unchecked-notice', node('strong', '', uncheckedLabel), open)
}
