import requests
def go(u,**k):
    try:
        r=requests.get(u,timeout=(8,20),headers={"User-Agent":"Mozilla/5.0"},**k); print("##",u,r.status_code,r.headers.get("content-type"),len(r.content)); return r.text
    except Exception as e: print("##",u,type(e).__name__,str(e)[:150]); return ""
B="https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService"
for op in ("getSecuritiesMarketTotalCapitalInfo","getGrantingOfCreditBalanceInfo","getNoSuchOperationXYZ"):
    print(go(f"{B}/{op}",params={"serviceKey":"TEST","resultType":"json","numOfRows":3})[:400])
import re
for i in ("15094809",):
    t=go(f"https://www.data.go.kr/data/{i}/openapi.do"); t2=re.sub(r"<script.*?</script>|<style.*?</style>","",t,flags=re.S); t2=re.sub(r"<[^>]+>"," ",t2); t2=re.sub(r"\s+"," ",t2); print(t2[:3500])
    for m in re.findall(r"(?:get[A-Z]\w+Info)",t): print(m,end=" ")
    j=t.find("swaggerJson"); print("\nSWAGGER",t[j:j+15000] if j>0 else "none")
