"""공매도 잔고 상위 종목 (숏스퀴즈 찾기).

- 공매도 잔고는 거래소가 2거래일쯤 늦게 공개 → 잔고 기준일과 주가 기준일이 다름
- 잔고 비중   = 공매도 잔고 주식수 ÷ 상장 주식수
- 갚는 날수   = 잔고 비중 ÷ 최근 20일 평균 하루 회전율 (숏커버에 평소 거래량으로 며칠 걸리나)
- 거래대금 배수 = 마지막 날 거래대금 ÷ 그 전 20일 평균
- 주가 등락은 거래소 등락률을 이어 곱함 (액면분할 때 가격이 튀는 것 방지)
"""
import csv
import io
from datetime import date, datetime, timedelta, timezone

import pandas as pd
from pykrx import stock

from . import krx
from .config import ROOT

KST = timezone(timedelta(hours=9))
CACHE = ROOT / "cache" / "short"
MARKETS = ("KOSPI", "KOSDAQ")


def _cached(kind: str, d: date, load) -> pd.DataFrame:
    path = CACHE / f"{kind}-{krx.ymd(d)}.csv.gz"
    if path.exists():
        return pd.read_csv(path, dtype={"티커": str}).set_index("티커")
    df = load()
    if not df.empty:
        CACHE.mkdir(parents=True, exist_ok=True)
        df.reset_index().to_csv(path, index=False)
    return df


def _by_market(fn, d: date, cols: list[str]) -> pd.DataFrame:
    parts = []
    for m in MARKETS:
        df = krx.call(fn, krx.ymd(d), market=m)
        if df is None or df.empty:
            return pd.DataFrame()       # 한 시장이라도 없으면 아직 공개 전으로 봄
        df = df[cols].copy()
        df["시장"] = m
        parts.append(df)
    out = pd.concat(parts)
    out.index = out.index.astype(str).str.zfill(6)
    out.index.name = "티커"
    return out[~out.index.duplicated()]


def trades(d: date) -> pd.DataFrame:
    """하루치 전 종목: 종가, 거래량, 거래대금, 등락률, 시가총액."""
    df = _cached("trade", d, lambda: _by_market(stock.get_market_ohlcv, d,
                                               ["종가", "거래량", "거래대금", "등락률", "시가총액"]))
    if df.empty or (df["종가"] == 0).all():
        raise RuntimeError(f"{d} 시세가 비어 있습니다")
    return df


def balances(d: date) -> pd.DataFrame:
    """하루치 전 종목 공매도 잔고. 아직 공개 전이면 빈 표."""
    def load():
        df = _by_market(stock.get_shorting_balance_by_ticker, d, ["공매도잔고", "상장주식수"])
        return df if not df.empty and df["공매도잔고"].sum() > 0 else pd.DataFrame()
    return _cached("balance", d, load)


def _checks(r: dict, c: dict) -> dict:
    return {"cover": r["cover_days"] is not None and r["cover_days"] >= c.get("cover_days", 3),
            "price": r["chg_1d"] >= c.get("up_1d", 5) or r["chg_5d"] >= c.get("up_5d", 10),
            "value": r["value_x"] is not None and r["value_x"] >= c.get("value_x", 2)}


