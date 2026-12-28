import json, time, requests, socket
B="https://freesis.kofia.or.kr"; S=requests.Session(); S.headers.update({"User-Agent":"Mozilla/5.0","Referer":B+"/"})
try: print({a[4][0] for a in socket.getaddrinfo("freesis.kofia.or.kr",443)})
except Exception as e: print(e)
def go(m,u,**k):
    t=time.time()
    for i in range(12):
        try:
            r=S.request(m,B+u,timeout=(5,30),**k); print("##",u,r.status_code,r.headers.get("content-type"),len(r.content),"try",i+1,round(time.time()-t,1),"s",flush=True); return r
        except requests.RequestException as e: err=type(e).__name__; time.sleep(1)
    print("##",u,"FAIL",err,flush=True)
r=go("GET","/robots.txt"); print(r.text[:300] if r is not None else "")
r=go("GET","/"); print(r.text[:1000] if r is not None else "")
for o in ("STATSCU0100000060BO","STATSCU0100000070BO"):
    r=go("POST","/meta/getMetaDataList.do",json={"dmSearch":{"tmpV40":"1000000","tmpV41":"1","tmpV1":"D","tmpV45":"20261201","tmpV46":"20261228","OBJ_NM":o}})
    if r is None: continue
    try:
        d=r.json()
        for k,v in d.items(): print(k,type(v).__name__,len(v) if hasattr(v,"__len__") else v); print(json.dumps(v[:3] if isinstance(v,list) else v,ensure_ascii=False)[:2500])
    except Exception: print("not json",r.text[:600])
