"""자사주 '지금 매수 후보' 성적표: 같은 방식으로 매매했다면 벌었을까?

- 지난 1년 자기주식 취득결정(직접 장내매수)을 하루씩 되짚으며, '그날 장 마감까지 알 수 있던 자료'로만 후보 조건을 검사
- 매수: 처음 후보가 된 다음 거래일 시가 (한 매입 계획당 한 번)
- 매도: ① 매입 종료 예정일 2거래일 전 종가
        ② 그 전에 회사가 거의 다 샀거나(추정 95%) 결과보고서를 내면 그다음 거래일 시가
- 수익률은 세금·수수료를 뺀 값. 같은 기간의 시장 지수(코스피/코스닥)와 비교
"""
import json
import re
import statistics as stat
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from .buyback import (CACHE, KST, MARKET, VIEW, _cached, _date, _kind, _num, _ymd, calc_pace, dart, filings, future_days,
                      pick_ok, pick_rule)

TRACK_FILE = Path("data") / "buyback" / "track.json"
SERIES = CACHE.parent / "track"


def load_plans(run_date: date, days: int, log) -> tuple[list[dict], dict, dict]:
    """지난 days 일의 직접 취득 계획(처음 공시 기준), 회사별 결과보고서 날짜, 회사별 처분결정 날짜."""
    start = run_date - timedelta(days=days)
    raw = filings(start, run_date, "B001", log) + filings(start, run_date, "E001", log)
    done, sold, decs = {}, {}, []
    for f in sorted(raw, key=lambda f: f["rcept_no"]):
        k = _kind(f["report_nm"])
        if not k or not f.get("stock_code") or "자회사" in f["report_nm"]:
            continue
        if k == "done":
            done.setdefault(f["corp_code"], []).append(_ymd(f["rcept_dt"]))
        elif k == "dispose":
            sold.setdefault(f["corp_code"], []).append(_ymd(f["rcept_dt"]))
        elif k == "direct":
            decs.append(f)
    plans = {}
    for f in decs:
        try:
            items = _cached(f"tsstkAqDecsn_{f['rcept_no']}", lambda f=f: dart(
                "tsstkAqDecsn.json", corp_code=f["corp_code"], bgn_de=f["rcept_dt"], end_de=f["rcept_dt"]).get("list", []))
        except RuntimeError as e:
            log(f"  ! {f['corp_name']} 상세 실패: {e}")
            continue
        for it in items:
            bgn, edd = _date(it.get("aqexpd_bgd")), _date(it.get("aqexpd_edd"))
            shares = _num(it.get("aqpln_stk_ostk"))
            if not (bgn and edd and shares) or bgn < start:
                continue
            # 나중에 나온 정정 공시로 덮어쓰지 않음 (그때는 몰랐던 정보)
            plans.setdefault((f["corp_code"], bgn), {
                "corp_code": f["corp_code"], "name": f["corp_name"], "code": f["stock_code"],
                "market": MARKET.get(f.get("corp_cls"), "기타"), "kind": "direct", "status": "진행 중",
                "rcept_no": f["rcept_no"], "decided": _ymd(f["rcept_dt"]).isoformat(),
                "start": bgn.isoformat(), "end": edd.isoformat(), "shares": shares,
                "amount": _num(it.get("aqpln_prc_ostk")), "day_limit": None,
                "how": (it.get("aq_mth") or "").strip(), "why": (it.get("aq_pp") or "").strip()})
    return list(plans.values()), done, sold


def series(p: dict, last: date) -> pd.DataFrame | None:
    """날짜별 시가·종가·거래량·기타법인 순매수. 끝난 계획은 저장해 두고 다시 받지 않음."""
    from pykrx import stock
    from .krx import call, ymd
    path, end = SERIES / f"{p['rcept_no']}.json", date.fromisoformat(p["end"])
    if path.exists():
        df = pd.DataFrame(json.loads(path.read_text(encoding="utf-8")))
        df.index = [date.fromisoformat(d) for d in df.pop("d")]
        return df
    s, e = date.fromisoformat(p["start"]), min(end + timedelta(days=7), last)
    px = call(stock.get_market_ohlcv, ymd(s - timedelta(days=45)), ymd(e), p["code"])
    vol = call(stock.get_market_trading_volume_by_date, ymd(s), ymd(e), p["code"])
    if px.empty or vol.empty or "기타법인" not in vol.columns:
        return None
    df = pd.DataFrame({"open": px["시가"], "close": px["종가"], "vol": px["거래량"]}).astype(float)
    df["corp"] = vol["기타법인"].astype(float).reindex(df.index).fillna(0)
    df.index = pd.to_datetime(df.index).date
    if last > end + timedelta(days=7):
        SERIES.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"d": [d.isoformat() for d in df.index], **{c: df[c].tolist() for c in df}}), encoding="utf-8")
    return df


