"""자사주 스크리닝 (OpenDART 공시 + KRX 기타법인 수급).

- 자기주식 취득결정(직접) / 신탁계약 체결결정 → 진행 중인 매입 목록
- 진행 정도 추정: 회사가 장내에서 직접 사면 거래소 통계상 '기타법인' 매수로 잡힘
  → 매입 기간 동안 그 종목의 기타법인 누적 순매수 ÷ 매입 예정 주식 수
  (다른 법인 매매도 섞이고, 신탁 매입은 증권사 쪽으로 잡힐 수 있어 '추정치')
- 결과보고서·신탁 해지 공시로 완료 여부 표시, 소각·처분 결정은 따로 목록
"""
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

KST = timezone(timedelta(hours=9))
API = "https://opendart.fss.or.kr/api/"
VIEW = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
MARKET = {"Y": "KOSPI", "K": "KOSDAQ"}


def dart(path: str, **params) -> dict:
    params["crtfc_key"] = os.environ["DART_API_KEY"].strip()
    for i in range(3):
        try:
            d = requests.get(API + path, params=params, timeout=30).json()
            if d.get("status") in ("000", "013"):   # 013 = 데이터 없음
                return d
            if d.get("status") == "020":
                raise RuntimeError("DART 하루 조회 한도 초과")
            raise RuntimeError(f"DART 오류 {d.get('status')}: {d.get('message')}")
        except requests.RequestException:
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"DART 접속 실패: {path}")


CACHE = Path(__file__).resolve().parent.parent / "cache" / "dart"


def _cached(name: str, fetch):
    """지난 공시는 바뀌지 않으므로 한 번 받은 결과를 cache/dart 에 보관."""
    path = CACHE / f"{name}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    data = fetch()
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def _list_range(s: date, e: date, ty: str) -> list[dict]:
    out, page = [], 1
    while True:
        d = dart("list.json", pblntf_detail_ty=ty, bgn_de=f"{s:%Y%m%d}", end_de=f"{e:%Y%m%d}",
                 page_no=page, page_count=100)
        out += d.get("list", [])
        if page >= int(d.get("total_page", 1) or 1):
            return out
        page += 1
        time.sleep(0.2)


def filings(start: date, end: date, ty: str, log) -> list[dict]:
    """전 시장 공시 목록. ty: 공시 상세유형 (B001 주요사항보고서, E001 자기주식 결과보고서,
    E002 신탁 보고서, I001 수시공시). 한 달 단위로 받고, 일주일 넘게 지난 달은 저장해 둔 것을 씀."""
    out, s = [], date(start.year, start.month, 1)
    while s <= end:
        nxt = date(s.year + (s.month == 12), s.month % 12 + 1, 1)
        e = min(nxt - timedelta(days=1), end)
        fetch = lambda s=s, e=e: _list_range(s, e, ty)  # noqa: E731
        rows = _cached(f"list_{ty}_{s:%Y%m}", fetch) if e < end - timedelta(days=7) else fetch()
        out += [r for r in rows if start <= _ymd(r["rcept_dt"]) <= end]
        s = nxt
    return out


def _ymd(t: str) -> date:
    return date(int(t[:4]), int(t[4:6]), int(t[6:8]))


def _date(txt: str) -> date | None:
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", txt or "")
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def _num(txt) -> float | None:
    t = re.sub(r"[^\d.]", "", str(txt or ""))
    return float(t) if t else None


def _kind(name: str) -> str | None:
    if "자기주식취득신탁계약해지" in name:
        return "trust_end"
    if "자기주식취득신탁계약체결" in name:
        return "trust"
    if "자기주식취득결정" in name:
        return "direct"
    if "자기주식처분결정" in name:
        return "dispose"
    if "주식소각결정" in name:
        return "cancel"
    if "자기주식취득결과보고서" in name or "신탁계약해지결과보고서" in name:
        return "done"
    return None


