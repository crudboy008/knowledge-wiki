import { libraryVersions, versionTitle } from './libraries'
import type { Run } from './api/contracts'
import { button, Dialog, icon, loading, node, pressed, problem } from './dom'
import { Pager } from './pager'

// 只读目录来自前端随包资源。绝不读取当前会话、当前库或模型配置。
type Batch = {
  version?: string // 完整匹配的冻结集版本，未匹配时缺省。
  id: string // 评测端批次号。
  path: string // 已校验的静态报告相对位置。
  title: string // 单文件报告名称。
  pack: string // 对应评测集的展示名。
  time: string // 评测端给出的生成时间。
  count: number // 按计划保留的题数。
  simulation: boolean // 模拟资料始终标识，不能当成实测。
  ids: string[] // 仅同版黄金清单、题干一致时允许同题关联。
}
type PackInfo = {
  version: string // 题库版本。
  points: number // 冻结必要知识点总数。
  path: string // 静态资料位置。
  history: boolean // 首轮档案与二期分开。
  docs: number // 本组制度数。
  questions: number // 本组问题数。
}
type Catalog = { batches: Batch[], sets: PackInfo[] }
type Point = { 陈述: string, 用途?: string, 依据: string[] }
type Standard = {
  行为要求: string
  必要知识点: Point[]
  行为检查: Point[]
  条件示例: Point[]
  判定边界: string
}
type Question = {
  id: string // 冻结题号。
  kind: string // 题型。
  question: string // 原题，供复制。
  answer: string // 当期修订参考答案。
  original: string // 未修订的原答案。
  note: string // 本地修订与原文依据。
  expected: string // 应命中文档原标注。
  points: Standard | null // 首轮没有二期知识点。
  review: Record<string,string> | null // 双审意见，保留原标注。
  origins: string[] // 复核意见对应的制度编号和行号。
}
type Pack = {
  docs: Record<string,{ name: string, lines: string[] }> // 原文与原行号一一对应。
  questions: Question[] // 保留评分包顺序。
}

const base = '/assets/evaluation/'
const historyReport = 'history/逐题回答与判卷.html'
const historyList = 'history/复测清单.html'
async function load<T>(path: string): Promise<T> {
  const res = await fetch(base + path, { cache:'no-store', credentials:'same-origin' })
  if (!res.ok) throw new Error('当前演示包中没有可用的评测资料。')
  return res.json() as Promise<T>
}

function link(path: string, ...children: (Node|string)[]) {
  const a = node('a','link', ...children)
  a.href = base + path
  a.target = '_blank'
  a.rel = 'noopener noreferrer'
  return a
}

function tabs(options: [string, () => void, boolean][]) {
  const nav = node('nav')
  for (const [text,show,selected] of options)
    nav.append(pressed(button(text,show,selected ? 'active' : ''),selected))
  return nav
}

export async function readEvaluationSummary() {
  const catalog=await load<Catalog>('catalog.json')
  return catalog.sets.find(item=>item.version==='v2')
}

