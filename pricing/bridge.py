"""Only this adapter knows the slicer. No printer commands."""
_price_session = str(time.time_ns())
_price_paths = {}
_price_cache = {}
_price_jobs = {}
_price_guard = threading.RLock()


def _emit_pricing_event(payload):
    if _active_page_ref:
        try:
            _active_page_ref.post_message(payload)
        except Exception:
            pass
    bridge_obj = globals().get('BRIDGE')
    if bridge_obj is not None:
        try:
            bridge_obj.push_device_event(payload)
        except Exception:
            pass


def _price_scan(idx, path, token):
    try:
        with open(path,'rb') as stream:
            plate = price_plate(idx,stream.read())
    except Exception:
        plate = None
    with _price_guard:
        if _price_jobs.get(idx) is not token:
            return
        _price_jobs.pop(idx)
        if plate:
            plate['slicedAt'] = str(time.time_ns())
            _price_cache[idx] = plate
    _emit_pricing_event({'type':'pricing','event':'slice','session':_price_session})

_price_slicing = None
_price_generation = 0
_price_index = 0


def price_event(event, ctx):
    global _price_generation, _price_index, _price_slicing, _price_session
    events = orca.LifecycleEvent
    if any(event == getattr(events,k,None) for k in ('ProjectOpened','ProjectClosed','NewProject','PlateDeleted')):
        with _price_guard:
            if event != getattr(events,'PlateDeleted',None):
                _price_session = str(time.time_ns())
            _price_paths.clear()
            _price_cache.clear()
            _price_jobs.clear()
        _price_generation += 1
        _price_index = 0
        _price_slicing = None
    elif event == getattr(events, 'PlateSelected', None):
        _price_index = int(ctx.index)
        return
    elif event == getattr(events, 'SliceStarted', None):
        try:
            _price_index = int(orca.host.model().current_plate_index)
        except Exception:
            pass
        _price_slicing = _price_index
        return
    elif event == events.GCodeExportFinished:
        started, _price_slicing = _price_slicing, None
        if ctx.code != orca.LifecycleEvtCode.Ok or not ctx.msg:
            return
        path = str(ctx.msg)
        if not path.lower().endswith(('.gcode','.gco')):
            return
        name = os.path.basename(path)
        temp = re.fullmatch(r'\.\d+\.(\d+)\.gcode', name, re.I)
        match = re.search(r'(?:plate|_p)[_-]?(\d+)\.gcode$',name,re.I)
        idx = int(temp[1]) if temp else (int(match[1])-1 if match and int(match[1]) else (started if started is not None else _price_index))
        with _price_guard:
            for other, previous in list(_price_paths.items()):
                if previous == path and other not in _price_cache:
                    _price_paths.pop(other,None)
                    _price_jobs.pop(other,None)
                    _price_cache.pop(other,None)
            _price_paths[idx] = path
            _price_cache.pop(idx,None)
            token = _price_jobs[idx] = object()
            _price_generation += 1
        threading.Thread(target=_price_scan,args=(idx,path,token),daemon=True).start()
        return
    else:
        return
    _emit_pricing_event({'type':'pricing','event':'slice','session':_price_session,'generation':_price_generation})


def price_plate(idx, raw):
    meta = _parse_gcode_metadata(raw)
    text = (raw[:360000]+b'\n'+raw[-180000:]).decode('utf8','ignore')
    def values(key):
        hit = re.search(r'^;\s*'+re.escape(key)+r'\s*=\s*([^\r\n]+)',text,re.M|re.I)
        return [s.strip(' "') for s in re.split('[;,]',hit[1])] if hit else []
    weights = values('filament used [g]')
    names = values('filament_settings_id')
    types = values('filament_type')
    costs = values('filament_cost')
    materials = []
    for f in meta['filaments']:
        i = f['paint_index']
        key = (names[i] if i<len(names) else f['material'])+' '+f['hex']
        kg = float(costs[i]) if i<len(costs) and re.fullmatch(r'\d+(\.\d+)?',costs[i]) else 0
        grams = float(weights[i]) if i<len(weights) else f['grams']
        materials.append(dict(name=key, family=types[i] if i<len(types) else '', color=f['hex'], g=grams, profile=kg, purge=0))
    if not materials or not meta['time_str'] or not meta['weight_g']:
        raise ValueError('metadata')
    seconds = round(sum(float(v)*dict(d=86400,h=3600,m=60,s=1)[k]
                        for v,k in re.findall(r'([\d.]+)\s*([dhms])',meta['time_str'])))
    if not seconds:
        raise ValueError('duration')
    swap_extra = int(meta.get('swap_extra_sec') or 0)
    seconds += swap_extra
    # Split only the existing Workbench estimate, by incoming tool volume.
    if meta['purge_g']:
        matrix = [float(x) for x in values('flush_volumes_matrix')]
        width = int(len(matrix)**.5)
        by_tool = {}
        prev = None
        for match in re.finditer(rb'^T(\d+)\b',raw,re.M):
            tool = int(match[1])
            if prev is not None and tool != prev and max(tool,prev)<width:
                by_tool[tool] = by_tool.get(tool,0)+matrix[prev*width+tool]
            prev = tool
        shares = [by_tool.get(f['paint_index'],0) for f in meta['filaments']]
        if not sum(shares):
            raise ValueError('purge')
        for m,w in zip(materials,shares):
            m['purge'] = meta['purge_g']*w/sum(shares)
    objects = set(re.findall(rb'^;\s*(?:start )?printing object .*? id:(\d+) copy (\d+)',raw,re.M))
    return dict(index=idx, hours=seconds//3600, minutes=seconds//60%60, seconds=seconds%60,
                swap_extra_sec=swap_extra,
                copies=1, parts=max(1,len(objects)), materials=materials, thumbnail=meta['thumbnail'],
                uncertain=len(materials)>1 and meta['purge_g'] is None)


def price_dispatch(page, m):
    op = m.get('op')
    if op == 'session':
        page.post_message(dict(type='pricing',request=m.get('request'),value=_price_session))
        return
    generation = _price_generation
    with _price_guard:
        paths = sorted(_price_paths.items())
        cached = dict(_price_cache)
        busy = bool(_price_jobs)
    def run():
        reply = dict(type='pricing', request=m.get('request'))
        try:
            if op == 'calculate':
                result = price_order(m['data'])
            elif op == 'plates' and busy and m.get('auto'):
                result = None
            elif op == 'plates':
                result = []
                for idx,path in paths:
                    if idx in cached:
                        result.append(cached[idx])
                        continue
                    with open(path,'rb') as stream:
                        plate = price_plate(idx,stream.read())
                    with _price_guard:
                        if generation == _price_generation:
                            _price_cache[idx] = plate
                    result.append(plate)
                if generation != _price_generation:
                    raise ValueError('stale')
            else:
                with _price_lock:
                    if not root or root == PLUGIN_DIR:
                        raise OSError('storage')
                    if op in ('draft','save') and m.get('session') != _price_session:
                        raise ValueError('stale')
                    result = PriceStore(root, PLUGIN_DIR).run(op,m)
                    if op in ('load','restore'):
                        result['session'] = _price_session
            reply['value'] = result
        except Exception as exc:
            reply['error'] = type(exc).__name__
        try:
            page.post_message(reply)
        except Exception:
            pass
    root = _get_data_dir() if op not in ('calculate','plates') else None
    threading.Thread(target=run,daemon=True).start()