def collect_buybacks(run_date: date, cfg: dict, log=print) -> dict:
    bc = cfg.get("buyback", {})
    look = bc.get("lookback_days", 180)
    start, end = run_date - timedelta(days=look), run_date
    raw = []
    for ty in ("B001", "E001", "E002"):
        raw += filings(start, end, ty, log)
    # 소각결정은 거래소 수시공시(양이 많음)라 최근 기간만
    raw += filings(run_date - timedelta(days=bc.get("cancel_days", 60)), end, "I001", log)
    rows = []
    for f in raw:
        k = _kind(f["report_nm"])
        if k and f.get("stock_code") and "자회사" not in f["report_nm"]:
            rows.append({**f, "kind": k, "fixed": "정정" in f["report_nm"]})
    log(f"  · 자사주 관련 공시 {len(rows)}건 ({start}~{end})")

    # 취득결정·신탁체결: 회사별 상세 (정정 공시가 있으면 최신 것이 반영됨)
    targets = {}
    for f in sorted(rows, key=lambda f: f["rcept_no"]):
        if f["kind"] in ("direct", "trust"):
            targets[(f["corp_code"], f["kind"])] = f
    plans = []
    for (corp, kind), f in targets.items():
        api = "tsstkAqDecsn.json" if kind == "direct" else "tsstkAqTrctrCnsDecsn.json"
        # 공시 상세는 접수번호별로 저장 (같은 공시를 다시 받지 않음)
        try:
            items = _cached(f"{api.split('.')[0]}_{f['rcept_no']}", lambda: dart(
                api, corp_code=corp, bgn_de=f["rcept_dt"], end_de=f["rcept_dt"]).get("list", []))
        except RuntimeError as e:
            log(f"  ! {f['corp_name']} 상세 실패: {e}")
            continue
        for it in items:
            if kind == "direct":
                bgn, edd = _date(it.get("aqexpd_bgd")), _date(it.get("aqexpd_edd"))
                shares, amount = _num(it.get("aqpln_stk_ostk")), _num(it.get("aqpln_prc_ostk"))
                how, why = it.get("aq_mth", ""), it.get("aq_pp", "")
                limit = _num(it.get("d1_prodlm_ostk"))      # 공시에 적힌 1일 매수 주문수량 한도
            else:
                bgn, edd = _date(it.get("ctr_pd_bgd")), _date(it.get("ctr_pd_edd"))
                shares, amount, limit = None, _num(it.get("ctr_prc")), None
                how, why = f"신탁계약 ({it.get('ctr_cns_int', '')})", it.get("ctr_pp", "")
            if not bgn or not edd:
                continue
            plans.append({"corp_code": corp, "name": f["corp_name"], "code": f["stock_code"],
                          "market": MARKET.get(f.get("corp_cls"), "기타"), "kind": kind,
                          "rcept_no": it.get("rcept_no", f["rcept_no"]),
                          "decided": f"{f['rcept_dt'][:4]}-{f['rcept_dt'][4:6]}-{f['rcept_dt'][6:]}",
                          "start": bgn.isoformat(), "end": edd.isoformat(),
                          "shares": shares, "amount": amount, "day_limit": limit, "how": how.strip(), "why": why.strip()})
    # 같은 공시가 정정으로 여러 번 오면 접수번호 기준 최신 하나만
    dedup = {}
    for p in sorted(plans, key=lambda p: p["rcept_no"]):
        dedup[(p["corp_code"], p["kind"], p["start"])] = p
    plans = list(dedup.values())

    # 완료·해지 표시
    for p in plans:
        late = [f for f in rows if f["corp_code"] == p["corp_code"] and f["kind"] in ("done", "trust_end")
                and f["rcept_dt"] >= p["decided"].replace("-", "")]
        if p["kind"] == "trust" and any(f["kind"] == "trust_end" for f in late):
            p["status"] = "해지"
        elif p["kind"] == "direct" and any(f["kind"] == "done" for f in late):
            p["status"] = "완료"
        elif date.fromisoformat(p["end"]) < run_date:
            p["status"] = "기간 종료"
        elif date.fromisoformat(p["start"]) > run_date:
            p["status"] = "시작 전"
        else:
            p["status"] = "진행 중"

    add_progress(plans, run_date, log, bc)
    for p in plans:   # 값을 못 구한 칸은 화면에 '–'로
        for k in ("cap_pct", "time_pct", "progress_pct", "other_corp_net", "price_chg", "shares_est", "pace"):
            p.setdefault(k, None)

    def simple(kind):
        out = []
        for f in sorted((f for f in rows if f["kind"] == kind and not f["fixed"]), key=lambda f: f["rcept_no"], reverse=True):
            out.append({"name": f["corp_name"], "code": f["stock_code"], "market": MARKET.get(f.get("corp_cls"), "기타"),
                        "date": f"{f['rcept_dt'][:4]}-{f['rcept_dt'][4:6]}-{f['rcept_dt'][6:]}",
                        "url": VIEW + f["rcept_no"]})
        return out[: bc.get("max_list", 40)]

    plans.sort(key=lambda p: ({"진행 중": 0, "시작 전": 1, "완료": 2, "기간 종료": 2, "해지": 3}[p["status"]],
                              -(p.get("cap_pct") or 0)))
    for p in plans:
        p["url"] = VIEW + p["rcept_no"]
    new_cut = (run_date - timedelta(days=14)).isoformat()
    return {
        "as_of": run_date.isoformat(), "lookback_days": look,
        "generated_at": datetime.now(KST).isoformat(timespec="minutes"),
        "plans": plans,
        "pace_rule": {**pace_rule(bc), "relief": bc.get("limit_relief") or None},
        "cancels": simple("cancel"), "disposals": simple("dispose"),
        "disposal_codes": sorted({f["stock_code"] for f in rows if f["kind"] == "dispose"}),
        "stats": {
            "active": sum(p["status"] == "진행 중" for p in plans),
            "active_amount": sum((p["amount"] or 0) for p in plans if p["status"] == "진행 중"),
            "new_2w": sum(p["decided"] >= new_cut for p in plans),
            "cancels_2w": sum(c["date"] >= new_cut for c in simple("cancel")),
        },
    }


