const $=id=>document.getElementById(id),结构=JSON.parse($('report-schema').textContent)
// 仅站内交付页面提供工作空间返回入口，离线单文件仍在报告内导航。
if (['http:', 'https:'].includes(location.protocol) && location.pathname.startsWith('/assets/evaluation/reports/')) {
  $('evaluationBack').href='/#evaluation'
  $('evaluationBack').textContent='← 返回评测中心'
}
const {指标,解释,检查,有,文,合计,均值,等值,去重,计数,一致,标签,统计,验证}=createChecks(结构)
// 先筛选整份快照，再按当前页切片。页码从 1 起，题号定位用筛选后的下标。
function 创建分页(标识,每页=10,单位='题'){
  let 页码=1,总数=0,重画=null
  const 页数=()=>Math.max(1,Math.ceil(总数/每页))
  const 首项=()=>(页码-1)*每页
  const 容器=()=>[...document.querySelectorAll('[data-pager="'+标识+'"]')]
  function 更新(新页,回到开头=true){
    页码=Math.min(页数(),Math.max(1,Math.trunc(新页)||1))
    重画()
    const 顶部=容器()[0]
    if(顶部&&回到开头){
      顶部.scrollIntoView({block:'start'})
      顶部.focus({preventScroll:true})
    }
  }
  function 绘制(数量,回调,定位=-1){
    总数=数量
    重画=回调
    if(定位>=0)页码=Math.floor(定位/每页)+1
    页码=Math.min(页码,页数())
    const 末页=页数()
    const 按钮=(序号,标题,说明,当前=false)=>'<button type="button" data-go="'+序号+'" aria-label="'+说明+'"'+(当前?' aria-current="page"':'')+(序号<1||序号>末页?' disabled':'')+'>'+标题+'</button>'
    let 页组='',前页=0
    const 候选=末页<=7?Array.from({length:末页},(_,i)=>i+1):[1,页码-1,页码,页码+1,末页]
    for(const n of [...new Set(候选)].sort((a,b)=>a-b)){
      if(n<1||n>末页)continue
      if(n-前页===2)页组+=按钮(n-1,n-1,'第 '+(n-1)+' 页')
      if(n-前页>2)页组+='<span class="dots-gap">…</span>'
      页组+=按钮(n,n,'第 '+n+' 页',n===页码);前页=n
    }
    const 数量文案=总数?'第 '+(首项()+1)+'–'+Math.min(页码*每页,总数)+' '+单位+'，共 '+总数+' '+单位:'共 0 '+单位
    for(const [位置,容] of 容器().entries()){
      容.tabIndex=-1
      容.hidden=!总数||(位置>0&&(末页===1||总数-首项()<=2))
      if(容.hidden){容.replaceChildren();continue}
      容.innerHTML='<span class="pg-stat" aria-live="polite">'+数量文案+'</span>'+
       '<select aria-label="每页数量">'+[5,10,20,50].map(n=>'<option value="'+n+'"'+(n===每页?' selected':'')+'>每页 '+n+' '+单位+'</option>').join('')+'</select>'+
       '<div class="pg-actions">'+按钮(页码-1,'‹','上一页')+'<span class="pg-numbers">'+页组+'</span><span class="pg-short">'+页码+' / '+末页+' 页</span>'+按钮(页码+1,'›','下一页')+'</div>'+
       (末页>2?'<label class="pg-jump">跳至 <input type="number" inputmode="numeric" min="1" max="'+末页+'" aria-label="跳转页码" value="'+页码+'"> 页 <button type="button" data-jump>跳转</button></label>':'')
      const 跳到=()=>{const input=容.querySelector('input');if(input.value===''){input.focus();return}更新(Number(input.value))}
      容.onclick=e=>{
        const b=e.target.closest('button')
        if(!b||b.disabled)return
        if(b.hasAttribute('data-jump'))跳到()
        else if(b.dataset.go)更新(+b.dataset.go)
      }
      容.onkeydown=e=>{if(e.key==='Enter'&&e.target.matches('input')){e.preventDefault();跳到()}}
      容.onchange=e=>{
        if(!e.target.matches('select'))return
        const 原首项=首项();每页=+e.target.value;更新(Math.floor(原首项/每页)+1,位置>0)
      }
    }
    return 首项()
  }
  return {绘制,起点:首项,容量:()=>每页,复位:()=>{页码=1},切片:数组=>数组.slice(首项(),首项()+每页)}
}


