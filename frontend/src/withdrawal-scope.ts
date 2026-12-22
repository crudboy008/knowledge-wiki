import type { Run, UnresolvedRelation } from './api/contracts'
import { button, node } from './dom'

export function withdrawalIssues(issues: UnresolvedRelation[] | null | undefined,
  openPage?: (pageId: string) => void, confirmation?: HTMLElement) {
  return node('section', 'notice', node('h3', '', '已识别的来源疑点'),
    issues == null ? node('p', '', '尚未算出。') : issues.length === 0 ? node('p', '', '本次未识别到疑点。')
      : node('ul', '', ...issues.map(issue => {
        const pageId = issue.page_id
        const title = pageId ? `${issue.name}（${pageId}）` : issue.name
        return node('li', '', pageId && openPage ? button(title, () => openPage(pageId), 'link') : title,
          ` · ${issue.reason}`, issue.doc_ids.length > 0 && ` · 原件 ${issue.doc_ids.join('、')}`)
      })),
    node('p', 'muted', '未登记的转述可能仍然存在。'), confirmation)
}

export function withdrawalScope(run: Run, showPreview?: () => void) {
  const ranges: Array<[string, string[] | null | undefined]> = [
    ['首轮受影响的存续原件', run.affected_doc_ids], ['补查新增的原件', run.late_doc_ids],
    ['退出知识页', run.retired_page_ids], ['从头重写的知识页', run.rebuild_page_ids],
  ]
  return node('section', 'panel', node('h2', '', '撤回范围'),
    node('p', '', `退出原件 · ${run.doc_id ?? '未取得'}　基础版本 · ${run.base_run_id ?? '未取得'}`),
    ...ranges.map(([label, ids]) => node('details', '',
      node('summary', '', `${label} · ${ids == null ? '尚未算出' : ids.length}`),
      ids && node('ul', 'maintenance-run-list', ...ids.map(id => node('li', '', id))))),
    withdrawalIssues(run.unresolved), showPreview && button('查看页面对照与历史依据', showPreview, 'chip'))
}