def pace_rule(bc: dict) -> dict:
    return {"rush_x": bc.get("rush_x", 1.5), "light_x": bc.get("light_x", 0.5), "heavy_pct": bc.get("heavy_pct", 25),
            "big_pct": bc.get("big_pct", 10)}


def future_days(after: date, end: date, holidays) -> list[date]:
    """after 다음 날부터 end 까지의 거래일 (주말·휴장일 제외)."""
    off = {str(h) for h in holidays or []}
    n = (end - after).days
    days = [after + timedelta(days=i) for i in range(1, n + 1)]
    return [d for d in days if d.weekday() < 5 and d.isoformat() not in off]


def calc_pace(p: dict, last: date, days_done: int, price: float | None, avg_value: float | None, bc: dict,
              left: list[date] | None = None) -> dict | None:
    """남은 기간에 하루 얼마씩 사야 하는지. 예) 100억을 20일 → 하루 5억이 원래 속도,
    5일 남았는데 50억이 남았으면 하루 10억 = 2배 → '몰아서 사야 함'.

    직접 장내매수만 계산: 신탁은 기타법인 수급에 거의 안 잡히고, 공개매수·장외취득은 매일 사는 방식이 아님."""
    if p["kind"] != "direct" or p["status"] != "진행 중" or not p["shares"] or p.get("other_corp_net") is None:
        return None
    if re.search("공개매수|장외", p["how"]):
        return None
    if left is None:
        left = future_days(last, date.fromisoformat(p["end"]), bc.get("krx_holidays"))
    if not left or not days_done:
        return None
    price = price or (p["amount"] or 0) / p["shares"]      # 현재가가 없으면 공시 단가
    remain = max(p["shares"] - max(p["other_corp_net"], 0), 0)
    base, need = p["shares"] / (days_done + len(left)), remain / len(left)
    ratio = need / base
    r = pace_rule(bc)
    # 하루 매수 한도 (한시 완화 기간에 걸친 날이 하루라도 있으면 전량 주문이 가능하므로 막히지 않음)
    relief = bc.get("limit_relief") or {}
    free = any(str(relief.get("start", "9999")) <= d.isoformat() <= str(relief.get("end", "")) for d in left)
    limit = p.get("day_limit")
    value_pct = round(need * price / avg_value * 100, 1) if avg_value else None   # 하루 살 금액 ÷ 평소 하루 거래대금
    return {
        "as_of": last.isoformat(), "days_left": len(left), "days_total": days_done + len(left),
        "base_amt": round(base * price), "need_amt": round(need * price), "remain_amt": round(remain * price),
        "ratio": round(ratio, 2), "avg_value": round(avg_value) if avg_value else None, "value_pct": value_pct,
        "group": "rush" if ratio >= r["rush_x"] else "light" if ratio <= r["light_x"] else "normal",
        "full": remain == 0,
        "unseen": p["other_corp_net"] < p["shares"] * 0.01,          # 산 흔적이 거의 없음 → 추정이 틀렸을 수 있음
        "limited": bool(limit and not free and need > limit),        # 매일 한도까지 사도 다 못 채움
        "limit_amt": round(limit * price) if limit else None,
        "big": bool(value_pct and value_pct >= r["big_pct"]),
        "heavy": bool(value_pct and value_pct >= r["heavy_pct"]),
    }