const 数字=n=>n==null?'未采集':n.toLocaleString('zh-CN')
const 百分比=n=>n==null?'—':Number((n*100).toFixed(2))+'%'
const 秒=n=>n==null?'未采集':(n/1000).toFixed(2)+' 秒'
const 无=s=>'<div class="absent">'+文(s)+'</div>'
const 折=(标题,体,样式='point-detail')=>'<details class="'+样式+'"><summary>'+标题+'</summary>'+体+'</details>'
function 表格(列,行){
 if(!行.length)return 无('未采集')
 return '<table><thead><tr>'+列.map(t=>'<th scope="col">'+t+'</th>').join('')+'</tr></thead><tbody>'+行.map(r=>'<tr>'+r.map((v,i)=>'<td data-title="'+列[i].replace('<br>','')+'">'+v+'</td>').join('')+'</tr>').join('')+'</tbody></table>'
}
let 数据,全部,元,复测=false
const 阶段=()=>数据.构建.阶段||[]
const 问答=t=>t.作答尝试?.map(x=>x.问答计量)||[]
const 历时=a=>!a.length||a.some(x=>x.耗时毫秒==null)?null:合计(a.map(x=>x.耗时毫秒))
function 用量行(label,groups,absent=false){
 const raw=groups.flatMap(x=>x.请求记录||[]),rs=raw.filter(x=>x.回执==='完整')
 const lost=absent||!groups.length||groups.some(x=>x.请求记录===null)
 const known=groups.some(x=>x.请求记录!==null)
 const partial=(v,part)=>v+(part?'<small>部分</small>':'')
 const count=x=>known?partial(数字(x),lost):'未采集'
 function sum(k){
  const ns=rs.map(x=>x[k]).filter(n=>n!=null)
  if(!known||(!ns.length&&raw.length))return '未采集'
  return partial(数字(合计(ns)),lost||ns.length<raw.length)
 }
 const total=rs.length||known&&!raw.length?partial(数字(合计(rs.map(x=>x.输入+x.输出))),lost||rs.length<raw.length):'未采集'
 const times=groups.filter(x=>x.耗时毫秒!=null)
 return [文(label),count(raw.length),count(rs.length),sum('输入'),sum('缓存读取'),sum('输出'),sum('推理'),total,times.length?partial(秒(历时(times)),absent||times.length!==groups.length):'未采集']
}
const 计量表=r=>表格(['阶段','请求','完整回执','输入词元','缓存读取','输出词元','推理词元','词元合计','耗时合计'],r)
function 批次(){
 $('batchNo').textContent=元.批次编号
 $('mark').textContent=元.数据性质==='模拟'?'模拟数据 · 非实测':'实测报告'
 $('scopeNote').textContent=元.范围说明
 $('identity').innerHTML=Object.entries(元).filter(([k])=>k!=='范围说明').map(([k,v])=>'<dt>'+文(k)+'</dt><dd>'+文(v)+'</dd>').join('')
 $('footer').textContent=(元.数据性质==='模拟'?'仅用于界面预览，样例不计入真实评测。':'只读归档。')+'问题标签供筛查，归因请核对原文及判定依据。'
 $('buildInfo').textContent=数据.构建.说明
 $('build').innerHTML=表格(['构建阶段','状态','进度','阶段结果','阶段耗时'],阶段().map(s=>[文(s.阶段),文(s.状态),文(s.进度),文(s.阶段结果),秒(s.计量.耗时毫秒)]))
 $('checks').innerHTML=阶段().map(s=>s.检查记录?.length?s.检查记录.map(e=>'<p><b>'+文(s.阶段)+' · '+文(e.批次)+'</b>　尝试 '+e.尝试序号+' · '+文(e.状态)+'　'+文(e.说明)+'<br><small>运行段 '+文(e.运行段编号)+' · 事件 '+e.事件序号+'</small></p>').join(''):'<p>'+文(s.阶段)+' · '+(s.检查记录?'无额外记录':'未采集')+'</p>').join('')||无('未采集检查记录')
 const groups=去重(全部.map(t=>t.问题类型))
 for(const k of groups)$('type').add(new Option(k,k))

 const rows=[...groups,''].map(k=>{
  const list=全部.filter(t=>!k||t.问题类型===k)
  return ['<button data-kind="'+文(k)+'">'+文(k||'整体')+'</button>',list.length,list.filter(t=>t.问题.length).length,...指标.map(n=>百分比(统计(list,n).均值))]
 })
 $('types').innerHTML=表格(['题型','题数','有线索',...指标.map(n=>n.length>3?n.slice(0,2)+'<br>'+n.slice(2):n)],rows)
 const a=阶段().map(s=>s.计量),b=全部.flatMap(问答),c=全部.map(t=>t.判卷计量)
 const miss=全部.some(t=>!问答(t).length)
 $('usage').innerHTML=计量表([用量行('应用累计',[...a,...b],!a.length||miss),用量行('构建',a),用量行('问答',b,miss),用量行('判卷',c)])
 $('segment-usage').innerHTML=阶段().length?计量表(阶段().map(s=>用量行(s.阶段,[s.计量]))):无('缺少分段记录')
 const missing=[],pending=[]
 function collect(label,g){
  if(!g||g.请求记录==null)pending.push(label)
  for(const r of g?.请求记录||[])if(r.回执!=='完整')missing.push([文(label),文(r.角色),文(r.运行段编号)+' / '+文(r.请求编号),文(r.回执),文(r.缺失原因)])
 }
 for(const s of 阶段())collect('构建 · '+s.阶段,s.计量)
 for(const t of 全部){
  if(!问答(t).length)collect(t.案例编号+' 问答',null)
  问答(t).forEach((x,i)=>collect(t.案例编号+' · 尝试 '+(i+1),x))
  collect(t.案例编号+' 判卷',t.判卷计量)
 }
 $('unreceived').innerHTML=missing.length?表格(['阶段与题号','角色','运行段 / 请求','回执','原因'],missing):无('已提供的请求中未发现不完整回执。')
 $('costNote').textContent='“部分”只累计有记录的量，缺失不补零。'+(pending.length?'未采集请求明细的记录有 '+pending.length+' 项。':'')
 $('latency').innerHTML=表格(['阶段','已计时 / 计划','平均','中位数','第 95 百分位','最长'],['问答','判卷'].map((k,i)=>{
  const ns=全部.map(t=>i?t.判卷计量.耗时毫秒:历时(问答(t))).filter(v=>v!=null).sort((a,b)=>a-b),n=ns.length
  return [k,n+' / '+全部.length,...(n?[均值(ns),(ns[Math.floor((n-1)/2)]+ns[Math.floor(n/2)])/2,ns[Math.ceil(.95*n)-1],ns[n-1]].map(秒):Array(4).fill('未采集'))]
 }))
}
// 题目状态常驻，具体问题标签按需展开。所有计数都按题去重。
function 建立筛选(取标签,匹配,切换,含未完成){
 const 范围=[['','全部'],['有问题线索','有问题线索'],...(含未完成?[['未完成作答','未完成作答']]:[]),['有不可算项','含不可算项'],['有不适用项','含不适用项']]
 let 当前='',标签名=''
 const 面板=$('tagPanel'),按钮=$('tagButton')
 function 展开(开){
  面板.hidden=!开;按钮.setAttribute('aria-expanded',String(开))
  if(!开)return
  const 位置=面板.getBoundingClientRect()
  if(位置.top<按钮.getBoundingClientRect().bottom||位置.bottom>innerHeight){
   $('questions').scrollIntoView({block:'start'})
  }
 }
 function 收起(){展开(false);按钮.focus({preventScroll:true})}
 按钮.onclick=()=>展开(面板.hidden)
 $('hideTags').onclick=收起
 document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!面板.hidden)收起()})
 function 选项(容器,值,操作){
  const el=document.createElement('button')
  el.type='button';el.append(document.createTextNode(值),document.createElement('span'))
  el.onclick=操作;容器.append(el);return el
 }
 function 更新(b,n,选中){b.firstElementChild.textContent=n;b.setAttribute('aria-pressed',String(选中))}
 const 常用=范围.map(([k,v])=>选项($('ranges'),v,()=>{当前=k;标签名='';展开(false);切换()}))
 function 清空(范围名=''){当前=范围名;标签名='';展开(false)}
 function 过滤(所有){
  常用.forEach((b,i)=>更新(b,所有.filter(t=>匹配(t,范围[i][0])).length,范围[i][0]===当前))
  const 组=所有.filter(t=>匹配(t,当前)),次数=new Map()
  for(const t of 组)for(const k of new Set(取标签(t)))次数.set(k,(次数.get(k)||0)+1)
  const 区=$('tagList');区.replaceChildren()
  function 添加(k,n){
   const opt=选项(区,k||'全部标签',()=>{标签名=k;收起();切换()})
   更新(opt,n,标签名===k)
  }
  添加('',组.length)
  for(const [k,n] of 次数)添加(k,n)
  if(标签名&&!次数.has(标签名))添加(标签名,0)
  if(!次数.size&&!标签名){const empty=document.createElement('small');empty.textContent='当前范围没有问题标签';区.append(empty)}
  $('tagName').textContent=标签名||'问题标签'
  按钮.classList.toggle('picked',!!标签名)
  按钮.setAttribute('aria-label',标签名?'问题标签，当前为'+标签名:'问题标签')
  return 组.filter(t=>!标签名||取标签(t).includes(标签名))
 }
 return {清空,过滤}
}
function 计入说明(有效,总数){
 if(!总数)return '当前范围没有题目'
 return 有效===总数?'全部 '+总数+' 题参与评分':总数+' 题中有 '+有效+' 题参与评分'
}
function 公式行(名称,公式,不可算,不适用){
 return '<tr><td>'+名称+'<span>'+公式+'</span></td><td>'+不可算+' 题</td><td>'+不适用+' 题</td></tr>'
}
// 先按状态、题号归并，再让原因和受影响指标完全相同的题共用一行。
function 原因清单(行,前缀){
 function 转述(v){
  if(v==='缺查读日志'||v==='缺送达回执')return '缺少查读记录，无法确认模型读到了哪些内容'
  if(v==='系统失败')return '系统执行失败，未取得回答'
  if(v==='无可核实事实'||v==='无可核实的事实'||v==='回答无可核实事实')return '回答中没有需要核对的事实'
  if(v==='仅核行为，无必要回答结论'||v==='无必要回答结论'||v==='仅核行为或知识依据，无必要回答结论')return '只需核对回答方式，无须给出具体结论'
  return v
 }
 const 题干=new Map(全部.map(t=>[t.案例编号,t.测试问题]))
 const root=$('reasons'),总题数=new Set(行.map(x=>x.题号)).size
 root.replaceChildren()
 $('excluded').hidden=!总题数
 $('excludedCount').textContent=总题数+' 题'
 $('allScored').hidden=!!总题数
 if(!总题数){$('excluded').open=false;return}
 const 加=(父,tag,text='',样式='')=>{
  const el=document.createElement(tag)
  el.textContent=text
  if(样式)el.className=样式
  父.append(el)
  return el
 }
 const 分组=new Map([['不可算',new Map()],['不适用',new Map()]])
 for(const {题号,状态,原因,名称} of 行){
  const 题组=分组.get(状态),说明=转述(原因)
  if(!题组.has(题号))题组.set(题号,new Map())
  const 原因表=题组.get(题号)
  if(!原因表.has(说明))原因表.set(说明,new Set())
  原因表.get(说明).add(名称)
 }
 if([...分组.values()].reduce((n,m)=>n+m.size,0)>总题数)
  加(root,'p','同一道题可能在不同指标下分属两组，上方题数已去重。','note')
 for(const [状态,题组] of 分组){
  if(!题组.size)continue
  const 分区=加(root,'section','','reason-group'),标题=加(分区,'h3')
  加(标题,'b',状态,状态==='不可算'?'no-score':'not-needed')
  加(标题,'span',题组.size+' 题')
  const 同类=new Map()
  for(const [题号,原因表] of 题组){
   const 明细=[...原因表].map(([原因,指标])=>[原因,[...指标]])
   const 键=JSON.stringify(明细)
   if(!同类.has(键))同类.set(键,{明细,题号集:[]})
   同类.get(键).题号集.push(题号)
  }
  for(const {明细,题号集} of 同类.values()){
   const 区=加(分区,'div','','reason-row'),正文=加(区,'div','','reason-text')
   for(const [原因,指标] of 明细){
    const 段=加(正文,'div',原因)
    加(段,'small','涉及指标　'+指标.join('、'))
   }
   const 题号区=题号集.length>8?加(区,'details'):区
   if(题号区!==区)加(题号区,'summary','查看 '+题号集.length+' 道题')
   const 链接=加(题号区,'div','','reason-links')
   for(const id of 题号集){
    const a=加(链接,'a');a.href=前缀+encodeURIComponent(id)
    加(a,'span',id,'num');加(a,'span',题干.get(id))
   }
  }
 }
}

