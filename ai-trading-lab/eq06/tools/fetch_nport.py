import re,subprocess,time,os,json,sys
UA='ai-trading-lab-research admin@example.org'
B='/tmp/claude-0/eq06'
T={'IVV':'S000004310','IWM':'S000004344','IYW':'S000004329','IYF':'S000004323','IYE':'S000004321','IYH':'S000004324','IYK':'S000004431','IYC':'S000004320'}
def get(url,path):
    if os.path.exists(path) and os.path.getsize(path)>1000: return open(path,errors='ignore').read()
    for i in range(3):
        subprocess.run(['curl','-s','-A',UA,'--max-time','120','-o',path,url])
        time.sleep(0.25)
        s=open(path,errors='ignore').read()
        if 'Request Rate Threshold' not in s and '404 Not Found' not in s: return s
        time.sleep(5)
    return s
rows=[]
for t,sid in T.items():
    a=open(f'{B}/gate/sec/{t}_NPORT-P.xml').read()
    ents=re.findall(r'<entry>(.*?)</entry>',a,re.S)
    for e in ents:
        ft=re.search(r'<filing-type>([^<]*)',e).group(1); fd=re.search(r'<filing-date>([^<]*)',e).group(1); href=re.search(r'<filing-href>([^<]*)',e).group(1)
        acc=os.path.basename(href).replace('-index.htm','')
        idx=get(href,f'{B}/sec2/nport/{acc}_index.htm')
        m=re.search(r'Accepted</div>\s*<div class="info">([^<]*)',idx); acc_ts=m.group(1) if m else ''
        x=get(os.path.dirname(href)+'/primary_doc.xml',f'{B}/sec2/nport/{acc}.xml')
        g=lambda p:(re.search(p,x).group(1) if re.search(p,x) else '')
        r=dict(ticker=t,series=sid,form=ft,filing_date=fd,accepted=acc_ts,accession=acc,series_in_doc=g(r'<seriesId>([^<]*)'),repPdEnd=g(r'<repPdEnd>([^<]*)'),repPdDate=g(r'<repPdDate>([^<]*)'),netAssets=g(r'<netAssets>([^<]*)'))
        for k in (1,2,3):
            m=re.search(rf'<mon{k}Flow redemption="([^"]*)" reinvestment="([^"]*)" sales="([^"]*)"',x)
            r[f'm{k}_sales'],r[f'm{k}_reinv'],r[f'm{k}_redem']=(m.group(3),m.group(2),m.group(1)) if m else ('','','')
        rows.append(r)
json.dump(rows,open(f'{B}/sec2/nport_rows.json','w'),indent=0)
print(len(rows))
