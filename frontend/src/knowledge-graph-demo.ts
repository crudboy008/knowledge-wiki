import './knowledge-graph.css'
import { createKnowledgeGraphView, type KnowledgeGraphPayload } from './knowledge-graph'

export const DEMO_KNOWLEDGE_GRAPH: KnowledgeGraphPayload = {
  nodes: [
    // 社群 1：核心产品与制度口径
    {
      id: 'n-housing-loan',
      title: '个人住房贷款',
      kind: 'entity',
      page_id: 'demo-page-housing-loan',
      citation_ids: ['DEMO-C01', 'DEMO-C02'],
    },
    {
      id: 'n-housing-policy',
      title: '住房贷款管理办法',
      kind: 'document',
      page_id: 'demo-page-policy',
      citation_ids: ['DEMO-C01', 'DEMO-C03'],
    },
    {
      id: 'n-loan-term-30y',
      title: '贷款期限30年',
      kind: 'metric',
      page_id: 'demo-page-housing-loan',
      citation_ids: ['DEMO-C02'],
      metric: {
        value: '30',
        unit: '年',
        period: '最长授信期限',
        definition: '虚构示例口径：个人一手住房按揭贷款最长授信期限原则上不超过 30 年，且借款人年龄与期限之和不超上限。',
      },
    },
    {
      id: 'n-down-payment-30',
      title: '最低首付比例30%',
      kind: 'metric',
      page_id: 'demo-page-policy',
      citation_ids: ['DEMO-C03'],
      metric: {
        value: '30%',
        unit: '首付比例',
        period: '首套房基准口径',
        definition: '虚构示例口径：普通自住首套个人住房贷款最低首付款比例按房屋成交价与评估价孰低值 30% 执行。',
      },
    },
    {
      id: 'n-lpr-pricing',
      title: 'LPR加点定价',
      kind: 'entity',
      page_id: 'demo-page-housing-loan',
      citation_ids: ['DEMO-C04'],
    },
    {
      id: 'n-repayment-plan',
      title: '等额本息还款',
      kind: 'entity',
      page_id: 'demo-page-housing-loan',
      citation_ids: ['DEMO-C04'],
    },
    {
      id: 'n-product-manual',
      title: '个人住房贷款产品手册',
      kind: 'page',
      page_id: 'demo-page-housing-loan',
      citation_ids: ['DEMO-C01'],
    },

    // 社群 2：客户与还款能力评估
    {
      id: 'n-customer',
      title: '个人客户',
      kind: 'entity',
      page_id: 'demo-page-customer',
      citation_ids: ['DEMO-C05'],
    },
    {
      id: 'n-co-borrower',
      title: '共同借款人',
      kind: 'entity',
      page_id: 'demo-page-customer',
      citation_ids: ['DEMO-C06'],
    },
    {
      id: 'n-credit-report',
      title: '征信查询',
      kind: 'entity',
      page_id: 'demo-page-customer',
      citation_ids: ['DEMO-C05'],
    },
    {
      id: 'n-income-proof',
      title: '收入证明',
      kind: 'document',
      page_id: 'demo-page-customer',
      citation_ids: ['DEMO-C06'],
    },
    {
      id: 'n-dti-50',
      title: '月供收入比50%',
      kind: 'metric',
      page_id: 'demo-page-customer',
      citation_ids: ['DEMO-C07'],
      metric: {
        value: '≤ 50%',
        unit: '偿债比',
        period: '月度测算',
        definition: '虚构示例口径：借款人及共同借款人家庭月住房贷款支出与月收入之比原则上控制在 50% 以内。',
      },
    },
    {
      id: 'n-kyc-guide',
      title: '客户准入审查细则',
      kind: 'document',
      page_id: 'demo-page-customer',
      citation_ids: ['DEMO-C05'],
    },

    // 社群 3：抵押物与估值风控
    {
      id: 'n-mortgage',
      title: '房产抵押',
      kind: 'entity',
      page_id: 'demo-page-mortgage',
      citation_ids: ['DEMO-C08'],
    },
    {
      id: 'n-appraisal',
      title: '押品价值评估',
      kind: 'entity',
      page_id: 'demo-page-mortgage',
      citation_ids: ['DEMO-C08'],
    },
    {
      id: 'n-ltv-70',
      title: '抵押率上限70%',
      kind: 'metric',
      page_id: 'demo-page-mortgage',
      citation_ids: ['DEMO-C09'],
      metric: {
        value: '70%',
        unit: 'LTV上限',
        period: '抵押登记前评估',
        definition: '虚构示例口径：住宅抵押物核定授信额度不得超过押品认定价值的 70%。',
      },
    },
    {
      id: 'n-registration',
      title: '不动产抵押登记',
      kind: 'entity',
      page_id: 'demo-page-mortgage',
      citation_ids: ['DEMO-C09'],
    },
    {
      id: 'n-collateral-policy',
      title: '押品管理实施细则',
      kind: 'document',
      page_id: 'demo-page-mortgage',
      citation_ids: ['DEMO-C08'],
    },
    {
      id: 'n-mortgage-guide-page',
      title: '抵押与评估操作指引',
      kind: 'page',
      page_id: 'demo-page-mortgage',
      citation_ids: ['DEMO-C08'],
    },

    // 社群 4：审批、签约与放款
    {
      id: 'n-approval',
      title: '贷款审批',
      kind: 'entity',
      page_id: 'demo-page-approval',
      citation_ids: ['DEMO-C10'],
    },
    {
      id: 'n-loan-contract',
      title: '借款合同',
      kind: 'document',
      page_id: 'demo-page-approval',
      citation_ids: ['DEMO-C11'],
    },
    {
      id: 'n-disbursement',
      title: '放款审核',
      kind: 'entity',
      page_id: 'demo-page-approval',
      citation_ids: ['DEMO-C11'],
    },
    {
      id: 'n-post-loan',
      title: '贷后监测',
      kind: 'entity',
      page_id: 'demo-page-approval',
      citation_ids: ['DEMO-C12'],
    },
    {
      id: 'n-sla-5d',
      title: '审批时效5个工作日',
      kind: 'metric',
      page_id: 'demo-page-approval',
      citation_ids: ['DEMO-C10'],
      metric: {
        value: '5',
        unit: '个工作日',
        period: '资料齐备后SLA',
        definition: '虚构示例口径：资料齐全进入终审队列后，标准住房按揭贷款在 5 个工作日内出具审批结论。',
      },
    },
    {
      id: 'n-contract-spec',
      title: '零售合同面签规范',
      kind: 'document',
      page_id: 'demo-page-approval',
      citation_ids: ['DEMO-C11'],
    },
  ],
  edges: [
    // 社群 1 核心关系与指标归属
    { id: 'e-01', source: 'n-housing-loan', target: 'n-housing-policy', kind: 'relation', label: '制度依据', citation_ids: ['DEMO-C01'] },
    { id: 'e-02', source: 'n-housing-loan', target: 'n-loan-term-30y', kind: 'metric', label: '期限上限', citation_ids: ['DEMO-C02'] },
    { id: 'e-03', source: 'n-housing-loan', target: 'n-down-payment-30', kind: 'metric', label: '首付要求', citation_ids: ['DEMO-C03'] },
    { id: 'e-04', source: 'n-housing-policy', target: 'n-down-payment-30', kind: 'metric', label: '规定口径', citation_ids: ['DEMO-C03'] },
    { id: 'e-05', source: 'n-housing-policy', target: 'n-loan-term-30y', kind: 'metric', label: '规定期限', citation_ids: ['DEMO-C02'] },
    { id: 'e-06', source: 'n-housing-loan', target: 'n-lpr-pricing', kind: 'relation', label: '采用定价', citation_ids: ['DEMO-C04'] },
    { id: 'e-07', source: 'n-housing-loan', target: 'n-repayment-plan', kind: 'relation', label: '支持方式', citation_ids: ['DEMO-C04'] },
    { id: 'e-08', source: 'n-lpr-pricing', target: 'n-repayment-plan', kind: 'relation', label: '决定月供', citation_ids: ['DEMO-C04'] },

    // 核心枢纽跨社群直连（围绕「个人住房贷款」）
    { id: 'e-09', source: 'n-customer', target: 'n-housing-loan', kind: 'relation', label: '申请产品', citation_ids: ['DEMO-C05'] },
    { id: 'e-10', source: 'n-co-borrower', target: 'n-housing-loan', kind: 'relation', label: '共同承担', citation_ids: ['DEMO-C06'] },
    { id: 'e-11', source: 'n-housing-loan', target: 'n-mortgage', kind: 'relation', label: '担保方式', citation_ids: ['DEMO-C08'] },
    { id: 'e-12', source: 'n-housing-loan', target: 'n-approval', kind: 'relation', label: '必经流程', citation_ids: ['DEMO-C10'] },
    { id: 'e-13', source: 'n-housing-loan', target: 'n-loan-contract', kind: 'relation', label: '签约文本', citation_ids: ['DEMO-C11'] },

    // 邻居之间的交叉线（用于验证局部 1 层 / 2 层完整保留交叉关系）
    { id: 'e-14', source: 'n-customer', target: 'n-co-borrower', kind: 'relation', label: '共同申请', citation_ids: ['DEMO-C06'] },
    { id: 'e-15', source: 'n-customer', target: 'n-approval', kind: 'relation', label: '提交审查', citation_ids: ['DEMO-C10'] },
    { id: 'e-16', source: 'n-approval', target: 'n-loan-contract', kind: 'relation', label: '通过后签署', citation_ids: ['DEMO-C11'] },
    { id: 'e-17', source: 'n-mortgage', target: 'n-loan-contract', kind: 'relation', label: '抵押条款附随', citation_ids: ['DEMO-C11'] },
    { id: 'e-18', source: 'n-housing-policy', target: 'n-approval', kind: 'relation', label: '规范审批', citation_ids: ['DEMO-C01'] },
    { id: 'e-19', source: 'n-housing-policy', target: 'n-mortgage', kind: 'relation', label: '约束担保', citation_ids: ['DEMO-C08'] },

    // 社群 2 内部关系
    { id: 'e-20', source: 'n-customer', target: 'n-credit-report', kind: 'relation', label: '核验信用', citation_ids: ['DEMO-C05'] },
    { id: 'e-21', source: 'n-customer', target: 'n-income-proof', kind: 'relation', label: '提供材料', citation_ids: ['DEMO-C06'] },
    { id: 'e-22', source: 'n-co-borrower', target: 'n-income-proof', kind: 'relation', label: '合并收入', citation_ids: ['DEMO-C06'] },
    { id: 'e-23', source: 'n-income-proof', target: 'n-dti-50', kind: 'metric', label: '测算指标', citation_ids: ['DEMO-C07'] },
    { id: 'e-24', source: 'n-customer', target: 'n-dti-50', kind: 'metric', label: '偿债约束', citation_ids: ['DEMO-C07'] },
    { id: 'e-25', source: 'n-kyc-guide', target: 'n-credit-report', kind: 'relation', label: '准入规范', citation_ids: ['DEMO-C05'] },
    { id: 'e-26', source: 'n-credit-report', target: 'n-approval', kind: 'relation', label: '风控输入', citation_ids: ['DEMO-C10'] },

    // 社群 3 内部关系
    { id: 'e-27', source: 'n-mortgage', target: 'n-appraisal', kind: 'relation', label: '价值核定', citation_ids: ['DEMO-C08'] },
    { id: 'e-28', source: 'n-mortgage', target: 'n-registration', kind: 'relation', label: '权属设立', citation_ids: ['DEMO-C09'] },
    { id: 'e-29', source: 'n-appraisal', target: 'n-ltv-70', kind: 'metric', label: '核定上限', citation_ids: ['DEMO-C09'] },
    { id: 'e-30', source: 'n-mortgage', target: 'n-ltv-70', kind: 'metric', label: '抵押率指标', citation_ids: ['DEMO-C09'] },
    { id: 'e-31', source: 'n-collateral-policy', target: 'n-appraisal', kind: 'relation', label: '评估标准', citation_ids: ['DEMO-C08'] },
    { id: 'e-32', source: 'n-collateral-policy', target: 'n-ltv-70', kind: 'metric', label: '限额要求', citation_ids: ['DEMO-C09'] },
    { id: 'e-33', source: 'n-registration', target: 'n-disbursement', kind: 'relation', label: '放款前提', citation_ids: ['DEMO-C11'] },

    // 社群 4 内部关系
    { id: 'e-34', source: 'n-approval', target: 'n-sla-5d', kind: 'metric', label: '时效承诺', citation_ids: ['DEMO-C10'] },
    { id: 'e-35', source: 'n-loan-contract', target: 'n-disbursement', kind: 'relation', label: '触发放款', citation_ids: ['DEMO-C11'] },
    { id: 'e-36', source: 'n-disbursement', target: 'n-post-loan', kind: 'relation', label: '转入监测', citation_ids: ['DEMO-C12'] },
    { id: 'e-37', source: 'n-contract-spec', target: 'n-loan-contract', kind: 'relation', label: '面签规范', citation_ids: ['DEMO-C11'] },
    { id: 'e-38', source: 'n-post-loan', target: 'n-repayment-plan', kind: 'relation', label: '跟踪履约', citation_ids: ['DEMO-C12'] },

    // 页间链接（灰色虚线 + 可独立筛选）
    { id: 'e-39', source: 'n-product-manual', target: 'n-housing-loan', kind: 'link', label: '章节归属', page_id: 'demo-page-housing-loan' },
    { id: 'e-40', source: 'n-product-manual', target: 'n-mortgage-guide-page', kind: 'link', label: '页间引用', page_id: 'demo-page-housing-loan' },
    { id: 'e-41', source: 'n-mortgage-guide-page', target: 'n-mortgage', kind: 'link', label: '操作说明', page_id: 'demo-page-mortgage' },
    { id: 'e-42', source: 'n-housing-policy', target: 'n-collateral-policy', kind: 'link', label: '制度参见', page_id: 'demo-page-policy' },
    { id: 'e-43', source: 'n-kyc-guide', target: 'n-contract-spec', kind: 'link', label: '流程衔接', page_id: 'demo-page-customer' },
  ],
}

