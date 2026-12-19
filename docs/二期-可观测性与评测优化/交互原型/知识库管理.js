const km=(()=>{
 const initial=['A01','A02','A05','A21','A22','A24','A26','A27','A28','A30','A41','A42','A43','A44']
 const books=[],docs=[...initial,...Object.keys(catalog.docs).filter(a=>!initial.includes(a)).sort()]
 const b=(label,fn,cls='chip')=>btn(label,'km.'+fn,cls)
 const plus=(label,fn,cls='chip')=>b(label,fn,cls+' km-add')
 const titles=['并购尽调','银行制度','信用卡业务','公司授信','贸易融资','支付结算','反洗钱合规','零售贷款','票据业务','跨境业务','风险计量','内控审计']
 const subtitles=['Squarespace 私有化交易公告、财务报告与合同修订','对公开户、工程款专户与支付限额管理制度','信用卡申请、授信及账单争议处理规范']
 let active=0,selected=0,tab='all',workspace=-1,working=null,clock,seq=100,upload,form,quickPage=1
 const filters={},state=()=>filters[tab==='all'?tab:selected+tab]??={q:'',type:'',p:1,sort:'new'}
 const now=()=>new Date().toLocaleDateString('sv-SE')
 const lib=()=>books[selected], focus=()=>books[active],publishedIn=x=>x.list.filter(r=>r.v),latest=x=>publishedIn(x)[0],used=x=>x.list.find(r=>x.current===r.v&&r.v)||latest(x)
 const title=r=>r.title|| (r.v===1?'初始资料':'完整资料'), status=r=>r.v?'已发布':r.failed?'失败':r.cancelled?'已取消':'构建中'
 const iconBox=(i,n=3)=>`<div class="libicon t${i%4}">${icon(n)}</div>`
 const tag=(s,c='')=>`<span class="miniTag ${c}">${s}</span>`
 const names=r=>r.mock?r.docs:r.docs.map(i=>files[i][1])
 const namesFor=(i,n)=>Array.from({length:n},(_,j)=>i===1?docs[j]+' '+catalog.docs[docs[j]].name:titles[i]+['操作指引','业务流程','常见问题','审查规范'][j%4]+`（${j+1}）.md`)
 function init(){
  titles.forEach((name,i)=>{
   const x={id:i,name,desc:subtitles[i]||name+'相关制度与操作指引',list:i?[]:runs,current:i?null:ver(),stamp:100-i}
   books.push(x);x.recent=i<2?3-i:i===3?1:0
   if(!i){runs.forEach(r=>{r.date='2026-12-'+(15+r.id);r.count=r.v===1?4:12});return}
   function add(v,n,day,kind='',label=''){
    const r={mock:true,owner:i,id:++seq,v,docs:namesFor(i,n),step:v?5:kind==='failed'?2:1,date:'2026-12-'+String(day).padStart(2,'0'),count:Math.round(n*3.7),title:label}
    if(kind)r[kind]=true
    x.list.unshift(r)
   }
   if(i===1){add(1,14,11,'','开户制度初版');Object.assign(x.list[0],{count:57,trace:true});add(2,30,13,'','补充支付规范');add(null,50,14,'cancelled');add(null,50,15,'failed');add(3,50,17,'','全量制度汇编')}
   else if(i===2)add(null,8,16,'failed')
   else add(1,17-i,18-i)
   x.current=latest(x)?.v
  })
 }
 function draw(){
  remember();if(modal.open)modal.close()
  clearVisual();detail=null;drawer=null;page=6;render();document.querySelector('main').scrollTop=0
 }
 function list(){collapsed=false;tab='all';workspace=-1;draw()}
 const globalPage=()=>page===6&&tab==='all'&&workspace<0
 const byRecent=()=>books.filter(x=>x.recent&&!x.arch).sort((a,b)=>b.recent-a.recent)
 function activate(id){
  remember();active=selected=id
  const x=focus(),r=used(x)
  x.recent=Date.now()
  if(r&&!r.mock&&current.v!==r.v)current=sessions.find(s=>s.v===r.v)
 }
 function enter(id){
  const x=books[id]
  if(x.arch)return archive(id)
  if(modal.open)modal.close()
  activate(id)
  const last=x.lastView
  if(last?.record)return record(id,last.record)
  if(last?.tab)return open(id,last.tab)
  if(!used(x))return open(id,x.list.length?'history':'versions')
  if(last?.session&&[...sessions,...demoChats].includes(last.session))return resume(last.session)
  route(last?.view??0,last?.topic??0)
 }
 function open(id,t='versions'){
  if(books[id].arch)return more(id)
  activate(id);workspace=-1;tab=t;draw()
 }
 function change(id,v,view=0){
  const x=books[id],r=x.list.find(a=>a.v===v&&v)
  if(!r||x.arch)return
  if(modal.open)modal.close()
  x.current=v;activate(id);route(view)
 }
 function route(i,t=0){
  if(i===6)return list()
  if(i===5){reportVersion=reportSet='';return go(5)}
  const x=focus(),r=used(x)
  if(!r)return open(active,'history')
  workspaceVersion();if(i===4)return enterChat()
  if(!r.mock&&i!==0)return go(i,t)
  selected=active;workspace=i;tab='space';draw()
 }
 function side(){
  const x=focus(),r=used(x),aside=document.querySelector('aside')
  const foot='<footer style="margin-top:auto">桌面交互原型 · 模拟数据</footer>'
  const brand='<span class="bankIdentity"><span class="logo" aria-hidden="true"></span><strong>宁波银行</strong><span class="bankProduct">知识库</span></span>'
  const head=document.querySelector('header')
  app.classList.toggle('lobbyMode',globalPage())
  app.classList.toggle('folded',!globalPage()&&collapsed)
  if(globalPage()){
   aside.innerHTML=''
   head.innerHTML=brand+plus('新建对话','newChat()','chip')
   return
  }
  const area=page===2?'history':page===6&&workspace<0?tab:null
  const view=area?-1:page===6?workspace:page
  x.lastView=page===2&&detail?{record:detail.id}:area?{tab:area}:chatting()?{session:page===4?current:chat}:{view,topic}
  const label=page===5?'评测中心':area==='history'?'构建记录':area==='versions'?'版本管理':view===0?'知识概览':pages[view]
  const localRun=working?.owner===active?working:null
  const nav=(i,name)=>`<button ${!r?'disabled':''} class="${i===view?'libon':''}" onclick="km.route(${i})">${icon(i)+name}</button>`
  aside.innerHTML='<button class="wkBack" title="返回全部知识库" aria-label="宁波银行知识库，返回全部知识库" onclick="km.list()">'+brand+'</button>'+
    b(`<span>${esc(x.name)}<small>${r?'V'+r.v+' · '+(r===latest(x)?'最新版本':'历史版本'):'暂无已发布版本'}</small></span>⌄`,'quick()','libswitch')+
    (localRun?b:plus)(localRun?'查看构建进度':'上传文档',localRun?`record(${active},${localRun.id})`:`add(${active},${r?.id||0},true)`,'primary upload-action')+
    '<div class="sidebarTitle">工作空间</div>'+nav(0,'知识概览')+nav(1,'原始资料')+nav(3,'知识页面')+nav(4,'智能问答')+
    '<div class="sidebarTitle">本库管理</div>'+b(icon(0)+'版本管理',`open(${active})`,area==='versions'?'libon':'')+b(icon(2)+'构建记录',`open(${active},'history')`,area==='history'?'libon':'')+
    b(icon(5)+'评测中心','route(5)',page===5?'libon':'')+(r?historyMenu():'')+foot
  const actions=head.querySelector('.actions')
  head.innerHTML=`<div class="wkCrumb">${brand}<button class="foldControl" title="${collapsed?'展开侧栏':'收起侧栏'}" aria-label="${collapsed?'展开侧栏':'收起侧栏'}" onclick="km.fold()">${icon(0)}</button>${b('全部知识库','list()','wkText')} / <b>${esc(x.name)}</b> / ${label}</div>`+
   (r&&!area&&page!==5?b(`V${r.v} · ${chatting()?'会话已绑定':'切换版本'}`,chatting()?'newChat()':`choose(${active})`,'chip wkVersion'):'<span class="tag">本库全部版本</span>')
  if(chatting())head.querySelector('.wkVersion').outerHTML=`<span class="tag">会话 V${chatVersion()}${chatVersion()!==r.v?' · 工作空间 V'+r.v:''}</span>`
  if(actions&&page===4)head.append(actions)
 }
 function overview(){
  const x=focus(),r=used(x),n=x.id
  const cards=[['原始资料',r.docs.length,'route(1)'],['知识页面',r.count,'route(3)'],['已发布版本',publishedIn(x).length,`open(${n})`],['构建记录',x.list.length,`open(${n},'history')`]]
  return `<div class="lib wkSummary"><div class="row"><div class="libgroup">${iconBox(n)}<h1>${esc(x.name)}</h1></div>${plus('新建对话','newChat()','primary upload-action')}</div>
   <p class="libintro">${esc(x.desc)}</p>
   <div class="wkStats">${cards.map(([name,count,fn])=>b(`<span>${name} <i>↗</i></span><strong>${count}</strong>`,fn,'wkStat')).join('')}</div>
   <div class="wkSection row"><h2>当前版本</h2>${b('管理版本　›',`open(${n})`,'plain')}</div>
   <div class="wkCurrent"><div><div class="libgroup"><b>V${r.v}　${esc(title(r))}</b>${r===latest(x)?tag('最新发布'):tag('历史版本','quiet')}${r.unchecked?.length?'<span class="tag">部分资料未核查</span>':''}</div><small>${r.date} 发布　·　${r.docs.length} 份资料${r.base?'　·　基于 V'+r.base+' 构建':''}</small></div>
   <div class="libgroup">${b('查看构建过程',`record(${n},${r.id})`)}${b('切换版本',`choose(${n})`)}</div></div>
   ${n===1?'<div class="wkSection row"><h2>本库评测</h2>'+b('评测中心　›','route(5)','plain')+'</div><div class="wkCurrent"><div><b>银行制度 · 黄金数据集第二版</b><br><small>50 份制度 · 305 道题 · 1,210 个必要知识点</small></div>'+b('查看评测集','route(5);km.centerTab(true)')+'</div>':''}
   <div class="wkSection row"><h2>原始资料</h2>${b('查看全部　›','route(1)','plain')}</div>
   ${names(r).slice(0,4).map((name,i)=>b(icon(1)+esc(name)+'<small>›</small>',r.mock?`file(${n},${r.id},${i})`:`originalDoc(${r.docs[i]})`,'line')).join('')}</div>`
 }
 function originalDoc(i){openDoc(i)}
 function knowledge(x,r){
  return `<div class="lib"><h1>知识页面</h1><p class="libintro">V${r.v} · ${esc(title(r))}　/　按资料查看知识摘录样例</p>`+
   文档列表('topics-'+r.id,r.docs.map((_,i)=>i),i=>r.docs[i],i=>b(icon(3)+esc(r.docs[i].replace(/\.(md|txt|csv)$/i,''))+'<small>查看摘录　›</small>',`excerptFor(${i})`,'line'),6)+'</div>'
 }
 function excerptFor(i){
  const x=focus(),r=used(x),name=r.docs[i],code=name.split(' ')[0]
  const doc=x.id===1&&(!r.sources||r.sources.has(name))&&catalog.docs[code]
  const lines=doc?doc.lines.filter(s=>s.length>14&&!/^(<!--|#|制度编号)/.test(s)).slice(0,3):[]
  dialog('知识摘录 · V'+r.v,`<h2>${esc(name)}</h2>`+(lines.length?lines.map(s=>'<p>'+esc(s)+'</p>').join('')+b('查看来源',`file(${x.id},${r.id},${i})`):'<p>此模拟资料只有文件名，未生成知识正文。</p>'))
 }


 // 一个会话只持有创建时选择的已发布版本。并购样例沿用原来的会话、引用和进度。
 const demoChats=[]
 let choice,chat
 const bound=s=>!!(s?.bound||s?.m?.length||s?.pending||s?.name)
 const chatting=()=>page===4||page===6&&workspace===4
 let collapsed=false,reportVersion='',reportSet=''
 function fold(){
  collapsed=!collapsed
  app.classList.toggle('folded',collapsed)
  const t=document.querySelector('.foldControl')
  t.title=collapsed?'展开侧栏':'收起侧栏'
  t.setAttribute('aria-label',t.title)
  if(page===2)showPhase(true)
 }
 function shelfIcon(index){
  const shapes=[
   '<rect x="3" y="3" width="7" height="7" rx="1.6"/><rect x="14" y="3" width="7" height="7" rx="1.6"/><rect x="3" y="14" width="7" height="7" rx="1.6"/><rect x="14" y="14" width="7" height="7" rx="1.6"/>',
   '<path d="M12 2.5l3 6.2 6.9 1-5 4.8 1.2 6.8-6.1-3.2-6.1 3.2 1.2-6.8-5-4.8 6.9-1Z"/>',
   '<rect x="2.5" y="4" width="19" height="4.5" rx="1.3"/><path d="M4.5 9v9.5A1.5 1.5 0 0 0 6 20h12a1.5 1.5 0 0 0 1.5-1.5V9M10 13h4"/>'
  ]
  return '<svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'+shapes[index]+'</svg>'
 }
 function landing(){
  const recent=state().category==='已下架'?[]:byRecent().slice(0,3)
  const s=state()
  return `<div class="lib lobby"><div class="row"><h1>我的知识库</h1>${plus('新建知识库','edit()','primary upload-action')}</div>
  ${recent.length?`<h2>最近访问</h2><div class="recentGrid">${recent.map(x=>{
    const r=used(x)
    return b(`${iconBox(x.id)}<span><b>${esc(x.name)}</b><small>${r?'V'+r.v+' · '+r.docs.length+' 份资料':'暂无已发布版本'}</small></span><i>↗</i>`,`enter(${x.id})`,'recentBook')
  }).join('')}</div>`:''}
  <nav>${['','已收藏','已下架'].map((k,i)=>b(shelfIcon(i)+(k||'全部知识库'),`category(${i})`,((s.category||'')===k)?'active':'')).join('')}</nav>
  ${s.category==='已下架'?'<p class="libintro">下架仅暂停使用，原有资料和版本保留。重新上架无需再次构建。</p>':''}${bar()}</div>`
 }
 function category(i){Object.assign(state(),{category:['','已收藏','已下架'][i],type:'',p:1,q:''});draw()}
 function center(){
  const x=focus()
  if(x.id===1&&examPage==='pack')return examHome()
  const set=examPage==='sets'
  const header=`<div class="lib center"><h1>评测中心</h1><nav>${b('评测报告',`centerTab(false)`,set?'':'active')}${b('评测集',`centerTab(true)`,set?'active':'')}</nav>`
  if(x.id!==1)return header+`<div class="libempty"><h2>暂无${set?'评测集':'评测报告'}</h2><p class="muted">此知识库还没有关联的${set?'评测集':'报告'}。</p></div></div>`
  const sets=[['黄金数据集 · 第二版','50 份制度 · 305 道题 · 1,210 个必要知识点','当前标准'],['黄金数据集 · 第一版','50 份制度 · 305 道题 · 1,303 个必要知识点','历史标准'],['首轮评测集','14 份制度 · 81 道题','历史归档'],['工程专户与工资代付','12 道模拟题','模拟样例']]
  if(set)return header+sets.map(([title,info,label],i)=>`<div class="librow">${iconBox(i,1)}<div><div class="libgroup"><b>${title}</b><span class="tag">${label}</span></div><small>${info}</small></div><div class="libgroup">${i===3?out('查看样例',singleReport):b('查看题目',`pack(${i})`)+b('评分规则',`pack(${i},true)`)}${b('关联报告',`related(${i})`,'plain')}</div></div>`).join('')+'</div>'
  const options=(arr,v)=>arr.map(([val,name])=>`<option value="${val}" ${String(val)===v?'selected':''}>${esc(name)}</option>`).join('')
  const filters=`<div class="libbar"><select aria-label="知识库版本" onchange="km.reportFilter(this.value,null)">${options([['','全部知识库版本'],...publishedIn(x).map(r=>[r.v,'V'+r.v+' · '+title(r)])],reportVersion)}</select><select aria-label="评测集" onchange="km.reportFilter(null,this.value)">${options([['','全部评测集'],...sets.map(([n],i)=>[i,n])],reportSet)}</select>${b('重置',`reportFilter('','')`,'plain')}</div>`
  const entries=[[3,3,'工程专户与工资代付','模拟报告',singleReport,singleReport+'#retest'],[1,2,'银行制度 · 首轮评测','历史归档',firstReport,retest]].filter(([v,k])=>(!reportVersion||+reportVersion===v)&&(!reportSet||+reportSet===k))
  return header+filters+'<p class="muted">库版本关联为演示示例。模拟报告仅供预览，未计入全量评测结果。</p>'+(entries.map(([v,k,n,label,href,recheck])=>`<div class="librow">${iconBox(k,5)}<div><div class="libgroup"><b>${n}</b><span class="tag">${label}</span></div><small>知识库 V${v}　·　${sets[k][1]}</small></div><div class="libgroup">${out('复测清单',recheck)}<a class="reportOpen" href="${href}" target="_blank" rel="noopener">查看报告 ↗</a></div></div>`).join('')||'<div class="libempty">当前条件下暂无关联报告</div>')+'</div>'
 }
 function centerTab(set){reportVersion=reportSet='';examGo(set?'sets':'reports')}
 function reportFilter(v,k){if(v!==null)reportVersion=v;if(k!==null)reportSet=k;render()}
 function related(i){reportVersion='';reportSet=String(i);examGo('reports')}
 function pack(i,rules=false){
  secondGold=i===0
  historyPack=i===2;examPage='pack';examTab=rules?'rubric':'questions'
  评测题页.复位();query=kind=activeCase='';render();document.querySelector('main').scrollTop=0
 }
 function globalChat(){
  if(!globalPage()){
   const r=used(focus())
   if(!r)return
   choice={id:active,v:r.v}
   return createChat()
  }
  pickChat()
 }
 function chatVersion(){return page===4?current.v:chat.run.v}
 function workspaceVersion(){
  const r=used(focus())
  if(!r?.mock&&r&&current.v!==r.v){
   remember();current=sessions.find(s=>s.v===r.v)
  }
 }


 function newChat(){globalChat()}
 function pickChat(){
  remember()
  choice={id:null,v:null,p:1,q:''}
  dialog('新建对话',`<div class="scopePicker"><p>选择一个知识库。对话开始后，知识库和版本将固定。</p>
  <input type="search" aria-label="搜索可用知识库" placeholder="搜索知识库" oninput="km.lookup(this.value)">
  <div id="scopeList" role="radiogroup" aria-label="选择知识库"></div>
  <div id="versionChoice"></div><div class="libgroup"><button class="chip" onclick="modal.close()">取消</button>
  <button class="primary upload-action" id="startTalk" disabled onclick="km.createChat()">开始对话</button></div></div>`)
  pickList();modal.querySelector('input').focus()
 }
 function lookup(q){Object.assign(choice,{p:1,q,id:null,v:null});pickList()}
 function turnScope(n){choice.p+=n;choice.id=null;choice.v=null;pickList()}
 function pickList(){
  const rows=books.filter(x=>!x.arch&&x.name.toLowerCase().includes(choice.q.trim().toLowerCase()))
  const max=Math.ceil(rows.length/4)
  modal.querySelector('#scopeList').innerHTML=(rows.slice((choice.p-1)*4,choice.p*4).map(x=>{
   const r=used(x)
   return `<button role="radio" aria-checked="${choice.id===x.id}" class="scopeRow" ${r?'':'disabled'} onclick="km.pickBook(${x.id})">${iconBox(x.id)}<span>${esc(x.name)}<small>${r?'当前 V'+r.v+' · '+r.docs.length+' 份资料':'暂无已发布版本'}</small></span><i></i></button>`
  }).join('')||'<p>没有匹配的知识库</p>')+(max>1?`<div class="libpages"><span>共 ${rows.length} 个知识库</span><button class="chip" onclick="km.turnScope(-1)" ${choice.p===1?'disabled':''}>上一页</button>${choice.p} / ${max}<button class="chip" onclick="km.turnScope(1)" ${choice.p>=max?'disabled':''}>下一页</button></div>`:'')
  const x=books[choice.id]
  modal.querySelector('#versionChoice').innerHTML=x?`<label>查询版本<select onchange="km.pickVersion(+this.value)">${publishedIn(x).map(r=>`<option value="${r.v}" ${r.v===choice.v?'selected':''}>V${r.v} · ${esc(title(r))}${r===used(x)?'（当前）':r===latest(x)?'（最新）':''} · ${r.docs.length} 份资料${r.unchecked?.length?' · 部分未核查':''}</option>`).join('')}</select></label>`:''
  modal.querySelector('#startTalk').disabled=!x
 }
 function pickBook(id){choice.id=id;choice.v=used(books[id]).v;pickList();modal.querySelector('[aria-checked=true]').focus()}
 function pickVersion(v){choice.v=v}
 function createChat(){
  const x=books[choice.id],r=x?.list.find(a=>a.v&&a.v===choice.v)
  if(!r||x.arch)return
  remember();modal.close()
  const s={...session(r.v),bound:true,last:Date.now()}
  if(r.mock){s.run=r;demoChats.unshift(s)}
  else sessions.unshift(s)
  resume(s)
 }
 function resume(s){
  remember()
  const r=s.run||published().find(a=>a.v===s.v)
  if(!r||books[r.owner??0].arch||!bound(s))return list()
  active=selected=r.owner??0;focus().recent=s.last=Date.now()
  if(r.mock){chat=s;workspace=4;tab='space';draw()}
  else{workspace=-1;tab='all';selectSession(s)}
 }
 function historyMenu(){
  const all=[...sessions.filter(bound),...demoChats].filter(s=>(s.run?.owner??0)===active).sort((a,b)=>(b.last||0)-(a.last||0))
  return plus('新建对话','newChat()','plus')+'<div class="sidebarTitle">最近对话</div><div class="localHistory">'+all.map(s=>{
   const x=books[s.run?.owner??0]
   const label=esc(s.name||s.m[0]?.text||'新对话')
   const on=chatting()&&(page===4?current:chat)===s
   return b(`<span>${label}</span><small>${esc(x.name)} · V${s.v}</small>`,`reopen(${!!s.run},${(s.run?demoChats:sessions).indexOf(s)})`,'recent scopedChat '+(on?'selected':''))
  }).join('')+'</div>'
 }
 function reopen(mock,i){resume((mock?demoChats:sessions)[i])}
 function lock(){
  const x=focus(),r={v:chatVersion()}
  return `<span class="boundScope" title="本会话固定查询此版本。查询其他知识库请新建对话。"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg><span>${esc(x.name)}</span> · V${r.v}</span>`
 }
 function enterChat(){
  const r=used(focus())
  if(r.mock){
   const s=chat?.run===r?chat:demoChats.find(a=>a.run===r)
   if(!s)return newChat()
   chat=s;selected=active;workspace=4;tab='space';draw();return
  }
  if(!bound(current))return newChat()
  go(4)
 }
 function mockChat(){
  const r=chat.run
  const history=chat.m.map(m=>`<div class="bubble">${esc(m.text)}</div><b class="answer-name">${mark}知识库回答</b><div class="reply">${esc(m.answer)}${m.ids.map(i=>b(esc(r.docs[i]),`file(${r.owner},${r.id},${i})`,'line')).join('')}</div>`).join('')
  return `<div class="chatgrid solo"><div class="chat"><div class="talk"><div class="talk-body">${history||`<h1>想查哪份资料？</h1><p>本次仅查询 ${esc(focus().name)} · V${r.v}。</p>${b('这个版本有哪些资料？','example()','chip')}`}</div></div><div class="compose"><textarea rows="1" aria-label="输入问题" placeholder="向当前知识版本提问…"></textarea><div class="row">${lock()}<small>资料名称检索演示</small><button class="send" aria-label="发送问题" onclick="km.ask()">↑</button></div></div></div></div>`
 }
 function bindChat(){
  if(page!==6||workspace!==4)return
  const input=document.querySelector('.compose textarea'),send=document.querySelector('.compose .send')
  input.value=chat.draft
  input.oninput=()=>{chat.draft=input.value;send.disabled=!input.value.trim()}
  input.oninput()
  input.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229){e.preventDefault();if(!e.repeat)ask()}}
  bottom()
 }
 function example(){chat.draft='这个版本有哪些资料？';ask()}
 function ask(){
  const text=chat.draft.trim(),r=chat.run
  if(!text||r.owner!==active||!chatting())return
  const q=text.toLowerCase().replace(/[？?。]/g,'')
  const list=/哪些资料|哪些文档|多少份|资料清单/.test(q)
  const ids=r.docs.map((_,i)=>i).filter(i=>list||r.docs[i].toLowerCase().includes(q)).slice(0,5)
  const answer=ids.length?(list?`这个版本有 ${r.docs.length} 份资料，以下列出${r.docs.length>5?'前 5 份':'全部资料'}。`:'当前版本的资料名中有以下匹配项。'):'当前版本没有匹配的资料名。此演示只按文件名查找，可输入关键词或文档编号。'
  chat.m.push({text,ids,answer});chat.draft='';chat.last=Date.now();render();document.querySelector('.compose textarea').focus()
 }

 function quick(){
  pop('切换知识库','<div class="libDialog"><input type="search" placeholder="搜索知识库名称" oninput="km.find(this.value)"><div id="libmatches"></div>'+b('管理全部知识库 →','list()','plain')+'</div>')
  find('');modal.querySelector('input').focus()
 }
 function find(q){
  const rows=books.filter(x=>!x.arch&&x.name.toLowerCase().includes(q.trim().toLowerCase())).sort((a,b)=>(b.recent||0)-(a.recent||0))
  document.querySelector('#libmatches').innerHTML=rows.slice(0,6).map(x=>b((x===focus()?'✓　':'')+esc(x.name)+`<small>${used(x)?'V'+used(x).v+' · '+used(x).docs.length+' 份资料':'暂无版本'}　›</small>`,`enter(${x.id})`,'line')).join('')||'<p>无匹配知识库</p>'
 }
 function choose(id){
  const x=books[id]
  if(!latest(x))return open(id,'history')
  pop(esc(x.name)+' · 选择版本','<div class="libDialog">'+publishedIn(x).slice(0,5).map(r=>b((used(x)===r&&active===id?'✓　':'')+'V'+r.v+' · '+esc(title(r))+`<small>${r.docs.length} 份资料</small>`,`change(${id},${r.v})`,'line')).join('')+b('查看全部版本 →',`open(${id})`,'plain')+'</div>')
 }
 function summary(x){
  const r=used(x),last=x.list[0]
  const count=publishedIn(x).length
  return `<article class="librow">${iconBox(x.id)}<div><div class="libgroup">${b(esc(x.name),`enter(${x.id})`,'libname')}${x.star?'★':''}${x.arch?tag('已下架','quiet'):x.recent>5?tag('最近访问','quiet'):''}${last&&!last.v?tag(last.failed?'构建失败':status(last),last.failed?'bad':'quiet'):!last?tag('待添加文档','quiet'):''}</div><p>${esc(x.desc||'尚未填写简介')}</p><div class="libmeta">${r?`<b>当前 V${r.v}</b><span>${r.docs.length} 份文档</span><span>${r.count} 个知识页面</span>`:'尚无已发布版本'}<span>${count} 个版本</span><span>${x.list.length} 次构建</span><span>${last?.date||now()}</span></div></div><div class="libgroup">${x.arch?b('重新上架',`archive(${x.id})`,'primary upload-action'):b('构建记录',`open(${x.id},'history')`,'plain')+b(last===working?'查看进度':'进入工作空间　→',last===working?`record(${x.id},${last.id})`:r?`enter(${x.id})`:`enter(${x.id})`)}${x.arch?'':b('···',`more(${x.id})`,'more')}</div></article>`
 }
 function entry(x,r){
  const v=tab==='versions',num=x.list.length-x.list.indexOf(r)
  return `<article class="librow">${iconBox(v?x.id:3,v?3:2)}<div><div class="libgroup">${v?'<b>V'+r.v+'　'+esc(title(r))+'</b>':b('第 '+num+' 次构建',`record(${x.id},${r.id})`,'libname')}${v?(used(focus())===r?'<span class="tag">当前使用</span>':r===latest(x)?tag('最新'):''):tag(status(r),r.failed?'bad':r.v?'':'quiet')}${r.unchecked?.length?tag('部分资料未核查','quiet'):''}</div><div class="libmeta"><span>${r.date||now()}</span><span>${r.docs.length} 份文档</span><span>${v?r.count+' 个知识页面':r.v?'发布为 V'+r.v:r.failed?'知识核查未通过':r.cancelled?'未发布':'执行中'}</span></div></div><div class="libgroup">${v?(r===used(x)||x.arch?'':b('设为当前',`change(${x.id},${r.v})`))+b('构建过程',`record(${x.id},${r.id})`,'plain')+(x.arch?'':b('基于此版本构建',`add(${x.id},${r.id})`))+b('···',`edit(${x.id},${r.id})`,'more'):b('查看详情　›',`record(${x.id},${r.id})`)}</div></article>`
 }
 function bar(){
  const s=state(),all=tab==='all',options=all?['全部状态','已发布','构建中','构建失败','已取消']:tab==='versions'?['全部版本','部分资料未核查']:['全部状态','已发布','失败','已取消','构建中']
  return `<div class="libbar"><input type="search" aria-label="搜索" placeholder="${all?'搜索知识库名称或简介':tab==='versions'?'搜索版本名称或版本号':'搜索构建序号、版本或日期'}" oninput="km.filter('q',this.value)"><select aria-label="筛选" onchange="km.filter('type',this.value)">${options.map((o,i)=>`<option value="${i?o:''}" ${o===s.type?'selected':''}>${o}</option>`).join('')}</select><select aria-label="排序" onchange="km.filter('sort',this.value)"><option value="new">最新优先</option><option value="old" ${s.sort==='old'?'selected':''}>最早优先</option></select></div><div id="librows"></div>`
 }
 function filter(k,val){state()[k]=val;if(k!=='p')state().p=1;rows();if(k==='p')document.querySelector('main').scrollTop=0}
 function rows(){
  if(!document.querySelector('#librows'))return
  const s=state(),x=lib(),all=tab==='all',match=t=>t.toLowerCase().includes(s.q.toLowerCase().trim())
  document.querySelector('.libbar input').value=s.q
  let items=all?books.filter(a=>match(a.name+' '+a.desc)&&!!a.arch===(s.category==='已下架')&&(s.category!=='已收藏'||a.star)&&(!s.type||a.list[0]&&status(a.list[0])===s.type.replace('构建失败','失败'))).sort((a,b)=>b.stamp-a.stamp):
   x.list.filter((r,j)=>(tab!=='versions'||r.v)&&match(`第 ${x.list.length-j} 次构建 V${r.v||''} ${r.v?title(r):''} ${r.date}`)&&(!s.type||status(r)===s.type||s.type==='部分资料未核查'&&r.unchecked?.length))
  if(s.sort==='old')items.reverse()
  const max=Math.max(1,Math.ceil(items.length/5));s.p=Math.min(max,Math.max(1,s.p))
  const turn=(n,l)=>`<button class="chip" ${n<1||n>max?'disabled':''} onclick="km.filter('p',${n})">${l}</button>`
  document.querySelector('#librows').innerHTML=(items.slice(5*s.p-5,5*s.p).map(a=>all?summary(a):entry(x,a)).join('')||'<div class="libempty">没有匹配记录　'+b('重置筛选','reset()')+'</div>')+`<div class="libpages"><span>共 ${items.length} 条 · 每页 5 条</span>${turn(s.p-1,'上一页')} ${s.p} / ${max} ${turn(s.p+1,'下一页')}</div>`
 }
 function reset(){Object.assign(state(),{p:1,q:'',type:'',sort:'new'});draw()}
 function home(){
  if(globalPage())return landing()
  if(workspace>=0)return space()
  const x=lib()
  const top=tab==='all'?`<div class="row"><h1>知识库管理</h1>${plus('新建知识库','edit()','primary upload-action')}</div><div class="libintro">进入独立工作空间，查看本库资料、知识与对话。</div>`:
   `<div class="row"><h1>${esc(x.name)}</h1><div class="libgroup">${x.arch?b('重新上架',`archive(${x.id})`):plus('添加文档',`add(${x.id},${(x===focus()?used(x):latest(x))?.id||0})`,'primary upload-action')}${b('···',`more(${x.id})`,'more')}</div></div><div class="libintro">${esc(x.desc)}</div><nav>${b('版本管理　'+publishedIn(x).length,`open(${x.id})`,tab==='versions'?'active':'')}${b('构建记录　'+x.list.length,`open(${x.id},'history')`,tab==='history'?'active':'')}</nav>`
  return '<div class="lib">'+top+(tab!=='all'&&!publishedIn(x).length&&tab==='versions'?'<div class="libempty"><h2>还没有可用版本</h2>'+(x.list.length?b('查看构建记录',`open(${x.id},'history')`):'添加文档，开始首次构建。')+'</div>':bar())+'</div>'
 }

 function dialog(name,text){pop(name,'<div class="libDialog">'+text+'</div>')}
 function busy(id){return working?.owner===id||id===0&&timer}
 function more(id){
  const x=books[id]
  if(x.arch)return archive(id)
  dialog(esc(x.name),b('修改名称与简介',`edit(${id})`,'line')+b(x.star?'取消收藏':'收藏知识库',`favorite(${id})`,'line')+(busy(id)?'<p class="muted">构建结束后可下架此知识库。</p>':b('下架知识库',`archive(${id})`,'line rust')))
 }
 function archive(id){
  const x=books[id],off=!!x.arch
  if(!off&&busy(id))return more(id)
  dialog(off?'重新上架知识库？':'下架知识库？',`<h2>${esc(x.name)}</h2><p class="muted">${publishedIn(x).length} 个已发布版本　·　${x.list.length} 次构建</p><p>${off?'重新上架后可继续使用原有版本和资料，无需重新构建。':'下架后，工作空间暂停使用，不能新建对话或上传文档。资料、历史版本、构建记录和评测结果都会保留。'}</p>${off?'':'<p class="muted">随时可在首页「已下架」中重新上架。</p>'}<div class="libgroup"><button class="chip" onclick="modal.close()">取消</button>${b(off?'确认重新上架':'确认下架',`setOffline(${id},${!off})`,'primary upload-action')}</div>`)
 }
 function setOffline(id,offline){
  const x=books[id]
  if(offline&&busy(id))return more(id)
  x.arch=offline
  filters.all=null
  list()
  const notice=document.createElement('div')
  notice.className='shelfNote row'
  notice.setAttribute('role','status')
  notice.innerHTML=`<span>「${esc(x.name)}」已${offline?'下架，资料已保留':'重新上架'}</span>`+(offline?b('查看已下架','category(2)','plain'):b('进入工作空间 →',`enter(${id})`,'plain'))
  document.querySelector('.lobby .row').after(notice)
 }
 function favorite(id){books[id].star=!books[id].star;draw()}
 function edit(id,rid){
  const x=books[id],r=x?.list.find(y=>y.id===rid)
  dialog(r?'修改版本名':x?'编辑知识库':'新建知识库',`<form onsubmit="event.preventDefault();km.save()"><label>${r?'版本名称':'知识库名称'}</label><input name="nm" placeholder="${r?'输入版本名称':'如：对公业务制度'}" required maxlength="48" pattern=".*\\S.*">${r?'':'<label>简介（可选）</label><input name="desc" maxlength="100" placeholder="这个知识库包含哪些资料？">'}<div class="libgroup"><button type="button" class="chip" onclick="modal.close()">取消</button><button class="primary upload-action">${x?'保存':'创建并添加文档'}</button></div></form>`)
  form={x,r};modal.querySelector('[name=nm]').value=r?title(r):x?.name||''
  if(!r)modal.querySelector('[name=desc]').value=x?.desc||''
  modal.querySelector('[name=nm]').focus()
 }
 function save(){
  const {x,r}=form,n=modal.querySelector('[name=nm]').value.trim()
  if(!n)return
  if(!r&&books.some(a=>a!==x&&a.name===n)){const field=modal.querySelector('[name=nm]');field.setCustomValidity('已有同名知识库，请换一个名称');field.oninput=()=>field.setCustomValidity('');field.reportValidity();return}
  if(r)r.title=n
  else{
   const d=modal.querySelector('[name=desc]').value.trim()
   if(x){x.name=n;x.desc=d}
   else{
    const id=books.length;books.push({id,name:n,desc:d,list:[],stamp:Date.now()})
    filters.all=null;open(id);add(id);return
   }
  }
  draw()
 }
 function record(id,rid){
  if(books[id].arch)return archive(id)
  activate(id)
  selected=id;workspace=-1;tab='history';const x=lib(),r=x.list.find(a=>a.id===rid)
  if(modal.open)modal.close()
  if(!r.mock){viewRun(runs.indexOf(r));document.querySelector('main').scrollTop=0;return}
  clearVisual();page=2;detail=r;render();document.querySelector('main').scrollTop=0
 }
 function back(){open(detail?.mock?detail.owner:0,'history')}
 // 每个目标库和基础版本各自保留临时清单，禁止切换时携带另一库的文件。
 function add(id,rid,auto=false){
  if(working||timer){
   const wi=working?.owner??0,wr=working||runs[0]
   return dialog('已有构建正在运行',`<p>「${esc(books[wi].name)}」正在构建。完成或取消后，才能开始下一次构建。</p>${b('查看构建进度',`record(${wi},${wr.id})`,'primary upload-action')}`)
  }
  if(id!==active)return
  if(books[id].arch)return dialog('已下架',b('重新上架',`archive(${id})`))
  upload={drafts:new Map(),id,base:rid||0}
  loadDraft(id,rid||0)
  if(auto)pickFiles()
 }
 function loadDraft(id,base){
  const x=books[id],key=id+'-'+base,r=x.list.find(y=>y.id===base)
  upload.bases??=new Map();upload.bases.set(id,base)
  if(!upload.drafts.has(key))upload.drafts.set(key,{extra:[],replaced:new Set(),pending:[],out:new Set(),name:'',p:1,filter:'all',q:'',warning:''})
  Object.assign(upload,{id,base,r,old:r?names(r):[],d:upload.drafts.get(key)})
  const opts=(arr,f,sel)=>arr.map(a=>`<option value="${a.id}" ${a.id===sel?'selected':''}>${esc(f(a))}</option>`).join('')
  const versions=publishedIn(x)
  dialog('上传文档',`<div class="uploadDesk">
   <div class="targetRow"><label>目标知识库<select id="destination" disabled>${opts(books.filter(a=>!a.arch),a=>a.name,id)}</select></label>
   <label>基础版本<select id="base" onchange="km.base(+this.value)">${r&&!r.v?`<option selected value="${r.id}">第 ${x.list.length-x.list.indexOf(r)} 次构建 · 沿用清单</option>`:''}${opts(versions,a=>'V'+a.v+' · '+title(a),base)}<option value="0" ${!r?'selected':''}>不复用资料</option></select></label></div>
   <div class="destHint">将在 <b>${esc(x.name)}</b> 创建 <b>V${(latest(x)?.v||0)+1}</b>　·　${versions.length?'保留历史版本，完成后手动切换':'首次构建，成功后可使用'}</div>
   ${r?.v&&r!==latest(x)?'<small class="rust">基于历史版本 V'+r.v+' 构建，之后版本的资料变更不会自动带入。</small>':''}
   <input type="file" id="pick" hidden multiple accept=".txt,.md,.csv" onchange="km.take(this)">
   <div class="row"><div class="libgroup">${plus('选择文件','pickFiles()','primary upload-action')}${b('添加示例资料','sample()')}</div><small>支持 TXT、Markdown、CSV</small></div>
   <div class="libfiles"></div>
   <label class="vfield">版本名称<input id="vname" maxlength="48" placeholder="选填，例如：补充开户规则" oninput="km.versionName(this.value)"></label>
   <small>本地演示只保留文件名，不读取正文、不外发。资料仅加入当前知识库。</small>
   <div class="row uploadFoot"><label><input id="checked" type="checkbox" onchange="km.confirmed()"> 已核对目标库及本次全量资料</label><div class="libgroup"><button class="chip" onclick="modal.close()">取消</button>${b('开始构建','start()','primary upload-action')}</div></div>
   </div>`)
  modal.querySelector('#vname').value=upload.d.name
  pickedFiles()
 }
 function target(id){const x=books[id];loadDraft(id,upload.bases.get(id)??(x===focus()?used(x):latest(x))?.id??0)}
 function base(rid){loadDraft(upload.id,rid)}
 function versionName(n){upload.d.name=n}
 function pickFiles(){modal.querySelector('#pick').click()}
 function take(input){
  include(Array.from(input.files,f=>f.name));input.value=''
 }
 function include(items){
  const {old,d}=upload,rejected=[]
  for(const n of items){
   if(!/\.(md|txt|csv)$/i.test(n)){rejected.push(n+' 格式不支持');continue}
   const conflict=[...old,...d.extra].find(a=>a.toLowerCase()===n.toLowerCase())
   if(conflict){
    if(old.includes(conflict)){if(!d.pending.includes(conflict))d.pending.push(conflict)}
    else rejected.push(n+' 已在新增清单中')
    continue
   }
   d.extra.unshift(n)
  }
  d.warning=rejected.length?`${rejected.length} 项未加入：${rejected[0]}`:''
  d.p=1;d.q='';d.filter='all';pickedFiles()
 }
 function sample(){
  const n=1+upload.d.extra.length+upload.old.length
  include(['操作细则（修订版）'+n+'.md','业务办理流程'+n+'.txt','核对清单'+n+'.csv'])
 }
 function replaceFiles(ok){
  const d=upload.d
  if(ok)for(const n of d.pending){d.out.delete(n);d.replaced.add(n)}
  d.pending=[];pickedFiles()
 }
 function remove(i){
  const {old,d}=upload
  if(i<old.length){const n=old[i];if(!d.replaced.delete(n)){if(d.out.has(n))d.out.delete(n);else d.out.add(n)}}
  else d.extra.splice(i-old.length,1)
  d.warning='';pickedFiles()
 }
 function confirmed(){modal.querySelector('.uploadFoot .primary').disabled=!!upload.d.pending.length||!upload.items.length||!modal.querySelector('#checked').checked}
 function pickedFiles(change=true){
  const u=upload,{old,d}=u
  u.items=[...old.filter(n=>!d.out.has(n)),...d.extra]
  const groups=[['all','全部',u.items.length],['kept','保留',old.length-d.out.size-d.replaced.size],['replaced','替换',d.replaced.size],['added','新增',d.extra.length],['out','移除',d.out.size]]
  const files=[...old,...d.extra].map((name,i)=>({name,i,key:i>=old.length?'added':d.out.has(name)?'out':d.replaced.has(name)?'replaced':'kept'}))
  const subset=files.filter(f=>(d.filter==='all'?f.key!=='out':f.key===d.filter)&&f.name.toLowerCase().includes(d.q.toLowerCase().trim())).sort((a,b)=>Number(b.key==='added')-Number(a.key==='added'))
  const max=Math.max(1,Math.ceil(subset.length/4));d.p=Math.max(1,Math.min(max,d.p))
  const html=subset.slice(d.p*4-4,d.p*4).map(f=>`<div class="row"><span>${f.key==='added'?'<span class="tag">新增</span> ':f.key==='replaced'?'<span class="tag">替换</span> ':''}${esc(f.name)}</span>${b(f.key==='out'?'恢复':f.key==='replaced'?'撤销替换':'移除',`remove(${f.i})`,'plain')}</div>`).join('')
  modal.querySelector('.libfiles').innerHTML=`<div class="row fileFilters"><div>${groups.map(([key,label,n])=>b(label+' '+n,`group('${key}')`,d.filter===key?'on':'')).join('')}</div><input type="search" placeholder="搜索文件名" aria-label="搜索文件名" oninput="km.look(this.value)"></div>`+(d.pending.length?`<div class="destHint" role="status">与基础版本同名的文件共 ${d.pending.length} 份，替换仅影响新版本。<div class="sameNames">${d.pending.map(esc).join('<br>')}</div><div class="libgroup">${b('跳过','replaceFiles(false)')}${b('确认替换','replaceFiles(true)','primary upload-action')}</div></div>`:'')+(d.warning?`<div class="rust">${esc(d.warning)}</div>`:'')+(html||'<p class="muted">'+(files.length?'无匹配文件':'请选择文件，或添加示例资料。')+'</p>')+
   (max===1?'':`<div class="libpages"><span>共 ${subset.length} 份</span><button class="chip" onclick="km.turn(-1)" ${d.p===1?'disabled':''}>上一页</button> ${d.p} / ${max} <button class="chip" onclick="km.turn(1)" ${d.p===max?'disabled':''}>下一页</button></div>`)
  modal.querySelector('.libfiles input').value=d.q
  if(change)modal.querySelector('#checked').checked=false
  confirmed()
 }
 function turn(n){upload.d.p+=n;pickedFiles(false)}
 function group(k){Object.assign(upload.d,{filter:k,p:1,q:''});pickedFiles(false)}
 function look(q){Object.assign(upload.d,{q,p:1});pickedFiles(false);modal.querySelector('.libfiles input').focus()}
 function start(){
  if(upload.d.pending.length||upload.id!==active||working||timer||!upload.items.length||!modal.querySelector("#checked").checked)return
  const x=books[upload.id],r={id:++seq,owner:x.id,base:upload.r?.v,kept:upload.old.length-upload.d.out.size-upload.d.replaced.size,replaced:upload.d.replaced.size,added:upload.d.extra.length,removed:upload.d.out.size,docs:upload.items,started:Date.now(),mock:true,step:-1,date:now(),title:modal.querySelector('#vname').value.trim()||'资料更新',count:upload.items.length*3}
  // 只有从原版本保留的样例文件可以继续打开正文，不能凭同名跨库关联。
  r.sources=new Set(upload.old.filter(n=>!upload.d.replaced.has(n)&&!upload.d.out.has(n)&&(!upload.r?.sources||upload.r.sources.has(n))))
  x.list.unshift(r);working=r;upload=null;x.stamp=Date.now();filters[x.id+'history']=null;filters[x.id+'versions']=null
  record(x.id,r.id)
  clock=setInterval(()=>{
   r.step=Math.min(3,Math.floor((Date.now()-r.started)/phaseTime)-1)
   if(Date.now()-r.started>=runEnd){
    x.current=used(x)?.v??1;r.v=(latest(x)?.v||0)+1;r.step=5;stop(r)
   }
  },150)
 }
 function stop(r){clearInterval(clock);working=null;if(page===6||page===2&&detail===r)render();else side()}
 function cancel(){working.cancelled=true;stop(working)}
 function filesView(r){
  return 文档列表('lib-'+r.id,r.docs.map((_,i)=>i),i=>r.docs[i],i=>b(esc(r.docs[i])+`<small>查看资料 ›</small>`,`file(${r.owner},${r.id},${i})`,'line'),5)
 }
 function file(id,rid,i){
  const r=books[id].list.find(a=>a.id===rid),name=r.docs[i],code=name.split(' ')[0]
  if(id===1&&(!r.sources||r.sources.has(name))&&catalog.docs[code]&&name===code+' '+catalog.docs[code].name)return sourceText(code)
  const original=files.findIndex(f=>f[1]===name)
  if(id===0&&r.sources?.has(name)&&original>=0)return pop('资料详情',fileBody(original))
  dialog(esc(name),`<p>${esc(books[id].name)} · ${r.v?'V'+r.v:'未发布'}</p><p>演示只保留文件名，未载入正文。</p>`)
 }
 function mockDetail(r){
  const x=books[r.owner]
  return `<div class="lib">${b('‹　'+esc(x.name)+' / 构建记录','back()','back')}<div class="row"><h1>第 ${x.list.length-x.list.indexOf(r)} 次构建</h1>${tag(status(r),r.failed?'bad':'')}</div><p class="muted">${r.date}　·　${r.docs.length} 份文档　·　${r.v?'发布为 V'+r.v:'未发布'}</p>${r.kept!=null?'<p class="muted">'+(r.base?'基于 V'+r.base+'　':'')+'保留 '+r.kept+' 份 · 替换 '+r.replaced+' 份 · 新增 '+r.added+' 份 · 移除 '+r.removed+' 份</p>':''}${r.trace&&window.originalTrace?'<a href="'+window.originalTrace+'" class="linkout" target="_blank" rel="noopener">打开原 14 份制度的批次与页面对照 ↗</a>':''}${buildPanel(r)}${r.failed?'<p>核查批次未返回结果，重试后仍未完成。此前已发布版本不受影响。</p>':''}${r.v?(used(x)===r?'':'<p>当前仍使用 V'+used(x).v+'，切换不会影响已有对话。</p>')+b((used(x)===r?'进入 V':'切换至 V')+r.v,`change(${x.id},${r.v})`,'primary upload-action'):r===working?b('取消本次构建','cancel()'):b('用相同资料重新构建',`add(${x.id},${r.id})`,'primary upload-action')}<h2>本次构建材料</h2>${filesView(r)}</div>`
 }
 function phase(r,i,s){
  const n=r.docs.length
  if(i>s.stage)return '<p>尚未执行</p>'
  const a=['检查资料清单与文件格式。',r.trace?'14 份制度分成 6 批，按来源查看提取结果。':`将 ${n} 份资料按每批最多 4 份分为 ${Math.ceil(n/4)} 批，提取实体、关系和指标。`,'汇总待核实条款，集中查阅来源。',r.failed&&s.finished?'核查批次未返回结果，发布已阻止。':'对照原文检查引证与事实。','合并重复条目，生成索引和发布清单。']
  return `<b>${flowTitles[i]}　·　${s.stage===i?(s.finished?status(r):'执行中'):'已完成'}</b><p>${a[i]}</p>`+(i===1?`<div class="libgroup">${b('查看分批',`batches(0)`)}<a class="linkout" target="_blank" rel="noopener" href="构建追溯-批量模拟.html">大批量追溯样例 ↗</a></div>`:'')
 }
 function batches(j){
  const r=detail,n=r.trace?6:Math.ceil(r.docs.length/4),cuts=[0,2,6,10,11,12,14],start=r.trace?cuts[j]:j*4
  dialog(`提取批次 · ${j+1} / ${n}`,r.docs.slice(start,r.trace?cuts[j+1]:start+4).map((s,i)=>b(esc(s),`file(${r.owner},${r.id},${start+i})`,'line')).join('')+'<div class="libgroup">'+(j?b('上一批',`batches(${j-1})`):'')+(j+1<n?b('下一批',`batches(${j+1})`):'')+'</div>')
 }
 function space(){
  const x=focus(),r=used(x)
  const base=`<div class="lib">${b('‹　版本管理',`open(${x.id})`,'back')}<h1>${esc(x.name)}</h1><p class="muted">V${r.v} · ${esc(title(r))}　/　${r.docs.length} 份资料　/　${r.count} 个知识页面</p>`
  if(workspace===0)return overview()
  if(workspace===1)return base+'<div class="row"><h2>原始资料</h2>'+plus('添加文档',`add(${x.id},${r.id})`,'primary upload-action')+'</div>'+filesView(r)+'</div>'
  if(workspace===4)return mockChat()
  return knowledge(x,r)
 }
 return {setOffline,center,pack,centerTab,fold,reportFilter,related,category,activate,enter,overview,originalDoc,excerptFor,newChat,lookup,turnScope,pickBook,pickVersion,createChat,reopen,lock,enterChat,bindChat,ask,example,bound,init,home,side,rows,quick,find,choose,change,route,list,open,record,back,filter,reset,more,edit,archive,favorite,save,add,target,base,versionName,look,confirmed,group,pickFiles,take,sample,replaceFiles,remove,turn,start,cancel,file,mockDetail,phase,batches,live:r=>working===r,original:()=>{active=0;books[0].current=ver()},currentId:()=>used(focus()).id}

})()
