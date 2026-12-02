import re,json,sys
s=open(sys.argv[1]).read().replace('‌',' ')
s=re.sub(r'\.{3,}',' ',s); s=re.sub(r'\s+',' ',s)
R=json.load(open(sys.argv[2]))
names=json.loads(sys.argv[3]); fyend=sys.argv[4]  # e.g. 04 or 03
num=lambda x:float(x.replace(',',''))
def nport_sum(t,start,end):
    S=Rd=0;n=0;seen=set()
    for r in sorted(R,key=lambda r:r['filing_date']):
        if r['ticker']!=t or r['form']!='NPORT-P': continue
        y,m,_=map(int,r['repPdDate'].split('-'))
        for k in (1,2,3):
            mm=m-(3-k); yy=y
            if mm<=0: mm+=12; yy-=1
            key=f'{yy:04d}-{mm:02d}'
            if start<=key<=end and key not in seen:
                seen.add(key); S+=abs(float(r[f'm{k}_sales'] or 0)); Rd+=abs(float(r[f'm{k}_redem'] or 0)); n+=1
    return S,Rd,n
res=[]
for t,nm in names.items():
    m=re.search(re.escape(nm)+r' Shares sold ([\d,]+) \$ ([\d,]+) ([\d,]+) \$ ([\d,]+) Shares redeemed \(([\d,]+) \) \(([\d,]+) \) \(([\d,]+) \) \(([\d,]+) \)',s)
    if not m: print(t,'no parse'); continue
    g=[num(x) for x in m.groups()]
    y1=int(sys.argv[5])
    for fy,(sold,red) in [(y1,(g[1],g[5])),(y1-1,(g[3],g[7]))]:
        mm=int(fyend)%12+1
        a=f'{fy-1}-{mm:02d}'; b=f'{fy}-{int(fyend):02d}'
        S,Rd,n=nport_sum(t,a,b)
        r=dict(ticker=t,fy_end=b,ncsr_sold=sold,ncsr_redeemed=red,nport_months=n,nport_sales=S,nport_redemptions=Rd,diff_sales_pct=round((S/sold-1)*100,3) if sold else None,diff_redem_pct=round((Rd/red-1)*100,3) if red else None)
        res.append(r); print(r)
json.dump(res,open(sys.argv[6],'w'),indent=1)