const DEMO_SOURCES: Record<string, { title: string; body: string }> = {
  'demo-page-housing-loan': {
    title: '【虚构示例原文】个人住房贷款产品手册',
    body: '本段为演示合成文本，非真实制度文件。\n\n个人住房贷款面向符合准入条件的个人客户，可与共同借款人联合申请，以所购住宅设定房产抵押作为主要担保方式。贷款最长授信期限为 30 年，执行 LPR 加点定价并支持等额本息等还款方式。',
  },
  'demo-page-policy': {
    title: '【虚构示例原文】住房贷款管理办法（节选）',
    body: '本段为演示合成文本，非真实制度文件。\n\n首套自住住房贷款最低首付比例按 30% 口径掌握，贷款审批须同步校验借款人资质、房产抵押评估与合规合同要件。',
  },
  'demo-page-customer': {
    title: '【虚构示例原文】个人客户与共同借款人审查口径',
    body: '本段为演示合成文本，非真实制度文件。\n\n审查环节需核验个人客户与共同借款人的征信查询记录及收入证明，家庭月供收入比原则上不高于 50%。',
  },
  'demo-page-mortgage': {
    title: '【虚构示例原文】房产抵押与押品评估操作指引',
    body: '本段为演示合成文本，非真实制度文件。\n\n房产抵押须完成押品价值评估并落实不动产抵押登记，住宅类押品抵押率上限为 70%，办妥登记后方可进入放款审核。',
  },
  'demo-page-approval': {
    title: '【虚构示例原文】贷款审批、合同签署与放款规范',
    body: '本段为演示合成文本，非真实制度文件。\n\n资料齐全后贷款审批时效为 5 个工作日；审批通过后按零售合同面签规范签署借款合同，经放款审核后转入贷后监测。',
  },
}

