"""Build deterministic inline assets. Does not invoke publication tooling."""
from pathlib import Path
import json
import re

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent / "anycubic_cloud_workbench.py"
START = "# BEGIN GENERATED PRICING"
END = "# END GENERATED PRICING"


def read(name):
    return (HERE / name).read_text(encoding='utf8')


def build():
    langs = 'pt en es de fr it zh ru ja'.split()
    catalog = {lang:{} for lang in langs}
    for name in ('labels.txt','commercial.txt','guide.txt'):
        for line in read(name).splitlines():
            key,*values = line.split('|')
            assert len(values)==9 and all(values) and key not in catalog['pt'], key
            for lang,val in zip(langs,values):
                catalog[lang][key]=val
    modules = '\n'.join(read(f+'.js') for f in ('panel','pdf','document','workflow'))
    licenses = [read(n+'-OFL.txt') for n in ('Inter','Montserrat')]
    modules = modules.replace('__FONTS__',read('fonts.json').strip()).replace('__LICENSES__',json.dumps(licenses))
    for key in re.findall(r"\bt\('(\w+)'\)",modules):
        assert key in catalog['pt'], key
    js = (read('mount.js').replace('__MODULES__',modules)
          .replace('__CSS__', json.dumps(read('panel.css')))
          .replace('__DICTIONARY__',json.dumps(catalog,ensure_ascii=False)))
    assert '</script' not in js.lower()
    extra={lang:{catalog['pt'][k]:v for k,v in d.items()} for lang,d in catalog.items() if lang!='pt'}
    # Merge only missing keys. The panel itself translates inside its shadow tree.
    setup='const priceLabels='+json.dumps(extra,ensure_ascii=False)+';\n'+"""
    for(const [lang,map] of Object.entries(priceLabels)){
      const target=lang==='en'?I18N_EN:I18N_EXTRA[lang]
      if(target)for(const [k,v] of Object.entries(map))if(!(k in target))target[k]=v
    }
    """
    setup=setup.replace('const priceLabels','var priceLabels')
    block='\n'.join([START,'# Edit pricing/ and run pricing/assemble.py instead.',
        *(read(f+'.py') for f in ('engine','storage','bridge')),
        '_PRICE_JS = '+repr(js),'_PRICE_I18N = '+repr(setup),END])
    src=PLUGIN.read_text(encoding='utf8')
    left,right=src.index(START),src.index(END)+len(END)
    result=src[:left]+block+src[right:]
    compile(result,str(PLUGIN),'exec')
    if result!=src:
        PLUGIN.write_text(result,encoding='utf8',newline='\n')
    print(len(catalog['pt']),'labels x 9 languages')
    return js


if __name__=='__main__':
    build()
