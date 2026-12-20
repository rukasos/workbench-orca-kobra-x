// Loaded only on first use. Shadow DOM keeps styles and translations local.
const root=host.attachShadow({mode:'open'})
root.innerHTML='<style>'+css+'</style><main><header></header><nav></nav><div id="notice" role="status" hidden></div><div class="grid"><section></section><aside aria-live="polite"></aside></div></main>'
const el=tag=>root.querySelector(tag),body=el('section'),side=el('aside'),notice=el('#notice')
const node=(parent,tag,text,cls)=>{const e=document.createElement(tag);if(text!=null)e.textContent=text;if(cls)e.className=cls;parent.append(e);return e}
const row=p=>node(p,'div',null,'row'),pair=p=>node(p,'div',null,'pair')
const toast=(text='')=>{notice.textContent=text;notice.hidden=!text}
function button(parent,label,action,primary=false){
  const b=node(parent,'button',label,primary?'primary':'')
  b.onclick=async()=>{b.disabled=true;try{await action()}catch(e){toast(t('error')+' '+(e.message||''))}finally{b.disabled=false}}
  return b
}
const num=x=>Number(x).toLocaleString(lang(),{maximumFractionDigits:2})
const duration=s=>Math.floor(s/3600)+' h '+Math.floor(s%3600/60)+' min'+(s%60?' '+s%60+' s':'')
const currencyMark={CNY:'CN¥',JPY:'JP¥'}
const currencyFormat=c=>new Intl.NumberFormat(lang(),{style:'currency',currency:c})
const symbol=c=>currencyMark[c]??currencyFormat(c).formatToParts(1).find(p=>p.type==='currency').value
function money(x,c){
  const fmt=currencyFormat(c)
  if(!currencyMark[c])return fmt.format(Number(x))
  return fmt.formatToParts(Number(x)).map(p=>p.type==='currency'?currencyMark[c]:p.value).join('')
}
const copy=x=>JSON.parse(JSON.stringify(x))
const localeCurrency=()=>({pt:'BRL',de:'EUR',fr:'EUR',it:'EUR',es:'EUR',en:'USD',ru:'RUB',zh:'CNY',ja:'JPY'})[lang()]||'USD'
function localizeCurrency(o){
  if(o&&!o.currencyPinned)o.currency=localeCurrency()
}
const defaults={rate:1.76,advanced:false,buy:3500,residual:25,life:24,usage:150,power:260,energy:.89456,maintenance:.8,reserve:0,
  basekg:100,loss:5,wage:15,failure:10,prep:1,remove:0,finish:1,assembly:0,wrap:0,file:0,pack:0,supplies:0,freight:0,target:50,increment:0,
  currency:localeCurrency(),currencyPinned:false,company:'',contact:'',activity:'',days:7,deadline:'',payment:lang()==='pt'?'PIX':'wirePay',pix:'',instructions:{},customMethod:'',care:'',foot:'',color:'#182744',profiles:{},interval:1,keep:7}
let cfg=copy(defaults),history=[],d,mode='guide',step=0,tab=0,selected=null,editing='',settings=null,origin=null,dirty=false,ready=false
let revision=0,draftTimer,calcTimer,live=null,posted=Promise.resolve()
const material=()=>({name:'PLA',color:'#8c8c8c',g:0,kg:cfg.basekg,purge:0})
const plate=()=>({parts:1,copies:1,hours:0,minutes:0,seconds:0,materials:[material()]})
const fresh=()=>({...copy(cfg),name:'',client:'',qty:1,size:1,plates:[plate()],manual:0,manualQty:1})
function queueDraft(){
  if(!ready||mode!=='guide')return
  clearTimeout(draftTimer)
  draftTimer=setTimeout(flush,550)
}
function flush(){
  clearTimeout(draftTimer)
  if(!ready)return
  const data={order:copy(d),editing,step,session:projectSession}
  posted=posted.then(()=>data.session===projectSession?rpc('draft',{data,session:data.session}):null).catch(()=>toast(t('error')))
  return posted
}
const hints={
  rate:()=>t('rateHint')+' 3 h × 1,76 = 5,28',
  buy:()=>t('machine')+' · 3 500 × (100% − 25%) = 2 625',
  residual:()=>t('buy')+' × 25% → 3 500 × 0,25 = 875',
  life:()=>t('life')+' · 2 × 12 = 24',
  usage:()=>t('time')+' · 5 h × 30 = 150 h',
  power:()=>t('power')+' · 0,26 kW = 260 W',
  energy:()=>t('energy')+' · 0,26 kW × 0,89456/kWh ≈ 0,23/h',
  maintenance:()=>t('maintenance')+' ÷ '+t('usage')+' · 120 ÷ 150 h = 0,80/h',
  reserve:()=>t('machine')+' × (1 + 10%) → 2,00/h × 1,10 = 2,20/h',
  basekg:()=>t('hint')+' 500 g × 2 → 50 × 2 = 100/kg',
  loss:()=>t('lossHint')+' 100 g + 5% = 105 g',
  failure:()=>t('machine')+' + '+t('material')+' · 9 ÷ (1 − 10%) = 10',
  wage:()=>t('manual')+' 15/h = 0,25/min',
  prep:()=>t('prep')+' · 4 × 1 min = 4 min',
  file:()=>t('order')+' × 10 min',remove:()=>t('plate')+' × 1 min',
  finish:()=>t('parts')+' · 12 × 1 min = 12 min',
  assembly:()=>t('product')+' · 2 × 5 min = 10 min',
  wrap:()=>t('product')+' · 2 × 1 min = 2 min',
  pack:()=>t('unit')+' · 0,80 + 0,20 = 1,00',
  supplies:()=>t('unit')+' · 2 × 0,50 = 1,00',freight:()=>t('order')+' × 1',
  target:()=>t('cost')+' 20 ÷ (1 − 50%) → '+t('price')+' 40',
  increment:()=>t('round')+' · 1,00 → 39,32 ≈ 40,00',days:()=>t('quote')+' · 7',
  interval:()=>t('backup')+' · 1 / 7 / 30',keep:()=>t('backup')+' × 7'}
