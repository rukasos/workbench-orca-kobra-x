(()=>{
const main=document.querySelector('.main'),workspace=main.querySelector('.workspace-grid')
const strip=document.createElement('div'),host=document.createElement('div')
strip.style.cssText='display:flex;justify-content:flex-end;padding:5px 14px;background:var(--surface)'
const button=document.createElement('button')
button.className='btn-sm primary'
strip.append(button)
main.insertBefore(strip,workspace);workspace.after(host)
host.hidden=true
const lang=()=>document.getElementById('langSelect').value||'pt'
const dictionary=__DICTIONARY__
const t=k=>(dictionary[lang()]||dictionary.pt)[k]||dictionary.pt[k]||k
const css=__CSS__
let seq=0
const pending=new Map()
function rpc(op,payload){
  return new Promise((resolve,reject)=>{
    const request=++seq
    const timer=setTimeout(()=>{pending.delete(request);reject(Error(t('error')))},30000)
    pending.set(request,m=>{clearTimeout(timer);m.error?reject(Error(m.error)):resolve(m.value)})
    window.orca.postMessage({...payload,type:'pricing',op,request})
  })
}
window.addEventListener('wb-pricing',e=>{
  const m=e.detail
  if(m.event){host.priceEvent?.(m.session);return}
  pending.get(m.request)?.(m);pending.delete(m.request)
})
function title(){button.textContent=host.hidden?'▦ '+t('pricing'):'‹ '+t('back')}
title()
document.getElementById('langSelect').addEventListener('change',()=>{title();host.priceLang?.()})
button.onclick=()=>{
  if(!host.hidden&&host.priceLeave?.()===false)return
  host.hidden=!host.hidden
  workspace.style.display=host.hidden?'':'none'
  title()
  if(!host.hidden)host.priceEnter?.()
  if(!host.hidden&&!host.shadowRoot){
    try{mountPanel()}catch(e){console.error(e);host.hidden=true;workspace.style.display='';button.textContent=t('error')}
  }
}
function mountPanel(){
__MODULES__
}
})()
