"""프록시 매매 시트: 미국 테마 → 다음 날 한국 관련 테마.

- 미국 쪽은 후보 종목 중 시가총액 상위 3개(us_top)만 사용
- 테마 수익률 = 바스켓 종목들의 하루 등락률 평균 (동일 비중)
- 짝짓기: 미국 거래일 d 의 테마 등락 ↔ d 다음에 열린 한국 거래일의 테마 등락
  (한국이 쉬는 동안 미국이 여러 날 열렸으면 그동안의 등락을 합쳐서 한 번으로 셈)
- 신뢰도: 최근 N 거래일 동안
    · 선행 상관 = 미국 테마와 다음 한국 거래일 테마 등락의 상관계수
    · 고유 상관 = 미국은 S&P500, 한국은 KOSPI 영향을 회귀로 뺀 나머지끼리의 상관
    · 적중률 = 미국 테마가 ±신호값 이상 움직인 날, 한국 테마가 같은 방향으로 움직인 비율
- 신호 다음 날 한국 반응 = 시가 갭(전일 종가→시가) + 장중(시가→종가). 하락 신호는 부호를 뒤집어 합산.
"""
import csv
import io
import json
import re
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone

from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml
import yfinance as yf

from .config import ROOT
from .yahoo import fill_days

KST = timezone(timedelta(hours=9))
NY = ZoneInfo("America/New_York")
US_IDX, KR_IDX = "^GSPC", "^KS11"
MCAP_CACHE = ROOT / "cache" / "proxy_mcap.json"


