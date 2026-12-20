"""Pricing 1.0.10 — pure calculation, no host access."""
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP


def price_order(d):
    def n(k, source=None, default=0):
        v = Decimal(str((source if source is not None else d).get(k, default)))
        if not v.is_finite() or not 0 <= v <= 10**10:
            raise ValueError(k)
        return v

    def count(k, source=None):
        v = n(k, source)
        if not v or int(v) != v:
            raise ValueError(k)
        return int(v)

    def amount(x):
        return x.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)

    q, size = count('qty'), count('size')
    whole, rest = divmod(q, size)
    full = bool(rest and d.get('full'))
    produced = (whole + 1) * size if full else q
    ratio = Decimal(q) / produced if d.get('stock') else Decimal(1)
    rate = n('rate')
    if d.get('advanced'):
        if n('residual') > 100:
            raise ValueError('residual')
        dep = n('buy') * (1 - n('residual') / 100) / (n('life') * n('usage'))
        rate = (dep + n('maintenance') + n('power') * n('energy') / 1000) * (1 + n('reserve') / 100)
    if max(n('failure'), n('target')) >= 100:
        raise ValueError('percent')
    base = [p for p in d['plates'] if not p.get('partial')]
    partial = [p for p in d['plates'] if p.get('partial')]
    if not base:
        raise ValueError('plates')
    groups = [(base, Decimal(whole + int(full)), whole + int(full))]
    estimated = bool(rest and not full and not partial)
    if rest and not full:
        groups.append((partial or base, Decimal(rest) / size if estimated else Decimal(1), 1))
    grams = seconds = raw = plate_count = parts = Decimal(0)
    materials = {}
    for plates, factor, cycles in groups:
        for p in plates:
            seconds += (n('hours', p)*3600 + n('minutes', p)*60 + n('seconds', p)) * factor
            plate_count += count('copies', p) * cycles
            parts += count('parts', p) * factor
            for m in p['materials']:
                weight = (n('g', m) + n('purge', m)) * factor
                grams += weight
                kg = n('kg', m)
                raw += weight * kg / 1000
                if weight:
                    key = (m.get('name','').strip(), m.get('color','').lower(), kg)
                    item = materials.setdefault(key, [Decimal(0), Decimal(0)])
                    item[0] += n('g',m)*factor
                    item[1] += n('purge',m)*factor
    loss = raw*n('loss')/100
    machine = seconds*rate/3600
    failure = (raw+loss+machine)*n('failure')/(100-n('failure'))
    common = (plate_count*(n('prep')+n('remove')) + parts*n('finish'))*n('wage')/60
    extras = produced-q
    assembly = n('assembly')*n('wage')/60
    wrap = n('wrap')*n('wage')/60 + n('pack')
    extra_cost = extras * ((assembly if d.get('assembleExtra') else 0) + (wrap if d.get('wrapExtra') else 0))
    shared = raw+loss+machine+failure+common
    inventory = shared*(1-ratio) + (extra_cost if d.get('stock') else 0)
    work = common*ratio + (n('file')+q*(n('assembly')+n('wrap')))*n('wage')/60
    supplies = q*(n('pack')+n('supplies')) + n('freight') + (0 if d.get('stock') else extra_cost)
    cost = amount((shared-common)*ratio + work + supplies)
    unit = cost/q
    step = n('increment') or Decimal('.01')
    scale = 1 if d.get('roundTotal') else q
    suggested = (cost/(1-n('target')/100)/scale/step).to_integral_value(rounding=ROUND_CEILING)*step*scale
    value = amount(n('manual')*q/count('manualQty') if d.get('fixed') else suggested)
    margin = (value-cost)*100/value if value else None
    rows = dict(raw=raw*ratio, loss=loss*ratio, machine=machine*ratio, failure=failure*ratio, work=work, supplies=supplies)
    # Allocate display cents by largest remainder, without changing order math.
    lines, fractions = [], []
    for (name,color,kg),(used,purge) in materials.items():
        cents = (used+purge)*ratio*kg/10
        fractions.append(cents-int(cents))
        lines.append(dict(name=name,color=color,kg=float(kg),grams=float(used*ratio),
                          purge=float(purge*ratio),cents=int(cents)))
    remaining = int(amount(rows['raw'])*100)-sum(x['cents'] for x in lines)
    for i in sorted(range(len(lines)),key=fractions.__getitem__,reverse=True)[:remaining]:
        lines[i]['cents'] += 1
    return dict(materials=lines,rows={k:float(amount(v)) for k,v in rows.items()}, seconds=round(seconds),
                grams=float(grams), rate=float(rate), estimated=estimated, produced=produced,
                inventory=float(amount(inventory)), cost=float(cost), unit=float(unit),
                suggested=float(suggested), total=float(value), profit=float(value-cost),
                margin=float(amount(margin)) if margin is not None else None,
                low=margin is None or margin < n('target'))
