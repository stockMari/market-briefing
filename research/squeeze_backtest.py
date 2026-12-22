"""숏스퀴즈 표시 기준이 과거에 맞았는지 확인 (한 번만 돌리는 연구용).

  python research/squeeze_backtest.py fetch 2025-04-01 2026-12-22   시세·잔고 받기 (cache/bt)
  python research/squeeze_backtest.py run                            계산 → research/result.json

- 판단 시점: t일 장 마감 뒤. 공매도 잔고는 t-2 거래일 것 (공개 지연 반영)
- 매수: 다음 거래일 시가. 시가가 0(거래정지)이면 제외. 수익은 1·5·10·20거래일째 종가
- 초과수익: 같은 기간 시총 5천억 이상 전 종목 평균을 뺀 값
"""
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
CACHE = Path(os.getenv("BT_CACHE", ROOT / "cache" / "bt"))
OUT = Path(os.getenv("BT_OUT", ROOT / "research"))
LAG, TOP, MIN_CAP, HOLD, COOL = 2, 50, 5e11, (1, 5, 10, 20), 10
RULE = dict(ratio=2, cover=3, up1=5, up5=10, vx=2)          # 시트의 현재 기준 그대로
PERIODS = {"A 재개 이후": ("2025-03-31", "2026-12-31"), "B 예전(일부 종목만 허용)": ("2021-05-03", "2023-11-03")}


def fetch(start: date, end: date):
    from briefing import krx, shorts
    from pykrx import stock
    (CACHE / "x").parent.mkdir(parents=True, exist_ok=True)
    days = krx.trading_days(start, end)
    print(len(days), "거래일", flush=True)
    for i, d in enumerate(days):
        for kind, fn, cols in (("t", stock.get_market_ohlcv, ["시가", "고가", "저가", "종가", "거래량", "거래대금", "등락률", "시가총액"]),
                               ("b", stock.get_shorting_balance_by_ticker, ["공매도잔고", "상장주식수"])):
            p = CACHE / f"{kind}-{krx.ymd(d)}.csv.gz"
            if p.exists():
                continue
            df = shorts._by_market(fn, d, cols)
            if df.empty:
                print("비어 있음", kind, d, flush=True)
                continue
            df.reset_index().to_csv(p, index=False)
        if i % 50 == 0:
            print(i, d, flush=True)


def load():
    T, B = {}, {}
    for p in sorted(CACHE.glob("t-*.csv.gz")):
        T[pd.Timestamp(p.name[2:10])] = pd.read_csv(p, dtype={"티커": str}).set_index("티커")
    for p in sorted(CACHE.glob("b-*.csv.gz")):
        b = pd.read_csv(p, dtype={"티커": str}).set_index("티커")
        B[pd.Timestamp(p.name[2:10])] = b["공매도잔고"] / b["상장주식수"].where(b["상장주식수"] > 0) * 100
    w = lambda c: pd.DataFrame({d: x[c] for d, x in T.items()}).T.sort_index().astype(float)  # noqa: E731
    x = {c: w(c) for c in ("시가", "고가", "저가", "종가", "거래량", "거래대금", "등락률", "시가총액")}
    x["ratio"] = pd.DataFrame(B).T.reindex(index=x["종가"].index, columns=x["종가"].columns)
    return x


def segment(x, a, b):
    """한 기간의 신호와 이후 수익률 표를 만듦."""
    x = {k: v.loc[a:b] for k, v in x.items()}
    C, chg = x["종가"].where(x["종가"] > 0), x["등락률"].fillna(0) / 100
    idx = (1 + chg).cumprod()                                      # 액면분할에 안 튀는 누적 지수
    rat = x["ratio"].shift(LAG)
    turn = x["거래량"] / (x["시가총액"] / C) * 100
    cover = rat / turn.rolling(20).mean().where(lambda v: v > 0)
    avg = x["거래대금"].shift(1).rolling(20).mean()
    vx = x["거래대금"] / avg.where(avg > 0)
    d1, d5 = chg * 100, (idx / idx.shift(5) - 1) * 100
    uni = (x["시가총액"] >= MIN_CAP) & (rat > 0) & C.notna()
    amt = rat * x["시가총액"]
    rk = lambda v: v.where(uni).rank(axis=1, ascending=False, method="first") <= TOP  # noqa: E731
    top = rk(rat) | rk(amt)
    c1, c2, c3 = cover >= RULE["cover"], (d1 >= RULE["up1"]) | (d5 >= RULE["up5"]), vx >= RULE["vx"]
    enough = rat >= RULE["ratio"]
    G = {"스퀴즈 조짐": uni & top & enough & c1 & c2 & c3,
         "지켜보기": uni & top & enough & c1 & (c2 ^ c3),
         "비교: 똑같이 급등, 공매도 적음": uni & c2 & c3 & (rat < 1),
         "비교: 공매도만 많음(급등 없음)": uni & top & enough & c1 & ~c2 & ~c3}
    # 다음 날 시가 매수. 시가→종가는 같은 날 가격이라 분할 영향 없음
    O = x["시가"].where(x["시가"] > 0)
    first = (C / O).shift(-1)
    ret = {h: (first * idx.shift(-h) / idx.shift(-1) - 1) * 100 for h in HOLD}
    base = (O / C).shift(-1) * idx.shift(-1)                       # 매수가를 누적 지수로 바꾼 값
    hi = pd.concat([(x["고가"].where(x["고가"] > 0) / C * idx).shift(-k).stack() for k in range(1, 11)], axis=1).max(axis=1).unstack()
    lo = pd.concat([(x["저가"].where(x["저가"] > 0) / C * idx).shift(-k).stack() for k in range(1, 11)], axis=1).min(axis=1).unstack()
    hi, lo = (hi.reindex_like(C) / base - 1) * 100, (lo.reindex_like(C) / base - 1) * 100
    mkt = {h: r.where(uni).mean(axis=1) for h, r in ret.items()}
    pos = {d: i for i, d in enumerate(C.index)}
    rows = []
    for g, m in G.items():
        last = {}
        for d, t in m.stack()[lambda s: s].index:
            i = pos[d]
            if i < 25 or i + 20 >= len(C.index) or (t in last and i - last[t] <= COOL) or pd.isna(first.at[d, t]):
                continue
            last[t] = i
            r = {"g": g, "date": d, "code": t, "ratio": rat.at[d, t], "cover": cover.at[d, t], "d1": d1.at[d, t], "d5": d5.at[d, t],
                 "vx": vx.at[d, t], "hi10": hi.at[d, t], "lo10": lo.at[d, t], "gap": (1 / first.at[d, t] * (1 + chg.shift(-1).at[d, t]) - 1) * 100}
            for h in HOLD:
                r[f"r{h}"], r[f"x{h}"] = ret[h].at[d, t], ret[h].at[d, t] - mkt[h].at[d]
            rows.append(r)
    return pd.DataFrame(rows), C.index