function 概览(list){
 const notes=[],未参与=[]
 const meters=指标.map((k,i)=>{
  const v=统计(list,k)
  for(const t of v.排除)未参与.push({题号:t.案例编号,状态:t.指标[k].状态,原因:t.指标[k].原因,名称:k})
  notes.push(公式行(k,解释[i],v.不可算,v.不适用))
  return '<div class="measure"><div class="meter-line"><span>'+k+'</span>'+(v.均值==null?'<span></span>':'<progress max="1" value="'+v.均值+'" aria-label="'+k+'"></progress>')+'<b>'+百分比(v.均值)+'</b></div><small>'+计入说明(v.可算,list.length)+'</small></div>'
 })
 $('definitions').innerHTML=notes.join('')
 原因清单(未参与,'#case/')
 const block=(k,items)=>'<div><h2>'+k+'</h2>'+items.join('')+'</div>'
 document.querySelector('.score-summary').innerHTML=block('构建与检索',meters.slice(0,4))+block('回答质量',meters.slice(4))
 const cnt=list.filter(t=>t.问题.length).length,done=list.filter(t=>t.答题状态==='已回答').length
 $('scope').textContent=元.侧别+'侧 · 单轮　'+list.length+' 题　已回答 '+done+' 题　'+cnt+' 题有问题线索'

}