def simulate(p: dict, df: pd.DataFrame, last: date, done: list[date], sold: list[date], bc: dict) -> dict | None:
    """한 매입 계획을 하루씩 되짚어 매수·매도. 조건에 한 번도 안 들면 None."""
    r, t = pick_rule(bc), bc.get("track") or {}
    s, end = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
    decided = date.fromisoformat(p["decided"])
    days = [d for d in df.index if d <= last]
    # 매입 기간의 거래일 (아직 오지 않은 날은 달력으로 계산)
    plan_days = [d for d in days if s <= d <= end] + (future_days(last, end, bc.get("krx_holidays")) if last < end else [])
    before = df[df.index < s]["close"]
    if len(plan_days) < 6 or before.empty:
        return None
    base = float(before.iloc[-1])
    reported = min((d for d in done if d > decided), default=None)
    exit_day, exit_alt = plan_days[-1 - t.get("sell_before", 2)], plan_days[-2]
    cum = df["corp"].where([d >= s for d in df.index], 0).cumsum()
    traded = df["vol"].where([d >= s for d in df.index], 0).cumsum()
    value = (df["close"] * df["vol"]).rolling(20, min_periods=5).mean()

    signal = None
    for i, d in enumerate(plan_days):
        if d > last or (reported and d >= reported):
            break
        if d <= decided:       # 공시가 나온 날까지는 매매할 수 없음
            continue
        left = plan_days[i + 1:]
        if not left or not traded[d]:
            continue
        c = calc_pace({**p, "other_corp_net": cum[d]}, d, i + 1, float(df.at[d, "close"]), float(value[d]), bc, left=left)
        if not c:
            continue
        c["done_pct"] = round(max(cum[d], 0) / traded[d] * 100, 1)
        chg = (float(df.at[d, "close"]) / base - 1) * 100
        selling = any(d - timedelta(days=180) <= x <= d for x in sold)
        if not selling and pick_ok(p, c, chg, r):
            signal = d
            break
    if not signal:
        return None
    out = {"name": p["name"], "code": p["code"], "market": p["market"], "url": VIEW + p["rcept_no"],
           "signal": signal.isoformat(), "plan_end": p["end"], "sell_plan": exit_day.isoformat()}
    after = [d for d in days if d > signal]
    if not after:
        return {**out, "state": "매수 예정"}
    fill = lambda d: float(df.at[d, "open"] or df.at[d, "close"])  # noqa: E731  거래정지로 시가가 없으면 종가
    buy = after[0]
    out.update(buy_date=buy.isoformat(), buy=fill(buy))
    if buy >= exit_day:
        return None
    cost = t.get("cost_pct", 0.25)
    net = lambda px: round((px / out["buy"] - 1) * 100 - cost, 2)  # noqa: E731
    for d in after:
        prev = [x for x in days if x < d][-1]
        early = "결과보고서 제출" if reported and d > reported else \
            "거의 다 삼(추정)" if d > buy and cum[prev] >= p["shares"] * t.get("full_pct", 95) / 100 else None
        if early:
            return {**out, "state": "매도", "sell_date": d.isoformat(), "sell": fill(d), "at": "open", "reason": early,
                    "ret": net(fill(d)), "ret_alt": net(fill(d))}
        if d == exit_day:
            px = float(df.at[d, "close"])
            alt = float(df.at[exit_alt, "close"]) if exit_alt in df.index and exit_alt <= last else None
            return {**out, "state": "매도", "sell_date": d.isoformat(), "sell": px, "at": "close",
                    "reason": f"종료 {t.get('sell_before', 2)}일 전", "ret": net(px), "ret_alt": net(alt) if alt else None}
    px = float(df.at[days[-1], "close"])
    return {**out, "state": "보유 중", "sell_date": days[-1].isoformat(), "sell": px, "at": "close", "ret": net(px)}


