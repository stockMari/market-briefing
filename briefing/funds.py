"""증시 자금 (투자자예탁금 · 신용융자 잔고).

출처: 공공데이터포털 "금융위원회_금융투자협회종합통계정보" (DATA_GO_KR_KEY 필요, 무료)
- 기준일 다음 영업일 오후 1시 이후 공개 → 아침 리포트에는 보통 2거래일 전 숫자가 들어감
- 신용비율(예탁금 대비) = 신용융자 전체 ÷ 투자자예탁금
- 시총 대비          = 시장별 신용융자 ÷ 그 시장 시가총액
"""
import json
import os
import time
from datetime import date, timedelta
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import urlopen

import pandas as pd

URL = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/"


def _call(op: str, start: date, end: date) -> list[dict]:
    # 인증키는 주소에 들어가므로, 오류 메시지에 주소가 찍히지 않게 직접 문장을 만듦 (실행 기록이 공개됨)
    key = unquote(os.environ["DATA_GO_KR_KEY"].strip())
    q = urlencode({"serviceKey": key, "resultType": "json", "numOfRows": 1000, "pageNo": 1,
                   "beginBasDt": f"{start:%Y%m%d}", "endBasDt": f"{end + timedelta(days=1):%Y%m%d}"})
    why = ""
    for i in range(4):
        try:
            with urlopen(URL + op + "?" + q, timeout=30) as r:
                body = r.read().decode("utf-8")
        except HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if "SERVICE_KEY" in body or "PERMISSION" in body or "NOT_REGISTERED" in body:
                raise RuntimeError("공공데이터포털이 인증키를 거절했습니다 (키가 다르거나 활용신청 전)") from None
            why = f"HTTP {e.code}"
        except OSError as e:
            why = type(e).__name__
        else:
            try:
                items = json.loads(body)["response"]["body"]["items"]
                rows = items.get("item") if isinstance(items, dict) else None
                rows = [rows] if isinstance(rows, dict) else rows or []
                if rows:
                    return rows
                why = "빈 응답"
            except (ValueError, KeyError, TypeError):
                why = "알 수 없는 응답"
        if i < 3:
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"공공데이터포털 조회 실패: {op} ({why})")


def _series(rows: list[dict], field: str) -> pd.Series:
    d = {date.fromisoformat(f"{r['basDt'][:4]}-{r['basDt'][4:6]}-{r['basDt'][6:8]}"): float(r[field])
         for r in rows if str(r.get(field) or "").strip()}
    return pd.Series(d).sort_index()


def build(cap: pd.DataFrame, dep: list[dict], cr: list[dict], end: date, weekly: bool) -> dict:
    df = pd.DataFrame({"deposit": _series(dep, "invrDpsgAmt"), "total": _series(cr, "crdTrFingWhl"),
                       "kospi": _series(cr, "crdTrFingScrs"), "kosdaq": _series(cr, "crdTrFingKosdaq")})
    df = df.loc[[d for d in df.index if d <= end]].dropna()
    df = df[(df > 0).all(axis=1)]
    if len(df) < 2:
        raise RuntimeError("예탁금·신용잔고 자료가 부족합니다")
    last = df.iloc[-1]
    # 단위(원)와 합계가 맞는지 확인: 다르면 틀린 숫자를 보여주지 않고 멈춤
    if not 5e12 < last["deposit"] < 1e15 or abs(last["kospi"] + last["kosdaq"] - last["total"]) > last["total"] * 0.01:
        raise RuntimeError("예탁금·신용잔고 숫자가 예상과 다릅니다 (단위나 합계 확인 필요)")
    df["ratio"] = df["total"] / df["deposit"] * 100
    cap = cap.reindex(df.index)
    df["kospi_cap"], df["kosdaq_cap"] = df["kospi"] / cap["KOSPI"] * 100, df["kosdaq"] / cap["KOSDAQ"] * 100
    at = df.index[-1]
    past = [d for d in df.index if d <= at - timedelta(days=7)] if weekly else list(df.index[:-1])
    base = past[-1] if past else df.index[0]
    num = lambda v, n=2: None if pd.isna(v) else round(float(v), n)  # noqa: E731

    def item(key, name, kind):
        s = df[key].dropna()
        k = 1e12 if kind == "won" else 1
        now, old = df.at[at, key], df.at[base, key]
        return {"key": key, "name": name, "kind": kind, "value": num(now / k), "change": num((now - old) / k, 3),
                "change_pct": num((now / old - 1) * 100) if kind == "won" else None,
                "low": num(s.min() / k), "high": num(s.max() / k), "spark": [num(v / k, 3) for v in s.tail(63)]}
    t = df.tail(125)
    return {
        "as_of": at.isoformat(), "base": base.isoformat(), "since": df.index[0].isoformat(),
        "items": [item("deposit", "투자자예탁금", "won"), item("ratio", "신용비율", "pct"),
                  item("kospi", "코스피 신용잔고", "won"), item("kosdaq", "코스닥 신용잔고", "won")],
        "total": item("total", "신용잔고 합계", "won"),
        "cap_ratio": {m: {"value": num(df.at[at, c], 3), "change": num(df.at[at, c] - df.at[base, c], 3)}
                      for m, c in (("KOSPI", "kospi_cap"), ("KOSDAQ", "kosdaq_cap"))},
        "trend": {"labels": [f"{d.month}/{d.day}" for d in t.index], "deposit": [num(v / 1e12) for v in t["deposit"]],
                  "KOSPI": [num(v / 1e12) for v in t["kospi"]], "KOSDAQ": [num(v / 1e12) for v in t["kosdaq"]]},
    }


def collect_funds(end: date, weekly: bool, log=print) -> dict | None:
    if not os.getenv("DATA_GO_KR_KEY", "").strip():
        log("  · 건너뜀 (DATA_GO_KR_KEY 없음)")
        return None
    from . import krx
    start = end - timedelta(days=370)
    dep = _call("getSecuritiesMarketTotalCapitalInfo", start, end)
    cr = _call("getGrantingOfCreditBalanceInfo", start, end)
    cap = pd.DataFrame({m: krx.index_daily(c, start, end)["상장시가총액"].astype(float) for m, c in krx.INDEX_CODE.items()})
    f = build(cap, dep, cr, end, weekly)
    log("  · {} 기준 ".format(f["as_of"]) + " · ".join(f"{i['name']} {i['value']}{'조' if i['kind'] == 'won' else '%'}" for i in f["items"]))
    return f
