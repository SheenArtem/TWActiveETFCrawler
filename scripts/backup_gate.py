"""
每日班次的守衛步驟用：後備類的班次現在可不可以起跑。

後備類的班次＝事件是 schedule，或 workflow_dispatch 帶 mode=backup（開發機的排程 scripts/local_megafunds_job.ps1
在台北 21:00 以後的那一次補完之後送出，排定 22:10）。它們的起跑時刻不可靠：GitHub 的 schedule 常延遲十幾個小時，
開發機的排程錯過了也會在能跑時補跑。主班次與手動觸發（mode=normal）不經過這一關。

兩條規則，照順序判；都通過才交給守衛的覆蓋率規則決定要不要抓：
1. 起跑時刻（UTC）要在 11:30～23:30 之間（含 11:30，不含 23:30）。
   - 早於 11:30：主班次（10:25Z 起跑，最長跑到 10:40Z）可能還沒跑完，後備會搶在它前面或與它同時 push
     （2026-12-15 有一班 schedule 在 10:41Z 起跑，主班次結束後 12 分鐘就整班重抓）；開發機的第一次回補
     （11:10Z 起跑）也還沒把兆豐與國泰補進來，覆蓋率一定不足，起跑了一定整班重抓，而這兩檔還是補不到，
     還可能與開發機同時 push；也可能是前一天的班次延遲跨過 00:00Z，這時 main.py 的請求日期是還沒收盤的
     下一天，資料日期會錯位（2026-11-24 00:40Z 發生過）。
   - 23:30 以後：跑到一半會跨過 00:00Z（2026-12-08 有一班 schedule 在 23:58Z 起跑）。
2. 今天（UTC 日期）要是交易日。非交易日沒有新資料，守衛的覆蓋率是 0，後備類的班次會整班重抓：
   沒有新增任何持股列，卻多一個改寫資料庫檔的 commit。
   判定用 src/trading_calendar.py 的 is_trading_day()，這裡不另寫日曆。判定本身出錯（例如日曆載入失敗）時
   當成交易日、繼續：這一條只是省資源，不是正確性的防線。

只用標準函式庫：守衛步驟在安裝相依套件之前執行，用的是 runner 內建的 python3，沒有 loguru 等第三方套件。
src/trading_calendar.py 開頭會 import loguru，沒裝的時候由 load_is_trading_day() 先放一個替身再載入。

結束碼：0＝可以繼續（stdout 一行說明）；10＝跳過（stdout 一行原因）；其他＝這支程式沒有正常結束，
工作流程這一班不抓、並讓班次失敗（GitHub 會寄信）。不抓是因為在錯的時段跑會寫進錯位的資料；
要失敗是因為靜靜跳過的話，後備類的班次會一直不跑而沒有人知道。

用法（工作流程不帶參數；--now 給測試與事後查問題用，UTC）：
    python3 scripts/backup_gate.py
    python3 scripts/backup_gate.py --now 2026-12-15T10:41
"""
import argparse
import logging
import sys
import types
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent

WINDOW_START = time(11, 30)  # 早於這個時刻（UTC）起跑就跳過
WINDOW_END = time(23, 30)    # 這個時刻（UTC）以後起跑就跳過
SKIP_EXIT_CODE = 10          # 「跳過」的結束碼；避開 1、2（python 當掉、參數錯誤）


def _as_utc(moment: datetime) -> datetime:
    """沒有時區資訊的當成 UTC；有時區資訊的換算成 UTC。"""
    if moment.tzinfo is None or moment.utcoffset() is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def skip_reason(now_utc: datetime, is_trading_day: Callable[[date], bool]) -> Optional[str]:
    """
    後備類的班次在 now_utc 起跑的話該不該跳過：要跳過回傳原因，可以繼續回傳 None。

    先看時段；時段外不問日曆。is_trading_day 收到的是 UTC 日期（date）。
    它丟出例外時在 stderr 留一行，當成交易日、繼續。
    """
    now = _as_utc(now_utc)
    stamp = now.strftime("%Y-%m-%dT%H:%MZ")
    if now.time() < WINDOW_START:
        return (f"後備班次：{stamp} 起跑，早於 {WINDOW_START:%H:%M}Z"
                "（主班次與開發機的第一次回補可能還沒跑完，或是前一天的班次延遲跨過 00:00Z），跳過")
    if now.time() >= WINDOW_END:
        return f"後備班次：{stamp} 起跑，已經是 {WINDOW_END:%H:%M}Z 以後（跑到一半會跨過 00:00Z），跳過"

    today = now.date()
    try:
        trading = is_trading_day(today)
    except Exception as exc:
        print(f"後備班次的把關：交易日判定失敗（{type(exc).__name__}: {exc}），當成交易日繼續", file=sys.stderr)
        return None
    if not trading:
        return f"後備班次：{today.isoformat()}（UTC）不是交易日，沒有新資料可抓，跳過"
    return None


def load_is_trading_day() -> Callable[[date], bool]:
    """
    回傳 src.trading_calendar.is_trading_day。

    那個模組開頭有 from loguru import logger，只用到 logger.warning(字串)。沒有 loguru 的 python
    （守衛步驟用的 runner 內建 python3）先在 sys.modules 放一個替身，logger 是標準函式庫的 logging；
    有 loguru 時不放。
    """
    root = str(ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        import loguru  # noqa: F401
    except ImportError:
        stand_in = types.ModuleType("loguru")
        stand_in.logger = logging.getLogger("loguru")
        sys.modules["loguru"] = stand_in
    from src.trading_calendar import is_trading_day
    return is_trading_day


def _parse_now(text: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"要寫成 YYYY-MM-DDTHH:MM 或 YYYY-MM-DDTHH:MM:SS（UTC）：{text!r}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="後備類的班次現在可不可以起跑（時段與交易日）")
    parser.add_argument("--now", type=_parse_now, metavar="YYYY-MM-DDTHH:MM",
                        help="把這個時刻（UTC，秒可以加在後面）當成起跑時刻；不帶就是現在。給測試與事後查問題用")
    args = parser.parse_args(argv)
    now = _as_utc(args.now) if args.now is not None else datetime.now(timezone.utc)

    def is_trading_day(day: date) -> bool:
        # 呼叫時才載入：載入日曆失敗也走 skip_reason 的「出錯就當成交易日」
        return load_is_trading_day()(day)

    reason = skip_reason(now, is_trading_day)
    if reason is not None:
        print(reason)
        return SKIP_EXIT_CODE
    print(f"後備班次：{now:%Y-%m-%dT%H:%MZ} 起跑，通過時段與交易日的把關，交給覆蓋率規則")
    return 0


if __name__ == "__main__":
    sys.exit(main())