export function renderEvaluation(target: HTMLElement, dialog: Dialog, registered: boolean, archivedRun: string | null, runs: Run[], showSets: boolean, back: () => void) {
  const page = node('div','wrap exam')
  target.replaceChildren(page)
  const overview = button('← 返回知识概览', back, 'chip')
  let catalog: Catalog
  let revision = 0
  async function start() {
    if (!registered) return home(false)
    page.replaceChildren(overview, loading('正在读取评测目录…'))
    try {
      catalog = await load<Catalog>('catalog.json')
      home(showSets)
    } catch (e) { page.replaceChildren(overview, problem(e, () => void start())) }
  }
  const label=(v:string)=>v==='first'?'首轮评测集':v==='v1'?'黄金数据集 · 第一版':'黄金数据集 · 第二版'
  function home(sets: boolean, selected='') {
    revision++
    page.replaceChildren(node('div','row',node('h1','','评测中心'),overview),
      tabs([['评测报告',()=>home(false),!sets],['评测集',()=>home(true),sets]]))
    if (page.isConnected) target.scrollTop = 0
    if (!registered) {
      page.append(node('p','muted','此知识库还没有关联的'+(sets?'评测集':'评测报告')+'。'))
      return
    }
    const examples=catalog.batches.filter(b=>b.simulation)
    function row(name:string, tag:string, info:string, ...actions:HTMLElement[]) {
      page.append(node('div','pack',node('div','pack-logo',icon('documents'),node('div','',
        node('b','',name),'　',node('span','tag',tag),node('small','',info))), ...actions))
    }
    if (sets) {
      for (const item of catalog.sets) {
        row(label(item.version),item.history?'历史归档':item.version==='v2'?'当前标准':'历史标准',
          `${item.docs} 份制度 · ${item.questions} 道题`+(item.points?' · '+item.points.toLocaleString('zh-CN')+' 个必要知识点':''),
          button('查看题目',()=>void openPack(item),'chip'),button('评分规则',()=>void openPack(item,true),'chip'),
          button('关联报告',()=>home(false,item.version),'link'))
      }
      for (const b of examples) row(b.pack,'模拟样例',b.count+' 道模拟题',link(b.path,'查看样例 ↗'),button('关联报告',()=>home(false,b.id),'link'))
      return
    }
    const version=node('select'),pack=node('select'),rows=node('div')
    version.setAttribute('aria-label','知识库版本')
    pack.setAttribute('aria-label','评测集')
    version.add(new Option('全部知识库版本',''))
    const published=libraryVersions(runs)
    for (const r of [...published].reverse()) version.add(new Option(versionTitle(published,r),r.run_id))
    pack.add(new Option('全部评测集',''))
    for (const item of catalog.sets) pack.add(new Option(label(item.version),item.version))
    for (const b of catalog.batches.filter(b=>!b.version)) pack.add(new Option(b.pack,b.id))
    pack.value=selected
    function report(path:string,name:string,badge:string,description:string) {
      const open=link(path,'查看报告 ↗')
      open.className='chip'
      rows.append(node('div','pack',node('div','pack-logo',icon('evaluation'),node('div','',
        node('b','',name),'　',node('span','tag',badge),node('small','',description))),
        link(path===historyReport?historyList:path+'#retest','复测清单 ↗'),open))
    }
    function refresh() {
      rows.replaceChildren()
      for(const b of catalog.batches) {
        if(version.value || pack.value && pack.value!==(b.version||b.id) || !/^reports\/[\w-]+\.html$/.test(b.path)) continue
        report(b.path,b.pack,b.simulation?'模拟报告':'评测归档',b.count+' 道题 · 未绑定知识库版本')
      }
      const first=catalog.sets.find(s=>s.history)
      if(first && (!version.value || version.value===archivedRun) && (!pack.value || pack.value==='first')) {
        const entry=Array.from(version.options).find(o=>o.value===archivedRun)
        report(historyReport,'银行制度 · 首轮评测','历史归档',(entry?.text.split(' · ')[0]||'首轮')+' · '+first.docs+' 份资料 · '+first.questions+' 道题')
      }
      if(!rows.childElementCount) rows.append(node('p','muted','当前条件下暂无关联报告'))
    }
    version.onchange=pack.onchange=refresh
    page.append(node('div','filters',version,pack,button('重置',()=>home(false),'chip')),rows)
    refresh()
  }
  async function openPack(info: PackInfo, rules=false) {
    const turn = ++revision
    const content = node('div','',loading())
    page.replaceChildren(node('div','row',button('← 返回评测集',()=>home(true),'chip'),overview),content)
    target.scrollTop = 0
    try {
      const pack = await load<Pack>(info.path)
      if (turn !== revision || !page.isConnected) return
      showPack(content, dialog, info.history, pack, catalog.batches.filter(b=>b.version===info.version),label(info.version),rules)
    } catch (e) { content.replaceChildren(problem(e,()=>void openPack(info))) }
  }
  void start()
}

