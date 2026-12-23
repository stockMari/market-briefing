"""스퀴즈 기준을 더 엄격하게 하면 나아지는지 확인. 시험할 기준은 결과를 보기 전에 아래처럼 정해 둠.

합격 기준(미리 정함): 10일 초과수익의 95% 범위가 0보다 크고, 공매도가 적은 급등주보다 낫고, 두 기간에서 모두 플러스.
"""
import json

import numpy as np
import pandas as pd

import squeeze_backtest as s

V = {  # ratio 잔고비중%, cover 갚는 날, up1/up5 상승률%, vx 거래대금 배수
    "0 현재 기준": dict(),
    "1 공매도 비중 5% 이상": dict(ratio=5),
    "2 갚는 데 7일 이상": dict(cover=7),
    "3 하루 +10% 또는 5일 +20%": dict(up1=10, up5=20),
    "4 거래대금 5배 이상": dict(vx=5),
    "5 모두 조금 엄격": dict(ratio=3, cover=5, up1=8, up5=15, vx=3),
    "6 모두 많이 엄격": dict(ratio=5, cover=7, up1=10, up5=20, vx=4),
    "7 현재 + 잔고 5일새 10% 감소": dict(covering=True),
    "8 현재 + 20일 신고가": dict(high=True),
}


def features(x, a, b):
    x = {k: v.loc[a:b] for k, v in x.items()}
    C, chg = x["종가"].where(x["종가"] > 0), x["등락률"].fillna(0) / 100
    idx = (1 + chg).cumprod()
    f = {"rat": x["ratio"].shift(s.LAG), "d1": chg * 100, "d5": (idx / idx.shift(5) - 1) * 100}
    turn = x["거래량"] / (x["시가총액"] / C) * 100
    f["cover"] = f["rat"] / turn.rolling(20).mean().where(lambda v: v > 0)
    avg = x["거래대금"].shift(1).rolling(20).mean()
    f["vx"] = x["거래대금"] / avg.where(avg > 0)
    f["uni"] = (x["시가총액"] >= s.MIN_CAP) & (f["rat"] > 0) & C.notna()
    rk = lambda v: v.where(f["uni"]).rank(axis=1, ascending=False, method="first") <= s.TOP  # noqa: E731
    f["top"] = rk(f["rat"]) | rk(f["rat"] * x["시가총액"])
    f["dbal"] = (f["rat"] / f["rat"].shift(5) - 1) * 100
    f["high"] = idx >= idx.rolling(20).max() - 1e-12
    O = x["시가"].where(x["시가"] > 0)
    first = (C / O).shift(-1)
    f["gap"] = ((1 + chg.shift(-1)) / first - 1) * 100
    f["ok"] = first.notna()
    base = (O / C).shift(-1) * idx.shift(-1)
    fw = lambda c, fn: fn(np.stack([(x[c].where(x[c] > 0) / C * idx).shift(-k).to_numpy() for k in range(1, 11)]), axis=0)  # noqa: E731
    with np.errstate(all="ignore"):
        import warnings
        warnings.simplefilter("ignore")
        f["hi"], f["lo"] = [pd.DataFrame(fw(c, fn), C.index, C.columns) / base * 100 - 100 for c, fn in (("고가", np.nanmax), ("저가", np.nanmin))]
    for h in s.HOLD:
        r = (first * idx.shift(-h) / idx.shift(-1) - 1) * 100
        f[f"r{h}"], f[f"x{h}"] = r, r.sub(r.where(f["uni"]).mean(axis=1), axis=0)
    return f


