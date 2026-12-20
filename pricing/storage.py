"""Single writer. Never store cloud credentials or G-code paths in exports."""
import os
import json
import time
import re
import base64
import threading

_price_lock = threading.RLock()


class PriceStore:
    def __init__(self, root, legacy=None):
        self.root = os.path.join(root, 'pricing')
        os.makedirs(self.root, exist_ok=True)
        self.path = os.path.join(self.root, 'quotes.json')

        self.archive = os.path.join(self.root,'orcamentos')
        os.makedirs(self.archive,exist_ok=True)
        if legacy and not os.path.exists(self.path):
            old = os.path.join(legacy,'pricing','quotes.json')
            if os.path.isfile(old):
                with open(old,encoding='utf8') as source:
                    self.write(self.validate(json.load(source)))

    def archive_pdf(self, record):
        dest = os.path.join(self.archive, record['id']+'.pdf')
        with open(dest+'.tmp','wb') as stream:
            stream.write(base64.b64decode(record['pdf'],validate=True))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(dest+'.tmp',dest)

    def read(self):
        if not os.path.exists(self.path):
            return dict(schema=1, sequence=0, config={}, history={}, draft=None, backup=0)
        with open(self.path, encoding='utf8') as file:
            return self.validate(json.load(file), deep=False)

    @staticmethod
    def validate(db, deep=True):
        if db.get('schema') != 1 or not isinstance(db['config'], dict):
            raise ValueError('schema')
        if type(db['sequence']) is not int or db['sequence'] < 0 or not isinstance(db['history'],dict):
            raise ValueError('sequence')
        if db.get('draft') is not None:
            draft = db['draft']
            if not isinstance(draft['order']['plates'],list) or draft['step'] not in range(5):
                raise ValueError('draft')
        if not isinstance(db['config'].get('profiles',{}),dict):
            raise ValueError('profiles')
        if deep:
            for key in ('interval','keep'):
                if not isinstance(db['config'].get(key,1),int) or db['config'].get(key,1)<1:
                    raise ValueError(key)
            if not isinstance(db.get('backup',0),(int,float)):
                raise ValueError('backup')
            def verify_assets(obj):
                if not isinstance(obj,dict):
                    raise ValueError('data')
                for field in ('logo','image','thumbnail'):
                    if obj.get(field) and not re.fullmatch(r'data:image/(?:jpeg|png);base64,[A-Za-z0-9+/=]+',obj[field]):
                        raise ValueError('image')
                for p in obj.get('plates',[]):
                    verify_assets(p)
            verify_assets(db['config'])
            if db.get('draft'):
                verify_assets(db['draft']['order'])
        for key, record in db['history'].items():
            if not re.fullmatch(r'ORC-\d{4,}(?:-R\d+)?', key) or record['id'] != key:
                raise ValueError('id')
            if not isinstance(record['data'], dict) or not record['pdf'].startswith('JVBER') or not record['image'].startswith('data:image/jpeg;base64,'):
                raise ValueError('document')
            if deep:
                verify_assets(record['data'])
                pdf = base64.b64decode(record['pdf'], validate=True)
                if not pdf.startswith(b'%PDF-') or not pdf.rstrip().endswith(b'%%EOF'):
                    raise ValueError('pdf')
                if not base64.b64decode(record['image'].split(',',1)[1],validate=True).startswith(b'\xff\xd8'):
                    raise ValueError('image')
                if not all(k in record for k in ('date','msg','result')) or 'total' not in record['result']:
                    raise ValueError('quote')
            if db['sequence'] < int(key.split('-')[1]):
                raise ValueError('sequence')
        return db

    def write(self, db, name='quotes.json'):
        dest = os.path.join(self.root, name)
        with open(dest+'.tmp','w',encoding='utf8') as file:
            json.dump(db,file,ensure_ascii=False,allow_nan=False,separators=(',',':'))
            file.flush()
            os.fsync(file.fileno())
        os.replace(dest+'.tmp',dest)

    def backup(self, db):
        stamp = time.time_ns()
        self.write(db, 'auto-%s.json' % stamp)
        db['backup'] = time.time()
        keep = max(1, min(100, int(db['config'].get('keep', 7))))
        files = sorted(f for f in os.listdir(self.root) if re.fullmatch(r'auto-\d+.json',f))
        for f in files[:-keep]:
            os.remove(os.path.join(self.root,f))

    @staticmethod
    def number(db, old, mode):
        if mode == 'new':
            return 'ORC-%04d' % (db['sequence']+1)
        if old not in db['history']:
            raise ValueError('missing')
        if mode == 'replace':
            return old
        if mode != 'revision':
            raise ValueError('mode')
        base = old.split('-R')[0]
        i = 1
        while base+'-R'+str(i) in db['history']:
            i += 1
        return base+'-R'+str(i)

    def run(self, op, m):
        if op == 'previous':
            self.write(m['data'],'previous.json')
            return True
        if op == 'draft':
            self.write(m.get('data'), 'draft.json')
            return True
        restoring = op == 'restore'
        if restoring:
            new = self.validate(json.loads(m['backup']))
            if os.path.exists(self.path):
                import shutil
                shutil.copyfile(self.path, os.path.join(self.root, 'before-%s.json'%time.time_ns()))
            self.write(new)
            self.write(new.get('draft'),'draft.json')
            op = 'load'
        db = self.read()
        draft_path = os.path.join(self.root,'draft.json')
        if os.path.isfile(draft_path):
            with open(draft_path,encoding='utf8') as stream:
                db['draft']=json.load(stream)
        h = db['history']
        if op == 'load':
            for rec in h.values():
                if restoring or not os.path.isfile(os.path.join(self.archive,rec['id']+'.pdf')):
                    self.archive_pdf(rec)
        if op in ('openPdf','openArchive'):
            if not hasattr(os,'startfile'):
                raise OSError('unsupported')
            target = self.archive
            if op == 'openPdf':
                rec = h[m['id']]
                target = os.path.join(self.archive,rec['id']+'.pdf')
                if not os.path.isfile(target):
                    self.archive_pdf(rec)
                if os.path.dirname(os.path.realpath(target)) != os.path.realpath(self.archive):
                    raise ValueError('archive')
                with open(target,'rb') as stream:
                    if stream.read() != base64.b64decode(rec['pdf'],validate=True):
                        raise ValueError('document')
            os.startfile(target)
            return True
        if op == 'get':
            return h[m['id']]
        if op == 'backup':
            return json.dumps(db,ensure_ascii=False)
        if op == 'number':
            return self.number(db,m.get('id'),m['mode'])
        if op == 'save':
            key = self.number(db,m.get('id'),m['mode'])
            record = m['record']
            if record['id'] != key or record['result'] != price_order(record['data']):
                raise ValueError('stale')
            if m['mode']=='replace':
                self.backup(db)
            if m['mode']=='new':
                db['sequence'] += 1
            h[key] = record
            db['draft'] = None
            self.validate(db)
            self.archive_pdf(record)
        elif op == 'settings':
            db['config'] = m['config']
        elif op != 'load':
            raise ValueError(op)
        days = max(1,int(db['config'].get('interval',1)))
        due = (time.time()-db.get('backup',0) >= days*86400 and bool(h or db['config']))
        if due:
            self.backup(db)
        if due or op != 'load':
            self.write(db)
        if op == 'save':
            self.write(None,'draft.json')
        previous = None
        path = os.path.join(self.root,'previous.json')
        if op == 'load' and os.path.isfile(path):
            try:
                with open(path,encoding='utf8') as file:
                    previous = json.load(file)
            except (OSError,ValueError):
                pass
        return dict(previous=previous,canOpen=hasattr(os,'startfile'),archive=self.archive,config=db['config'],draft=db['draft'],history=[
            [k,r['date'],r['data']['name'],r['data']['client'],r['result']['total'],r['data']['currency']]
            for k,r in reversed(list(h.items()))])
