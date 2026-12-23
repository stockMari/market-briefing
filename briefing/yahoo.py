"""야후 시세의 빈 날 채우기 (미국 종목용).

야후는 가끔 최근 며칠 중 하루를 통째로 비워 보냄. 마지막 날뿐 아니라 '그 전날'만 비는 일도 있는데,
그러면 마지막 날 등락률까지 계산이 안 됨. → 빈 날을 찾아 (1) 일봉을 다시 받고 (2) 안 되면 1시간봉으로 채움.
"""
import time
from datetime import date, timedelta

import pandas as pd
import yfinance as yf
from pandas.tseries.holiday import (AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay, USMartinLutherKingJr,
                                    USMemorialDay, USPresidentsDay, USThanksgivingDay, nearest_workday, sunday_to_monday)



class NYSE(AbstractHolidayCalendar):
    """뉴욕증시 정기 휴장일 (갑자기 정해지는 특별 휴장은 알 수 없음)."""
    rules = [Holiday("New Year", month=1, day=1, observance=sunday_to_monday), USMartinLutherKingJr, USPresidentsDay,
             GoodFriday, USMemorialDay, Holiday("Juneteenth", month=6, day=19, observance=nearest_workday),
             Holiday("July 4", month=7, day=4, observance=nearest_workday), USLaborDay, USThanksgivingDay,
             Holiday("Christmas", month=12, day=25, observance=nearest_workday)]


def us_trading_days(start: date, end: date) -> list[date]:
    off = {d.date() for d in NYSE().holidays(pd.Timestamp(start) - pd.Timedelta(days=5), pd.Timestamp(end) + pd.Timedelta(days=5))}
    return [d.date() for d in pd.bdate_range(start, end) if d.date() not in off]


AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}


def _daily(tickers, start: date, end: date) -> dict[str, pd.DataFrame]:
    df = yf.download(sorted(tickers), start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                     interval="1d", auto_adjust=True, group_by="column", threads=True, progress=False)
    df.index = pd.to_datetime(df.index).date
    return {k: df[k] for k in AGG if k in df.columns.get_level_values(0)}


def _hourly(tickers, start: date, end: date) -> dict[str, pd.DataFrame]:
    """1시간봉(정규장)을 하루로 묶은 표. 시각은 뉴욕 기준."""
    df = yf.download(sorted(tickers), start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                     interval="60m", auto_adjust=True, prepost=False, group_by="column", threads=True, progress=False)
    if df.empty:
        return {}
    idx = pd.to_datetime(df.index)
    days = (idx.tz_convert("America/New_York") if idx.tz is not None else idx).date
    return {k: getattr(df[k].groupby(days), how)(**({"min_count": 1} if how == "sum" else {}))
            for k, how in AGG.items() if k in df.columns.get_level_values(0)}


def _merge(data: dict, fresh: dict) -> dict:
    return {k: (v.combine_first(fresh[k][[c for c in fresh[k].columns if c in v.columns]]).sort_index()
                if k in fresh else v) for k, v in data.items()}


def empty_days(close: pd.DataFrame, open_days, end: date, recent: int = 6) -> list[date]:
    """최근 거래일 중 가격이 평소의 80%도 안 들어온 날."""
    count = close.notna().sum(axis=1)
    usual = count[count.index <= end].tail(40).median()
    days = sorted(d for d in open_days if d <= end)[-recent:]
    return [d for d in days if count.get(d, 0) < usual * 0.8]


def fill_days(data: dict, end: date, log, idx: str = "^GSPC", chunk: int = 200, wait: int = 20) -> dict:
    """data = {'Close': 표, ...} (날짜 × 티커). 빈 날을 채워 돌려줌. 끝내 못 채우면 RuntimeError."""
    start = end - timedelta(days=10)
    # 실제로 장이 열린 날: 일봉에 나온 날 + 지수 일봉·1시간봉에 나온 날
    open_days = {d for d in data["Close"].index if start <= d <= end and data["Close"].loc[d].notna().any()}
    for get in (_daily, _hourly):
        try:
            open_days |= set(get([idx], start, end)["Close"].dropna(how="all").index)
        except Exception as e:  # noqa: BLE001
            log(f"  · 거래일 확인용 지수 조회 실패: {e}")
    # 어디에도 안 나오는 날이라도 정기 휴장일이 아니면 '빈 날'. (특별 휴장이 오래 걸림돌이 되지 않게 최근 이틀만)
    open_days |= set(us_trading_days(start, end)[-2:])
    bad = empty_days(data["Close"], open_days, end)
    for step, (name, get) in enumerate((("일봉", _daily), ("1시간봉", _hourly), ("일봉", _daily), ("1시간봉", _hourly))):
        if not bad:
            return data
        if step == 2:
            time.sleep(wait)
        log(f"  ! 야후에 {', '.join(map(str, bad))} 가격이 비어 있음 → {name}으로 다시 받기")
        close = data["Close"]
        need = [t for t in close.columns if close[t].reindex(bad).isna().any()]
        for i in range(0, len(need), chunk):
            try:
                fresh = get(need[i:i + chunk], bad[0] - timedelta(days=1), bad[-1])
                fresh = {k: v[[d in bad for d in v.index]] for k, v in fresh.items()}
                data = _merge(data, fresh)
            except Exception as e:  # noqa: BLE001
                log(f"    · {name} 받기 실패: {e}")
        bad = empty_days(data["Close"], open_days, end)
        if not bad:
            log("  · 빈 날을 모두 채움")
    if bad:
        raise RuntimeError(f"미국 {', '.join(map(str, bad))} 가격을 받지 못했습니다")
    return data


def reset_login():
    """야후 접속 열쇠(crumb)가 거부됐을 때 새로 받도록 비움."""
    try:
        from yfinance.data import YfData
        d = YfData()
        d._crumb = d._cookie = None
    except Exception:  # noqa: BLE001
        pass