def events(f, m, drop_limit=True):
    if drop_limit:                                       # 시가가 상한가 근처면 실제로 사기 어려움
        m = m & ~(f["gap"] >= 29)
    m = (m & f["ok"]).to_numpy()
    n, out = len(f["ok"]), []
    for j in np.flatnonzero(m[25:n - 20].any(axis=0)):
        last = -99
        for i in np.flatnonzero(m[:, j]):
            if 25 <= i < n - 20 and i - last > s.COOL:
                out.append((i, j)); last = i
    if not out:
        return pd.DataFrame(columns=["date", "code"])
    i, j = np.array(out).T
    e = pd.DataFrame({k: f[k].to_numpy()[i, j] for k in ("rat", "cover", "d1", "d5", "vx", "gap", "hi", "lo", *[f"{p}{h}" for p in "rx" for h in s.HOLD])})
    e["date"], e["code"] = f["ok"].index[i], f["ok"].columns[j]
    return e.sort_values(["date", "code"]).reset_index(drop=True)


def boot(e, c=None, k="x10", n=5000):
    """달 단위 재추출 95% 범위. c 를 주면 e-c 평균 차이."""
    mon = lambda d: d["date"].dt.to_period("M")  # noqa: E731
    months = sorted(set(mon(e)) | (set(mon(c)) if c is not None else set()))
    w = np.random.default_rng(0).multinomial(len(months), np.ones(len(months)) / len(months), n)
    def mean(d):
        g = d[k].groupby(mon(d)).agg(["sum", "count"]).reindex(months).fillna(0)
        with np.errstate(all="ignore"):
            return (w @ g["sum"].to_numpy()) / (w @ g["count"].to_numpy())
    v = mean(e) - (mean(c) if c is not None else 0)
    return [round(float(q), 2) for q in np.nanpercentile(v, [2.5, 97.5])]


def mask(f, v, short=True):
    r = {**s.RULE, **v}
    m = f["uni"] & ((f["d1"] >= r["up1"]) | (f["d5"] >= r["up5"])) & (f["vx"] >= r["vx"])
    if v.get("high"):
        m &= f["high"]
    if not short:
        return m & (f["rat"] < 1)
    m &= f["top"] & (f["rat"] >= r["ratio"]) & (f["cover"] >= r["cover"])
    return m & (f["dbal"] <= -10) if v.get("covering") else m


def run():
    x, res = s.load(), {}
    for p, (a, b) in s.PERIODS.items():
        if len(x["종가"].loc[a:b]) < 60:
            continue
        f = features(x, a, b)
        res[p] = {"days": len(f["ok"]), "check_n": len(events(f, mask(f, {}), False)), "v": {}}
        for name, v in V.items():
            e, c = events(f, mask(f, v)), events(f, mask(f, v, False))
            o = {"n": len(e), "stocks": e["code"].nunique(), "months": e["date"].dt.to_period("M").nunique() if len(e) else 0, "control_n": len(c)}
            if len(e) >= 5:
                o |= {"up15": round((e["hi"] >= 15).mean() * 100, 1), "dn15": round((e["lo"] <= -15).mean() * 100, 1),
                      "c_up15": round((c["hi"] >= 15).mean() * 100, 1), "c_dn15": round((c["lo"] <= -15).mean() * 100, 1)}
                for h in s.HOLD:
                    k = f"x{h}"
                    o[k] = {"mean": round(e[k].mean(), 2), "median": round(e[k].median(), 2), "beat": round((e[k] > 0).mean() * 100, 1),
                            "raw": round(e[f"r{h}"].mean(), 2), "no_top3": round(e[k].sort_values()[:-3].mean(), 2), "ci": boot(e, None, k),
                            "control": round(c[k].mean(), 2), "diff": round(e[k].mean() - c[k].mean(), 2), "diff_ci": boot(e, c, k)}
            if len(e) and len(e) <= 60:
                o["events"] = [[str(r.date.date()), r.code, *[round(float(getattr(r, k)), 1) for k in ("rat", "cover", "d1", "d5", "vx", "r5", "r10", "r20", "x10")]] for r in e.itertuples()]
            res[p]["v"][name] = o
    (s.OUT / "tight.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for p, o in res.items():
        print("==", p, o["days"], "일 · 확인용 건수", o["check_n"])
        for k, v in o["v"].items():
            print(k, {a: b for a, b in v.items() if a != "events"})


if __name__ == "__main__":
    run()