function openDemoModal(title: string, body: string): void {
  const backdrop = document.createElement('div')
  backdrop.className = 'kg-demo-modal-backdrop'
  backdrop.setAttribute('role', 'dialog')
  backdrop.setAttribute('aria-modal', 'true')

  const modal = document.createElement('div')
  modal.className = 'kg-demo-modal'

  const head = document.createElement('div')
  head.className = 'kg-demo-modal-head'
  const h3 = document.createElement('strong')
  h3.textContent = title
  const closeBtn = document.createElement('button')
  closeBtn.type = 'button'
  closeBtn.className = 'kg-close-btn'
  closeBtn.textContent = '×'
  closeBtn.setAttribute('aria-label', '关闭弹窗')
  head.append(h3, closeBtn)

  const p = document.createElement('p')
  p.className = 'kg-demo-modal-body'
  p.textContent = body

  const close = (): void => {
    backdrop.remove()
    document.removeEventListener('keydown', onKeyDown)
  }
  const onKeyDown = (event: KeyboardEvent): void => {
    if (event.key === 'Escape') close()
  }

  closeBtn.addEventListener('click', close)
  backdrop.addEventListener('click', (event) => {
    if (event.target === backdrop) close()
  })
  document.addEventListener('keydown', onKeyDown)

  modal.append(head, p)
  backdrop.append(modal)
  document.body.append(backdrop)
  closeBtn.focus()
}

