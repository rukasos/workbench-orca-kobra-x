(()=>{
const main=document.querySelector('.main'),workspace=main.querySelector('.workspace-grid')
const host=document.createElement('div')
const button=document.createElement('button')
button.id='btnOpenPricing'
button.type='button'
const filesBtn=document.getElementById('btnOpenFiles')
const devCards=filesBtn?filesBtn.closest('.dev-cards'):document.querySelector('.dev-cards')
button.className='btn-sm primary'
if(devCards){
  button.style.cssText='width:100%;margin-top:6px;justify-content:center;display:flex;align-items:center;gap:6px;'
  if(filesBtn&&filesBtn.parentElement===devCards)filesBtn.after(button)
  else devCards.append(button)
}else{
  const strip=document.createElement('div')
  strip.style.cssText='display:flex;justify-content:flex-end;padding:5px 14px;background:var(--surface)'
  strip.append(button)
  main.insertBefore(strip,workspace)
}
workspace.after(host)
host.hidden=true
const lang=()=>document.getElementById('langSelect').value||(typeof currentLang==='string'&&currentLang)||'en'
const dictionary=__DICTIONARY__
const t=k=>(dictionary[lang()]||dictionary.en||dictionary.pt)[k]||dictionary.pt[k]||k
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
function title(){
  const next=host.hidden?'▦ '+t('pricing'):'‹ '+t('back')
  if(button.textContent!==next)button.textContent=next
  const nextTitle=t('pricing')
  if(button.title!==nextTitle)button.title=nextTitle
}
title()
// The dashboard reapplies translations after every status update. Only redraw
// the pricing form when the selected language actually changes.
let lastPricingLang=lang()
window._wbSyncPricingLang=()=>{
  title()
  const nextLang=lang()
  if(nextLang===lastPricingLang)return
  lastPricingLang=nextLang
  host.priceLang?.()
}
document.getElementById('langSelect').addEventListener('change',window._wbSyncPricingLang)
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
