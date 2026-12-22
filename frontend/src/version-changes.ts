import { actionKey, api, ApiError } from './api/client'
import type { Library, Page } from './api/contracts'
import type { VersionChanges } from './api/maintenance'
import { button, dateTime, Dialog, loading, node, problem } from './dom'
import { comparePageBodies } from './maintenance-comparison'
import { documentReader, evidenceReader } from './reading'
import { duplicateSourceNames, sourceLabel } from './source-label'
import { uncheckedNotice } from './unchecked'
import { withdrawalIssues } from './withdrawal-scope'
import './maintenance.css'

const statusLabels: Record<VersionChanges['status'], string> = {
  candidate: '待启用', current: '当前使用', historical: '曾经启用', discarded: '已放弃',
}

type VersionActions = {
  /** 启用走工作台的同一入口，与概览切换使用相同前置条件。 */
  activate(confirmUnresolved?: boolean): Promise<void>
  /** 版本状态发生变化后重新读工作台。 */
  refresh(): Promise<void>
}

export function openVersionChanges(dialog: Dialog, library: Library, id: string, actions: VersionActions) {
  const title = '版本差异预览'
  const content = node('div', 'maintenance-dialog')
  const show = () => dialog.show(title, content)
  let request = 0
  const isOpen = () => content.isConnected && dialog.element.open
  const drillDown = (caption: string, body: HTMLElement) => dialog.show(caption, node('div', 'maintenance-dialog',
    button('返回差异预览', show, 'link'), body))

  function pageHistory(version: string, pageId: string, candidate: Page | null, back: () => void) {
    const history = node('div')
    const display = (body: HTMLElement) => drillDown('基础版知识页历史', node('div', '',
      button('返回正文对照', back, 'link'), body))
    const load = async () => {
      history.replaceChildren(loading('正在读取基础版修订…'))
      try {
        const items = await api.pageRevisions(library.library_id, version, pageId)
        history.replaceChildren(node('p', 'muted', `基础版本 ${version} · 页面 ${pageId}`),
          ...items.map(item => button(`${['human', 'user'].includes(item.actor) ? '人工修订 · ' : ''}${item.title} · ${dateTime(item.created_at)} · ${item.revision_id}`,
            () => void openRevision(item.revision_id), 'line')))
        if (items.length === 0) history.append(node('p', '', '基础版暂无可查修订。'))
      } catch (error) { history.replaceChildren(problem(error, () => void load())) }
    }
    const openRevision = async (revisionId: string) => {
      const body = node('div', '', button('返回基础版修订列表', () => display(history), 'link'), loading('正在读取历史正文…'))
      display(body)
      const status = body.lastElementChild
      try {
        const revision = await api.pageRevision(library.library_id, version, pageId, revisionId)
        if (revision.page_id !== pageId || revision.revision_id !== revisionId) throw new Error('修订与所选页面不一致。')
        status?.remove()
        body.append(node('p', '', `${revision.title} · 历史任务 ${revision.run_id} · ${dateTime(revision.created_at)}`),
          comparePageBodies(revision.content, candidate?.markdown ?? null, '所选历史修订', '目标版正文'),
          node('h4', '', '历史正文引证'),
          ...revision.evidence.map((item, index) => button(`第 ${index + 1} 条 · 正文第 ${item.start}–${item.end} 行`, () =>
            display(node('div', '', button('返回历史正文', () => display(body), 'link'),
              evidenceReader(revision.run_id, item.cid))), 'chip')))
        if (revision.evidence.length === 0) body.append(node('p', '', '此修订没有可展示的引证。'))
      } catch (error) { status?.replaceWith(problem(error, () => void openRevision(revisionId))) }
    }
    display(history)
    void load()
  }

  function compare(preview: VersionChanges, pageId: string) {
    const result = node('div', '', loading('正在读取两版正文与引证…'))
    const before = preview.base_run_id && !preview.added_page_ids.includes(pageId)
      ? api.page(preview.base_run_id, pageId) : Promise.resolve(null)
    const after = preview.retired_page_ids.includes(pageId) ? Promise.resolve(null) : api.page(id, pageId)
    drillDown('知识页前后对照', result)
    const citations = (label: string, page: Page | null, version: string | null) => node('section', '',
      node('h4', '', label), page && version && page.citations.length ? node('div', 'row',
        ...page.citations.map((citation, index) => button(`引用 ${index + 1}`, () => {
          dialog.show('引用详情', node('div', '', button('返回正文对照', () => drillDown('知识页前后对照', result), 'link'),
            evidenceReader(version, citation)))
        }, 'chip'))) : node('p', 'muted', '此侧没有可展示的引证。'))
    void Promise.allSettled([before, after]).then(results => {
      const get = (reply: PromiseSettledResult<Page | null>) => {
        if (reply.status === 'rejected') { result.append(problem(reply.reason)); return null }
        if (reply.value && reply.value.page.page_id !== pageId) {
          result.append(problem(new Error('正文与所选页面编号不一致。')))
          return null
        }
        return reply.value
      }
      result.replaceChildren(node('p', 'muted', `页面编号 · ${pageId}`))
      const old = get(results[0])
      const candidate = get(results[1])
      result.append(comparePageBodies(old?.markdown ?? null, candidate?.markdown ?? null,
        old ? `基础版 · ${old.page.title}` : '基础版', candidate ? `候选版 · ${candidate.page.title}` : '候选版'),
      citations('基础版引证', old, preview.base_run_id), citations('候选版引证', candidate, id))
      const base = preview.base_run_id
      if (base && preview.operation === 'withdraw_source' && !preview.added_page_ids.includes(pageId)) {
        result.append(button('基础版修订历史', () => pageHistory(base, pageId, candidate,
          () => drillDown('知识页前后对照', result)), 'chip'))
      }
    })
  }

  function pageGroup(preview: VersionChanges, label: string, ids: string[]) {
    return node('details', '', node('summary', '', `${label} · ${ids.length}`),
      ids.length > 0 && node('ul', 'maintenance-run-list', ...ids.map(pageId => node('li', '',
        button(`${pageId} · 查看两版`, () => compare(preview, pageId), 'link')))))
  }

  function documents(label: string, ids: string[] | undefined, version: string | null, full = false) {
    const summary = node('summary', '', full ? label : `${label} · ${ids?.length ?? '尚未算出'}`)
    const result = node('details', '', summary)
    if (!version || (!full && !ids?.length)) return result
    const body = node('ul', 'maintenance-run-list', ...(ids ?? []).map(doc => node('li', '', doc)))
    result.append(body)
    const load = async () => {
      try {
        const detail = await api.run(version)
        if (detail.run.run_id !== version) throw new Error('原件清单与预览中的版本不一致。')
        const names = duplicateSourceNames(detail.documents)
        const byId = new Map(detail.documents.map(doc => [doc.doc_id, doc]))
        if (full) summary.textContent = `${label} · ${detail.documents.length}`
        body.replaceChildren(...(ids ?? detail.documents.map(doc => doc.doc_id)).map(docId => {
          const doc = byId.get(docId)
          return node('li', '', doc ? button(sourceLabel(doc, names), () =>
            drillDown('原件详情', documentReader({ version, document: doc, label: sourceLabel(doc, names) })), 'link') : docId)
        }))
      } catch (error) { body.append(problem(error)) }
    }
    result.addEventListener('toggle', () => { if (result.open) void load() }, { once: true })
    return result
  }

  function render(preview: VersionChanges) {
    const controls = node('div', 'row end')
    const feedback = node('div')
    const discard = button('放弃候选', () => {
      const notice = node('div', 'notice', node('p', '', '放弃后此候选不能启用，当前版本仍在使用。'))
      const confirm = button('确认放弃', async () => {
        if (confirm.disabled || !isOpen()) return
        confirm.disabled = discard.disabled = activate.disabled = true
        try {
          await api.discardVersion(id, actionKey())
          await actions.refresh()
          if (isOpen()) dialog.close()
        } catch (error) {
          if (!isOpen()) return
          feedback.append(problem(error))
          const stateUnknown = error instanceof ApiError && (error.status === 409 || error.receiptUncertain)
          if (stateUnknown) {
            feedback.append(button('刷新版本状态', async () => {
              await actions.refresh()
              if (isOpen()) dialog.close()
            }, 'chip'))
          } else {
            confirm.disabled = discard.disabled = false
            activate.disabled = waitingForConfirmation && !confirmIssues.checked
          }
        }
      }, 'danger')
      notice.append(node('div', 'row', button('取消', () => feedback.replaceChildren(), 'chip'), confirm))
      feedback.replaceChildren(notice)
    }, 'chip')
    const confirmIssues = node('input')
    confirmIssues.type = 'checkbox'
    const activate = button('设为当前', async () => {
      if (activate.disabled || !isOpen()) return
      activate.disabled = discard.disabled = true
      feedback.replaceChildren(loading('正在切换当前版本…'))
      try {
        await actions.activate(confirmIssues.checked || undefined)
        if (isOpen()) dialog.close()
      } catch (error) {
        if (!isOpen()) return
        feedback.replaceChildren(problem(error))
        if (error instanceof ApiError && (error.status === 409 || error.receiptUncertain)) {
          feedback.append(button('刷新版本后重新选择', async () => {
            await actions.refresh()
            if (isOpen()) dialog.close()
          }, 'chip'))
        } else {
          activate.disabled = preview.unresolved.length > 0 && !confirmIssues.checked
          discard.disabled = false
        }
      }
    }, 'primary')
    const withdrawal = preview.operation === 'withdraw_source'
    const waitingForConfirmation = preview.status === 'candidate' && preview.unresolved.length > 0
    if (waitingForConfirmation) {
      activate.disabled = true
      confirmIssues.addEventListener('change', () => { activate.disabled = !confirmIssues.checked || discard.disabled })
    }
    controls.append(button('关闭预览', () => dialog.close(), 'chip'))
    if (preview.status === 'candidate') controls.append(discard, activate)
    else if (preview.status === 'historical') controls.append(activate)

    content.replaceChildren(
      node('p', '', `${library.name} · ${statusLabels[preview.status]}`),
      node('p', 'muted', `基础版本 ${preview.base_run_id ?? '无'} · 目标版本 ${id}`),
      documents('新增原件', preview.added_doc_ids, id),
      documents('退出原件', preview.removed_doc_ids, preview.base_run_id),
      ...(withdrawal ? [
        documents('基础版原件清单', undefined, preview.base_run_id, true),
        documents('目标版原件清单', undefined, id, true),
        documents('首轮受影响的存续原件', preview.affected_doc_ids, id),
        documents('补查新增的原件', preview.late_doc_ids, id),
      ] : []),
      pageGroup(preview, '新增知识页', preview.added_page_ids),
      pageGroup(preview, '退出知识页', preview.retired_page_ids),
      pageGroup(preview, '重写知识页', preview.rebuild_page_ids),
      pageGroup(preview, '变更知识页', preview.changed_page_ids),
      pageGroup(preview, '引证变化', preview.citation_changed_page_ids),
      ...(preview.unchecked.length > 0 ? [uncheckedNotice(preview.unchecked, dialog)] : []),
      ...((withdrawal || preview.unresolved.length > 0) ? [withdrawalIssues(preview.unresolved,
        pageId => compare(preview, pageId),
        waitingForConfirmation ? node('label', 'check', confirmIssues, '我已核对并接受本候选所列存疑范围') : undefined)] : []),
      feedback, controls)
  }

  const load = async () => {
    const token = ++request
    content.replaceChildren(loading('正在读取版本差异…'))
    try {
      const preview = await api.versionChanges(id)
      if (preview.run_id !== id || preview.library_id !== library.library_id) throw new Error('差异预览与所选知识库或版本不一致。')
      if (token === request && isOpen()) render(preview)
    } catch (error) {
      if (token === request && isOpen()) content.replaceChildren(problem(error, () => void load()))
    }
  }
  show()
  void load()
}
