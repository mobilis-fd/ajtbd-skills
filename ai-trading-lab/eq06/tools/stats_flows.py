import os
import csv,json,datetime as dt,numpy as np
B=os.environ.get('EQ06_DATA','data/eq06'); T='IVV IWM IYW IYF IYE IYH IYK IYC'.split()
def pdate(s): return dt.datetime.strptime(s.strip(),'%b %d, %Y').date()
def num(s):
    s=s.replace(',','').strip(); return None if s in('','--') else float(s)
sess=[dt.date.fromisoformat(r[0]) for r in list(csv.reader(open(os.environ.get('SESSIONS_CSV','data/equity_v03pre/inputs/sessions.csv'))))[1:]]
S0,S1=sess[0],sess[-1]; sset=set(sess)
out={}
for t in T:
    H={}
    for r in list(csv.reader(open(f'{B}/parsed/{t}/Historical.csv')))[1:]:
        d=pdate(r[0]); H[d]=(num(r[1]),num(r[2]),num(r[3]))
    yd=json.load(open(f'{B}/yahoo/yahoo_{t}.json'))['chart']['result'][0]
    off=yd['meta'].get('gmtoffset',-18000)
    ydates=set(dt.datetime.fromtimestamp(x+off,dt.UTC).date() for x in yd['timestamp'])
    inwin=[d for d in sess]
    miss=[d for d in inwin if d not in H or not H[d][0] or not H[d][2]]
    nonsess_rows=[d for d in H if S0<=d<=S1 and d not in sset]
    # flows on session calendar (yahoo sessions full range)
    cal=sorted(d for d in ydates if d in H and H[d][0] and H[d][2])
    nav=np.array([H[d][0] for d in cal]); sh=np.array([H[d][2] for d in cal]); div=np.array([H[d][1] or 0 for d in cal])
    tna=nav*sh
    flow=tna[1:]-tna[:-1]*(nav[1:]+div[1:])/nav[:-1]
    fr=flow/tna[:-1]
    c=np.array(cal[1:])
    m=c>=dt.date(2010,1,1)
    # NAV anomalies: |price/NAV-1|>3%
    q=yd['indicators']['quote'][0]
    px={dt.datetime.fromtimestamp(x+off,dt.UTC).date():q['close'][i] for i,x in enumerate(yd['timestamp'])}
    anom=[(str(d),round((px[d]/H[d][0]-1)*1e4)) for d in cal if px.get(d) and abs(px[d]/H[d][0]-1)>0.03]
    yrs={}
    for d,f in zip(c,flow): yrs.setdefault(d.year,0); yrs[d.year]+=f
    out[t]=dict(missing_sessions_2002_12_to_2026_11=len(miss), missing_list=[str(x) for x in miss[:10]], nonsession_rows_in_window=len(nonsess_rows),
       nonsession_examples=[str(x) for x in sorted(nonsess_rows)[:6]],
       flow_pct_tna_since2010={'zero_days_frac':round(float((fr[m]==0).mean()),3),'p50_abs_bps':round(float(np.median(np.abs(fr[m])))*1e4,1),'p99_abs_bps':round(float(np.quantile(np.abs(fr[m]),.99))*1e4,1),'max_abs_pct':round(float(np.max(np.abs(fr[m])))*100,2)},
       price_nav_gt_300bps=len(anom), anom_examples=anom[:8], tna_last_bn=round(tna[-1]/1e9,2),
       flow_2025_bn=round(yrs.get(2025,0)/1e9,2), flow_2026ytd_bn=round(yrs.get(2026,0)/1e9,2))
    print(t,json.dumps(out[t]))
json.dump(out,open(f'{B}/stats2.json','w'),indent=1)