const 判断=x=>x==null?'待核':x?'是':'否'
const 段标=a=>a?a[0]===a[1]?a[0]:a.join('–'):'未知'
const 摘录=u=>u==null?'未知':Object.entries(u).map(([id,q])=>文(id)+'「'+文(q)+'」').join('、')||'无'
const 行=t=>'<div>'+t+'</div>'
const 摘要行=(k,x)=>'<div class="summary-pair"><strong>'+k+'</strong>'+行(x)+'</div>'
const 参考=t=>折('参考答案 · '+文(t.预期行为),行(文(t.参考答案??'参考答案未收录')),'ref')
const 重点=t=>t.问题.find(p=>p.问题!=='无关查读')||t.问题[0]
const 线索=t=>{
 const 排除=t.问题.filter(p=>p.问题==='无关查读')
 const 其他=t.问题.filter(p=>p.问题!=='无关查读').map(p=>{
 const 位置=p.位置
 const 对象=t.必要知识点.find(k=>k.编号===位置)?.陈述
   ?? (/^F[1-9]\d*$/.test(位置)?t.问答裁定?.回答事实?.[Number(位置.slice(1))-1]?.回答原句:null)
 const 标题=对象&&对象!==p.说明?'<span class="subject">'+文(对象)+'</span>':'　'
 return '<div class="issue"><b>'+文(p.问题)+' · '+文(位置)+'</b>'+标题+文(p.说明)+'</div>'
}).join('')
 const 详情=排除.map(p=>{
   const 段=t.送达段落?.[p.位置]
   return '<div class="evidence"><small>'+文(p.位置)+(段?' · '+文(段.页面)+' 第 '+段.起行+'–'+段.末行+' 行':'')+'</small><p>'+文(段?.正文??p.说明)+'</p></div>'
 }).join('')
 return 其他+(排除.length?折('无关查读 · '+排除.length+' 条，展开查看原文',详情):'')||'<p>本题没有已标记的问题线索。</p>'
}
function 标记(t){
 const n=标签(t).length
 if(t.答题状态!=='已回答')return '<em class="bad">'+文(t.答题状态)+'</em>'
 if(n)return '<em class="bad">'+n+' 类线索</em>'
 if(Object.values(t.指标).some(v=>v.状态==='不可算'))return '<em class="muted">有缺项</em>'
 return '<em class="ok">无线索</em>'
}
function 证据(t){
 const j=t.问答裁定,页=t.构建裁定?.知识点,ps=t.送达段落
 const cell=(label,text,css='')=>'<td data-name="'+label+'" class="'+css+'">'+文(text)+'</td>'
 const ks=t.必要知识点.map(k=>{
   const v=页?.[k.编号],r=j?.读取依据[k.编号],f=j?.答中依据[k.编号]
   return '<tr><td>'+文(k.编号)+' · '+文(k.陈述)+'<br><small>'+文(k.用途)+'　'+文(k.依据.join('、'))+'</small></td>'+
   cell('收录',v?.收录??'未评',v?.收录==='正确'?'ok':'bad')+
   cell('送达正文',r==null?'未知':Object.keys(r).join('、')||'未支持')+
   cell('答中依据',k.用途!=='必要结论'?'只核依据':f==null?'未知':f.join('、')||'未答中')+'</tr>'
 }).join('')
 const 开始=ks?'<div class="panel"><table><tbody><tr><th>必要知识点与原文行号</th><th>收录</th><th>送达正文</th><th>答中依据</th></tr>'+ks+'</tbody></table></div>':'<p>本题没有必要知识点。</p>'
 const 行为=t.行为检查.map(k=>行(文(k.编号)+' · '+文(k.陈述)+'　'+文(k.依据.join('、'))+'　符合要求 · '+判断(j?.行为检查[k.编号]))).join('')
 const 来源=Object.entries(t.依据原文).map(([id,r])=>'<div class="evidence"><small>'+文(id)+' · '+文(r.文档)+'　原文第 '+r.行号+' 行</small><p>'+文(r.摘录)+'</p></div>').join('')
 const 证=t.引用==null?'未采集引用记录':t.引用.map(r=>行(文(r.引用编号)+' · '+文(r.制度编号)+'　'+文(r.文件名)+'　'+(r.定位问题?'<span class="bad">'+文(r.定位问题)+'</span>':'原文第 '+段标(r.原文行号)+' 行')+'<br><small>库内资料 '+文(r.库内资料编号)+' · 标准行 '+段标(r.标准行号)+(r.原文起列与末列?' · 原文列 '+r.原文起列与末列.join(' 至 '):'')+'</small>')).join('')||'没有引用'
 const 页证=t.必要知识点.map(k=>{
  const v=页?.[k.编号]
  return '<div class="evidence"><b>'+文(k.编号)+' · '+文(k.陈述)+' · '+文(v?.收录??'未评')+'</b>　'+文(v?.原因??'')+(v?.证据||[]).map(e=>行(文(e.页面)+' · 第 '+e.行号+' 行　'+文(e.摘录))).join('')+行('读取依据　'+摘录(j?.读取依据[k.编号]))+'</div>'
 }).join('')
 const 段=ps==null?'缺少送达记录，无法据此判断是否读到正文。':Object.entries(ps).map(([id,r])=>'<div class="evidence"><small>'+文(id)+' · '+(j?.相关段落==null?'相关性未知':j.相关段落.includes(id)?'相关':'无关')+'　'+文(r.页面)+' · 第 '+段标([r.起行,r.末行])+' 行</small><p>'+文(r.正文)+'</p></div>').join('')||'没有记录到送达的正文段落。'
 const 事实=j?.回答事实==null?'未取得回答事实裁定。':j.回答事实.map((f,i)=>'<div class="evidence"><b>F'+(i+1)+' · '+文(f.陈述)+'</b><p>回答原句　'+文(f.回答原句)+'</p><p>相关 · '+判断(f.相关)+'　正确 · '+判断(f.正确)+'　制度依据 · '+文(f.制度依据.join('、')||'未知')+'</p><p>支持段落　'+摘录(f.支持段落)+'</p>'+(f.原因?'<p class="bad">'+文(f.原因)+'</p>':'')+'</div>').join('')||'没有可核实的回答事实。'
 return 折('逐项查读与作答 · '+t.必要知识点.length+' 个知识点',开始+行为+'<h3>知识页与读取依据</h3>'+页证+'<h3>送达正文 · '+文(t.查读状态)+'</h3>'+段+'<h3>回答事实与支持段落</h3>'+事实+'<h3>回答引用</h3>'+证)+折('制度原文与依据 · '+Object.keys(t.依据原文).length+' 处',来源||'没有附带原文摘录。')
}
function 题次用量(t){
 const parts=(t.作答尝试||[]).map(a=>['问答 · 尝试 '+a.尝试序号,a.问答计量,a.结果+'　'+a.说明])
 if(!parts.length)parts.push(['问答',{请求记录:null,耗时毫秒:null,说明:'无尝试记录'},''])
 parts.push(['判卷',t.判卷计量,''])
 const details=parts.map(([k,x,n])=>'<p><b>'+k+'</b>　'+文(n)+' '+文(x.说明)+'</p>'+(x.请求记录||[]).map(r=>'<p>'+文(r.运行段编号)+' / '+文(r.请求编号)+' · '+文(r.角色)+' · '+文(r.回执)+(r.缺失原因?' · '+文(r.缺失原因):'')+'</p>').join('')).join('')
 return 折('逐题用量与耗时　问答 '+秒(历时(问答(t)))+'　判卷 '+秒(t.判卷计量.耗时毫秒),'<div class="panel">'+计量表(parts.map(([k,x])=>用量行(k,[x])))+'</div>'+details,'task-usage')
}
function 操作(t){
 return '<div class="case-actions"><button class="copy" data-copy="'+t.案例编号+'">复制原题</button><span class="status" role="status"></span><a href="#'+(复测?'case':'retest')+'/'+t.案例编号+'">'+(复测?'查看回答与判定':'同题复测清单')+' →</a></div>'
}
function 卡片(t,open){
 const id=t.案例编号,tag=标签(t)
 const note=tag.length?tag.join(' · '):t.答题状态!=='已回答'?t.答题状态:t.查读状态!=='完整'?t.查读状态:'未标记问题线索'
 if(复测)return '<article class="case" id="q-'+id+'"><div class="case-meta"><h2>'+id+'</h2><span>'+文(t.问题类型)+'</span>'+标记(t)+'</div><p class="question">'+文(t.测试问题)+'</p>'+操作(t)+参考(t)+折('查看原判定与线索',摘要行('原回答',文(t.实际回答??t.答题状态))+摘要行('行为结果',文(t.行为结果))+线索(t))+'</article>'
 const scores=指标.map(k=>{
  const v=t.指标[k]
  return '<div><span>'+k+'</span><b>'+(v.状态==='可算'?百分比(v.值)+'<small>'+v.分子+' / '+v.分母+'</small>':v.状态+'<small>'+文(v.原因)+'</small>')+'</b></div>'
 }).join('')
 return '<details id="q-'+id+'"'+(open?' open':'')+'><summary><span class="num">'+id+'</span><strong>'+文(t.测试问题)+'</strong><em>'+文(t.问题类型)+'</em>'+标记(t)+'</summary><div class="body">'+
 摘要行(元.数据性质==='模拟'?'模拟回答':'实际回答',文(t.实际回答??('未取得回答 · '+t.答题状态)))+
 摘要行('行为结果',文(t.行为结果)+(t.问答裁定?.说明?'　'+文(t.问答裁定.说明):''))+
 参考(t)+'<div class="sum-note"><b>'+文(note)+'</b>'+(t.问题.length?文(重点(t).说明):'')+'</div><div class="values">'+scores+'</div>'+
 (t.问题.length?折('判定依据 · '+t.问题.length+' 条线索',线索(t)):'')+证据(t)+题次用量(t)+操作(t)+'</div></details>'
}