def collect_shorts(run_date: date, cfg: dict, log=print, now: datetime | None = None) -> dict:
    c = cfg.get("shorts", {})
    top, min_cap = c.get("top", 50), c.get("min_mcap_eok", 5000)
    now = now or datetime.now(KST)
    # 저녁 6시 이후면 오늘 장까지, 아니면 어제까지
    end = run_date if run_date < now.date() or now.hour >= 18 else run_date - timedelta(days=1)
    days = [d for d in krx.trading_days(end - timedelta(days=60), end) if d <= end][-21:]
    last = days[-1]
    log(f"  · 시세 {days[0]} ~ {last}")
    t = {d: trades(d) for d in days}

    # 잔고 최신 공개일 찾기
    bal_i = next((i for i in range(len(days) - 1, len(days) - 8, -1) if not balances(days[i]).empty), None)
    if bal_i is None:
        raise RuntimeError("최근 공매도 잔고를 받지 못했습니다")
    bal_day, bal_prev_day = days[bal_i], days[bal_i - 5]
    ratio = lambda b: b["공매도잔고"] / b["상장주식수"].where(b["상장주식수"] > 0) * 100  # noqa: E731
    now_b, now_r = balances(bal_day), ratio(balances(bal_day))
    prev = balances(bal_prev_day)
    prev_r = ratio(prev) if not prev.empty else pd.Series(dtype=float)
    log(f"  · 공매도 잔고 기준일 {bal_day} (비교 {bal_prev_day})")

    cur = t[last]
    names = krx.sector_members(last)
    cap = cur["시가총액"]
    # 업종 분류에 있는 종목만 (ETF 등 제외)
    uni = [x for x in now_r.dropna().index if x in names.index and x in cur.index
           and cur.at[x, "종가"] > 0 and cap[x] >= min_cap * 1e8 and now_r[x] > 0]
    if not uni:
        raise RuntimeError("조건에 맞는 종목이 없습니다")
    amount = now_b["공매도잔고"].loc[uni] * cur["종가"].loc[uni]
    rank_r = now_r.loc[uni].sort_values(ascending=False).index[:top].tolist()
    rank_a = amount.sort_values(ascending=False).index[:top].tolist()

    chg = pd.DataFrame({d: x["등락률"] for d, x in t.items()}).T.fillna(0)
    value = pd.DataFrame({d: x["거래대금"] for d, x in t.items()}).T
    # 하루 회전율(%) = 거래량 ÷ 상장주식수
    turn = pd.DataFrame({d: x["거래량"] / (x["시가총액"] / x["종가"].where(x["종가"] > 0)) * 100 for d, x in t.items()}).T
    cum = lambda x, n: round(float(((1 + chg[x].tail(n) / 100).prod() - 1) * 100), 2)  # noqa: E731

    rows = []
    for x in dict.fromkeys(rank_r + rank_a):
        avg_v, avg_t = value[x].iloc[:-1].mean(), turn[x].tail(20).mean()
        old = prev_r.get(x)
        r = {
            "code": x, "name": names.at[x, "종목명"], "market": cur.at[x, "시장"], "sector": names.at[x, "업종명"],
            "rank_ratio": rank_r.index(x) + 1 if x in rank_r else None,
            "rank_amount": rank_a.index(x) + 1 if x in rank_a else None,
            "ratio": round(float(now_r[x]), 2), "amount": int(amount[x]),
            "bal_chg_pct": round(float(now_r[x] / old - 1) * 100, 1) if old and old > 0 else None,
            "cover_days": round(float(now_r[x] / avg_t), 1) if avg_t and avg_t > 0 else None,
            "value": int(value[x].iloc[-1]), "value_avg": int(avg_v) if pd.notna(avg_v) else None,
            "value_x": round(float(value[x].iloc[-1] / avg_v), 1) if avg_v and avg_v > 0 else None,
            "close": int(cur.at[x, "종가"]), "mcap": int(cap[x]),
            "chg_1d": cum(x, 1), "chg_5d": cum(x, 5), "chg_20d": cum(x, 20),
        }
        r["checks"] = _checks(r, c)
        n = sum(r["checks"].values())
        enough = r["ratio"] >= c.get("min_ratio", 2)      # 비중이 너무 작으면 공매도가 주가를 움직였다고 보기 어려움
        r["state"] = "" if not enough else "squeeze" if n == 3 else "watch" if n == 2 and r["checks"]["cover"] else ""
        r["covering"] = r["bal_chg_pct"] is not None and r["bal_chg_pct"] <= -c.get("covering_pct", 10)
        rows.append(r)
    log(f"  · 시총 {min_cap:,}억 이상 {len(uni)}종목 → 비중·금액 상위 {top} · 스퀴즈 조짐 {sum(r['state'] == 'squeeze' for r in rows)}")
    return {"as_of": last.isoformat(), "balance_date": bal_day.isoformat(), "balance_prev_date": bal_prev_day.isoformat(),
            "generated_at": datetime.now(KST).isoformat(timespec="minutes"), "universe": len(uni), "top": top,
            "min_mcap_eok": min_cap, "rule": {"min_ratio": c.get("min_ratio", 2), "cover_days": c.get("cover_days", 3), "up_1d": c.get("up_1d", 5),
                                              "up_5d": c.get("up_5d", 10), "value_x": c.get("value_x", 2),
                                              "covering_pct": c.get("covering_pct", 10)},
            "rows": rows}


def to_csv(s: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["비중 순위", "금액 순위", "종목코드", "종목명", "시장", "업종", "잔고비중%", "잔고금액(억)", "잔고 5거래일 변화%",
                "갚는 데 걸리는 날", "거래대금(억)", "평소 거래대금(억)", "거래대금 배수", "종가", "1일%", "5일%", "20일%", "시가총액(억)", "상태",
                f"(주가 {s['as_of']} / 잔고 {s['balance_date']} 기준)"])
    for r in s["rows"]:
        w.writerow([r["rank_ratio"], r["rank_amount"], r["code"], r["name"], r["market"], r["sector"], r["ratio"],
                    round(r["amount"] / 1e8), r["bal_chg_pct"], r["cover_days"], round(r["value"] / 1e8),
                    round(r["value_avg"] / 1e8) if r["value_avg"] is not None else "", r["value_x"], r["close"],
                    r["chg_1d"], r["chg_5d"], r["chg_20d"], round(r["mcap"] / 1e8),
                    {"squeeze": "스퀴즈 조짐", "watch": "지켜보기"}.get(r["state"], "")])
    return "\ufeff" + buf.getvalue()
