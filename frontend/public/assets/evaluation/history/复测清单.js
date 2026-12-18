const cards = [...document.querySelectorAll('.case')];
const selector = document.querySelector('#group');
const filter = document.querySelector('#filter');
const count = document.querySelector('#count');
const 清单页=创建分页('retest')
function render(翻页=false,题号=''){
  if(!翻页)清单页.复位()
  const term=filter.value.trim().toLowerCase()
  const 结果=cards.filter(card=>{
    const group=card.dataset.group
    const match=selector.value==='全部'||(selector.value==='复测'?group!=='合格':group===selector.value)
    const text=(card.id+' '+card.querySelector('.question').textContent).toLowerCase()
    return match&&text.includes(term)
  })
  const idx=结果.findIndex(c=>c.id===题号)
  if(题号&&idx<0){
    selector.value='全部'
    filter.value=''
    return render(false,题号)
  }
  清单页.绘制(结果.length,()=>render(true),idx)
  document.getElementById('cases').replaceChildren(...清单页.切片(结果))
  document.querySelector('.empty').hidden=结果.length>0
  count.textContent='匹配 '+结果.length+' / '+cards.length+' 题'
}
selector.addEventListener('change',()=>render())
filter.addEventListener('input',()=>render())
function revealAnchor(){
  const id=location.hash.slice(1)
  if(!cards.some(card=>card.id===id))return
  render(true,id)
  document.getElementById(id).scrollIntoView()
}
window.addEventListener('hashchange', revealAnchor);
document.getElementById('shortcuts').addEventListener('click', event => {
  if (event.target.hash === location.hash) revealAnchor();
});
document.querySelector('#cases').addEventListener('click', async (event) => {
  const button = event.target.closest('button.copy');
  if (!button) return;
  const row = button.closest('.case');
  const question = row.querySelector('.question');
  const status = row.querySelector('.status');
  try {
    await navigator.clipboard.writeText(question.textContent);
    status.textContent = '已复制';
  } catch {
    const range = document.createRange();
    range.selectNodeContents(question);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    status.textContent = '题干已选中，可按 Ctrl+C 复制';
  }
});
render();
revealAnchor();