const 页=创建分页('preview',5)
function 满足(t,f){
 if(f==='未完成作答')return t.答题状态!=='已回答'
 if(f==='有问题线索')return t.问题.length>0
 if(f==='有不可算项'||f==='有不适用项')return Object.values(t.指标).some(x=>x.状态===f.slice(1,-1))
 return true
}
const 筛选栏=建立筛选(标签,满足,()=>刷新(),true)
function 刷新(定位='',reset=true,提示=''){
 const type=$('type').value,search=$('search').value.trim().toLowerCase()
 const list=全部.filter(t=>!type||t.问题类型===type)
 const rows=筛选栏.过滤(list.filter(t=>[t.案例编号,t.测试问题,复测?'':t.实际回答].join(' ').toLowerCase().includes(search)))
 if(定位&&!rows.some(t=>t.案例编号===定位)){
  if(!全部.some(t=>t.案例编号===定位))return 刷新('',true,'未找到这个题号。')
  重置();return 刷新(定位,true,'已解除冲突筛选，已定位原题')
 }
 概览(list)
 if(reset)页.复位()
 $('count').textContent=rows.length+' / '+全部.length+' 题'
 $('hint').textContent=[type?'题型 · '+type:'',提示].filter(Boolean).join('　')
 function draw(first=false){
  页.绘制(rows.length,()=>draw(),first&&定位?rows.findIndex(t=>t.案例编号===定位):-1)
  $('items').innerHTML=页.切片(rows).map(t=>卡片(t,t.案例编号===定位)).join('')||'<div class="empty">没有匹配的题目，试试其他筛选条件或重置。</div>'
 }
 draw(true)
 if(定位){
  const item=$('q-'+定位),head=document.querySelector('[data-pager]')
  const target=innerWidth>720&&item===$('items').firstElementChild&&!head.hidden?head:item
  target.scrollIntoView({block:'start'})
 }
}
function 重置(){筛选栏.清空();$('type').value='';$('search').value=''}
function 切换(mode){
 复测=mode
 document.body.classList.toggle('retest-view',复测)
 $('summaryTab').removeAttribute('aria-current');$('retestTab').removeAttribute('aria-current')
 $(复测?'retestTab':'summaryTab').setAttribute('aria-current','page')
 $('title').textContent=元.报告名称+(复测?' · 复测清单':'')
 document.title=(元.数据性质==='模拟'?'模拟 · ':'')+$('title').textContent+' · '+元.批次编号
 $('crumb').textContent=复测?'复测清单':'评测报告'
 $('reviewIntro').hidden=!复测
 $('qTitle').textContent=$('tocQuestions').textContent=复测?'复测题目':'逐题核对'
 $('qHint').textContent=复测?'仅复制题干，不附带参考答案':'展开查看回答、依据与用量'
 $('search').placeholder=复测?'搜索题号或问题':'搜索题号、问题或回答'
 $('search').setAttribute('aria-label',$('search').placeholder)
 重置()
 if(复测)筛选栏.清空('有问题线索')
}
function 导航(首次=false){
 const h=location.hash.slice(1),path=h.split('/'),q=path[1]||''
 if(['case','report','retest'].includes(path[0])||!h){
  切换(path[0]==='retest')
  刷新(q)
  if(!q)window.scrollTo(0,0)
  return
 }
 // 从目录链接直接打开文件时，先绘制概览和题目，再定位对应章节。
 if(首次||(复测&&!['top','questions','batch'].includes(h))){切换(false);刷新()}
 if(!['top','methods','process','performance','cost','questions','batch'].includes(h))return
 const el=$(h);if(el.tagName==='DETAILS')el.open=true
 el.scrollIntoView({block:'start'})
}
function 启动(d){
 验证(d);数据=d;全部=d.逐题;元=d.元数据
 批次();$('reader').hidden=false;$('notice').hidden=true
 $('search').oninput=()=>刷新()
 $('type').onchange=()=>{$('search').value='';筛选栏.清空();刷新()}
 $('reset').onclick=()=>{重置();刷新()}
 $('types').onclick=e=>{const b=e.target.closest('[data-kind]');if(!b)return;重置();$('type').value=b.dataset.kind;刷新();$('questions').scrollIntoView()}
 $('items').onclick=async e=>{
  const b=e.target.closest('button[data-copy]');if(!b)return
  const q=全部.find(t=>t.案例编号===b.dataset.copy).测试问题,info=b.nextElementSibling
  try{await navigator.clipboard.writeText(q);info.textContent='已复制题干'}
  catch{
    const range=document.createRange(),sel=window.getSelection()
    range.selectNodeContents(b.closest('article,details[id]').querySelector('.question,summary strong'))
    sel.removeAllRanges();sel.addRange(range);info.textContent='已选中题干，请手动复制'
  }
 }
 window.addEventListener('hashchange',()=>导航())
 document.addEventListener('click',e=>{
  const a=e.target.closest('a[href^="#"]')
  if(!a||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return
  if(a.hash===location.hash){e.preventDefault();导航()}
 })
 导航(true)
}
try{
 const d=JSON.parse($('report-data').textContent)
 检查(d!==null,'报告缺少批次数据。');启动(d)
}catch(err){
 $('reader').hidden=true;$('notice').hidden=false
 $('notice').textContent='无法展示报告。'+(err instanceof SyntaxError?'数据格式错误。':err.message)
}