def pick_rule(bc: dict) -> dict:
    return {"min_value_pct": 10, "min_done_pct": 5, "min_ratio": 0.8, "min_days_left": 5, "min_avg_value_eok": 5,
            "max_price_chg": 20, **(bc.get("pick") or {})}


def is_burn(p: dict) -> bool:
    why = p.get("why") or ""
    return "소각" in why and "소각하지" not in why


def pick_ok(p: dict, c: dict | None, price_chg: float | None, r: dict) -> bool:
    """'지금 매수 후보' 조건을 모두 통과하는지. 화면과 성적표(track.py)가 같은 함수를 씀."""
    if not c or c.get("value_pct") is None or c.get("done_pct") is None or price_chg is None:
        return False
    if not (is_burn(p) or re.search("주주|주가|주식가격", p.get("why") or "")):      # 임직원 보상만을 위한 매입은 제외
        return False
    return (c["value_pct"] >= r["min_value_pct"] and c["done_pct"] >= r["min_done_pct"] and c["ratio"] >= r["min_ratio"]
            and c["days_left"] >= r["min_days_left"] and c["avg_value"] >= r["min_avg_value_eok"] * 1e8
            and price_chg <= r["max_price_chg"] and not c["unseen"])


def mark_picks(b: dict, bc: dict) -> dict:
    """후보에 점수를 붙이고 목록 맨 위로 올림.

    점수(100) = 매입 비중 40 (평소 거래대금의 30%에서 만점) + 소각 목적 25 + 시총 대비 규모 20 (5%에서 만점)
              + 남은 기간 15 (20거래일에서 만점). 순서를 정하는 용도일 뿐, 수익률이 검증된 점수는 아님."""
    r = pick_rule(bc)
    selling = set(b.get("disposal_codes") or [d["code"] for d in b.get("disposals", [])])
    part = lambda v, full: min(max(v / full, 0), 1)  # noqa: E731
    for p in b["plans"]:
        p["pick"], c, chg = None, p.get("pace"), p.get("price_chg")
        if p.get("code") not in selling and pick_ok(p, c, chg, r):
            p["pick"] = {"burn": is_burn(p), "falling": chg <= -5,
                         "score": round(40 * part(c["value_pct"], 30) + 25 * is_burn(p) + 20 * part(p.get("cap_pct") or 0, 5)
                                        + 15 * part(c["days_left"], 20))}
    b["plans"].sort(key=lambda p: -(p["pick"]["score"] if p["pick"] else -1))   # 나머지는 원래 순서 유지
    b["pick_rule"] = r
    return b


