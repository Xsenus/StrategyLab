"""Offline reference experiment. No network, API, DB, CLI eval or broker."""
import csv
import hashlib
import json
import math
import random
import sys
import platform
from pathlib import Path

import pandas as pd
from qt_reference import backtest
from lean_sma import SMA

ROOT = Path(__file__).resolve().parents[1]

def validate(c):
    if c['run_mode'] != 'SYNTHETIC_ONLY' or c['schema'] != 1 or c['execution_lag_bars'] != 1:
        raise ValueError("Mode, version or lag")
    if set(c['lookbacks']) != {'sma','momentum'} or set(c['series']) != {'SIM-A','SIM-B'}:
        raise ValueError("Only predefined families and synthetic fixtures")
    ns = sum(c['lookbacks'].values(), [])
    if not ns or len(ns)>30 or not all(type(i) is int and 1 < i <= 365 for i in ns):
        raise ValueError("Lookbacks")
    if any(not v or len(v)!=len(set(v)) for v in c['lookbacks'].values()):
        raise ValueError("Each family must have unique parameters")
    if not (max(ns) <= c['score_after_bars'] - 2 and 0.1 <= c['holdout_fraction'] <= 0.5
            and c['score_after_bars'] + 100 <= c['days'] <= 10000):
        raise ValueError("Calendar or warm-up")
    if c['cost_bps'] != [10,20]:
        raise ValueError("This demo fixes the cost stress pair")

def series(seed, days):
    rng = random.Random(seed)
    a = [100.0]
    for _ in range(days-1):
        a.append(round(a[-1] * math.exp(rng.gauss(0,0.017)), 6))
    return a

def signals(p, family, n):
    if family == 'sma':
        indicator = SMA(n)
        return [int(ready and x>avg) for x in p for avg,ready in [indicator.update(x)]]
    if family == 'momentum':
        return [int(i>=n and x>p[i-n]) for i,x in enumerate(p)]
    if family in ('cash','hold'):
        return [int(family=='hold')]*len(p)
    raise ValueError(family)

def compare(p, w, bps):
    if len(p)!=len(w) or len(p)<3 or any(not math.isfinite(v) or v<=0 for v in p):
        raise ValueError("Check prices")
    if any(x not in (0,1) for x in w):
        raise ValueError("Invalid weight")
    px, target = pd.DataFrame({'sim':p}), pd.DataFrame({'sim':w})
    # qtlib drops the first flat days. Restore the common calendar for comparison.
    ref = backtest(px,target,cost_bps=bps,lag=1).reindex(px.index,fill_value=0.0)
    # Independent scalar replay. At close i first account for the interval
    # just ended, then apply the signal of i-1 for the NEXT interval.
    pos, prev = 0,0
    rows = []
    for i, (gross,cost,net,turnover) in enumerate(ref.itertuples(index=False,name=None)):
        g = pos*(p[i]-p[i-1])/p[i-1] if i else 0.0
        turn = abs(pos-prev)
        charge = bps*turn/10000.0
        if any(abs(a-b)>1e-12 or not math.isfinite(a) for a,b in
               zip((gross,cost,net,turnover),(g,charge,g-charge,turn))):
            raise ArithmeticError(f"Mismatch on bar {i}")
        rows.append((net,turnover,pos))
        prev,pos = pos,(w[i-1] if i else 0)
    return rows

def stats(rows):
    peak = equity = 1.
    dd = 0.
    changes = 0
    for net,turnover,_ in rows:
        equity *= (1+net)
        peak = max(peak,equity)
        dd = max(dd,1-equity/peak)
        changes += int(turnover)
    return [round(100*(equity-1),6),round(100*dd,6),changes]

def save(path,header,rows):
    with path.open('w',encoding='utf-8',newline='') as f:
        out=csv.writer(f,lineterminator='\n')
        out.writerow(header)
        out.writerows(rows)

def fingerprint(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()

def run(out):
    c = json.loads((ROOT/'experiment.json').read_text(encoding='utf-8'))
    validate(c)
    out.mkdir(parents=True, exist_ok=True)
    trials = [(key,n) for key,values in c['lookbacks'].items() for n in values]+[('hold',0),('cash',0)]
    days, first = c['days'], c['score_after_bars']
    split = first + int((days-first)*(1-c['holdout_fraction']))
    dates = pd.date_range(c['start_utc'],periods=days,tz='UTC').strftime('%Y-%m-%d').tolist()
    matrix, prices, audit = [],[],[]
    for symbol,seed in c['series'].items():
        p = series(seed,days)
        prices.extend(zip([symbol]*days,dates,p))
        for family,n in trials:
            w = signals(p,family,n)
            if signals(p[:split],family,n)!=w[:split]:
                raise ArithmeticError("Future dependence")
            results = [compare(p,w,fee) for fee in c['cost_bps']]
            if any(b[0]>a[0]+1e-12 for a,b in zip(*results)):
                raise ArithmeticError("Cost monotonicity")
            for fee,r in zip(c['cost_bps'],results):
                matrix.append([symbol,family,n,fee,*stats(r[first:split]),*stats(r[split:]),'SYNTHETIC_ONLY'])
            if family=='sma' and n==c['lookbacks']['sma'][0]:
                audit.extend((symbol,d,p[i],w[i],pos,turn,round(net,12)) for i,(d,(net,turn,pos)) in enumerate(zip(dates,results[0])))
    save(out/'results.csv',['series','rule','lookback','cost_bps','dev_net_pct','dev_dd_pct','dev_changes',
         'tail_net_pct','tail_dd_pct','tail_changes','verdict'],matrix)
    save(out/'prices.csv',['series','date_utc','sim_close'],prices)
    save(out/'trace.csv',['series','date_utc','sim_close','signal','position_earning_now','turnover','net_10bps'],audit)
    files = ['results.csv','prices.csv','trace.csv']
    meta = dict(status='SYNTHETIC_ONLY', Python=platform.python_version(),pandas=pd.__version__,
        first_score_date=dates[first],tail_from=dates[split],last_date=dates[-1],runs=len(matrix),
        bars_verified=len(matrix)*days, checks=['scalar replay','prefix invariance','cost monotonicity'],
        files={x:fingerprint(out/x) for x in files},
        inputs={x:fingerprint(ROOT/x) for x in ['experiment.json','src/lab.py','src/lean_sma.py','src/qt_reference.py','sources.json']})
    (out/'manifest.json').write_text(json.dumps(meta,indent=2)+'\n',encoding='utf-8')
    return meta

if __name__=='__main__':
    meta=run(ROOT/'runs'/'latest')
    print(meta['status'], meta['runs'], 'runs,',meta['bars_verified'],'bars checked')
    ref=json.loads((ROOT/'sample'/'manifest.json').read_text(encoding='utf-8'))
    print('Matches sample tables:',meta['files']==ref['files'])
    sys.exit(0 if meta['files']==ref['files'] else 2)