def summary(tr: list[dict]) -> dict | None:
    """매매 묶음의 성적. bench = 같은 기간 지수, 종목당 같은 금액을 넣었다고 봄."""
    if not tr:
        return None
    ret, ex = [x["ret"] for x in tr], [x["ret"] - x["bench"] for x in tr if x.get("bench") is not None]
    top = sorted(ret)[:-1]
    return {"n": len(ret), "win": round(sum(v > 0 for v in ret) / len(ret) * 100), "avg": round(stat.mean(ret), 2),
            "median": round(stat.median(ret), 2), "best": max(ret), "worst": min(ret),
            "avg_wo_best": round(stat.mean(top), 2) if top else None,
            "bench": round(stat.mean(x["bench"] for x in tr if x.get("bench") is not None), 2) if ex else None,
            "excess": round(stat.mean(ex), 2) if ex else None,
            "beat": round(sum(v > 0 for v in ex) / len(ex) * 100) if ex else None,
            # 우연인지 보는 대략적인 잣대: 평균 초과수익 ÷ 표준오차
            "t": round(stat.mean(ex) / (stat.stdev(ex) / len(ex) ** 0.5), 1) if len(ex) > 2 and stat.stdev(ex) else None}


def collect_track(run_date: date, cfg: dict, log=print) -> dict:
    from pykrx import stock
    from .krx import INDEX_CODE, call, trading_days, ymd
    bc = cfg.get("buyback", {})
    look = (bc.get("track") or {}).get("days", 365)
    start = run_date - timedelta(days=look)
    last = trading_days(run_date - timedelta(days=14), run_date - timedelta(days=1))[-1]
    plans, done, sold = load_plans(run_date, look, log)
    plans = [p for p in plans if not re.search("공개매수|장외", p["how"]) and date.fromisoformat(p["start"]) <= last]
    index = {}
    for m, code in INDEX_CODE.items():
        x = call(stock.get_index_ohlcv, ymd(start), ymd(last), code)
        x.index = pd.to_datetime(x.index).date
        index[m] = x
    trades, tested, failed = [], 0, 0
    for p in plans:
        try:
            df = series(p, last)
        except Exception as e:  # noqa: BLE001
            failed += 1
            log(f"    · {p['name']} 시세 실패: {e}")
            continue
        if df is None or df.empty:
            failed += 1
            continue
        tested += 1
        tr = simulate(p, df, last, done.get(p["corp_code"], []), sold.get(p["corp_code"], []), bc)
        if not tr:
            continue
        ix = index.get(p["market"])
        if tr["state"] != "매수 예정" and ix is not None:
            b, e = date.fromisoformat(tr["buy_date"]), date.fromisoformat(tr["sell_date"])
            if b in ix.index and e in ix.index:
                tr["bench"] = round((float(ix.at[e, "시가" if tr["at"] == "open" else "종가"]) / float(ix.at[b, "시가"]) - 1) * 100, 2)
        trades.append(tr)
    closed = sorted((t for t in trades if t["state"] == "매도"), key=lambda t: t["sell_date"], reverse=True)
    opened = sorted((t for t in trades if t["state"] == "보유 중"), key=lambda t: t["sell_plan"])
    wait = [t for t in trades if t["state"] == "매수 예정"]
    alt = [{**t, "ret": t["ret_alt"]} for t in closed if t.get("ret_alt") is not None]
    log(f"  · 성적표: 매입 계획 {tested}건 검사(실패 {failed}) → 매도 끝 {len(closed)}, 보유 {len(opened)}, 매수 예정 {len(wait)}")
    return {"as_of": last.isoformat(), "since": start.isoformat(), "generated_at": datetime.now(KST).isoformat(timespec="minutes"),
            "tested": tested, "failed": failed, "rule": bc.get("track") or {}, "closed": closed, "open": opened, "wait": wait,
            "stats": summary(closed), "stats_open": summary(opened), "stats_alt": summary(alt)}