def add_progress(plans: list[dict], run_date: date, log, bc: dict | None = None):
    """KRX 기타법인 순매수로 매입 진행 정도 추정 + 시총 대비 규모, 결정 후 주가 변화."""
    try:
        from pykrx import stock
        from .krx import call, ymd, trading_days
        last = trading_days(run_date - timedelta(days=14), run_date - timedelta(days=1))[-1]
        caps = pd.concat([call(stock.get_market_cap, ymd(last), market=m) for m in ("KOSPI", "KOSDAQ")])
    except Exception as e:  # noqa: BLE001
        log(f"  ! KRX 연결 실패 (진행률 추정 생략): {e}")
        return
    n_ok = 0
    for p in plans:
        if p["status"] in ("시작 전",):
            continue
        cap = caps.loc[p["code"]] if p["code"] in caps.index else None
        price = float(cap["종가"]) if cap is not None and cap["종가"] else None
        if cap is not None and p["amount"]:
            p["cap_pct"] = round(p["amount"] / float(cap["시가총액"]) * 100, 2)
        if p["shares"] is None and p["amount"] and price:
            p["shares_est"] = int(p["amount"] / price)   # 신탁: 계약금액 ÷ 현재가
        s, e = date.fromisoformat(p["start"]), min(date.fromisoformat(p["end"]), last)
        total = (date.fromisoformat(p["end"]) - s).days or 1
        p["time_pct"] = round(min(max((min(run_date, date.fromisoformat(p["end"])) - s).days / total, 0), 1) * 100)
        if e < s:
            continue
        try:
            vol = call(stock.get_market_trading_volume_by_date, ymd(s), ymd(e), p["code"])
            px = call(stock.get_market_ohlcv, ymd(min(s - timedelta(days=7), last - timedelta(days=40))), ymd(e), p["code"])
        except Exception as ex:  # noqa: BLE001
            log(f"  · {p['name']} 수급 조회 실패: {ex}")
            continue
        if vol.empty or "기타법인" not in vol.columns:
            continue
        cum = vol["기타법인"].cumsum()
        planned = p["shares"] or p.get("shares_est")
        p["other_corp_net"] = int(cum.iloc[-1])
        p["other_corp_curve"] = [int(v) for v in cum.tolist()]
        if planned:
            p["progress_pct"] = round(max(cum.iloc[-1], 0) / planned * 100, 1)
        if not px.empty:
            before = px[px.index < pd.Timestamp(s)]["종가"]
            base = float(before.iloc[-1]) if len(before) else float(px["종가"].iloc[0])
            p["price_chg"] = round((float(px["종가"].iloc[-1]) / base - 1) * 100, 2)
        has_vol = "거래량" in px.columns and not px.empty
        avg_value = float((px["종가"] * px["거래량"]).tail(20).mean()) if has_vol else None   # 거래대금 ≈ 종가 × 거래량
        p["pace"] = calc_pace(p, last, len(vol), price, avg_value, bc or {})
        traded = float(px[px.index >= pd.Timestamp(s)]["거래량"].sum()) if has_vol else 0
        if p["pace"] and traded:   # 매입 시작 후 전체 거래 중 회사가 사 간 비중(추정)
            p["pace"]["done_pct"] = round(max(p["other_corp_net"], 0) / traded * 100, 1)
        n_ok += 1
    log(f"  · 기타법인 수급으로 진행률 추정 {n_ok}건")
