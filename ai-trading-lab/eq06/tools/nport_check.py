import os
import csv,glob,re,datetime as dt,json
B=os.environ.get('EQ06_DATA','data/eq06')
def pdate(s): return dt.datetime.strptime(s.strip(),'%b %d, %Y').date()
out=[]
for t,s in [('IVV','S000004310'),('IWM','S000004344')]:
    rows=[r for r in list(csv.reader(open(f'{B}/parsed/{t}/Historical.csv')))[1:] if r[1] not in('0','--') and r[3] not in ('0','--','')]
    H=sorted((pdate(r[0]),float(r[1]),float(r[3])) for r in rows if float(r[3])>0)
    dates=[h[0] for h in H]; D={h[0]:h for h in H}
    seen=set()
    for f in sorted(glob.glob(f'{B}/sec/{s}_*.xml')):
        x=open(f).read(); rd=dt.date.fromisoformat(re.search('<repPdDate>([^<]*)',x).group(1)); na=float(re.search('<netAssets>([^<]*)',x).group(1))
        if rd in seen: continue
        seen.add(rd)
        i=dates.index(rd) if rd in D else max(k for k,d in enumerate(dates) if d<=rd)
        nav,sh=D[dates[i]][1],D[dates[i]][2]
        sh_next=H[i+1][2] if i+1<len(H) else None; sh_prev=H[i-1][2]
        r=dict(fund=t,repPdDate=str(rd),ishares_date=str(dates[i]),nport_netAssets=na,nav=nav,shares_T=sh,
               diff_T_bps=round((nav*sh/na-1)*1e4,2), diff_Tplus1_bps=round((nav*sh_next/na-1)*1e4,2) if sh_next else None, diff_Tminus1_bps=round((nav*sh_prev/na-1)*1e4,2),
               implied_shares=round(na/nav))
        out.append(r); print(r)
json.dump(out,open(f'{B}/nport_check.json','w'),indent=1)
