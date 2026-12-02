import csv, json, datetime as dt, sys, os, statistics as st
import numpy as np
BASE=os.environ.get('EQ06_DATA','data/eq06')
T='IVV IWM IYW IYF IYE IYH IYK IYC'.split()
def pdate(s): return dt.datetime.strptime(s.strip(),'%b %d, %Y').date()
def num(s):
    s=s.replace(',','').strip()
    return None if s in ('','--','-') else float(s)
def load_hist(t):
    rows=list(csv.reader(open(f'{BASE}/parsed/{t}/Historical.csv')))[1:]
    out=[]
    for r in rows:
        out.append((pdate(r[0]),num(r[1]),num(r[2]),num(r[3])))
    return out
def load_dist(t):
    rows=list(csv.reader(open(f'{BASE}/parsed/{t}/Distributions.csv')))[1:]
    return [dict(rec=pdate(r[0]) if r[0] not in('','--') else None, ex=pdate(r[1]), pay=pdate(r[2]) if r[2] not in ('','--') else None, tot=num(r[3]), inc=num(r[4]), stcg=num(r[5]), ltcg=num(r[6]), roc=num(r[7])) for r in rows if r and r[1]]
def load_y(t):
    d=json.load(open(f'{BASE}/yahoo/yahoo_{t}.json'))['chart']['result'][0]
    ts=d['timestamp']; q=d['indicators']['quote'][0]
    off=d['meta'].get('gmtoffset',-18000)
    dates=[dt.datetime.utcfromtimestamp(x+off).date() for x in ts]
    px={dd:(q['open'][i],q['close'][i],q['volume'][i]) for i,dd in enumerate(dates)}
    ev=d.get('events',{})
    divs={dt.datetime.utcfromtimestamp(v['date']+off).date():v['amount'] for v in ev.get('dividends',{}).values()}
    spl={dt.datetime.utcfromtimestamp(v['date']+off).date():v['splitRatio'] for v in ev.get('splits',{}).values()}
    return px,divs,spl