function field(p,o,k,label=t(k),type='number',help='',change=null){
  const l=node(p,'label',label),e=node(l,type==='textarea'?'textarea':'input')
  if(type!=='textarea')e.type=type
  if(type==='checkbox'){e.checked=!!o[k];l.prepend(e)}
  else{e.value=o[k]??'';if(type==='number'){
    e.required=true;e.min=['qty','size','parts','copies','life','usage','days','interval','keep'].includes(k)?1:0
    e.step=['qty','size','parts','copies','hours','minutes','seconds','days','interval','keep'].includes(k)?1:'any'
    if(k==='keep')e.max=100
    if(['minutes','seconds'].includes(k))e.max=59
    if(['failure','target'].includes(k))e.max=99.99
    if(k==='residual')e.max=100
  }else e.maxLength=type==='textarea'?500:125}
  if(help)node(l,'small',help)
  e.oninput=()=>{
    if(!e.validity.valid){revision++;toast(t('error'));return}
    o[k]=type==='checkbox'?e.checked:type==='number'?e.valueAsNumber:e.value
    if(mode==='settings'){dirty=true;toast(t('pending'))}else toast()
    if(change)change(o[k])
    update()
  }
  return e
}
function flag(p,o,k,title,redraw=false){field(p,o,k,title,'checkbox','',redraw?draw:null)}
function fileField(p,o,k,label){
  const l=node(p,'div',null,'upload'),input=node(l,'input');input.type='file';input.hidden=true;input.accept='image/png,image/jpeg,image/webp'
  button(l,'＋ '+(k==='image'?t('choose'):label),()=>input.click())
  if(o[k]){node(l,'img').src=o[k];button(p,'− '+label,()=>{o[k]='';dirty=true;draw()})}
  input.onchange=async()=>{
    try{
      const img=await createImageBitmap(input.files[0]),c=document.createElement('canvas'),f=Math.min(1,600/Math.max(img.width,img.height))
      c.width=img.width*f;c.height=img.height*f;c.getContext('2d').drawImage(img,0,0,c.width,c.height);img.close()
      o[k]=c.toDataURL('image/png');if(k==='image')o.autoImage=false;dirty=true;draw()
    }catch{toast(t('error'))}
  }
}
function valid(){const e=body.querySelector(':invalid');if(e)e.reportValidity();return !e}
function update(){
  const ticket=++revision;clearTimeout(calcTimer)
  if(mode==='guide')queueDraft()
  if(!['guide','settings'].includes(mode))return
  calcTimer=setTimeout(async()=>{
    if(ticket!==revision||body.querySelector(':invalid'))return
    try{
      const data=mode==='settings'?updated(d,settings):d
      const result=await rpc('calculate',{data})
      if(ticket!==revision)return
      live=result;summary(data,result)
      for(const [key,value] of [['unit',result.total/d.qty],['total',result.total]]){
        const input=el('#sale_'+key)
        if(input&&root.activeElement!==input)input.value=value.toFixed(2)
      }
      if(mode==='guide'&&step===4&&el('#preview')){
        const id=editing||await rpc('number',{mode:'new'})
        if(ticket!==revision)return
        const doc=await issue(d,result,id,today())
        if(ticket===revision&&el('#preview'))el('#preview').src=doc.image
      }
    }catch{if(ticket===revision)toast(t('error'))}
  },130)
}
function summary(data,r){
  side.replaceChildren()
  const line=(k,value,cls='')=>{const a=row(side);node(a,'span',t(k));node(a,'b',value,cls)}
  const cash=x=>money(x,data.currency)
  node(side,'h2',t('summary'));node(side,'strong',data.name)
  line('qty',data.qty);line('time',duration(r.seconds));line('material',num(r.grams)+' g')
  if(r.estimated)node(side,'small',t('estimated'),'warn')
  if(r.produced>data.qty){line('extras',r.produced-data.qty);if(data.stock)line('stock',cash(r.inventory))}
  node(side,'hr');node(side,'h3',t('detail'))
  for(const k of ['raw','loss','machine','failure','work','supplies']){
    const v=r.rows[k]
    if(v==null)continue
    line(k,cash(v))
    if(k==='loss'&&data.loss)node(side,'small',num(data.loss)+'% × '+cash(r.rows.raw)+' · '+t('lossHint'))
    if(k==='work'&&data.wage)node(side,'small',num(r.rows.work*60/data.wage)+' min · '+cash(data.wage)+'/h')
    if(k==='machine')node(side,'small',t('rate')+' · '+cash(r.rate)+'/h')
    if(k!=='raw'||!r.materials?.length)continue
    const box=node(side,'div',null,'filament-costs')
    for(const m of r.materials){
      const item=node(box,'div',null,'filament-line')
      const head=row(item),title=node(head,'span')
      const hex=m.color||m.name.match(/#[0-9a-f]{6}$/i)?.[0]
      if(/^#[0-9a-f]{6}$/i.test(hex))node(title,'i').style.backgroundColor=hex
      title.append(m.name||t('material'))
      node(head,'b',cash(m.cents/100))
      node(item,'small',num(m.grams)+' g + '+num(m.purge)+' g ('+t('purge')+') · '+cash(m.kg)+'/kg')
    }
  }
  node(side,'hr')
  line('cost',cash(r.cost));line('unit',cash(r.unit));node(side,'hr')
  line('suggested',cash(r.suggested));line('total',cash(r.total),'big')
  line('profit',cash(r.profit));line('margin',r.margin==null?'—':num(r.margin)+'%')
  if(r.low)node(side,'strong',t('low'),'warn')
}
function updated(old,prefs){
  const next=copy(old)
  for(const k of Object.keys(defaults))if(k in prefs&&(!old.overrides?.includes(k)))next[k]=prefs[k]
  for(const p of next.plates)for(const m of p.materials)if(!m.custom)m.kg=prefs.profiles[m.name]??(m.profile||prefs.basekg)
  return next
}
function override(key){return ()=>{d.overrides=[...new Set([...(d.overrides||[]),key])]}}
const jobs={file:'order',prep:'plate',remove:'plate',finish:'parts',assembly:'product',wrap:'product',pack:'product',supplies:'product',freight:'order'}
function activity(p,o){
  const group=node(p,'div',null,'jobs')
  for(const [k,base] of Object.entries(jobs)){
    const unit=['pack','supplies','freight'].includes(k)?symbol(o.currency):'min'
    const help=t(k+'Help')
    field(group,o,k,t(k)+' ('+unit+(k==='freight'?'':' / '+t(base))+')','number',help,o===d?override(k):null)
  }
}
function product(){
  field(body,d,'name',t('product'),'text')
  const qty=field(body,d,'qty',t('ordered'),'number',t('example'))
  const size=field(body,d,'size',t('yield'),'number',t('yieldHelp'))
  const runs=field(body,{runs:Math.ceil(d.qty/d.size)},'runs',t('runs'),'number','',v=>{d.qty=v*d.size;qty.value=d.qty;options()})
  runs.min=1;runs.step=1
  let box=node(body,'div')
  function options(){
    box.replaceChildren();runs.value=Math.ceil(d.qty/d.size)
    node(box,'div',t('qty')+' · '+d.qty+'   /   '+t('runs')+' · '+runs.value,'hint')
    if(d.qty%d.size){
      flag(box,d,'full',t('full'),true)
      if(d.full){
        node(box,'small',t('extras')+' · '+(runs.value*d.size-d.qty))
        flag(box,d,'stock',t('stock'));flag(box,d,'assembleExtra',t('assembly')+' · '+t('extras'));flag(box,d,'wrapExtra',t('wrap')+' · '+t('extras'))
      }else node(box,'small',t('partial')+' · '+d.qty%d.size)
    }
  }
  qty.onchange=size.onchange=()=>{if(valid())options()};options()
  fileField(body,d,'image',t('image'))
}
let scanTicket=0,scanTimer,archive=''
function useSlice(plates){
  for(const p of plates)for(const m of p.materials){
    const prev=d.plates.find(v=>v.index===p.index)?.materials.find(v=>v.name===m.name&&v.custom)
    m.kg=prev?.kg??cfg.profiles[m.name]??(m.profile||d.basekg)
    if(prev)m.custom=true
  }
  d.plates=plates
  if(!d.image||d.autoImage){d.image=plates.find(p=>p.thumbnail)?.thumbnail||'';d.autoImage=true}
  draw()
}
const sliceKey=list=>JSON.stringify(list,(k,v)=>k==="thumbnail"?undefined:v)
function scan(){
  const ticket=++scanTicket
  clearTimeout(scanTimer)
  scanTimer=setTimeout(async()=>{
    if(!ready||saving||mode!=='guide')return
    const order=d
    try{
      const list=await rpc('plates',{auto:true})
      if(ticket!==scanTicket||d!==order||mode!=='guide'||saving||!list?.length)return
      if(list.some(p=>!p)){toast(t('missing'));return}
      const key=sliceKey(list)
      if(d.sliceKey===key)return
      if(editing||d.fromHistory){
        toast(t('autoSlice')+' · '+t('import'));return
      }
      d.sliceKey=key
      useSlice(list)
      toast(t('autoSlice')+' · '+list.length)
    }catch{if(ticket===scanTicket)toast(t('missing'))}
  },180)
}
function printing(){
  button(body,t('import'),async()=>{
    const list=await rpc('plates',{}).catch(()=>[])
    if(mode!=='guide'||step!==1)return
    if(!list.length){toast(t('missing'));return}
    const box=node(body,'section');body.prepend(box);node(box,'small',t('check'))
    const selection=list.map(p=>{
      const l=node(box,'label',t('plate')+' '+(p.index+1)+' · '+p.materials.map(m=>m.name).join(' / '))
      const check=node(l,'input');check.type='checkbox';check.checked=true;l.prepend(check);return check
    })
    button(box,t('confirm'),()=>{
      const plates=list.filter((_,i)=>selection[i].checked)
      if(!plates.length)return
      d.sliceKey=sliceKey(list);useSlice(plates)
    })
  })
  node(body,'small',t('check'))
  d.plates.forEach((p,i)=>{
    node(body,'hr');const bar=row(body)
    node(bar,'h3',t('plate')+' '+((p.index??i)+1))
    if(d.plates.length>1)button(bar,'− '+t('plate'),()=>{d.plates.splice(i,1);draw()})
    if(p.thumbnail){const img=node(body,'img');img.src=p.thumbnail;img.width=100}
    if(d.qty%d.size&&!d.full)flag(body,p,'partial',t('partial'))
    const time=pair(body);field(time,p,'hours',t('hours'));field(time,p,'minutes',t('minutes'))
    const a=pair(body);field(a,p,'copies',t('plates'),'number',t('groupHelp'));field(a,p,'parts',t('parts'),'number',t('partsHelp'))
    if(p.uncertain){
      node(body,'small',t('check'),'warn')
      flag(body,p,'checked',t('confirm')+' · '+t('purge'))
    }
    p.materials.forEach((m,j)=>{
      const a=node(body,'div',null,'filament-edit');field(a,m,'name',t('material'),'text','',()=>{m.family=''})
      if(p.index==null)field(a,m,'color',t('color'),'color')
      if(p.materials.length>1)button(a,'−',()=>{p.materials.splice(j,1);draw()})
      const b=pair(body);field(b,m,'g',t('material')+' (g)');field(b,m,'purge',t('purge')+' (g)','number',t('lossHint'))
      field(body,m,'kg',t('perkg')+' ('+symbol(d.currency)+')','number',t('hint'),()=>m.custom=true)
      button(body,t('savedPrice'),async()=>{
        if(!valid()||!m.name)return
        const next=copy(cfg);next.profiles[m.name]=m.kg
        await rpc('settings',{config:next});cfg=next;toast(t('saved'))
      })
    })
    button(body,'+ '+t('material'),()=>{p.materials.push(material());draw()})
  })
  button(body,'+ '+t('plate'),()=>{d.plates.push(plate());draw()})
}
