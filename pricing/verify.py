"""Offline contract checks against assembled production sources."""
import ast
import tempfile
import subprocess
import sys
import json
import re
from pathlib import Path
from assemble import build, PLUGIN

js=build()
tree=ast.parse(PLUGIN.read_text(encoding='utf8'))
env={'re':re}
for item in tree.body:
    if isinstance(item,ast.Assign) and getattr(item.targets[0],'id','') in ('DASHBOARD_HTML','START_PRINT_DIALOG_HTML','_PRICE_JS','_PRICE_I18N'):
        env[item.targets[0].id]=ast.literal_eval(item.value)
    if isinstance(item,ast.FunctionDef) and item.name in ('_parse_gcode_metadata','_parse_hex_rgb','_rgb_to_hex'):
        exec(compile(ast.Module([item],[]),'plugin','exec'),env)
    if isinstance(item,ast.ClassDef) and item.name=='AnycubicCloudPage':
        func=next(f for f in item.body if getattr(f,'name','')=='get_ui')
        exec(compile(ast.Module([func],[]),'plugin','exec'),env)
exec(PLUGIN.read_text(encoding='utf8').split('# BEGIN GENERATED PRICING')[1].split('# END GENERATED PRICING')[0],env)
html=env['get_ui'](None)
assert js in html
for doc in (html,env['START_PRINT_DIALOG_HTML']):
    for script in re.findall('<script>(.*?)</script>',doc,re.S):
        subprocess.run(['node','--check'],input=script.encode(),check=True)
mixedMaterials=Path(__file__).with_name('document.js').read_text(encoding='utf8').split('async function issue')[0]
subprocess.run(['node','-'],input=(mixedMaterials+"""
const check=(names,expected)=>{
  const actual=materialLabel([{materials:names.map(name=>({name}))}])
  if(actual!==expected)throw Error(actual)
}
check(['ELEGOO PLA Branco','ELEGOO PLA Preto','3NMax PLA+ Matte Vermelho'],'PLA')
check(['PLA Silk','PETG HF Preto','PLA+'],'PLA + PETG')
check(['TPU 95A'],'TPU')
check(['Unknown @Anycubic'],'—')
const t=k=>k
const tips=materialCare([{materials:['PLA','PLA Silk','PETG','TPU 95A','ABS'].map(name=>({name}))}])
if(tips.length!==4||!tips.includes('PLA · careHeat')||!tips.includes('TPU · careFlex'))throw Error(tips)
if(materialCare([{materials:[{name:'PVA'}]}]).some(s=>s.includes('careClean')))throw Error('dry care')

""").encode(),check=True)
price=env['price_order']
sample=dict(qty=1,size=1,plates=[dict(copies=4,parts=12,hours=3,minutes=47,materials=[dict(g=65.1,kg=100)])],rate=1.76,wage=15,prep=1,finish=1,loss=5,failure=10,target=50,fixed=True,manual=45,manualQty=1)
assert price(sample)['cost']==18.99
sample['plates'][0]['materials'][0]['purge']=5.7
result=price(sample)
assert (result['cost'],result['margin'],result['profit'])==(19.66,56.31,25.34)
assert price(dict(sample,qty=20))['seconds']==272400
order=dict(qty=100,size=30,full=True,stock=True,plates=[dict(copies=1,parts=30,hours=1,materials=[dict(g=300,kg=100)])],wage=12,finish=1)
assert price(order)['cost']==120 and price(order)['inventory']==24
assert price(order)['materials'][0]['cents']==10000
colors=[dict(name='PLA',color='#ffffff',kg=85,g=35),dict(name='PLA',color='#000000',kg=100,g=15),
        dict(name='PLA',color='#ff0000',kg=90,g=10),dict(name='Silk',color='#ffdd00',kg=150,g=5)]
test=dict(sample,plates=[dict(copies=1,parts=1,materials=colors)])
mix=price(test)
assert [m['cents'] for m in mix['materials']]==[298,150,90,75]
assert mix['rows']['raw']==6.13
colors[0]['purge']=2
test['plates'].append(dict(copies=1,parts=1,materials=[dict(colors[0]),dict(colors[0],kg=99)]))
lines=price(test)['materials']
assert len(lines)==5 and lines[0]['grams']==70 and lines[0]['purge']==4
assert sum(x['cents'] for x in lines)==round(price(test)['rows']['raw']*100)
test['plates']=[dict(copies=1,parts=1,materials=[dict(name=k,g=1,kg=5) for k in 'abc'])]
assert [x['cents'] for x in price(test)['materials']]==[1,1,0]
assert price(dict(order,stock=False))['cost']==144
assert price(dict(order,full=False))['estimated']
assert price(dict(order,full=False,increment=1,roundTotal=True))['suggested']==120
assert price(dict(order,full=False,increment=1))['suggested']==200
for key,val in [('failure',100),('target',100),('qty',0),('size',0),('wage',-1)]:
    try:price(dict(sample,**{key:val}))
    except ValueError:continue
    raise AssertionError(key)
