"""마켓 브리핑 실행 파일.

사용법
  python run.py --mode weekly            이번 주 리포트 만들기
  python run.py --mode daily             오늘 리포트 만들기
  python run.py --mode weekly --sample   샘플 숫자로 디자인만 확인
  python run.py --mode weekly --date 2026-10-17   특정 날짜에 실행한 것처럼 만들기
  python run.py --rebuild                저장된 숫자로 페이지만 다시 만들기
"""
import json
import argparse
import time
from datetime import date, datetime, timedelta, timezone

from briefing.config import ROOT, load_config
from briefing.site import build_site, save_report

KST = timezone(timedelta(hours=9))


def main():
    ap = argparse.ArgumentParser(description="마켓 브리핑 만들기")
    ap.add_argument("--mode", choices=["daily", "weekly", "earnings", "buyback", "kr_earnings", "proxy", "shorts"])
    ap.add_argument("--date", help="실행일 (YYYY-MM-DD). 비우면 오늘")
    ap.add_argument("--sample", action="store_true", help="샘플 데이터로 만들기")
    ap.add_argument("--preview", help="미리보기용 HTML 저장 경로")
    ap.add_argument("--rebuild", action="store_true", help="데이터 수집 없이 페이지만 다시 만들기")
    args = ap.parse_args()
    if not args.rebuild and not args.mode:
        ap.error("--mode daily 또는 --mode weekly 를 지정해 주세요")

    cfg = load_config()
    run_date = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    site_dir = ROOT / cfg["site"]["output_dir"]

    if args.rebuild:
        pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
        print(f"[완료] 페이지 {len(pages)}개 다시 생성")
        return
    if args.mode == "earnings":
        update_earnings(run_date, cfg, site_dir)
        pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
        print(f"[완료] 실적 캘린더 · 페이지 {len(pages)}개 생성")
        return
    if args.mode == "proxy":
        update_proxy(run_date, site_dir, wait_new=not args.date)
        pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
        print(f"[완료] 프록시 시트 · 페이지 {len(pages)}개 생성")
        return
    if args.mode == "shorts":
        ok = update_shorts(run_date, cfg, site_dir)
        pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
        print(f"[완료] 공매도 시트 · 페이지 {len(pages)}개 생성")
        if not ok:
            raise SystemExit(1)
        return
    if args.mode == "kr_earnings":
        update_kr_earnings(run_date, cfg, site_dir)
        pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
        print(f"[완료] 국내 실적 · 페이지 {len(pages)}개 생성")
        return
    if args.mode == "buyback":
        update_buyback(run_date, cfg, site_dir)
        pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
        print(f"[완료] 자사주 스크리닝 · 페이지 {len(pages)}개 생성")
        return
    if args.sample:
        from briefing.sample import build_sample
        report = build_sample(args.mode, run_date, cfg)
    else:
        from briefing.collect import build_report
        report = build_report(args.mode, run_date, cfg)
        print("[7] 시장 요약 3줄")
        report["summary"], report["summary_source"] = make_summary(report, cfg)
        update_earnings(run_date, cfg, site_dir)
        update_proxy(run_date, site_dir)
        if args.mode == "daily":
            update_kr_earnings(run_date, cfg, site_dir)
            update_buyback(run_date, cfg, site_dir)
            update_shorts(run_date, cfg, site_dir)

    save_report(report, site_dir)
    pages = build_site(site_dir, preview_path=args.preview and ROOT / args.preview)
    print(f"[완료] {report['mode']} {report['label']} ({report['title']}) · 페이지 {len(pages)}개 생성")


def update_earnings(run_date, cfg: dict, site_dir):
    """실적 캘린더: 평일엔 이번 주, 주말엔 다음 주. 실패해도 리포트는 계속 만듦."""
    if not cfg.get("earnings_calendar", {}).get("enabled", True):
        return
    print("[8] 실적 캘린더")
    try:
        from briefing.earnings import build_week
        from briefing.site import save_earnings
        from briefing.yahoo import reset_login
        for left in (2, 1, 0):
            try:
                week = build_week(run_date, cfg)
                break
            except Exception as e:  # noqa: BLE001
                # 야후가 접속 열쇠를 거부하는 일이 있음 → 새로 받아 다시 시도
                if not left or not any(w in str(e) for w in ("Crumb", "Unauthorized")):
                    raise
                print("  · 야후 접속이 거부됨 → 잠시 뒤 다시 시도")
                reset_login()
                time.sleep(20)
        week["filters"]["logo_url"] = cfg["earnings_calendar"].get("logo_url", "")
        save_earnings(week, site_dir)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 실적 캘린더 실패: {e}")


