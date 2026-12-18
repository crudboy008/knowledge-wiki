// 打包端和离线页面共用逐题关联与汇总一致性检查。
export function createChecks(结构){
const 指标=Object.keys(结构.$defs.样本.properties.指标.properties)
const 解释=['正确或错误收录数 ÷ 必要知识点数','正确收录数 ÷ 已收录数','实际送达正文充分支持的正确知识点数 ÷ 正确收录数','相关段落数 ÷ 去重送达段落数','相关事实数 ÷ 可核实事实数','制度原文支持的事实数 ÷ 可核实事实数','已正确回答的必要结论数 ÷ 必要结论数','送达正文支持的事实数 ÷ 可核实事实数']
const 检查=(ok,why)=>{if(!ok)throw Error(why)}
const 有=(o,k)=>Object.prototype.hasOwnProperty.call(o,k)
const 文=v=>String(v??'未采集').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'","&#39;")
const 合计=a=>a.reduce((n,x)=>n+x,0)
const 均值=a=>a.length?合计(a)/a.length:null
const 等值=(a,b)=>a===b||(typeof a==='number'&&typeof b==='number'&&Math.abs(a-b)<1e-10)
const 去重=a=>[...new Set(a)]
const 计数=a=>{const m=new Map();for(const x of a)m.set(x,1+(m.get(x)||0));return Object.fromEntries(m)}
const 一致=(a,b)=>Object.keys(a).length===Object.keys(b).length&&Object.keys(a).every(k=>有(b,k)&&a[k]===b[k])
// 只覆盖模板内置的结构约束。导出端仍须按完整规范和同版原始档案校验。
function 结构检查(x,s,key){
 if(s.$ref)return 结构检查(x,结构.$defs[s.$ref.split('/').pop()],key)
 if(s.anyOf){if(x===null)return;return 结构检查(x,s.anyOf[0],key)}
 const bad=key+' 的数据格式不符合契约'
 if(有(s,'const'))检查(x===s.const,bad+'，本模板仅支持 '+s.const)
 if(s.enum)检查(s.enum.includes(x),bad)
 if(s.type==='object'){
  检查(x&&typeof x==='object'&&!Array.isArray(x),bad)
  for(const k of s.required||[])检查(有(x,k),key+' 缺少“'+k+'”')
  for(const [k,v] of Object.entries(x)){
   const sub=s.properties&&有(s.properties,k)?s.properties[k]:s.additionalProperties
   检查(sub&& !['__proto__','prototype','constructor'].includes(k),key+' 出现未约定的字段 '+k)
   结构检查(v,sub,key+'.'+k)
  }
 }else if(s.type==='array'){
  检查(Array.isArray(x)&&x.length>=(s.minItems||0)&&x.length<=(s.maxItems||Infinity),bad)
  x.forEach((v,i)=>结构检查(v,s.items,key+'['+i+']'))
 }else if(s.type==='integer'||s.type==='number'){
  检查(Number.isFinite(x)&&(s.type!=='integer'||Number.isSafeInteger(x))&&x>=(s.minimum??-Infinity)&&x<=(s.maximum??Infinity),bad)
 }else if(s.type){
  检查(typeof x===s.type&&(!s.pattern||new RegExp(s.pattern).test(x))&&(!s.format||Number.isFinite(Date.parse(x))),bad)
 }
}
const 标签=t=>去重(t.问题.map(x=>x.问题))
function 统计(list,k){
 const vs=list.map(t=>t.指标[k]),nums=vs.filter(x=>x.状态==='可算').map(x=>x.值)
 return {均值:均值(nums),可算:nums.length,不可算:vs.filter(x=>x.状态==='不可算').length,不适用:vs.filter(x=>x.状态==='不适用').length,排除:list.filter(t=>t.指标[k].状态!=='可算')}
}
function 核对组(list,g){
 const bad='汇总与逐题记录不一致'
 检查(g&&list.length===g.题数&&list.filter(t=>t.问题.length).length===g.问题题数,bad)
 检查(一致(计数(list.flatMap(标签)),g.按问题统计题数)&&一致(计数(list.map(t=>t.行为结果)),g.行为结果),bad)
 for(const k of 指标){
  const x=统计(list,k),u=g.指标[k],skip=new Map(u.未计入.map(v=>[v.案例编号,v]))
  检查(等值(x.均值,u.逐题均值)&&x.可算===u.可算&&x.不可算===u.不可算&&x.不适用===u.不适用&&x.排除.length===u.未计入.length&&x.排除.every(t=>skip.get(t.案例编号)?.状态===t.指标[k].状态&&skip.get(t.案例编号).原因===t.指标[k].原因),bad+' · '+k)
 }
}
function 验证(d){
 结构检查(d,结构,'报告')
 const {元数据:m,构建:b,汇总:g,逐题:list}=d,requests=new Set(),events=new Set()
 检查(b.版本编号===m.版本编号,'构建版本与报告版本不一致')
 检查(m.计划题数===list.length&&m.实际完成次数===list.filter(t=>t.答题状态==='已回答').length,'计划题数或完成次数不一致')
 检查(去重(list.map(t=>t.案例编号)).length===list.length,'发现重复题号。本版只接收知识库侧单轮数据。')
 function 计量(c){
  if(c.请求记录===null||c.耗时毫秒===null)检查(c.说明.trim(),'计量缺失需说明原因')
  for(const r of c.请求记录||[]){
   const id=r.运行段编号+'/'+r.请求编号
   检查(!requests.has(id),'重复请求 '+id);requests.add(id)
   检查(r.回执==='完整'?r.输入!=null&&r.输出!=null:!!r.缺失原因,'回执字段不完整 '+id)
   检查((r.缓存读取==null||r.输入==null||r.缓存读取<=r.输入)&&(r.推理==null||r.输出==null||r.推理<=r.输出),'词元子项超出总量 '+id)
  }
 }
 for(const s of b.阶段||[]){
  计量(s.计量)
  for(const e of s.检查记录||[]){const id=e.运行段编号+'/'+e.事件序号;检查(!events.has(id),'重复构建事件 '+id);events.add(id)}
 }
 for(const t of list){
  const id=t.案例编号,j=t.问答裁定,c=t.构建裁定
  检查((t.答题状态==='已回答')===(t.实际回答!==null)&&(!j||t.实际回答),id+' 答卷状态不符')
  for(const k of 指标){
   const v=t.指标[k]
   检查(v.状态==='可算'?v.分母>0&&v.分子!==null&&v.分子<=v.分母&&等值(v.值,v.分子/v.分母):v.原因.trim()&&v.值===null&&(v.状态==='不可算'?v.分子===null&&v.分母===null:v.分子===0&&v.分母===0),id+' 的指标状态或比例异常 · '+k)
  }
  if(c)检查(c.案例编号===id&&c.输入摘要===t.构建任务摘要,id+' 构建裁定错配')
  if(j)检查(j.案例编号===id&&j.输入摘要===t.问答任务摘要,id+' 问答裁定错配')
  const keys=t.必要知识点.map(k=>k.编号),req=t.必要知识点.filter(k=>k.用途==='必要结论').map(k=>k.编号)
  const 相同=(a,d)=>Object.keys(d).length===a.length&&a.every(k=>有(d,k))
  检查(new Set(keys).size===keys.length&&(!c||相同(keys,c.知识点))&&(!j||(相同(keys,j.读取依据)&&相同(req,j.答中依据)&&相同(t.行为检查.map(x=>x.编号),j.行为检查))),id+' 证据编号不匹配')
  for(const k of [...t.必要知识点,...t.行为检查])for(const r of k.依据)检查(有(t.依据原文,r),id+' 缺少原文 '+r)
  for(const a of Object.values(c?.知识点||{})){
   if(a.收录==='遗漏')检查(a.已查全库&&!a.证据.length,id+' 构建遗漏未核清')
   if(['正确','错误'].includes(a.收录))检查(a.证据.length,id+' 收录结论缺证据')
  }
  const ps=t.送达段落||{},fs=j?.回答事实||[]
  const 支持=u=>{if(t.查读状态!=='完整')检查(u===null,id+' 缺查读证据却给出支持判定')
   for(const [key,str] of Object.entries(u||{}))检查(有(ps,key)&&ps[key].正文.includes(str),id+' 摘录与正文不符')}
  if(j){
   if(t.查读状态!=='完整')检查(j.相关段落===null,id+' 无完整查读记录')
   for(const p of j.相关段落||[])检查(有(ps,p),id+' 无效段号')
   Object.values(j.读取依据).forEach(支持)
   for(const f of fs){检查(t.实际回答.includes(f.回答原句)&&f.制度依据.every(k=>有(t.依据原文,k)),id+' 事实引证不匹配');支持(f.支持段落)}
   for(const ids of Object.values(j.答中依据))for(const fid of ids||[]){
    const f=fs[Number(fid.slice(1))-1]
    检查(/^F[1-9]\d*$/.test(fid)&&f&&f.正确!==false&&f.相关!==false,id+' 答中依据不匹配')
   }
  }
  for(const p of Object.values(ps))检查(p.起行<=p.末行,id+' 段落行号有误')
  for(const q of t.引用||[]){
   for(const s of [q.原文行号,q.标准行号])检查(!s||s[0]<=s[1],id+' 引用范围无效')
   检查(q.定位问题||(q.制度编号&&q.原文行号&&q.标准行号),id+' 缺少引用定位说明')
  }
  if(t.作答尝试?.length)检查(t.作答尝试.at(-1).结果===t.答题状态,id+' 末次尝试与答题状态不符')
  if(t.作答尝试&&!t.作答尝试.length)检查(t.答题状态!=='已回答',id+' 已回答但无作答尝试')
  if(!j)检查(t.行为结果==='未评',id+' 缺问答裁定却标注行为结果')
  else {
   const a=[j.行为符合,...Object.values(j.行为检查)]
   检查(t.行为结果===(a.includes(false)?'不符合':a.includes(null)?'待核':'符合'),id+' 行为结果不符合裁定')
  }
  计量(t.判卷计量)
  for(const [i,x] of (t.作答尝试||[]).entries()){检查(x.尝试序号===i+1,id+' 尝试序号不连续');计量(x.问答计量)}
 }
 核对组(list,g)
 const kinds=去重(list.map(t=>t.问题类型))
 检查(Object.keys(g.分题型).length===kinds.length,'分题型数量异常')
 for(const k of kinds)核对组(list.filter(t=>t.问题类型===k),g.分题型[k])
}
return {指标,解释,检查,有,文,合计,均值,等值,去重,计数,一致,标签,统计,验证}
}
