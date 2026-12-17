"""
證交所交易日曆：週末與國定假日都不是交易日。

請求日期與報表日期都必須落在交易日。只避開週末的話，國定假日會被當成交易日：
摩根 PCF 的估值日是下一交易日，會被夾回假日寫進 DB，DB 最新日期變成假日，
產生一份內容等於前一交易日的假報表（2026-09-25 中秋即為一例）。

休市日取自證交所「市場開休市日期」（網站查詢可指定年份；OpenAPI holidaySchedule 只有當年）：
    https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?response=json&date=<年>0101
這份清單混有「國曆新年開始交易日」「農曆春節前最後交易日」等**有開盤**的日子，
只收名稱不含「開始交易」「最後交易」的列；「市場無交易，僅辦理結算交割作業」要收。
週末本來就休市，不必列。

**每年要補下一年的清單**：.github/workflows/trading-calendar.yml 每週檢查，證交所公布後
由 scripts/update_trading_calendar.py 補上並開 PR（也可在本機手動跑）。未涵蓋的年份只排除
週末（假日又會產生假報表）。颱風假不在證交所的清單內，發生時手動補上，並重生補好之前發布的日報
（做法見 .ai/guides/date-alignment.md）。
"""
from datetime import date, timedelta
from typing import Optional

from loguru import logger

# 證交所平日休市日（不含週末），以年份分組
TWSE_CLOSED_WEEKDAYS = {
    2026: frozenset({
        "2026-01-01",  # 開國紀念日
        "2026-02-12", "2026-02-13",  # 市場無交易，僅辦理結算交割作業
        "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20",  # 農曆春節（含補假）
        "2026-02-27",  # 和平紀念日補假
        "2026-04-03",  # 兒童節補假
        "2026-04-06",  # 民族掃墓節補假
        "2026-05-01",  # 勞動節
        "2026-06-19",  # 端午節
        "2026-07-10",  # 颱風休市（巴威）
        "2026-09-25",  # 中秋節
        "2026-09-28",  # 教師節
        "2026-10-09",  # 國慶日補假
        "2026-10-23",  # 颱風休市
        "2026-10-26",  # 臺灣光復暨金門古寧頭大捷紀念日補假
        "2026-12-25",  # 行憲紀念日
    }),
    2027: frozenset({
        "2027-01-01",  # 中華民國開國紀念日
        "2027-02-02",  # 市場無交易，僅辦理結算交割作業。
        "2027-02-03",  # 市場無交易，僅辦理結算交割作業。
        "2027-02-04",  # 農曆除夕及春節
        "2027-02-05",  # 農曆除夕及春節
        "2027-02-08",  # 農曆除夕及春節
        "2027-02-09",  # 農曆除夕及春節
        "2027-02-10",  # 農曆除夕及春節
        "2027-03-01",  # 和平紀念日
        "2027-04-05",  # 兒童節及民族掃墓節
        "2027-04-06",  # 兒童節及民族掃墓節
        "2027-04-30",  # 勞動節
        "2027-06-09",  # 端午節
        "2027-09-15",  # 中秋節
        "2027-09-28",  # 孔子誕辰紀念日/ 教師節
        "2027-10-11",  # 國慶日
        "2027-10-25",  # 臺灣光復暨金門古寧頭大捷紀念日
        "2027-12-24",  # 行憲紀念日
        "2027-12-31",  # 117年中華民國開國紀念日
    }),
}

_warned_years = set()


def is_trading_day(day: date) -> bool:
    """day 是否為證交所交易日（接受 date 或 datetime）。"""
    if day.weekday() >= 5:
        return False
    closed = TWSE_CLOSED_WEEKDAYS.get(day.year)
    if closed is None:
        if day.year not in _warned_years:
            _warned_years.add(day.year)
            logger.warning(
                f"No TWSE holiday list for {day.year} in src/trading_calendar.py; "
                f"only weekends are treated as closed until that year is added"
            )
        return True
    return day.strftime("%Y-%m-%d") not in closed


def last_trading_day(day: date) -> date:
    """不晚於 day 的最近一個交易日：週末與國定假日都往前退（傳入 datetime 就回 datetime）。"""
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def confirmed_previous_trading_day(day: date) -> Optional[date]:
    """已收錄休市日的交易日才有可確認的前一交易日，供報表標示比較期間。"""
    if day.year not in TWSE_CLOSED_WEEKDAYS or not is_trading_day(day):
        return None
    previous = last_trading_day(day - timedelta(days=1))
    return previous if previous.year in TWSE_CLOSED_WEEKDAYS else None


def next_trading_day(day: date) -> date:
    """day 之後（不含 day）的第一個交易日。多數投信的日期參數是 PCF 適用日＝持股基準日的下一個交易日。"""
    day += timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def trading_days_between(start: date, end: date) -> int:
    """start 之後（不含）到 end（含）之間有幾個交易日；end 不晚於 start 時是 0。"""
    count = 0
    day = start + timedelta(days=1)
    while day <= end:
        if is_trading_day(day):
            count += 1
        day += timedelta(days=1)
    return count
