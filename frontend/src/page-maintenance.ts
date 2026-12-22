import { actionKey, api, ApiError } from './api/client'
import type { Library } from './api/contracts'
import type { ManagedPage, PageChange, PageRevision, PageRevisionDetail } from './api/maintenance'
import { button, dateTime, Dialog, loading, node, problem } from './dom'
import { comparePageBodies } from './maintenance-comparison'
import { Pager } from './pager'
import { evidenceReader } from './reading'
import './maintenance.css'

type PageAction = PageChange['action']
const actions: Record<PageAction, string> = { edit: '编辑正文', rename: '改名', delete: '删除页面', restore: '恢复此稿' }
const actionNames: Record<string, string> = { ...actions, create: '创建', baseline: '登记既有正文' }
const actorNames: Record<string, string> = { human: '人工', user: '人工', model: '模型', system: '系统', baseline: '版本基线' }

export function openPageMaintenance(dialog: Dialog, library: Library, base: string,
  onCandidate: (id: string, foreground: boolean) => void, selectedPage?: string) {
  const content = node('div', 'maintenance-dialog')
  const heading = node('p', 'muted', `${library.name} · 历史查阅版本 ${base}`)
  const view = node('div')
  content.append(heading, view)
  const isOpen = () => content.isConnected && dialog.element.open
  let screen = 0

  const pages = async () => api.managedPages(library.library_id, base, true)
  const revisions = (page: string) => api.pageRevisions(library.library_id, base, page)
  const detail = async (page: string, id: string) => {
    const revision = await api.pageRevision(library.library_id, base, page, id)
    if (revision.page_id !== page || revision.revision_id !== id) throw new Error('修订与所选页面不一致。')
    return revision
  }

  function list(onlyDeleted = !selectedPage) {
    const token = ++screen
    view.replaceChildren(loading('正在读取页面历史入口…'))
    void pages().then(items => {
      if (!isOpen() || token !== screen) return
      const search = node('input', 'search')
      search.type = 'search'
      search.placeholder = '搜索页面名称或路径'
      search.setAttribute('aria-label', search.placeholder)
      const deleted = node('input')
      deleted.type = 'checkbox'
      deleted.checked = onlyDeleted
      const pager = new Pager('页', 5)
      const rows = node('div')
      function draw() {
        const key = search.value.trim().toLocaleLowerCase()
        const filtered = items.filter(page => (!deleted.checked || page.deleted)
          && `${page.title} ${page.path}`.toLocaleLowerCase().includes(key))
        rows.replaceChildren(
          ...(filtered.length ? pager.slice(filtered).map(page => button(
            `${page.title} · ${page.path}${page.deleted ? ' · 已删除' : ''}`,
            () => pageView(page), 'line')) : [node('p', 'muted', deleted.checked ? '暂无匹配的已删页面。' : '暂无匹配页面。')]),
          pager.controls(filtered.length, draw))
      }
      const reset = () => { pager.reset(); draw() }
      search.addEventListener('input', reset)
      deleted.addEventListener('change', reset)
      view.replaceChildren(node('div', 'libbar', search, node('label', 'check', deleted, '只看已删页')), rows)
      draw()
    }).catch(error => { if (isOpen() && token === screen) view.replaceChildren(problem(error, () => list(onlyDeleted))) })
  }

  function pageView(page: ManagedPage) {
    const token = ++screen
    const toolbar = node('div', 'row', button('← 页面历史入口', () => list(page.deleted), 'link'))
    const header = node('section', '', node('h3', '', page.title),
      node('p', 'muted', `${page.path} · ${page.page_id}${page.deleted ? ' · 已删除' : ''}`))
    const history = node('section', '', loading('正在读取历史修订…'))
    if (!page.deleted) for (const action of ['edit', 'rename', 'delete'] as const) {
      toolbar.append(button(actions[action], () => editor(page, action), action === 'delete' ? 'danger' : 'chip'))
    }
    view.replaceChildren(toolbar, header, history)
    void revisions(page.page_id).then(items => {
      if (!isOpen() || token !== screen) return
      if (items.some(revision => revision.page_id !== page.page_id)) throw new Error('修订历史与所选页面不一致。')
      history.replaceChildren(node('h3', '', '修订历史'), ...(items.length ? items.map((item: PageRevision) =>
        button(`${actionNames[item.action] ?? '页面修订'} · ${actorNames[item.actor] ?? '操作者未标记'} · ${dateTime(item.created_at)} · ${item.title} · 任务 ${item.run_id}`,
          () => historyDetail(page, item), 'line')) : [node('p', 'muted', '此页暂无可查修订。')]))
    }).catch(error => { if (isOpen() && token === screen) history.replaceChildren(problem(error, () => pageView(page))) })
  }

  async function historyDetail(page: ManagedPage, revision: PageRevision) {
    const token = ++screen
    const back = button('← 返回修订历史', () => pageView(page), 'link')
    view.replaceChildren(back, loading('正在读取完整修订…'))
    try {
      const [previous, current] = await Promise.all([
        detail(page.page_id, revision.revision_id), detail(page.page_id, page.revision_id),
      ])
      if (!isOpen() || token !== screen) return
      view.replaceChildren(back, node('h3', '', previous.title), node('p', 'muted',
        `修订 ${previous.revision_id} · ${previous.path} · 任务 ${previous.run_id} · ${dateTime(previous.created_at)}`),
      comparePageBodies(current.content, previous.content, page.deleted ? '当前版已删除' : '当前正文', '所选历史正文'))
      if (previous.restore_from) view.append(node('p', 'muted', `恢复来源 · ${previous.restore_from}`))
      if (previous.evidence?.length) view.append(node('section', '', node('h4', '', '历史正文引证'),
        node('div', 'row', ...previous.evidence.map((evidence, index) => button(
          `引用 ${index + 1} · 正文第 ${evidence.start}–${evidence.end} 行`, () => {
            dialog.show('历史引证', node('div', '', button('← 返回修订正文', () => dialog.show('知识页维护与历史', content), 'link'),
              evidenceReader(previous.run_id, evidence.cid)))
          }, 'chip')))))
      if (previous.content !== null) {
        view.append(button(actions.restore, () => editor(page, 'restore', previous), 'primary'))
      } else {
        view.append(node('p', 'notice', previous.deleted ? '这是删除记录。请选择一份仍有完整正文的旧修订。'
          : '这份修订未留存完整正文，无法恢复。'))
      }
    } catch (error) {
      if (isOpen() && token === screen) view.replaceChildren(back, problem(error, () => void historyDetail(page, revision)))
    }
  }

  async function editor(page: ManagedPage, action: PageAction, restoring?: PageRevisionDetail) {
    const token = ++screen
    const back = () => restoring ? void historyDetail(page, restoring) : pageView(page)
    const backButton = button('← 返回页面历史', back, 'link')
    view.replaceChildren(backButton, loading('正在核对当前修订…'))
    try {
      const start = await detail(page.page_id, page.revision_id)
      if (!isOpen() || token !== screen) return
      let baseline = start
      let workingBase = base
      let inFlight = false
      let unknown = false
      let recheck = false
      const input = node('textarea')
      input.value = start.content ?? ''
      input.required = true
      const name = node('input')
      name.value = action === 'rename' ? page.path.split('/').at(-1) ?? page.title : ''
      name.required = action === 'rename'
      name.pattern = '[A-Za-z0-9_\\-]+(?:\\.md)?'
      name.title = '可使用字母、数字、下划线和连字符，末尾可带 .md。'
      const restoreName = node('label', 'field', '恢复为其他文件名（字母、数字、下划线或连字符）', name)
      restoreName.hidden = true
      const save = node('button', action === 'delete' ? 'danger' : 'primary', action === 'delete' ? '确认删除并生成候选' : '保存为候选')
      save.type = 'submit'
      const errorBox = node('div')
      const comparison = node('div')
      const baseLabel = node('p', 'muted', `本次基础版本 · ${workingBase}`)
      const review = () => { save.disabled = inFlight || unknown || recheck || (action === 'edit' && start.content === null) }
      const form = node('form', '', node('h3', '', `${actions[action]} · ${page.title}`),
        baseLabel,
        node('p', 'muted', '操作只生成待启用候选。当前版本和原件继续保留。'),
        action === 'edit' && node('label', 'field', '正文（Markdown）', input),
        action === 'rename' && node('label', 'field', '新的页面文件名（字母、数字、下划线或连字符）', name),
        action === 'delete' && node('p', 'notice', '确认生成删除此页的候选。历史修订仍可查。'),
        action === 'restore' && restoring !== undefined && comparePageBodies(start.content, restoring.content, '当前正文', '待恢复正文'),
        action === 'restore' && restoreName,
        comparison, errorBox, node('div', 'row end', button('取消', back, 'chip'), save))
      if (action === 'edit' && start.content === null) {
        errorBox.replaceChildren(node('p', 'notice', '此版没有可读的完整正文，无法打开编辑。'))
      }
      const reloadForConflict = async () => {
        comparison.replaceChildren(loading('正在核对最新页面内容…'))
        try {
          const libraryNow = (await api.libraries()).find(item => item.library_id === library.library_id)
          const live = libraryNow?.current_run_id
          if (!live) throw new Error('无法核实当前版本，请刷新工作台。')
          const latest = (await api.managedPages(library.library_id, live, true)).find(item => item.page_id === page.page_id)
          if (!latest) throw new Error('当前版本已无法定位此页，请重新打开知识页面。')
          const checked = await api.pageRevision(library.library_id, live, page.page_id, latest.revision_id)
          if (checked.page_id !== page.page_id || checked.revision_id !== latest.revision_id) {
            throw new Error('返回的最新修订与所选页面不一致。')
          }
          const available = action !== 'restore' || live === workingBase
            || (await api.pageRevisions(library.library_id, live, page.page_id)).some(item =>
              item.page_id === page.page_id && item.revision_id === restoring?.revision_id)
          if (!isOpen() || token !== screen) return
          const accept = button('使用此修订继续，保留输入', () => {
            baseline = checked
            workingBase = live
            baseLabel.textContent = `本次基础版本 · ${workingBase}`
            recheck = false
            accept.disabled = true
            review()
          }, 'chip')
          comparison.replaceChildren(comparePageBodies(baseline.content, checked.content,
            `提交时所见正文 · ${workingBase}`, `最新正文 · ${live}`))
          if (baseline.path !== checked.path) comparison.append(node('p', 'muted', `页面路径已变更 · ${baseline.path} → ${checked.path}`))
          if (live === workingBase && checked.revision_id === baseline.revision_id) {
            recheck = false
            review()
          } else if (available && (!checked.deleted || action === 'restore')) {
            comparison.append(accept)
          } else {
            comparison.append(node('p', 'muted', '当前页面状态或可用的历史已变化。可以复制当前输入，再刷新工作台重新选择。'))
          }
        } catch (error) {
          if (isOpen() && token === screen) comparison.replaceChildren(problem(error, () => void reloadForConflict()))
        }
      }
      form.addEventListener('submit', async event => {
        event.preventDefault()
        if (save.disabled || !isOpen() || token !== screen) return
        const expected = { base_run_id: workingBase, expected_revision_id: baseline.revision_id }
        const change: PageChange = action === 'edit' ? { ...expected, action, content: input.value }
          : action === 'rename' ? { ...expected, action, name: name.value.trim() }
            : action === 'delete' ? { ...expected, action, confirmed: true }
              : { ...expected, action, revision_id: restoring!.revision_id,
                ...(name.value.trim() ? { restore_name: name.value.trim() } : {}) }
        inFlight = true
        review()
        errorBox.replaceChildren(loading('正在生成页面维护候选…'))
        try {
          const receipt = await api.changePage(library.library_id, page.page_id, change, actionKey())
          const foreground = isOpen() && token === screen
          if (foreground) dialog.close()
          onCandidate(receipt.run_id, foreground)
        } catch (error) {
          if (!isOpen() || token !== screen) return
          errorBox.replaceChildren(problem(error))
          if (error instanceof ApiError && error.status === 409) {
            if (action === 'restore' && error.problem?.code === 'PAGE_PATH_CONFLICT') {
              restoreName.hidden = false
              name.focus()
            } else if (['STATE_CHANGED', 'PAGE_REVISION_CONFLICT'].includes(error.problem?.code ?? '')) {
              recheck = true
              void reloadForConflict()
            }
          }
          unknown = error instanceof ApiError && error.receiptUncertain
          if (unknown) errorBox.append(node('p', 'notice', '候选回执未确认。请到版本管理核对后再决定是否重新操作。'))
        } finally {
          inFlight = false
          review()
        }
      })
      view.replaceChildren(backButton, form)
      review()
      if (action === 'edit' && start.content !== null) input.focus()
      else if (action === 'rename') name.focus()
    } catch (error) {
      if (isOpen() && token === screen) view.replaceChildren(backButton, problem(error, () => void editor(page, action, restoring)))
    }
  }

  dialog.show('知识页维护与历史', content)
  if (!selectedPage) list()
  else {
    view.replaceChildren(loading('正在核对所选知识页面…'))
    void pages().then(items => {
      if (!isOpen()) return
      const page = items.find(item => item.page_id === selectedPage)
      if (page) pageView(page)
      else view.replaceChildren(node('p', 'notice', '此版没有已登记的所选页面。'),
        button('查看其他页面历史', () => list(false), 'chip'))
    }).catch(error => { if (isOpen()) view.replaceChildren(problem(error, () => list(false))) })
  }
}