raw=b'; estimated printing time (normal mode) = 1h 10m 5s\n; filament used [g] = 10,20\n; filament_cost = 80,120\n; flush_volumes_matrix = 0,600,150,0\n; filament_density = 1.24,1.24\nT0\nT1\nT0\n'
p=env['price_plate'](1,raw)
assert p['swap_extra_sec']==134 and (p['hours'],p['minutes'],p['seconds'])==(1,12,19) and p['materials'][1]['profile']==120,p
assert abs(sum(m['purge'] for m in p['materials'])-.9)<.0001,p
raw_cfg=b'; machine_tool_change_time = 20\n'+raw
p_cfg=env['price_plate'](1,raw_cfg)
assert p_cfg['swap_extra_sec']==0 and (p_cfg['hours'],p_cfg['minutes'],p_cfg['seconds'])==(1,10,5),p_cfg
with tempfile.TemporaryDirectory() as folder:
    from types import SimpleNamespace as NS
    import time
    events=NS(PlateSelected=1,SliceStarted=2,GCodeExportFinished=3,ProjectClosed=4)
    env.update(orca=NS(LifecycleEvent=events,LifecycleEvtCode=NS(Ok=0)),_active_page_ref=None)
    event=env['price_event']
    for i in (0,1):
        path=Path(folder)/('slice%d.gcode'%i)
        path.write_bytes(raw)
        event(1,NS(index=i))
        event(2,None)
        event(1,NS(index=i+1))
        event(3,NS(code=0,msg=str(path)))
        for _ in range(200):
            if i in env['_price_cache']:break
            time.sleep(.01)
        assert env['_price_cache'][i]['materials'][1]['profile']==120
        path.unlink()
    assert sorted(env['_price_cache'])==[0,1]
    session=env['_price_session']
    events.PlateDeleted=5
    event(5,None)
    assert env['_price_session']==session
    event(4,None)
    assert env['_price_session']!=session
    assert not env['_price_cache'] and not env['_price_paths']
    store=env['PriceStore'](folder)
    store.run('settings',dict(config={'rate':1.76}))
    rec=dict(id='ORC-0001',date='2026',msg='test',data=dict(sample,name='test',client='',currency='BRL'),image='data:image/jpeg;base64,/9g=',pdf='JVBERi0xLjQKJSVFT0Y=',result=result)
    store.run('save',dict(mode='new',record=rec))
    assert store.run('number',dict(mode='revision',id=rec['id']))=='ORC-0001-R1'
    archive=Path(store.archive)/'ORC-0001.pdf'
    original=archive.read_bytes()
    from unittest.mock import patch
    with patch.object(env['os'],'startfile',create=True) as launch:
        store.run('openArchive',{})
        launch.assert_called_once_with(store.archive)
        store.run('openPdf',dict(id=rec['id']))
        launch.assert_called_with(str(archive))
        try:store.run('openPdf',dict(id='../unknown'))
        except KeyError:pass
        else:raise AssertionError('unknown id')
        assert launch.call_count==2
    assert original.startswith(b'%PDF')
    archive.unlink()
    reopened=env['PriceStore'](folder,str(Path(folder)/'new-plugin'))
    assert reopened.run('load',{})['history'][0][0]=='ORC-0001'
    assert archive.read_bytes()==original
    backup=store.run('backup',{})
    store.run('restore',dict(backup=backup))
    assert store.run('number',dict(mode='new'))=='ORC-0002'
    assert store.run('get',dict(id=rec['id']))==rec
    revision=dict(rec,id='ORC-0001-R1')
    store.run('save',dict(mode='revision',id=rec['id'],record=revision))
    assert store.run('number',dict(mode='new'))=='ORC-0002'
    assert store.run('get',dict(id=rec['id']))==rec
    try:store.run('restore',dict(backup=backup.replace('JVBER','XXXXX')))
    except ValueError:pass
    else:raise AssertionError('invalid backup')
    assert store.run('get',dict(id=revision['id']))==revision
    store.run('previous',dict(data=dict(order=sample,step=1)))
    store.run('draft',dict(data=dict(order=sample,step=2)))
    assert env['PriceStore'](folder).run('load',{})['previous']['step']==1
    assert env['PriceStore'](folder).run('load',{})['draft']['step']==2
assert price(dict(sample,advanced=True,buy=3500,residual=25,life=24,usage=150,power=260,energy=.89456,maintenance=.8))['cost']==19.67
assert price(dict(sample,qty=10,manual=45,manualQty=1))['total']==450
if len(sys.argv)>1:
    dest=Path(sys.argv[1])
    dest.write_text(html.replace('<head>','<head><script>'+Path(__file__).with_name('smoke.js').read_text(encoding='utf8')+'</script>'),encoding='utf8')
print('OK: syntax, pricing, rounding, lots, purge, history and restore')
