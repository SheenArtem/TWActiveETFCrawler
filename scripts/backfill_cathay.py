"""
從連得到國泰 API 的機器補 00400A 的持股，並重生受影響的報表。

為什麼需要：國泰 API 前面的 Akamai 自 2026-12-11 起擋 GitHub runner（403），每日班次抓不到；
台灣的一般網路（開發機）正常。這支給本機排程每天跑（scripts/local_megafunds_job.ps1，接在兆豐之後），
也可以手動跑。細節見 .ai/guides/data-sources.md「國泰：API 被 Akamai 擋」。

做什麼：
1. 問來源已經發布到哪個基準日（GetETFAssets 的 preDate）；DB 最後一個資料日期之後、到那一天為止的
   交易日都要補。
2. 逐日查持股（SearchDate＝要補的那一天）。持股回應沒有日期欄位，所以只收「帶著基金規模」的那幾天：
   scraper 只有在同一天的 GetETFAssets 標的基準日等於這一天時才放基金規模。
3. 依日期先後寫入 DB（Database.insert_holdings）。國泰不是來源日期，寫入層的重複防護照常生效：
   內容與前一個資料日逐列相同的那一天不寫（來源其實還沒發布），列在補不到的日子裡。
4. 重生這些日期起已發布的報表：只有 00400A 用新資料，其他 ETF 固定在發布當時的資料日期
   （scripts/pinned_reports.py）。還沒發布的那一天不用處理，下一個每日班次會帶到。

只改工作目錄裡的 data/、docs/、reports/，不做任何 git 操作。

用法：
    python scripts/backfill_cathay.py            # 補到來源最新
    python scripts/backfill_cathay.py --dry-run  # 只看要補哪幾天，不寫
結束碼：0 = 補完或沒有要補的；1 = 有日子補不到或報表核對沒過（已寫入的部分照樣留著，訊息會講明）。
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from loguru import logger  # noqa: E402

import pinned_reports  # noqa: E402
from backfill_megafunds import MAX_DAYS, trading_days_after  # noqa: E402
from src.database import Database  # noqa: E402
from src.fund_net_assets import FUND_NET_ASSETS_KEY  # noqa: E402
from src.trading_calendar import is_trading_day, last_trading_day  # noqa: E402

ETF = "00400A"


def run(scraper, db_path: Path, docs_dir: Path, reports_dir: Path, today: date,
        dry_run: bool = False, max_days: int = MAX_DAYS, say=print) -> dict:
    """
    補 00400A 到來源已發布的最新基準日，並重生受影響的已發布報表。

    Args:
        scraper: 有 get_latest_data_date(etf, 日期) 與 get_etf_holdings(etf, 日期) 的物件
            （CathayScraper；測試用替身）
        today: 今天的日期（查到最近一個交易日為止）

    Returns:
        {etf, last_in_db, source_latest, inserted, missing, reports, ok}；ok=False 時 message 講原因。
        欄位與 backfill_megafunds.run() 相同，排程用同一套方式組 commit 訊息。
    """
    result = {"etf": ETF, "last_in_db": None, "source_latest": None, "inserted": [], "missing": [],
              "reports": [], "ok": False}

    def stop(message: str, ok: bool = False) -> dict:
        result.update(ok=ok, message=message)
        say(message)
        return result

    db = Database(str(db_path))
    last_in_db = db.get_latest_date(ETF)
    result["last_in_db"] = last_in_db
    if not last_in_db:
        return stop(f"{ETF} 在 DB 裡沒有任何資料，不知道從哪一天補起")

    limit = last_trading_day(today).isoformat()
    source_latest = scraper.get_latest_data_date(ETF, limit)
    if not source_latest:
        return stop("問不到國泰已經發布到哪一天（這台機器連不到國泰 API，或 API 改版）；什麼都沒寫")
    result["source_latest"] = source_latest
    if source_latest > limit or not is_trading_day(date.fromisoformat(source_latest)):
        return stop(f"國泰回的基準日是 {source_latest}，不是不晚於 {limit} 的交易日；什麼都沒寫")

    todo = trading_days_after(last_in_db, source_latest)
    say(f"DB 最後一天 {last_in_db}；來源最新 {source_latest}；要補 {len(todo)} 天：{todo}")
    if not todo:
        return stop("沒有要補的資料", ok=True)
    if len(todo) > max_days:
        return stop(f"要補 {len(todo)} 天，超過上限 {max_days} 天；確認 DB 沒問題後用 --max-days 放寬。什麼都沒寫")

    snapshots = {}
    for day in todo:
        rows = scraper.get_etf_holdings(ETF, day)
        if rows and all(row.get("date") == day and FUND_NET_ASSETS_KEY in row for row in rows):
            snapshots[day] = rows
            say(f"  {day}: {len(rows)} 檔，權重合計 {sum(r['weight'] for r in rows):.2f}%")
        else:
            result["missing"].append(day)
            say(f"  {day}: 來源查不到這一天（或基金資產的基準日不是這一天），沒有補")
    if dry_run:
        return stop("--dry-run：沒有寫入", ok=not result["missing"])

    for day, rows in snapshots.items():
        db.insert_holdings(rows)
        if db.get_latest_date(ETF) == day:
            result["inserted"].append(day)
        else:
            result["missing"].append(day)
            say(f"  {day}: 寫入層沒有收（內容與前一個資料日逐列相同：來源多半還沒發布這一天），沒有補")
    result["missing"].sort()
    if not result["inserted"]:
        return stop("要補的日子都補不到；什麼都沒寫")

    report_dates = [d for d in pinned_reports.published_dates(docs_dir) if d >= result["inserted"][0]]
    outcomes = pinned_reports.regenerate(report_dates, [ETF], db_path=db_path, docs_dir=docs_dir,
                                         reports_dir=reports_dir) if report_dates else []
    for outcome in outcomes:
        say(f"  報表 {outcome['date']}: {outcome['status']}")
        for line in outcome["notes"] + [f"!! {p}" for p in outcome["problems"]]:
            say(f"      {line}")
    result["reports"] = [{"date": o["date"], "status": o["status"]} for o in outcomes]
    if not report_dates:
        say("這幾天的報表都還沒發布，下一個每日班次會帶到")
    reports_ok = all(o["status"] in ("written", "unchanged") for o in outcomes)
    if result["missing"]:
        return stop(f"已補 {result['inserted']}；補不到的日子：{result['missing']}")
    if not reports_ok:
        return stop(f"已補 {result['inserted']}，但有報表沒通過核對、沒有重生（見上）")
    return stop(f"已補 {result['inserted']}，重生 {sum(o['status'] == 'written' for o in outcomes)} 份報表", ok=True)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="本機回補國泰 00400A 並重生受影響的報表")
    parser.add_argument("--dry-run", action="store_true", help="只列出要補的日期，不寫 DB 也不動報表")
    parser.add_argument("--max-days", type=int, default=MAX_DAYS, help=f"一次最多補幾個交易日（預設 {MAX_DAYS}）")
    parser.add_argument("--result-file", help="把結果寫成 JSON（排程用來組 commit 訊息）")
    parser.add_argument("--log-file", help="訊息另外以 UTF-8 寫進這個檔（排程用：主控台的編碼不可靠）")
    args = parser.parse_args(argv)
    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    from src.cathay_scraper import CathayScraper

    def say(message: str):
        print(message)
        if args.log_file:
            with open(args.log_file, "a", encoding="utf-8", newline="\n") as f:
                f.write(message + "\n")

    if args.log_file:
        logger.add(args.log_file, level="WARNING", encoding="utf-8")
    result = run(CathayScraper(), pinned_reports.DB_PATH, pinned_reports.DOCS_DIR, pinned_reports.REPORTS_DIR,
                 date.today(), dry_run=args.dry_run, max_days=args.max_days, say=say)
    if args.result_file:
        Path(args.result_file).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