function showPack(root: HTMLElement, dialog: Dialog, history: boolean, pack: Pack, batches: Batch[], title:string, rules:boolean) {
  const { docs, questions } = pack
  const ids = Object.keys(docs)
  const content = node('div'), menu = node('div')
  const papers = new Pager('份'), cases = new Pager('题')
  const associated = batches.filter(b => b.ids.length > 0)
  root.replaceChildren(node('h1','','银行制度 · '+title),node('div','row',
    node('small','',`模拟材料　·　${ids.length} 份资料　·　${questions.length} 道题`),
    history ? link(historyReport,'首轮报告 ↗') : node('span','tag',associated.some(x=>!x.simulation)?'已有评测报告':'待全量评测')),menu,content)
  let query='',kind='',index=0
  function show(tab: number) {
    const labels = ['题目 '+questions.length,'原始资料 '+ids.length,'评分规则']
    menu.replaceChildren(tabs(labels.map((name,i)=>[name,()=>show(i),i===tab])))
    content.replaceChildren()
    if (tab===0) renderList()
    if (tab===1) papersPage()
    if (tab===2) criteria()
  }
  function readDoc(id: string, line?: number) {
    const doc=docs[id]
    if (!doc) return
    if (line) {
      dialog.show(id+' · '+doc.name,node('div','',node('h3','',`第 ${line} 行`),
        node('p','pre',doc.lines[line-1] ?? '没有相应行记录。'),button('查看完整制度',()=>readDoc(id),'chip')))
    } else {
      const text = node('div','pre')
      doc.lines.forEach((s,i)=>{if(s&&!s.startsWith('<!--')) text.append(node('p','',node('small','',`第 ${i+1} 行`),node('br'),s))})
      dialog.show(id+' · '+doc.name,text)
    }
    dialog.element.scrollTop=0
    dialog.body.scrollTop=0
  }
  function basis(ref: string) {
    const [id,n]=ref.split(':')
    return button(`${id} · 第 ${n} 行`,()=>{if(id)readDoc(id,Number(n))},'link')
  }
  function papersPage() {
    content.replaceChildren(node('p','muted','本组中文制度正文 · 点击查看行号和原文'),papers.controls(ids.length,papersPage))
    for (const id of papers.slice(ids)) {
      const row=button('',()=>readDoc(id),'line')
      row.append(node('b','',id),node('span','',docs[id]!.name),node('small','line-end','查看正文 ›'))
      content.append(row)
    }
    content.append(papers.controls(ids.length,papersPage,true))
  }
  function criteria() {
    if (history) {
      content.append(node('h2','','首轮逐题评分'), node('p','','核心结论 40 分、适用条件 20 分、证据支持 20 分、有据陈述 10 分、回答行为 10 分。逐项核对回答及可见引文，另查否决项。'),
        link(historyReport+'#criteria','打开首轮评分说明 ↗'))
      return
    }
    content.append(node('h2','','二期评分 · 八项指标'),node('p','','构建与检索分别看知识覆盖率、知识准确率、知识召回率和检索精确率。回答质量分别看答案相关性、答案正确性、答案完整性和忠实度。'),
      node('p','','各项分别对参与评分的题目取平均，不合成总分。行为单列，构建过程、词元消耗和耗时仅用于分析。'),
      ...associated.map(b=>link(b.path,b.title+' ↗')),node('h2','',title),
      node('p','','必要结论核对内容完整性，知识依据只核对追问或拒答所需的规则。行为检查和非必答示例单列。'))
  }
  function standards(s: Standard) {
    const box=node('details','standards',node('summary','',`标准知识点 · ${s.必要知识点.length} 项`),node('p','',s.行为要求))
    function group(label:string, rows:Point[]) {
      if (!rows.length) return
      box.append(node('h3','',label),node('ol','',...rows.map(p=>node('li','',p.陈述,node('br'),...p.依据.map(basis)))))
    }
    group('必要结论',s.必要知识点.filter(k=>k.用途==='必要结论'))
    group('仅核对知识依据',s.必要知识点.filter(k=>k.用途==='知识依据'))
    group('行为检查',s.行为检查)
    group('非必答示例',s.条件示例)
    if(s.判定边界) box.append(node('p','','判定边界　'+s.判定边界))
    box.append(node('small','','冻结标准 · 行为与示例不计入知识点分母'))
    return box
  }
  function renderList() {
    const search=node('input','search'), select=node('select')
    search.type='search'
    search.setAttribute('aria-label','检索评测题')
    search.placeholder='输入题号、题干或资料编号'
    search.value=query
    select.setAttribute('aria-label','题型筛选')
    select.add(new Option('全部题型',''))
    for (const k of new Set(questions.map(q=>q.kind))) select.add(new Option(k,k))
    select.value=kind
    const list=node('div','question-list'), detail=node('section','panel'), before=node('div'), count=node('div','qcount')
    count.setAttribute('aria-live','polite')
    detail.id='case-view'
    content.append(node('div','filters',search,select),count,before,node('div','split',list,detail))
    let rows:Question[]=[]
    function filter(reset:boolean) {
      query=search.value;kind=select.value
      const needle=query.trim().toLowerCase()
      rows=questions.filter(q=>(!kind || q.kind===kind)&&[q.id,q.question,q.expected].join(' ').toLowerCase().includes(needle))
      if (reset) index=0
      count.textContent=rows.length<=5?'共 '+rows.length+' 道题':''
      choose(index)
    }
    function choose(i:number, jump=false) {
      index=i
      cases.locate(i)
      before.replaceChildren(cases.controls(rows.length,()=>choose(cases.offset)))
      const q=rows[index]
      list.replaceChildren(...cases.slice(rows).map((item,j)=>{
        const b=button('',()=>choose(cases.offset+j,true),item===q?'chosen':'')
        b.append(node('small','',item.id+' · '+item.kind),node('span','',item.question))
        return pressed(b,item===q)
      }))
      if (!q) {detail.replaceChildren(node('p','muted','没有匹配的题目。'));return}
      const copy=button('复制原题',async ()=>{
        try { await navigator.clipboard.writeText(q.question);copy.textContent='已复制' }
        catch {
          const range=document.createRange(),selection=getSelection()
          range.selectNodeContents(heading)
          selection?.removeAllRanges();selection?.addRange(range)
          copy.textContent='原题已选中，可手动复制'
        }
      },'chip')
      const heading=node('h2','',q.question)
      detail.replaceChildren(node('div','row',node('small','',q.id+' · '+q.kind),copy),heading,
        node('h3','','参考答案 · 本地版'),node('p','pre',q.answer))
      if(q.points) detail.append(standards(q.points))
      if(q.original) detail.append(node('details','',node('summary','','原版答案与修订依据'),node('p','pre',q.original),node('p','pre',q.note)))
      const links=node('div','pills')
      for(const id of new Set(q.expected.match(/[A-Z]\d+/g))) if(docs[id]) links.append(button(id,()=>readDoc(id),'chip'))
      detail.append(node('h3','','应命中文档 · 原标注'),node('div','pre',q.expected),links)
      if (history) {
        detail.append(link(historyReport+'#'+q.id,'同题判卷 ↗'),link(historyList+'#'+q.id,'同题复测清单 ↗'))
      } else {
        for (const b of associated.filter(b=>b.ids.includes(q.id)))
          detail.append(link(b.path+'#case/'+q.id,(b.simulation?'同题模拟报告':'同题报告')+' · '+b.id+' ↗'))
        if(q.review) detail.append(node('small','','复核意见未覆盖原标注'),node('br'),button('查看双审意见与原文定位',()=>{
          const body=node('div','exam')
          for(const [k,v] of Object.entries(q.review!)) body.append(node('h3','',k),node('p','pre',String(v ?? '—')))
          body.append(node('h3','','正文定位'),...q.origins.map(basis))
          dialog.show(q.id+' · 双审意见',body)
        },'link'))
      }
      const go=(text:string,n:number)=>{const b=button(text,()=>choose(n,true),'chip');b.disabled=!rows[n];return b}
      detail.append(node('div','row step',go('上一题',i-1),node('small','',`${i+1} / ${rows.length}`),go('下一题',i+1)))
      const selected=list.querySelector<HTMLElement>('.chosen')
      if(selected) {
        const offset=selected.getBoundingClientRect().top-list.getBoundingClientRect().top
        if(offset<0 || offset+selected.offsetHeight>list.clientHeight) list.scrollTop+=offset
      }
      if(jump) detail.scrollIntoView({block:'start'})
    }
    search.oninput=select.onchange=()=>filter(true)
    filter(false)
  }
  show(rules?2:0)
}
