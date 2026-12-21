// Test fixture only. Never included by assemble.py.
let handler,record,session='projectA'
window.onerror=(msg,_,line)=>{document.title='FAIL '+msg+' '+line}
window.orca={onMessage(fn){handler=fn},postMessage(m){
 if(m.type!=='pricing')return
 let value={canOpen:true,config:{company:'Studio',activity:'Impressões 3D',contact:'studio@example.com',deadline:'1 a 3 dias úteis',pix:'teste@example.com',care:''},history:[]}
 if(m.op==='load'){value.session=session;value.draft={step:4,session:'old',order:{name:'Previous',plates:[]}}}
 if(m.op==='session')value=session
 if(m.op==='calculate')value={materials:[{name:'PLA',color:'#ff0000',grams:120,purge:3,kg:100,cents:1230}],rows:{raw:12.3},total:m.data.fixed?m.data.manual:20/(1-m.data.target/100),margin:m.data.target,profit:25,cost:20,suggested:40,seconds:13639,grams:123,rate:1.76,unit:20}
 if(m.op==='number'){value='ORC-0015';window.numberRead=true}
 if(m.op==='save'){record=m.record;window.saved=record.pdf}
 if(m.op==='plates')value=[0,1].map(index=>({index,parts:1,copies:1,hours:1,minutes:10,materials:[{name:index?'3NMax PLA+ Matte Vermelho @Anycubic':'ELEGOO PLA Branco',profile:100,g:50,purge:0,color:'#33aa00'}]}))
 setTimeout(()=>handler(JSON.stringify({type:'pricing',request:m.request,value})),1)
}}
window.addEventListener('load',async()=>{
 const wait=()=>new Promise(resolve=>setTimeout(resolve,300))
 try{
 const button=document.getElementById('btnOpenPricing')
 if(!button||button.previousElementSibling?.id!=='btnOpenFiles')throw Error('sidebar placement')
 button.click();await wait()
 const root=document.querySelector('.workspace-grid').nextElementSibling.shadowRoot
 const click=(selector,i=0)=>root.querySelectorAll(selector)[i].click()
 const set=(e,val)=>{e.value=val;e.dispatchEvent(new Event('input',{bubbles:true}))}
 if(root.querySelector('section input').value)throw Error('old session')
 const productInput=root.querySelector('section input')
 set(productInput,'Old product')
 productInput.focus();productInput.setSelectionRange(3,3)
 for(let i=0;i<4;i++)window._wbSyncPricingLang()
 if(root.activeElement!==productInput||!productInput.isConnected||productInput.selectionStart!==3||productInput.value!=='Old product')throw Error('same language sync drops input focus or caret')
 await wait()
 if(root.activeElement!==productInput||!productInput.isConnected)throw Error('async redraw drops input focus')
 handler(JSON.stringify({type:'pricing',event:'slice',session}));await wait()
 if(root.querySelector('section input').value!=='Old product')throw Error('same project')
 session='projectB';handler(JSON.stringify({type:'pricing',event:'slice',session}));await wait()
 if(root.querySelector('section input').value)throw Error('project switch')
 click('header button',1);await wait()
 const recover=[...root.querySelectorAll('section button')].find(b=>b.textContent.includes('Old product'))
 if(!recover)throw Error('missing previous draft')
 const oldConfirm=window.confirm;window.confirm=()=>true
 recover.click();await wait()
 if(root.querySelector('section input').value!=='Old product')throw Error('recovery')
 click('header button',0);await wait();window.confirm=oldConfirm
 set(root.querySelector('section input'),'Suporte modular')
 click('nav button',1)
 if(root.querySelector('#syncSlice'))throw Error('optional sync')
 if(root.querySelectorAll('.filament-edit').length!==2)throw Error('auto plates')
 click('nav button',2);await wait()
 if(root.querySelector('section').textContent.includes('BRL'))throw Error('currency')
 click('nav button',3);await wait()
 set(root.querySelector('#sale_unit'),45);await wait()
 set(root.querySelector('section input'),60);await wait()
 if(root.querySelector('#sale_total').value!=='50.00')throw Error('margin')
 set(root.querySelector('#sale_unit'),45);await wait()
 click('nav button',4);await wait()
 if(!window.numberRead||!root.querySelector('#preview').src)throw Error('preview number')
 const langChoice=document.getElementById('langSelect')
 for(const code of ['en','es','de','fr','it','zh','ru','ja','pt']){
   langChoice.value=code;langChoice.dispatchEvent(new Event('change'));await wait()
   if(!root.querySelector('#preview').src)throw Error('preview '+code)
   if(code==='de'&&!root.querySelector('section').textContent.includes('Hitze'))throw Error('German care')
 }
 set(root.querySelector('section input'),'ROSE')
 button.click();button.click();await wait()
 if(root.querySelector('nav button').getAttribute('aria-current')!=='true'||root.querySelector('section input').value!=='Suporte modular')throw Error('return to product')
 click('nav button',4);await wait()
 if(root.querySelector('section input').value!=='ROSE')throw Error('lost client')
 const pay=root.querySelector('section select')
 pay.value='cardPay';pay.dispatchEvent(new Event('change'))
 if(root.querySelector('section').textContent.includes('Chave Pix'))throw Error('pix')
 const next=root.querySelector('section select');next.value='PIX';next.dispatchEvent(new Event('change'))
 click('section button.primary');await wait()
 click('section button.primary');await wait()
 const dialog=root.querySelector('dialog[open]')
 if(!dialog||dialog.querySelector('img').src!==record.image)throw Error('preview')
 click('dialog button',1);await wait()
 if(dialog.querySelector('output').textContent!=='125%')throw Error('zoom')
 click('dialog button',2);await wait()
 if(dialog.querySelector('output').textContent!=='100%')throw Error('fit')
 click('dialog button.primary');await wait()
 if(root.querySelector('dialog[open]'))throw Error('close')
 if(record?.data.manual!==45||record?.data.plates.length!==2)throw Error('lost draft')
 if(!record)throw Error('save '+root.textContent.slice(-240))
 if(!root.querySelector('.filament-line i')||!root.querySelector('.filament-line small').textContent.includes('120 g'))throw Error('filament')
 click('header button',0);await wait()
 click('header button',2);await wait()
 for(let i=0;i<6;i++){click('nav button',i);await wait()}
 click('nav button',2)
 const languages=document.getElementById('langSelect')
 for(const code of ['en','es','de','fr','it','zh','ru','ja','pt']){
   languages.value=code;languages.dispatchEvent(new Event('change'))
   await wait()
   if(code==='zh'||code==='ja'){
     const mark=code==='zh'?'CN¥':'JP¥'
     if(!root.querySelector('section').textContent.includes(mark)||!root.querySelector('aside').textContent.includes(mark))throw Error(mark)
     click('nav button',3)
     const currency=root.querySelector('section select')
     if(!currency.selectedOptions[0].textContent.includes(mark)||!currency.textContent.includes('CNY · CN¥')||!currency.textContent.includes('JPY · JP¥'))throw Error('selector '+mark)
     click('nav button',2);await wait()
   }
   if(code==='de'&&(!root.querySelector('section').textContent.includes('€')||root.querySelector('section').textContent.includes('R$')))throw Error('EUR')
   if(code==='pt'&&!root.querySelector('section').textContent.includes('R$'))throw Error('BRL')
   if(root.textContent.includes('undefined')||root.querySelectorAll('nav button').length!==6)throw Error(code)
 }
 button.click()
 if(document.querySelector('.workspace-grid').style.display==='none')throw Error('monitor')
 if(!document.title.startsWith('FAIL'))document.title='PASS'
 const test=document.createElement('pre');test.id='resultPDF';test.textContent=record.pdf;document.body.append(test)
 }catch(e){document.title='FAIL '+e.message+' '+e.stack}
})
