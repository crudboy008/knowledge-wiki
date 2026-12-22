import { ApiError } from './api/client'
import type { Doc, Library } from './api/contracts'
import { button, Dialog, loading, node, problem } from './dom'

type WithdrawOptions = {
  library: Library
  base: string
  versionLabel: string
  document: Doc
  total: number
  destination: string
  submit(): Promise<string>
  openTask(id: string, isOpen: () => boolean): Promise<void>
}

export const lastSourceMessage = '最后一份原件不能撤回，当前版本仍在使用。如需暂停问答，请手动下架知识库。'

export function openSourceWithdrawal(options: WithdrawOptions, dialog: Dialog) {
  const target = node('p', '', options.document.name, node('small', '', ` · 原件编号 ${options.document.doc_id}`))
  const scope = node('p', 'muted', `${options.library.name} · 基础版本 ${options.versionLabel}`)
  if (options.total === 1) {
    dialog.show('撤回原件', node('div', 'maintenance-dialog', scope, target, node('p', 'notice', lastSourceMessage),
      button('关闭', () => dialog.close(), 'chip')))
    return
  }

  const checked = node('input')
  checked.type = 'checkbox'
  const submit = node('button', 'danger', '确认提交撤回')
  submit.type = 'submit'
  const feedback = node('div', '', '')
  feedback.setAttribute('aria-live', 'polite')
  const form = node('form', 'build-form maintenance-dialog', scope, target,
    node('p', '', '原件退出候选，旧版继续保留。受影响的存续原件可能需要重新提取，历史人工稿可在差异预览中查阅。候选需要手动启用。'),
    node('section', 'outbound', node('strong', '', '核对外发资料'),
      node('p', '', `受影响的存续原件正文、整理使用的已有知识和按需查证的同库存续原文可能发送至${options.destination}。所选原件不作为候选的原文证据。仅限公开或合成资料。`),
      node('label', 'check', checked, '我已核对本次撤回范围和外发渠道，确认相关资料可以外发。')),
    feedback, node('div', 'row end', button('取消', () => dialog.close(), 'chip'), submit))
  let inFlight = false
  let requiresRefresh = false
  let receipt: string | undefined
  const isOpen = () => form.isConnected && dialog.element.open
  const review = () => { submit.disabled = inFlight || !checked.checked || requiresRefresh || receipt !== undefined }
  checked.addEventListener('change', review)

  async function openTask(id: string) {
    try {
      await options.openTask(id, isOpen)
      if (isOpen()) dialog.close()
    } catch (error) {
      if (isOpen()) feedback.replaceChildren(node('p', 'notice', `撤回任务 ${id} 已受理，当前版本仍在使用。`),
        problem(error, () => void openTask(id)))
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault()
    if (submit.disabled || !isOpen()) return
    inFlight = true
    checked.disabled = true
    review()
    feedback.replaceChildren(loading('正在提交撤回任务…'))
    try {
      receipt = await options.submit()
      if (isOpen()) feedback.replaceChildren(node('p', 'notice', `撤回任务 ${receipt} 已受理，正在读取任务详情…`))
      await openTask(receipt)
    } catch (error) {
      if (!isOpen()) return
      requiresRefresh = error instanceof ApiError && error.status === 409 && !error.receiptUncertain
      const uncertain = error instanceof ApiError && error.receiptUncertain
      feedback.replaceChildren(problem(error))
      if (uncertain) feedback.append(node('p', '', '回执待核对。再次提交将沿用这次的动作编号。'))
      if (requiresRefresh) feedback.append(node('p', '', '请关闭弹窗，刷新后重新选择原件。'))
    } finally {
      inFlight = false
      checked.disabled = receipt !== undefined
      review()
    }
  })
  dialog.show('撤回原件', form)
  review()
}
