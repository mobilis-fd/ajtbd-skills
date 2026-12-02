import sys, xml.etree.ElementTree as ET, csv, os
ns={'ss':'urn:schemas-microsoft-com:office:spreadsheet'}
src, outdir = sys.argv[1], sys.argv[2]
os.makedirs(outdir, exist_ok=True)
import re
data=open(src,encoding='utf-8-sig').read()
data=re.sub(r'&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)','&amp;',data)
t=ET.fromstring(data)
for ws in t.findall('ss:Worksheet',ns):
    name=ws.get('{urn:schemas-microsoft-com:office:spreadsheet}Name')
    rows=[]
    for r in ws.iter('{urn:schemas-microsoft-com:office:spreadsheet}Row'):
        rows.append([ (c.find('ss:Data',ns).text if c.find('ss:Data',ns) is not None else '') or '' for c in r.findall('ss:Cell',ns)])
    fn=os.path.join(outdir, name.replace(' ','_').replace('/','_')+'.csv')
    with open(fn,'w',newline='') as f: csv.writer(f).writerows(rows)
    print(name, len(rows))