def _prices(tickers: list[str], start: date, end: date, log) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(종가, 시가) 표."""
    df = yf.download(sorted(set(tickers)), start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                     interval="1d", auto_adjust=True, group_by="column", threads=True, progress=False)
    if df.empty:
        raise RuntimeError("시세를 받지 못했습니다")
    df.index = pd.to_datetime(df.index).date
    close, open_ = df["Close"].dropna(how="all"), df["Open"]
    missing = [t for t in set(tickers) if t not in close.columns or close[t].dropna().empty]
    if missing:
        log(f"  · 시세 없는 종목(코드 확인 필요): {', '.join(sorted(missing))}")
    return close, open_.reindex(close.index).where(lambda x: x > 0)


def last_closed(run_date: date, now: datetime | None = None) -> tuple[date, date]:
    """(미국, 한국) 장이 이미 끝난 마지막 날짜. 장중의 덜 끝난 가격을 종가로 쓰지 않기 위함.

    과거 날짜로 실행하면(run_date < 오늘) 그 전날까지. 주말·휴일은 시세 표에 없으니 따로 빼지 않음.
    """
    now = now or datetime.now(KST)
    before = run_date - timedelta(days=1)
    if run_date < now.astimezone(KST).date():
        return before, before
    ny, kr = now.astimezone(NY), now.astimezone(KST)
    us_end = ny.date() if (ny.hour, ny.minute) >= (16, 5) else ny.date() - timedelta(days=1)
    kr_end = kr.date() if (kr.hour, kr.minute) >= (15, 45) else kr.date() - timedelta(days=1)
    return us_end, kr_end


def _missing_last_day(close: pd.DataFrame, idx: str) -> date | None:
    """지수는 있는데 개별 종목 가격이 대부분 빈 마지막 날이 있으면 그 날짜."""
    if idx not in close.columns or close[idx].dropna().empty:
        raise RuntimeError(f"{idx} 시세를 받지 못했습니다")
    end = close[idx].last_valid_index()
    prev = [d for d in close.index if d < end][-5:]
    usual = close.loc[prev].notna().sum(axis=1).median()
    return end if close.loc[end].notna().sum() < usual * 0.8 else None


def _full_prices(tickers, idx, start, end, log, tries=3, wait=30):
    """_prices + 야후가 마지막 날을 빈칸으로 주면 다시 받아 채움. (종가, 시가, 끝내 빈 날짜)"""
    close, open_ = _prices(tickers, start, end, log)
    for n in range(tries):
        bad = _missing_last_day(close, idx)
        if not bad:
            return close, open_, None
        log(f"  ! {bad} 가격이 대부분 비어 있음 ({idx}) → 다시 받기 {n + 1}/{tries}")
        if n:
            time.sleep(wait)
        c2, o2 = _prices(tickers, bad - timedelta(days=7), end, lambda *_: None)
        close, open_ = close.combine_first(c2), open_.combine_first(o2)
    return close, open_, _missing_last_day(close, idx)


def fill_from_krx(close: pd.DataFrame, open_: pd.DataFrame, kr_end: date, log) -> tuple[pd.DataFrame, pd.DataFrame]:
    """야후가 빠뜨린 최근 한국 거래일을 거래소(KRX) 시세로 채움.

    야후는 새벽에 직전 한국 거래일을 지수까지 통째로 비워 보내는 일이 있어, 그냥 두면 하루 늦은 시트가 됨.
    종가는 '전 거래일 값 × (1 + 거래소 등락률)' 로 이어 붙임 (액면분할 등이 있어도 끊기지 않게).
    """
    try:
        from pykrx import stock
        from .krx import INDEX_CODE, call, index_daily, ymd
        idx = index_daily(INDEX_CODE["KOSPI"], kr_end - timedelta(days=14), kr_end)["종가"]
        days = [d for d in idx.index if d <= kr_end]
        close, open_ = close.copy(), open_.copy()
        tick = [t for t in close.columns if t != KR_IDX]
        for i, d in enumerate(days):
            row = close.loc[d] if d in close.index else pd.Series(np.nan, index=close.columns)
            # 상장폐지·거래정지로 원래 비는 종목이 있으니, 그 전날보다 확실히 많이 비었을 때만 채움
            before = close[close.index < d]
            usual = before[tick].notna().sum(axis=1).tail(5).median() if len(before) else 0
            if i == 0 or (pd.notna(row.get(KR_IDX)) and row[tick].notna().sum() >= usual * 0.8):
                continue
            q = pd.concat([call(stock.get_market_ohlcv, ymd(d), market=m) for m in ("KOSPI", "KOSDAQ")])
            q.index = q.index.astype(str).str.zfill(6)
            if (q["종가"] == 0).all():
                raise RuntimeError(f"{d} 거래소 시세가 비어 있음")
            if d not in close.index:
                close.loc[d], open_.loc[d] = np.nan, np.nan
                close, open_ = close.sort_index(), open_.sort_index()
            if pd.isna(close.loc[d, KR_IDX]):
                close.loc[d, KR_IDX] = float(idx[d])
            prev, n = days[i - 1], 0
            for t in tick:
                code = t.split(".")[0]
                if pd.notna(close.loc[d, t]) or code not in q.index or prev not in close.index or pd.isna(close.loc[prev, t]):
                    continue
                r = q.loc[code]
                if not r["종가"]:
                    continue
                close.loc[d, t] = close.loc[prev, t] * (1 + float(r["등락률"]) / 100)
                if r["시가"]:
                    open_.loc[d, t] = close.loc[d, t] * float(r["시가"]) / float(r["종가"])
                n += 1
            log(f"  · 야후에 없는 한국 {d} 시세를 거래소 자료로 채움 ({n}종목)")
        last = close[KR_IDX].last_valid_index()
        if days and last < days[-1]:
            log(f"  ! 한국 시세가 {last} 까지만 있음 (거래소 최신 {days[-1]})")
        return close, open_
    except Exception as e:  # noqa: BLE001
        log(f"  ! 거래소 시세로 확인·보충 실패, 야후 자료만 사용: {e}")
        return close, open_


def market_caps(tickers, log) -> dict[str, float]:
    """미국 종목 시가총액(달러). 7일간 보관. 새로 못 받으면 예전 값을 사용."""
    cache = json.loads(MCAP_CACHE.read_text()) if MCAP_CACHE.exists() else {}
    today, failed = date.today(), []
    for t in sorted(set(tickers)):
        if t in cache and (today - date.fromisoformat(cache[t]["ts"])).days < 7:
            continue
        try:
            cap = (yf.Ticker(t).info or {}).get("marketCap")
        except Exception:  # noqa: BLE001
            cap = None
        if cap:
            cache[t] = {"cap": cap, "ts": today.isoformat()}
        else:
            failed.append(t)
        time.sleep(0.2)
    if failed:
        log(f"  · 시가총액 못 받은 종목: {', '.join(failed)}")
    MCAP_CACHE.parent.mkdir(parents=True, exist_ok=True)
    MCAP_CACHE.write_text(json.dumps(cache))
    return {t: v["cap"] for t, v in cache.items()}


def pick_leaders(cands, caps: dict, live: set, top: int) -> list[str]:
    """지금 거래되는 후보 중 시가총액 큰 순으로 top 개. (시총을 모르면 맨 뒤, 적힌 순서 유지)"""
    return sorted((t for t in cands if t in live), key=lambda t: -(caps.get(t) or 0))[:top]


def _corr(a, b, need=20) -> float | None:
    x = pd.DataFrame({"a": list(a), "b": list(b)}).dropna()
    if len(x) < need or x["a"].std() == 0 or x["b"].std() == 0:
        return None
    return round(float(x["a"].corr(x["b"])), 2)


def _resid(y, x) -> pd.Series:
    """y 에서 시장(x) 영향을 뺀 나머지."""
    d = pd.DataFrame({"y": list(y), "x": list(x)})
    ok = d.dropna()
    if len(ok) < 20 or ok["x"].var() == 0:
        return pd.Series(np.nan, index=d.index)
    beta = ok["y"].cov(ok["x"]) / ok["x"].var()
    return d["y"] - ok["y"].mean() - beta * (d["x"] - ok["x"].mean())


def follow_score(corr, corr_own, hit_rate, hit_n, st: dict) -> int | None:
    """따라가기 점수(0~100) = 선행 상관 40 + 고유 상관 30 + 적중률 30. 신호 표본이 적으면 None."""
    if corr is None or corr_own is None or hit_rate is None or hit_n < st.get("min_signals", 10):
        return None
    part = lambda v, full: min(max(v / full, 0), 1)  # noqa: E731
    return round(40 * part(corr, 0.6) + 30 * part(corr_own, 0.4) + 30 * part(hit_rate - 50, 30))


def grade(score, st: dict) -> str:
    if score is None:
        return "표본 부족"
    return "잘 따라감" if score >= st.get("score_strong", 60) else "보통" if score >= st.get("score_mid", 40) else "약함"


def reaction(sig_rows: list[dict], min_n: int) -> dict | None:
    """신호 다음 날 한국 반응: 시가 갭과 장중을 나눠서 (신호 방향이 +)."""
    d = pd.DataFrame(sig_rows)
    if d.empty:
        return None
    d = d.dropna(subset=["gap", "intra", "kr"])
    n = len(d)
    if n < min_n:
        return None
    sgn = np.sign(d["us"])
    gap, intra, tot = d["gap"] * sgn, d["intra"] * sgn, d["kr"] * sgn
    se = intra.std() / n ** 0.5
    t = intra.mean() / se if se else 0
    # 우연일 수 있는 작은 차이는 '장중 방향 없음'으로 둠
    kind = "장중에도 이어짐" if t >= 1.65 else "장중 되돌림" if t <= -1.65 else "장중 방향 없음"
    return {"n": n, "total": round(float(tot.mean()), 2), "gap": round(float(gap.mean()), 2),
            "intra": round(float(intra.mean()), 2), "intra_win": round(float((intra > 0).mean() * 100)), "kind": kind}


def _basket(ret: pd.DataFrame, tickers) -> pd.Series:
    cols = [t for t in tickers if t in ret.columns]
    return ret[cols].mean(axis=1, skipna=True) if cols else pd.Series(dtype=float)


def kr_info(v) -> dict:
    """proxy_map.yaml 의 한국 종목 한 줄: "이름" 또는 {name, link, why}."""
    return {"link": "", "why": "", **v} if isinstance(v, dict) else {"name": v, "link": "", "why": ""}


def check_names(themes, log):
    """적어 둔 이름과 거래소에 등록된 이름이 다르면 알려줌 (종목 코드를 잘못 적는 실수 방지)."""
    try:
        from pykrx import stock
        want = {t.split(".")[0]: kr_info(v)["name"] for th in themes for t, v in th["kr"].items()}
        clean = lambda s: re.sub(r"[^0-9a-z가-힣]", "", s.lower())  # noqa: E731
        bad = []
        for code, name in want.items():
            real = stock.get_market_ticker_name(code)
            if not isinstance(real, str) or not real:
                bad.append(f"{code} {name}→이름 없음")
            elif clean(real) not in clean(name) and clean(name) not in clean(real):
                bad.append(f"{code} {name}→{real}")
        log(f"  · 종목 이름 확인 {len(want)}개" + (f", 다른 이름: {', '.join(bad)}" if bad else ", 모두 일치"))
    except Exception as e:  # noqa: BLE001
        log(f"  · 종목 이름 확인 건너뜀: {e}")


def collect_proxy(run_date: date, log=print) -> dict:
    conf = yaml.safe_load((ROOT / "proxy_map.yaml").read_text(encoding="utf-8"))
    st = conf.get("settings", {})
    sig, look = st.get("signal_pct", 2.0), st.get("lookback_days", 120)
    themes = conf.get("themes", [])
    check_names(themes, log)
    us_t = [t for th in themes for t in th["us"]]
    kr_t = [t for th in themes for t in th["kr"]]
    start = run_date - timedelta(days=int(look * 1.6) + 30)
    us_end, kr_end = last_closed(run_date)
    us, _ = _prices(us_t + [US_IDX], start, us_end, log)
    us = us[[d <= us_end for d in us.index]]
    # 빈 날이 끝내 안 채워지면 여기서 중단 (옛 신호를 오늘 신호처럼 보여주지 않도록 기존 시트 유지)
    us = fill_days({"Close": us}, us_end, log, US_IDX)["Close"]
    kr, kr_open, _ = _full_prices(kr_t + [KR_IDX], KR_IDX, start, kr_end, log)
    kr, kr_open = fill_from_krx(kr, kr_open, kr_end, log)
    us = us[[d <= us_end for d in us.index]]
    kr = kr[[d <= kr_end for d in kr.index]]
    # 최근 5거래일 안에 시세가 있는 종목만 (상장폐지·합병 종목 제외)
    live = {t for t in us.columns if t != US_IDX and us[t].tail(5).notna().any()}
    kr_live = {t for t in kr.columns if kr[t].tail(5).notna().any()}
    caps = market_caps(live, log)
    top = st.get("us_top", 3)
    us_ret, kr_ret = us.pct_change(fill_method=None) * 100, kr.pct_change(fill_method=None) * 100
    kr_open = kr_open.reindex(kr.index)
    gap_ret = (kr_open / kr.shift(1) - 1) * 100       # 전일 종가 → 시가
    intra_ret = (kr / kr_open - 1) * 100              # 시가 → 종가
    kr_days = list(kr[KR_IDX].dropna().index)
    kr_ret, gap_ret, intra_ret = (x.loc[kr_days] for x in (kr_ret, gap_ret, intra_ret))
    min_n, recent_n = st.get("min_signals", 10), st.get("recent_days", 40)

    def by_kr_day(series) -> dict:
        """미국 등락을 '그다음 한국 거래일'별로 묶어 합산: {한국일: (미국 마지막일, 등락)}"""
        res = {}
        for d, v in series.items():
            i = bisect_right(kr_days, d)
            if i < len(kr_days):
                prev = res.get(kr_days[i], (d, 0.0))[1]
                res[kr_days[i]] = (d, ((1 + prev / 100) * (1 + v / 100) - 1) * 100)
        return res

    us_mkt = by_kr_day(us_ret[US_IDX].dropna())

    out = []
    for th in themes:
        leaders = pick_leaders(th["us"], caps, live, top)
        kr_names = {t: kr_info(v) for t, v in th["kr"].items() if t in kr_live}
        u, k = _basket(us_ret, leaders).dropna(), _basket(kr_ret, kr_names).dropna()
        if u.empty or k.empty:
            log(f"  ! {th['name']}: 시세가 없어 제외")
            continue
        kg, ki = _basket(gap_ret, kr_names), _basket(intra_ret, kr_names)
        paired = by_kr_day(u)
        rows = [{"us_d": d, "us": v, "kr_d": n, "kr": k[n], "gap": kg.get(n), "intra": ki.get(n),
                 "us_m": us_mkt.get(n, (None, np.nan))[1], "kr_m": kr_ret[KR_IDX].get(n)}
                for n, (d, v) in sorted(paired.items()) if n in k.index][-look:]
        pr = pd.DataFrame(rows)
        if len(pr) < 20:
            log(f"  ! {th['name']}: 비교할 날이 부족해 제외")
            continue
        corr = _corr(pr["us"], pr["kr"])
        corr_own = _corr(_resid(pr["us"], pr["us_m"]), _resid(pr["kr"], pr["kr_m"]))
        corr_recent = _corr(pr["us"].tail(recent_n), pr["kr"].tail(recent_n))
        corr_before = _corr(pr["us"].iloc[:-recent_n], pr["kr"].iloc[:-recent_n])
        diff = corr_recent - corr_before if None not in (corr_recent, corr_before) else 0
        trend = "강해짐" if diff >= 0.2 else "약해짐" if diff <= -0.2 else ""
        sig_rows = [r for r in rows if abs(r["us"]) >= sig]
        hits = [(r["us"] > 0) == (r["kr"] > 0) for r in sig_rows]
        react = reaction(sig_rows, min_n)
        stocks = {}
        for t in kr_names:
            y = [kr_ret[t].get(n) for n in pr["kr_d"]]
            sh = [(r["us"] > 0) == (kr_ret[t].get(r["kr_d"]) > 0) for r in sig_rows if pd.notna(kr_ret[t].get(r["kr_d"]))]
            stocks[t] = {"corr": _corr(pr["us"], y, 40),
                         "hit": round(sum(sh) / len(sh) * 100) if len(sh) >= min_n else None}
        last_us_d = u.index[-1]
        us_1d, us_5d = float(u.iloc[-1]), float(((1 + u.tail(5) / 100).prod() - 1) * 100)
        signal = "강세 전이 기대" if us_1d >= sig else "약세 전이 주의" if us_1d <= -sig else ""
        if kr_days[-1] > last_us_d:      # 그 뒤로 한국장이 이미 열렸으면(미국 휴장 등) 지난 신호
            signal = ""
        # 최근 60일 누적 흐름 (미국·한국)
        def curve(s):
            s = s.tail(60)
            return [round(float(v), 2) for v in ((1 + s / 100).cumprod() - 1) * 100]

        members_us = [{"ticker": t, "chg": round(float(us_ret[t].dropna().iloc[-1]), 2),
                       "mcap_b": round(caps[t] / 1e9, 1) if caps.get(t) else None}
                      for t in leaders if t in us_ret.columns and not us_ret[t].dropna().empty]
        members_kr = [{"ticker": t, **n, "chg": round(float(kr_ret[t].dropna().iloc[-1]), 2), **stocks[t]}
                      for t, n in kr_names.items() if t in kr_ret.columns and not kr_ret[t].dropna().empty]
        hit_rate = round(sum(hits) / len(hits) * 100) if hits else None
        members_kr.sort(key=lambda m: -(m["corr"] if m["corr"] is not None else -9))
        score = follow_score(corr, corr_own, hit_rate, len(hits), st)
        out.append({
            "name": th["name"], "group": th.get("group", ""), "note": th.get("note", ""), "grade": grade(score, st), "score": score,
            "us_date": last_us_d.isoformat(), "kr_date": k.index[-1].isoformat(),
            "us_1d": round(us_1d, 2), "us_5d": round(us_5d, 2),
            "kr_1d": round(float(k.iloc[-1]), 2), "kr_5d": round(float(((1 + k.tail(5) / 100).prod() - 1) * 100), 2),
            "signal": signal, "corr": corr, "corr_own": corr_own,
            "corr_recent": corr_recent, "corr_before": corr_before, "trend": trend, "react": react,
            "hit_rate": hit_rate, "hit_n": len(hits),
            "us_curve": curve(u), "kr_curve": curve(k),
            "us_members": members_us, "kr_members": members_kr,
            "recent": [{"us_date": r["us_d"].isoformat(), "us": round(r["us"], 2), "kr_date": r["kr_d"].isoformat(),
                        "kr": round(float(r["kr"]), 2)} for r in sig_rows[-5:]][::-1],
        })
    out.sort(key=lambda r: (-(r["score"] if r["score"] is not None else -1), -abs(r["us_1d"])))
    log(f"  · 프록시 테마 {len(out)}개 (미국 {max(t["us_date"] for t in out)}, 한국 {kr_days[-1]} 까지)")
    return {"as_of": run_date.isoformat(), "signal_pct": sig, "lookback_days": look, "us_top": top,
            "score_strong": st.get("score_strong", 60), "score_mid": st.get("score_mid", 40), "recent_days": recent_n,
            "generated_at": datetime.now(KST).isoformat(timespec="minutes"), "themes": out}


def to_csv(p: dict) -> str:
    """엑셀·구글 시트에서 열 수 있는 표."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["분류", "테마", "따라가기 점수", "등급", "최근 추세", "미국 기준일", "미국 1일%", "미국 5일%", "신호",
                "선행상관", "고유상관(시장 제외)", "적중률%", "신호 횟수", "신호 다음날 한국 평균%", "그중 시가 갭%", "그중 장중%",
                "장중 성격", "한국 기준일", "한국 1일%", "한국 5일%", "미국 종목(시총 상위)", "한국 종목(잘 따라간 순, 상관)",
                "종목별 관계와 이유", "주의"])
    for r in p["themes"]:
        x = r["react"] or {}
        w.writerow([r["group"], r["name"], r["score"], r["grade"], r["trend"], r["us_date"], r["us_1d"], r["us_5d"], r["signal"],
                    r["corr"], r["corr_own"], r["hit_rate"], r["hit_n"], x.get("total"), x.get("gap"), x.get("intra"),
                    x.get("kind"), r["kr_date"], r["kr_1d"], r["kr_5d"],
                    " ".join(f"{m['ticker']}({m['chg']:+.1f})" for m in r["us_members"]),
                    " ".join(f"{m['name']}({m['corr'] if m['corr'] is not None else '-'})" for m in r["kr_members"]),
                    " / ".join(f"{m['name']}[{m.get('link', '')}] {m.get('why', '')}" for m in r["kr_members"]), r.get("note", "")])
    return "\ufeff" + buf.getvalue()   # 엑셀에서 한글이 깨지지 않게 BOM
