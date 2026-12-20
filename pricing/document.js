// The commercial sheet never exposes profile names, consumption or internal prices.
function materialLabel(plates){
  const families=new Set()
  for(const p of plates)for(const m of p.materials){
    const match=(m.family||m.name||'').split('@')[0].toUpperCase().replace(/[_-]/g,' ')
      .match(/\b(PETG|PET|PLA|ABS|ASA|TPU|TPE|PVA|PVB|HIPS|PC|PCTG|PPS|PEEK|PEI|POM|PP|PA(?:6|12|66)?|NYLON)(?![A-Z])/)
    if(match)families.add(match[1]==='NYLON'?'PA':match[1])
    else families.add('—')
  }
  return [...families].join(' + ')||'—'
}
function materialCare(plates){
  const groups=new Map()
  for(const family of materialLabel(plates).split(' + ')){
    const key=family==='PLA'?'careHeat':['PET','PETG','PCTG','PC'].includes(family)?'careSurface':
      ['TPU','TPE'].includes(family)?'careFlex':['ABS','ASA','HIPS','PVB'].includes(family)?'careSolvent':
      /^(PA\d*|PVA)$/.test(family)?'careDry':null
    if(key)groups.set(key,[...(groups.get(key)||[]),family])
  }
  const lines=Array.from(groups,([key,names])=>names.join(' + ')+' · '+t(key))
  if(!groups.has('careSurface'))lines.push(t(groups.has('careDry')||!groups.size?'careSurface':'careClean'))
  return lines
}
async function issue(d,r,id,date) {
  const loaded=await loadFonts().then(()=>true,()=>false)
  const c=document.createElement('canvas'),ctx=c.getContext('2d')
  c.width=1860;c.height=2631;ctx.scale(1.5,1.5)
  ctx.fillStyle='#fff';ctx.fillRect(0,0,1240,1754)
  const ink='#182744',soft='#435979',accent=/^#[a-f0-9]{6}$/i.test(d.color)?d.color:ink
  const runs=[]
  const measure=value=>loaded&&[...value].every(ch=>faces[currentFace].glyph[ch])
    ?[...value].reduce((w,ch)=>w+faces[currentFace].glyph[ch][1],0)*currentSize/1000
    :ctx.measureText(value).width
  let currentFace,currentSize
  function font(face,size){currentFace=face;currentSize=size;ctx.font=size+'px '+faces[face].name+', "Segoe UI",sans-serif'}
  function write(value,x,y,size,face,color){
    font(face,size)
    if(loaded&&[...value].every(ch=>faces[face].glyph[ch]))runs.push({value,x,y,size,face,color})
    else{ctx.fillStyle=color;ctx.fillText(value,x,y)}
  }
  function block(value,x,y,width,size=22,face=0,color=ink,right=false){
    font(face,size)
    const emit=str=>{
      const v=str.trim()
      if(!v)return
      write(v,right==='center'?x+(width-measure(v))/2:right?x+width-measure(v):x,y,size,face,color)
      y+=Math.ceil(size*1.42)
    }
    for(const para of String(value??'').split('\n')){
      let buf=''
      for(const word of para.trim().split(/\s+/)){
        if(buf&&measure(buf+' '+word)>width){emit(buf);buf=''}
        if(buf)buf+=' '
        for(const ch of word){
          if(buf&&measure(buf+ch)>width){emit(buf);buf=''}
          buf+=ch
        }
      }
      emit(buf)
    }
    return y
  }
  function line(y){ctx.fillStyle='#d3dce9';ctx.fillRect(72,y,1096,2)}
  async function pic(url,x,y,size){
    if(!url)return
    const img=new Image();img.src=url;await img.decode()
    const k=size/Math.max(img.width,img.height)
    ctx.drawImage(img,x,y,img.width*k,img.height*k)
  }
  const cash=x=>money(x,d.currency)
  const left=72,right=1168,width=right-left
  await pic(d.logo,left,73,96)
  const x=d.logo?190:left
  let y=block(d.company,x,97,735-x,38,2,accent)
  y=block(d.activity,x,y-10,735-x,21,0,soft)
  y=block(d.contact,x,y+3,735-x,19,0,soft)
  let meta=block(t('quote').toUpperCase()+'  #'+id,748,97,right-748,26,3,ink,true)
  meta=block(t('docDate')+': '+date,748,meta+3,right-748,20,0,soft,true)
  y=Math.max(200,y+6,meta+12)
  ctx.fillStyle=ink;ctx.fillRect(left,y,width,3)
  y+=22;line(y)
  const info=[['docClient',d.client,left,false],['deadline',d.deadline,446,'center'],['docValidity',d.days+' '+t('dayUnit'),820,true]]
  let top=y
  for(const [key,,start,align] of info)
    top=Math.max(top,block(t(key).toUpperCase()+':',start,y+36,348,17,1,soft,align))
  let end=top
  for(const [,value,start,align] of info)
    end=Math.max(end,block(value||'—',start,top+10,348,23,1,ink,align))
  y=end+5;line(y);y+=22
  const columns=[['product',d.name||'—',left,320,false],['docMaterial',materialLabel(d.plates),406,168,'center'],['time',duration(r.seconds),586,238,'center'],['shortQty',String(d.qty),834,96,'center'],['price',cash(r.total),950,218,true]]
  ctx.fillStyle='#f1f5f9';ctx.fillRect(left,y,width,80)
  end=y+170
  for(const [key,value,start,span,align] of columns){
    block(t(key).toUpperCase(),start,y+34,span,17,1,soft,align)
    const offset=key==='product'&&d.image?94:0
    end=Math.max(end,block(value,start+offset,y+138,span-offset,22,key==='product'||key==='price'?1:0,ink,align)+12)
  }
  if(d.image){await pic(d.image,left,y+103,78);end=Math.max(end,y+206)}
  if(d.qty>1)end=block(t('unit')+' · '+cash(r.total/d.qty),610,end,right-610,19,0,soft,true)
  y=end;line(y);y+=24
  const details=payDetails(d)
  const pay=block((payName(d)||t('payment')).toUpperCase(),left,y+38,600,19,1,soft)
  const total=block(cash(r.total),700,y+56,right-700,42,2,accent,true)
  y=Math.max(total-15,details?block((d.payment==='PIX'?t('pixKey')+'  ':'')+details,left,pay+6,600,20)+6:pay)
  line(y);y+=20
  const tips=d.includeCare===false?[]:materialCare(d.plates)
  const notes=(d.care||'').split('\n').map(p=>p.replace(/^[•-]\s*/,'').trim()).filter(Boolean)
  if(tips.length||notes.length){
    y=block(t('docCare').toUpperCase()+':',left,y+30,width,19,1,soft)+10
    for(const paragraph of new Set([...tips,...notes])){
      write('•',left,y,19,0,soft)
      y=block(paragraph,left+21,y,width-21,19,0,soft)+4
    }
  }
  line(y+8);y=block(d.foot||d.company,left,y+52,width,17,0,soft)
  if(y>1730)throw Error(t('care'))
  const pdf=vectorPdf(c,runs)
  for(const run of runs){
    font(run.face,run.size);ctx.fillStyle=run.color
    ctx.fillText(run.value,run.x,run.y)
  }
  const image=c.toDataURL('image/jpeg',.95)
  const msg=[d.company,id,d.client,d.qty+' × '+d.name+' · '+cash(r.total),t('deadline')+' · '+d.deadline,t('days')+' · '+d.days,payName(d),payDetails(d),d.contact].filter(Boolean).join('\n')
  return {image,pdf,msg}
}