function mountDemoPage(): void {
  const app = document.getElementById('app')
  if (!app) return

  const shell = document.createElement('div')
  shell.className = 'kg-demo-shell'

  const header = document.createElement('header')
  header.className = 'kg-demo-header'

  const titleGroup = document.createElement('div')
  titleGroup.className = 'kg-demo-title-group'
  const badge = document.createElement('span')
  badge.className = 'kg-demo-badge'
  badge.textContent = '虚构示例'
  const title = document.createElement('h1')
  title.className = 'kg-demo-title'
  title.textContent = '知识图谱交互原型（个人住房贷款合成样例）'
  const note = document.createElement('span')
  note.className = 'kg-demo-note'
  note.textContent = '数据为本地合成，仅用于视图与交互演示，不连接真实库'
  titleGroup.append(badge, title, note)

  const presets = document.createElement('div')
  presets.className = 'kg-demo-presets'

  const main = document.createElement('main')
  main.className = 'kg-demo-main'
  const graphMount = document.createElement('div')
  graphMount.style.flex = '1 1 auto'
  graphMount.style.display = 'flex'
  main.append(graphMount)

  header.append(titleGroup, presets)
  shell.append(header, main)
  app.replaceChildren(shell)

  const controller = createKnowledgeGraphView({
    container: graphMount,
    graph: DEMO_KNOWLEDGE_GRAPH,
    watermarkUrl: '/assets/wiki.png',
    onOpenPage: (pageId) => {
      const entry = DEMO_SOURCES[pageId]
      openDemoModal(
        entry?.title ?? `【虚构示例原文】${pageId}`,
        entry?.body ?? '该页面为虚构示例演示节点，未关联真实业务文档。',
      )
    },
    onOpenCitation: (cid) => {
      openDemoModal(
        `【虚构示例出处】${cid}`,
        `引用编号：${cid}\n\n此弹窗用于演示图谱详情页直接查看出处卡片的交互效果。真实页面中将直接复用现有 evidenceReader 与 Dialog。`,
      )
    },
  })

  const presetActions: Array<{ label: string; run: () => void }> = [
    {
      label: '全库云图',
      run: () => {
        controller.returnToFull()
        controller.selectNode(null)
        controller.fitToView()
      },
    },
    {
      label: '全库点选',
      run: () => {
        controller.returnToFull()
        controller.selectNode('n-housing-loan')
      },
    },
    {
      label: '局部一层',
      run: () => {
        controller.enterLocal(1, 'n-housing-loan')
      },
    },
    {
      label: '局部两层',
      run: () => {
        controller.enterLocal(2, 'n-housing-loan')
      },
    },
  ]

  for (const action of presetActions) {
    const btn = document.createElement('button')
    btn.type = 'button'
    btn.className = 'kg-demo-preset-btn'
    btn.textContent = action.label
    btn.addEventListener('click', action.run)
    presets.append(btn)
  }
}

mountDemoPage()