def boot(df, f, n=4000, seed=0):
    """같은 달에 몰린 신호는 서로 비슷하므로 '달' 단위로 다시 뽑아 95% 범위를 구함."""
    rng = np.random.default_rng(seed)
    parts = [p for _, p in df.groupby(df["date"].dt.to_period("M"))]
    v = []
    for _ in range(n):
        s = pd.concat([parts[i] for i in rng.integers(0, len(parts), len(parts))])
        v.append(f(s))
    return [round(float(q), 2) for q in np.nanpercentile(v, [2.5, 97.5])]


def run():
    x, res = load(), {}
    try:
        from briefing import krx
        names = krx.sector_members(max(x["종가"].index).date())["종목명"].to_dict()
    except Exception as e:  # noqa: BLE001
        print("이름 못 받음", e)
        names = {}
    for name, (a, b) in PERIODS.items():
        if len(x["종가"].loc[a:b]) < 60:
            continue
        ev, days = segment(x, a, b)
        out = {"days": len(days), "from": str(days[0].date()), "to": str(days[-1].date()), "groups": {}}
        for g, e in ev.groupby("g"):
            s = {"n": len(e), "stocks": e["code"].nunique(), "months": e["date"].dt.to_period("M").nunique(), "gap": round(e["gap"].mean(), 2),
                 "up15": round((e["hi10"] >= 15).mean() * 100, 1), "dn15": round((e["lo10"] <= -15).mean() * 100, 1)}
            for h in HOLD:
                s[f"d{h}"] = {"mean": round(e[f"r{h}"].mean(), 2), "median": round(e[f"r{h}"].median(), 2), "excess": round(e[f"x{h}"].mean(), 2),
                              "excess_median": round(e[f"x{h}"].median(), 2), "beat": round((e[f"x{h}"] > 0).mean() * 100, 1)}
            out["groups"][g] = s
        sq = "스퀴즈 조짐"
        for other in ("비교: 똑같이 급등, 공매도 적음", "비교: 공매도만 많음(급등 없음)"):
            two = ev[ev["g"].isin([sq, other])]
            if (two["g"] == sq).sum() < 5:
                continue
            out[f"차이 vs {other}"] = {k: {"diff": round(float(f(two)), 2), "ci": boot(two, f, 2000)} for k, f in {
                **{f"x{h}": (lambda s, h=h: s.loc[s["g"] == sq, f"x{h}"].mean() - s.loc[s["g"] != sq, f"x{h}"].mean()) for h in HOLD},
                "up15": lambda s: ((s.loc[s["g"] == sq, "hi10"] >= 15).mean() - (s.loc[s["g"] != sq, "hi10"] >= 15).mean()) * 100}.items()}
        e = ev[ev["g"] == sq]
        if len(e):
            out["스퀴즈 초과수익 범위"] = {f"x{h}": boot(e, lambda s, h=h: s[f"x{h}"].mean(), 2000) for h in HOLD}
            out["events"] = [{**{k: (round(float(v), 2) if isinstance(v, float) else v) for k, v in r.items() if k not in ("g", "date")},
                              "date": str(r["date"].date()), "name": names.get(r["code"], r["code"])} for r in e.sort_values("date").to_dict("records")]
        res[name] = out
    OUT.mkdir(exist_ok=True)
    (OUT / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({p: {k: v for k, v in o.items() if k != "events"} for p, o in res.items()}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    if sys.argv[1] == "fetch":
        fetch(date.fromisoformat(sys.argv[2]), date.fromisoformat(sys.argv[3]))
    else:
        run()