res={}
for t in T:
    h=load_hist(t); raw_n=len(h)
    zero=[r for r in h if not r[1] or not r[3]]
    h=sorted([r for r in h if r[1] and r[3]])
    dates=[r[0] for r in h]
    dup=len(dates)-len(set(dates))
    px,ydiv,spl=load_y(t)
    ys=sorted(d for d in px if px[d][1] is not None)
    first=dates[0]; last=dates[-1]
    yset=set(d for d in ys if first<=d<=last); hset=set(dates)
    missing=sorted(yset-hset); extra=sorted(hset-set(ys))
    weekend=[d for d in extra if d.weekday()>=5]
    D=dict((r[0],r) for r in h)
    # splits
    split_chk=[]
    for sd,ratio in spl.items():
        a,b=map(float,ratio.split(':')); k=a/b
        prev=max(d for d in dates if d<sd); cur=min(d for d in dates if d>=sd)
        split_chk.append(dict(date=str(sd),ratio=ratio,nav_ratio=D[cur][1]/D[prev][1],shares_ratio=D[cur][3]/D[prev][3]))
    # premium vs yahoo close
    prem=[]; prem_d=[]
    for d in dates:
        if d in px and px[d][1]:
            prem.append(px[d][1]/D[d][1]-1); prem_d.append(d)
    prem=np.array(prem)
    big=[(str(prem_d[i]),round(prem[i]*1e4,1)) for i in np.argsort(-np.abs(prem))[:5]]
    yrs={}
    for d,p in zip(prem_d,prem):
        yrs.setdefault(d.year,[]).append(abs(p))
    # dividends
    dist=load_dist(t)
    iex={x['ex']:x['tot'] for x in dist}
    match=0; mism=[]; only_i=[]; only_y=[]
    for d,a in iex.items():
        if d in ydiv:
            if abs(ydiv[d]-a)<=max(1e-4,0.005*a): match+=1
            else: mism.append((str(d),a,ydiv[d]))
        else: only_i.append((str(d),a))
    for d,a in ydiv.items():
        if d not in iex: only_y.append((str(d),a))
    # Ex-div column in Historical vs distributions
    hex_={r[0]:r[2] for r in h if r[2]}
    exdiff=[(str(d),hex_.get(d),iex.get(d)) for d in set(hex_)|set(iex) if d>=first and (hex_.get(d) is None or iex.get(d) is None or abs(hex_[d]-iex[d])>1e-6)]
    # shares changes
    S=np.array([r[3] for r in h]); N=np.array([r[1] for r in h])
    dS=np.diff(S); nz=dS[dS!=0]
    from math import gcd
    g=0
    for x in nz[-500:]: g=gcd(g,int(abs(x)))
    # flows: method A dS*NAV_t ; method B TNA_t - TNA_{t-1}*(NAV_t+div_t)/NAV_{t-1}
    div_on=np.array([iex.get(d,0.0) or 0.0 for d in dates])
    TNA=S*N
    fA=dS*N[1:]
    fB=TNA[1:]-TNA[:-1]*(N[1:]+div_on[1:])/N[:-1]
    # lag analysis: corr(dS_t/S_{t-1}, prem_{t-k})
    pmap=dict(zip(prem_d,prem))
    lag={}
    rel=dS/S[:-1]
    for k in range(-2,4):
        xs=[];ys_=[]
        for i in range(1,len(dates)):
            j=i-k
            if 0<=j<len(dates) and dates[j] in pmap and dates[j]>=dt.date(2010,1,1):
                xs.append(pmap[dates[j]]); ys_.append(rel[i-1])
        lag[k]=round(float(np.corrcoef(xs,ys_)[0,1]),3) if len(xs)>100 else None
    # stale shares: longest run of no change since 2010
    run=0;best=0;bestend=None
    for i in range(1,len(dates)):
        if dates[i]<dt.date(2010,1,1): continue
        if S[i]==S[i-1]: run+=1
        else: run=0
        if run>best: best=run;bestend=dates[i]
    # gaps > 5 calendar days in iShares dates
    gaps=[(str(dates[i-1]),str(dates[i])) for i in range(1,len(dates)) if (dates[i]-dates[i-1]).days>5]
    res[t]=dict(raw_rows=raw_n, zero_rows=len(zero), rows=len(h), first=str(first), last=str(last), dup=dup,
        missing_vs_yahoo=len(missing), missing_list=[str(x) for x in missing[:15]], extra_vs_yahoo=len(extra), extra_weekend=len(weekend), extra_list=[str(x) for x in extra[:15]],
        gaps=gaps[:10], splits=split_chk, prem_n=len(prem), prem_med_abs_bps=round(float(np.median(np.abs(prem)))*1e4,2), prem_p99_abs_bps=round(float(np.quantile(np.abs(prem),.99))*1e4,1), prem_big=big,
        prem_by_period={k:round(float(np.median(v))*1e4,2) for k,v in sorted(yrs.items()) if k in (2001,2005,2008,2012,2016,2020,2024,2026)},
        div_i=len(iex), div_y=len(ydiv), div_match=match, div_mism=mism[:10], div_only_i=only_i[:10], div_only_y=only_y[:10], exdiv_col_diff=len(exdiff), exdiv_col_diff_ex=sorted(exdiff)[:5],
        share_change_days_frac=round(float((dS!=0).mean()),3), share_change_frac_since2015=round(float((dS[np.array(dates[1:])>=dt.date(2015,1,1)]!=0).mean()),3), gcd_last500=g, min_abs_change=float(np.min(np.abs(nz))) if len(nz) else None,
        flowA_minus_B_med_abs_pct_of_TNA=round(float(np.median(np.abs(fA-fB)/TNA[:-1]))*1e4,3), corr_A_B=round(float(np.corrcoef(fA,fB)[0,1]),4),
        lag_corr_dSrel_vs_premium=lag, longest_unchanged_run_since2010=best, run_end=str(bestend),
        TNA_last_bn=round(TNA[-1]/1e9,2))
json.dump(res,open(f'{BASE}/analysis.json','w'),indent=1,default=str)
for t in T: print(t, json.dumps(res[t],default=str)[:3000]); print()