def update_buyback(run_date, cfg: dict, site_dir):
    """자사주 스크리닝 (DART_API_KEY 필요). 실패해도 리포트는 계속 만듦."""
    import os
    if not cfg.get("buyback", {}).get("enabled", True) or not os.getenv("DART_API_KEY"):
        print("[9] 자사주 스크리닝 건너뜀 (DART_API_KEY 없음)")
        return
    print("[9] 자사주 스크리닝")
    try:
        from briefing.buyback import collect_buybacks
        from briefing.site import save_buyback
        save_buyback(collect_buybacks(run_date, cfg), site_dir)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 자사주 스크리닝 실패: {e}")
    try:
        from briefing.site import save_latest
        from briefing.track import TRACK_FILE, collect_track
        save_latest(collect_track(run_date, cfg), site_dir, TRACK_FILE)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 자사주 성적표 실패, 기존 성적표를 유지합니다: {e}")


def update_proxy(run_date, site_dir, wait_new=False):
    """프록시 매매 시트 (미국 테마 → 한국 테마). 실패해도 리포트는 계속 만듦."""
    print("[11] 프록시 시트")
    try:
        from briefing.proxy import collect_proxy, to_csv
        from briefing.site import PROXY_FILE, save_latest
        from briefing.proxy import last_closed
        last = lambda p: max((t["us_date"] for t in p["themes"]), default="")  # noqa: E731
        want = last_closed(run_date)[0]
        # 장 마감 직후에는 야후에 그날 종가가 몇 분 늦게 올라옴 → 3분 간격으로 최대 4번 더 확인 (미국 휴장일이면 그대로 진행)
        for left in range(4 if wait_new and want.weekday() < 5 else 0, -1, -1):
            try:
                data = collect_proxy(run_date)
                if last(data) >= want.isoformat() or not left:
                    break
                print(f"  · 미국 {want} 종가가 아직 없음 → 3분 뒤 다시 확인")
            except RuntimeError as e:
                if not left:
                    raise
                print(f"  ! {e} → 3분 뒤 다시 확인")
            time.sleep(180)
        old = site_dir / PROXY_FILE
        if old.exists() and last(data) < last(json.loads(old.read_text(encoding="utf-8"))):
            raise RuntimeError("새로 받은 가격이 기존 시트보다 오래됨")
        save_latest(data, site_dir, PROXY_FILE)
        (site_dir / PROXY_FILE).with_suffix(".csv").write_text(to_csv(data), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"  ! 프록시 시트 실패, 기존 시트를 유지합니다: {e}")
        mark_proxy_stale(run_date, site_dir)


def mark_proxy_stale(run_date, site_dir):
    """새로 만들지 못했는데 기존 시트가 지난 미국장 것이면, 화면에 '지난 자료' 경고를 띄움. (다음에 성공하면 저절로 사라짐)"""
    try:
        from briefing.proxy import last_closed
        from briefing.site import PROXY_FILE, save_latest
        from briefing.yahoo import us_trading_days
        path = site_dir / PROXY_FILE
        old = json.loads(path.read_text(encoding="utf-8"))
        end = last_closed(run_date)[0]
        want = us_trading_days(end - timedelta(days=10), end)[-1]
        if max(t["us_date"] for t in old["themes"]) < want.isoformat():
            old["stale"] = {"want": want.isoformat(), "at": datetime.now(KST).isoformat(timespec="minutes")}
            save_latest(old, site_dir, PROXY_FILE)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 지난 자료 표시 실패: {e}")


def update_shorts(run_date, cfg: dict, site_dir) -> bool:
    """공매도 잔고 상위 (숏스퀴즈 시트). 실패해도 리포트는 계속 만들고, 기존 시트는 그대로 둠."""
    if not cfg.get("shorts", {}).get("enabled", True):
        return True
    print("[12] 공매도 시트")
    try:
        from briefing.shorts import collect_shorts, to_csv
        from briefing.site import SHORTS_FILE, save_latest
        data = collect_shorts(run_date, cfg)
        save_latest(data, site_dir, SHORTS_FILE)
        (site_dir / SHORTS_FILE).with_suffix(".csv").write_text(to_csv(data), encoding="utf-8")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  ! 공매도 시트 실패: {e}")
        return False


def update_kr_earnings(run_date, cfg: dict, site_dir):
    """국내 실적 (DART_API_KEY 필요). 실패해도 리포트는 계속 만듦."""
    import os
    if not cfg.get("kr_earnings", {}).get("enabled", True) or not os.getenv("DART_API_KEY"):
        print("[10] 국내 실적 건너뜀 (DART_API_KEY 없음)")
        return
    print("[10] 국내 실적")
    try:
        from briefing.kr_earnings import collect_kr_earnings
        from briefing.site import KR_EARN_FILE, save_latest
        save_latest(collect_kr_earnings(run_date, cfg), site_dir, KR_EARN_FILE)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 국내 실적 실패: {e}")


def make_summary(report: dict, cfg: dict):
    """config.yaml 의 summary.engine: rule(무료 자동 문장) / claude(Claude API)"""
    from briefing.summary import write_summary
    if cfg.get("summary", {}).get("engine") == "claude":
        from briefing.ai import summarize
        lines = summarize(report, cfg)
        if lines:
            return lines, "claude"
        print("  · Claude 요약 대신 자동 문장으로 작성합니다")
    return write_summary(report), "rule"


if __name__ == "__main__":
    main()
