"""프록시 매매 시트: 미국 테마 → 다음 날 한국 관련 테마.

- 테마 수익률 = 바스켓 종목들의 하루 등락률 평균 (동일 비중)
- 짝짓기: 미국 거래일 d 의 테마 등락 ↔ d 다음에 열린 한국 거래일의 테마 등락
- 신뢰도: 최근 N 거래일 동안
    · 선행 상관 = 미국 테마(d) 와 한국 테마(d 다음 날) 등락의 상관계수
    · 적중률 = 미국 테마가 ±신호값 이상 움직인 날, 한국 테마가 다음 날 같은 방향으로 움직인 비율
"""
import csv
import io
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import yaml
import yfinance as yf

from .config import ROOT

KST = timezone(timedelta(hours=9))


def _closes(tickers: list[str], start: date, end: date, log) -> pd.DataFrame:
    df = yf.download(sorted(set(tickers)), start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                     interval="1d", auto_adjust=True, group_by="column", threads=True, progress=False)
    if df.empty:
        return pd.DataFrame()
    c = df["Close"]
    if isinstance(c, pd.Series):
        c = c.to_frame(tickers[0])
    c.index = pd.to_datetime(c.index).date
    missing = [t for t in set(tickers) if t not in c.columns or c[t].dropna().empty]
    if missing:
        log(f"  · 시세 없는 종목(코드 확인 필요): {', '.join(sorted(missing))}")
    return c.dropna(how="all")


def _basket(ret: pd.DataFrame, tickers) -> pd.Series:
    cols = [t for t in tickers if t in ret.columns]
    return ret[cols].mean(axis=1, skipna=True) if cols else pd.Series(dtype=float)


def collect_proxy(run_date: date, log=print) -> dict:
    conf = yaml.safe_load((ROOT / "proxy_map.yaml").read_text(encoding="utf-8"))
    st = conf.get("settings", {})
    sig, look = st.get("signal_pct", 2.0), st.get("lookback_days", 120)
    themes = conf.get("themes", [])
    us_t = [t for th in themes for t in th["us"]]
    kr_t = [t for th in themes for t in th["kr"]]
    start = run_date - timedelta(days=int(look * 1.6) + 30)
    us = _closes(us_t, start, run_date - timedelta(days=1), log)
    kr = _closes(kr_t, start, run_date - timedelta(days=1), log)
    us = us[[d < run_date for d in us.index]]
    kr = kr[[d < run_date for d in kr.index]]
    us_ret, kr_ret = us.pct_change(fill_method=None) * 100, kr.pct_change(fill_method=None) * 100

    out = []
    for th in themes:
        u, k = _basket(us_ret, th["us"]).dropna(), _basket(kr_ret, th["kr"]).dropna()
        if u.empty or k.empty:
            continue
        # 미국 d → 그 다음 한국 거래일
        pairs = []
        for d, v in u.items():
            nxt = [x for x in k.index if x > d]
            if nxt:
                pairs.append((d, v, nxt[0], k[nxt[0]]))
        pairs = pairs[-look:]
        pu = pd.Series([p[1] for p in pairs])
        pk = pd.Series([p[3] for p in pairs])
        corr = round(float(pu.corr(pk)), 2) if len(pairs) > 10 else None
        hits = [(a > 0) == (b > 0) for _, a, _, b in pairs if abs(a) >= sig]
        last_us_d = u.index[-1]
        us_1d, us_5d = float(u.iloc[-1]), float(((1 + u.tail(5) / 100).prod() - 1) * 100)
        # 한국이 그 미국 움직임에 이미 반응했는지 (미국 마지막 날 이후 한국 거래일이 있으면)
        after = [x for x in k.index if x > last_us_d]
        kr_react = round(float(k[after[0]]), 2) if after else None
        signal = "강세 전이 기대" if us_1d >= sig else "약세 전이 주의" if us_1d <= -sig else ""
        # 최근 60일 누적 흐름 (미국·한국)
        def curve(s):
            s = s.tail(60)
            return [round(float(v), 2) for v in ((1 + s / 100).cumprod() - 1) * 100]

        members_us = [{"ticker": t, "chg": round(float(us_ret[t].dropna().iloc[-1]), 2)}
                      for t in th["us"] if t in us_ret.columns and not us_ret[t].dropna().empty]
        members_kr = [{"ticker": t, "name": n, "chg": round(float(kr_ret[t].dropna().iloc[-1]), 2)}
                      for t, n in th["kr"].items() if t in kr_ret.columns and not kr_ret[t].dropna().empty]
        out.append({
            "name": th["name"], "us_date": last_us_d.isoformat(), "kr_date": k.index[-1].isoformat(),
            "us_1d": round(us_1d, 2), "us_5d": round(us_5d, 2),
            "kr_1d": round(float(k.iloc[-1]), 2), "kr_5d": round(float(((1 + k.tail(5) / 100).prod() - 1) * 100), 2),
            "kr_react": kr_react, "signal": signal, "corr": corr,
            "hit_rate": round(sum(hits) / len(hits) * 100) if hits else None, "hit_n": len(hits),
            "us_curve": curve(u), "kr_curve": curve(k),
            "us_members": members_us, "kr_members": members_kr,
            "recent": [{"us_date": a.isoformat(), "us": round(b, 2), "kr_date": c.isoformat(), "kr": round(e, 2)}
                       for a, b, c, e in pairs[-5:]][::-1],
        })
    out.sort(key=lambda r: -abs(r["us_1d"]))
    log(f"  · 프록시 테마 {len(out)}개")
    return {"as_of": run_date.isoformat(), "signal_pct": sig, "lookback_days": look,
            "generated_at": datetime.now(KST).isoformat(timespec="minutes"), "themes": out}


def to_csv(p: dict) -> str:
    """엑셀·구글 시트에서 열 수 있는 표."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["테마", "미국 기준일", "미국 1일%", "미국 5일%", "신호", "한국 기준일", "한국 1일%", "한국 5일%",
                "선행상관", "적중률%", "적중 표본수", "미국 종목", "한국 종목"])
    for r in p["themes"]:
        w.writerow([r["name"], r["us_date"], r["us_1d"], r["us_5d"], r["signal"], r["kr_date"], r["kr_1d"], r["kr_5d"],
                    r["corr"], r["hit_rate"], r["hit_n"],
                    " ".join(f"{m['ticker']}({m['chg']:+.1f})" for m in r["us_members"]),
                    " ".join(f"{m['name']}({m['chg']:+.1f})" for m in r["kr_members"])])
    return "\ufeff" + buf.getvalue()   # 엑셀에서 한글이 깨지지 않게 BOM
