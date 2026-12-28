import json, requests
H={"User-Agent":"Mozilla/5.0","Referer":"https://freesis.kofia.or.kr/"}
B="https://freesis.kofia.or.kr"
def show(t,f):
    try:
        r=f(); print("##",t,r.status_code,r.headers.get("content-type"),len(r.content)); return r
    except Exception as e: print("##",t,"ERR",type(e).__name__,str(e)[:300])
r=show("robots",lambda:requests.get(B+"/robots.txt",headers=H,timeout=20)); print(r.text[:400] if r is not None else "")
show("home",lambda:requests.get(B+"/",headers=H,timeout=20))
for o in ("STATSCU0100000060BO","STATSCU0100000070BO"):
    q={"dmSearch":{"tmpV40":"1000000","tmpV41":"1","tmpV1":"D","tmpV45":"20261201","tmpV46":"20261228","OBJ_NM":o}}
    r=show(o,lambda:requests.post(B+"/meta/getMetaDataList.do",json=q,headers=H,timeout=30))
    if r is not None:
        try:
            d=r.json(); print(list(d)); 
            for k,v in d.items(): print(k,len(v) if hasattr(v,"__len__") else v); print(json.dumps(v[:4] if isinstance(v,list) else v,ensure_ascii=False)[:2500])
        except Exception as e: print("not json",r.text[:600])
for u in ("/stat/FreeSIS.do?parentDivId=MSIS10000000000000&serviceId=STATSCU0100000060","/stat/FreeSIS.do?parentDivId=MSIS10000000000000&serviceId=STATSCU0100000070"):
    r=show(u,lambda:requests.get(B+u,headers=H,timeout=20))
    if r is not None: print(r.text[:500].replace("\n"," "))
for u in ("/stat/STATSCU0100000060.xml","/ui/STATSCU0100000060.xml","/meta/STATSCU0100000060BO.xml"):
    r=show(u,lambda:requests.get(B+u,headers=H,timeout=20))
from briefing import krx
from datetime import date
d=krx.index_daily("1001",date(2026,12,15),date(2026,12,28)); print(d.tail(4).to_string()); print(krx.index_daily("2001",date(2026,12,15),date(2026,12,28)).tail(2).to_string())
