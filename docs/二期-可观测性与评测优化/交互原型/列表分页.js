// 静态原型先筛选整份快照，再按当前页切片。页码从 1 起，题号定位用筛选后的下标。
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
