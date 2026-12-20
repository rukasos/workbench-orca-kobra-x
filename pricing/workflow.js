const methods=['PIX','cardPay','debitPay','wirePay','cashPay','PayPal','Apple Pay','Google Pay','SEPA','Zelle','Venmo','Wise','Alipay','WeChat Pay','UPI','Mercado Pago','Boleto','customPay']
const payName=o=>o.payment==='customPay'?o.customMethod:t(o.payment)
const payDetails=o=>o.payment==='PIX'?o.pix:o.payment==='cashPay'?'':o.instructions?.[o.payment]
function paymentFields(o){
  if(!methods.includes(o.payment)){o.customMethod=o.payment;o.payment='customPay'}
  o.instructions={...o.instructions}
  const sel=node(node(body,'label',t('payment')),'select')
  for(const k of methods)node(sel,'option',t(k)).value=k
  sel.value=o.payment
  const changed=()=>{
    if(mode==='guide')for(const k of ['payment','instructions','pix','customMethod'])override(k)()
    else dirty=true
  }
  sel.onchange=()=>{o.payment=sel.value;changed();draw()}
  if(o.payment==='customPay')field(body,o,'customMethod',t('payment'),'text','',changed).required=true
  if(o.payment==='PIX')field(body,o,'pix',t('pixKey'),'text','',changed)
  else if(o.payment!=='cashPay'){
    const key=['wirePay','SEPA'].includes(o.payment)?'bankInfo':['cardPay','debitPay'].includes(o.payment)?'termsPay':'payInfo'
    field(body,o.instructions,o.payment,t(key),'text','',changed)
  }
}
function sale(){
  field(body,d,'target',t('target')+' %','number',t('marginHelp'),()=>{override('target')();d.fixed=false})
  flag(body,d,'roundTotal',t('round'))
  field(body,d,'increment',t('increment')+' · '+symbol(d.currency),'number',t('roundHelp'),override('increment'))
  node(body,'hr')
  const saleFields=pair(body)
  for(const key of ['unit','total']){
    const e=field(saleFields,{value:''},'value',t(key)+' · '+symbol(d.currency),'number','',v=>{
      d.fixed=true;d.manual=v;d.manualQty=key==='total'?d.qty:1
    })
    e.id='sale_'+key;e.required=false
  }
  button(body,t('suggested')+' · '+t('auto'),()=>{d.fixed=false;update()})
}
function quote(){
  field(body,d,'client',t('client'),'text')
  for(const key of ['deadline','days'])field(body,d,key,t(key),key==='days'?'number':'text',key==='deadline'?t('deadlineHelp'):'',override(key))
  paymentFields(d)
  if(d.includeCare==null)d.includeCare=true
  field(body,d,'includeCare',t('autoCare'),'checkbox','',draw)
  if(d.includeCare)for(const tip of materialCare(d.plates))node(body,'small','• '+tip)
  field(body,d,'care',t('extraCare'),'textarea','',override('care'))
  const actions=row(body)
  button(actions,t('save'),()=>{
    if(!valid())return
    if(!editing)return save('new')
    actions.replaceChildren()
    for(const k of ['revision','new','replace'])button(actions,t(k),()=>save(k))
  },true)
  button(actions,t('company'),()=>go('settings',4))
  const preview=node(body,'img',null,'sheet');preview.id='preview'
}
const today=()=>new Date().toLocaleDateString(lang())
let saving=false
async function save(choice){
  if(saving||!valid())return
  if(d.plates.some(p=>p.uncertain&&!p.checked)){toast(t('check'));return}
  if(!d.name.trim()||d.plates.some(p=>!p.materials.length||!p.materials.some(m=>m.g>0)||!(p.hours||p.minutes||p.seconds))){
    toast(t('error')+' '+t('product')+' / '+t('print'));return
  }
  if(choice==='replace'&&!confirm(t('confirm')))return
  saving=true
  const params={mode:choice,id:editing},data=copy(d),date=today()
  el('main').inert=true
  try{
    await flush()
    const id=await rpc('number',params)
    const result=await rpc('calculate',{data})
    const doc=await issue(data,result,id,date)
    const record={id,data,result,date,version:'1.0.10',...doc}
    const db=await rpc('save',{...params,record,session:projectSession})
    history=db.history;editing=id;selected=record;mode='record';draw();toast(t('saved'))
  }finally{saving=false;el('main').inert=false;checkProject()}
}
function download(name,blob){
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name
  document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(a.href),60000)
}
function bytes(value,type){return new Blob([Uint8Array.from(atob(value),c=>c.charCodeAt(0))],{type})}
function pdf(rec){download(rec.id+'.pdf',bytes(rec.pdf,'application/pdf'))}
let canOpen=false
function nativeAction(bar,id){
  if(!canOpen)return
  button(bar,t(id?'externalPdf':'folderPdf'),async()=>{
    try{await rpc(id?'openPdf':'openArchive',id?{id}:{})}
    catch{toast(t('openPdfError'))}
  })
}
function viewPdf(rec){
  const dialog=node(root,'dialog',null,'pdf-view')
  dialog.setAttribute('aria-label',t('viewPdf')+' · '+rec.id)
  const tools=node(dialog,'header')
  node(tools,'strong',rec.id)
  let zoom=100
  const less=button(tools,'−',()=>resize(zoom-25))
  less.setAttribute('aria-label',t('zoomOutPdf'))
  const value=node(tools,'output')
  const more=button(tools,'+',()=>resize(zoom+25))
  more.setAttribute('aria-label',t('zoomInPdf'))
  button(tools,t('fitPdf'),()=>resize(100))
  button(tools,t('download'),()=>pdf(rec))
  const close=button(tools,t('closePdf'),()=>dialog.close(),true)
  const area=node(dialog,'div',null,'pdf-page')
  const page=node(area,'img')
  page.alt=rec.id;page.src=rec.image;page.draggable=false
  function resize(n){
    zoom=Math.min(300,Math.max(50,n))
    page.style.width=zoom+'%';value.textContent=zoom+'%'
    less.disabled=zoom===50;more.disabled=zoom===300
  }
  resize(100)
  dialog.onclose=()=>dialog.remove()
  dialog.showModal();close.focus()
}
function list(){
  if(previousDraft?.order){
    const old=previousDraft.order
    button(body,t('recoverDraft')+(old.name?' · '+old.name:''),()=>{
      if(!confirm(t('recoverDraft')+' · '+t('confirm')))return
      d=copy(old);d.fromHistory=true;editing=previousDraft.editing||'';step=0
      go('guide')
    })
  }
  if(archive)node(body,'small',t('archivePath')+' '+archive)
  nativeAction(body)
  const input=field(body,{q:''},'q',t('search'),'search'),items=node(body,'div')
  function filter(){
    items.replaceChildren()
    for(const [id,date,name,client,total,currency] of history){
      if(![id,name,client].join(' ').toLowerCase().includes(input.value.toLowerCase()))continue
      const item=node(items,'div',null,'list');node(item,'strong',id+' · '+name)
      node(item,'small',[client,date,money(total,currency)].join(' · '))
      const bar=row(item)
      button(bar,t('open'),async()=>{selected=await rpc('get',{id});go('record')},true)
      button(bar,t('viewPdf'),async()=>viewPdf(await rpc('get',{id})))
      nativeAction(bar,id)
      button(bar,t('download'),async()=>pdf(await rpc('get',{id})))
    }
    if(!items.childElementCount)node(items,'small',t('empty'))
  }
  input.oninput=filter;filter()
}
function record(){
  const rec=selected,bar=row(body)
  node(bar,'h2',rec.id)
  button(bar,t('viewPdf'),()=>viewPdf(rec),true)
  nativeAction(bar,rec.id);nativeAction(bar)
  button(bar,t('download'),()=>pdf(rec))
  button(bar,t('image'),()=>download(rec.id+'.jpg',bytes(rec.image.split(',')[1],'image/jpeg')))
  button(bar,t('copy')+' · WhatsApp',async()=>{
    const box=node(body,'textarea');box.value=rec.msg;box.select()
    try{await navigator.clipboard.writeText(rec.msg);box.remove();toast(t('copy')+' ✓')}catch{document.execCommand('copy')}
  })
  const actions=row(body)
  for(const key of ['edit','duplicate','refresh'])button(actions,t(key),()=>{
    if(d.name&&!confirm(t('confirm')))return
    d=copy(rec.data);d.fromHistory=true;editing=key==='duplicate'?'':rec.id
    if(key==='refresh'){
      for(const k of ['rate','advanced','buy','life','usage','power','energy','maintenance','reserve','residual','loss','failure','wage'])d[k]=cfg[k]
      for(const p of d.plates)for(const m of p.materials){m.custom=false;m.kg=cfg.profiles[m.name]??(m.profile||cfg.basekg)}
    }
    step=0;go('guide');scan()
  })
  node(body,'img',null,'sheet').src=rec.image
  summary(rec.data,rec.result)
}
function preferences(){
  const o=settings
  const input=(k,unit='',label=k)=>field(body,o,k,t(label)+' '+unit,'number',hints[k]?.()||'')
  if(tab===0){
    flag(body,o,'advanced',t('advanced'),true)
    node(body,'small',t('rateHint'))
    if(o.advanced){
      for(const [k,u] of Object.entries({buy:symbol(o.currency),residual:'%',life:'',usage:'h',power:'W',energy:symbol(o.currency)+'/kWh',maintenance:symbol(o.currency)+'/h',reserve:'%'}))input(k,u)
    }else input('rate',symbol(o.currency)+'/h')
  }else if(tab===1){
    input('basekg',symbol(o.currency)+'/kg','material');input('loss','%');input('failure','%')
    input('wage',symbol(o.currency)+'/h','work')
    for(const k of Object.keys(o.profiles))field(body,o.profiles,k,k+' /kg')
  }else if(tab===2)activity(body,o)
  else if(tab===3){
    input('target','%');input('increment',symbol(o.currency))
    const label=node(body,'label',t('currency')),sel=node(label,'select')
    node(sel,'option',t('auto')+' · '+localeCurrency()+' · '+symbol(localeCurrency())).value=''
    node(label,'small',t('noExchange'))
    for(const code of ['BRL','USD','EUR','GBP','JPY','CNY','RUB','MXN','ARS','CAD','AUD','INR','CHF','PLN','CLP','COP','PEN','UYU'])node(sel,'option',code+' · '+symbol(code)).value=code
    sel.value=o.currencyPinned?o.currency:'';sel.onchange=()=>{dirty=true;o.currencyPinned=!!sel.value;o.currency=sel.value||localeCurrency();draw()}
  }else if(tab===4){
    fileField(body,o,'logo',t('logo'))
    for(const [k,title] of Object.entries({company:t('company'),activity:t('company')+' · 2',contact:t('contact'),color:t('color'),deadline:t('deadline'),days:t('days'),care:t('care'),foot:t('foot')}))
      field(body,o,k,title,k==='days'?'number':k==='color'?'color':k==='care'?'textarea':'text',hints[k]?.()||'')
    paymentFields(o)
  }else{
    if(archive)node(body,'small',t('archivePath')+' '+archive)
    button(body,t('backup'),async()=>download('Workbench-pricing-'+Date.now()+'.json',new Blob([await rpc('backup',{})],{type:'application/json'})))
    const label=node(body,'label',t('restore')),file=node(label,'input');file.type='file';file.accept='.json'
    file.onchange=async()=>{
      try{
        if(!file.files[0]||!confirm(t('restore')+' · '+t('confirm')))return
        await posted;load(await rpc('restore',{backup:await file.files[0].text()}));toast(t('saved'))
      }catch{toast(t('error'))}
    }
  }
  const bar=row(body)
  button(bar,t('prefs'),async()=>{
    if(!valid())return
    const next=copy(settings)
    await rpc('settings',{config:next})
    cfg=next;d=updated(d,cfg);dirty=false;await flush();toast(t('saved'));update()
  },true)
  if(tab<5)button(bar,t('next'),()=>{if(valid()){tab++;draw()}})
}
function go(next,i=0){
  if(saving)return
  if(mode==='settings'&&dirty&&!confirm(t('pending')+' · '+t('confirm')))return
  if(mode==='guide')flush()
  dirty=false;mode=next;tab=i
  if(next==='settings')settings=copy(cfg)
  if(next==='guide')scan()
  draw()
}
function draw(){
  ++revision;clearTimeout(calcTimer);toast()
  const head=el('header'),nav=el('nav')
  for(const e of [body,head,nav,side])e.replaceChildren()
  node(head,'strong',mode==='settings'?t('settings'):t('pricing'))
  if(mode!=='guide')button(head,t('back'),()=>go(mode==='record'?'history':'guide'))
  if(mode==='guide'||mode==='history'){
    button(head,t('new'),()=>{if(!d.name||confirm(t('confirm'))){d=fresh();editing='';step=0;go('guide');scan()}})
    if(mode==='guide')button(head,t('history'),()=>go('history'))
    button(head,t('settings'),()=>go('settings'))
  }
  nav.hidden=mode==='history'||mode==='record'
  side.hidden=mode==='history';el('.grid').classList.toggle('single',side.hidden)
  if(mode==='history')list()
  else if(mode==='record')record()
  else{
    const guide=mode==='guide'
    const labels=guide?['product','print','work','price','quote']:['machine','material','work','price','company','backup']
    const index=guide?step:tab
    labels.forEach((k,i)=>button(nav,(i+1)+' · '+t(k),()=>{if(valid()){if(guide)step=i;else tab=i;draw()}}).setAttribute('aria-current',String(index===i)))
    node(body,'small',t('step')+' '+(index+1)+' / '+labels.length,'step')
    node(body,'h2',guide?t('q'+index):t(labels[index]))
    if(guide){
      ;[product,printing,()=>{node(body,'small',t('manual'));activity(body,d)},sale,quote][step]()
      const bar=node(body,'footer')
      if(step)button(bar,t('back'),()=>{if(valid()){step--;draw()}})
      if(step<4)button(bar,t('next'),()=>{if(valid()){step++;draw()}},true)
    }else preferences()
    update()
  }
  host.scrollTop=body.scrollTop=side.scrollTop=0
}
let projectSession='',previousDraft=null
function rememberDraft(snapshot){
  const o=snapshot?.order
  if(!o||!(o.name||o.client||o.fixed||o.qty>1||o.overrides?.length||o.image||o.plates?.some(p=>p.hours||p.minutes||p.seconds||p.materials.some(m=>m.g))))return
  previousDraft=snapshot
  posted=posted.then(()=>rpc('previous',{data:snapshot})).catch(()=>toast(t('error')))
}
function changeProject(session){
  if(!ready||!session||session===projectSession||saving)return
  clearTimeout(draftTimer);clearTimeout(scanTimer);++scanTicket
  if(!(editing&&selected?.id===editing&&JSON.stringify(d)===JSON.stringify(selected.data)))
    rememberDraft({order:copy(d),editing,step,session:projectSession})
  projectSession=session;d=fresh();editing='';step=0
  if(mode==='guide'){draw();scan()}
  else if(mode==='settings')update()
  else if(mode==='history')draw()
}
async function checkProject(){
  if(!ready)return
  const before=projectSession
  try{
    const session=await rpc('session',{})
    if(before===projectSession)changeProject(session)
    scan()
  }catch{toast(t('error'))}
}
function load(db){
  canOpen=!!db.canOpen
  archive=db.archive||''
  cfg={...defaults,...db.config};history=db.history
  if(db.config.currencyPinned==null&&cfg.currency!=='BRL'&&db.config.currency)cfg.currencyPinned=true
  localizeCurrency(cfg)
  projectSession=db.session
  previousDraft=db.previous||null
  const draft=db.draft?.session===projectSession?db.draft:null
  if(!draft)rememberDraft(db.draft)
  d=draft?.order||fresh();step=0;editing=draft?.editing||''
  if(!editing&&!d.fromHistory){d.currencyPinned=cfg.currencyPinned;d.currency=cfg.currency}
  ready=true;mode='guide';dirty=false;draw();scan()
}
host.priceEvent=session=>{if(session){changeProject(session);scan()}else checkProject()}
window.addEventListener('focus',checkProject)
document.addEventListener('visibilitychange',()=>{if(!document.hidden)checkProject()})
host.priceEnter=()=>{
  if(!ready)return
  step=0;mode='guide';draw();checkProject()
}
host.priceLeave=()=>{
  if(saving)return false
  if(mode==='settings'&&dirty&&!confirm(t('pending')+' · '+t('confirm')))return false
  if(mode==='guide')flush()
  dirty=false
}
host.priceLang=()=>{
  if(!ready)return
  localizeCurrency(cfg);localizeCurrency(settings)
  if(!editing&&!d.fromHistory)localizeCurrency(d)
  draw()
  if(!cfg.currencyPinned&&mode==='guide'&&!editing&&!d.fromHistory)toast(t('noExchange'))
}
rpc('load',{}).then(load).catch(()=>{mode='settings';tab=5;settings=copy(cfg);d=fresh();draw();toast(t('error'))})
