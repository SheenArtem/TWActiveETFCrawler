"""
基金規模：各投信申購買回清單上的「基金淨資產價值」（新台幣元）。

scraper 在抓持股的同一份來源內容裡讀出這個數字，以 FUND_NET_ASSETS_KEY 放進該次回傳的每一列持股，
不另外帶日期（持股列的 date 就是來源標示的基準日）；Database.insert_holdings() 把它寫進 fund_assets 表，
行情檔（docs/etf_market_data.json 的 aum）再從資料庫取用。

讀不到、解析失敗或自我檢查不過，都只記一行 WARNING、不放這個鍵，持股照常回傳。
各家的欄位位置與日期語意見 .ai/guides/data-sources.md 的「基金規模」。
"""
import math
import re
from typing import Any, Callable, Dict, List, Optional

from loguru import logger

FUND_NET_ASSETS_KEY = 'fund_net_assets'

# 解析自我檢查的容許差：|淨資產 ÷ 單位數 − 單位淨值|。單位淨值多公告到小數 2 位，四捨五入最多差 0.005。
NAV_TOLERANCE = 0.006

# 金額或數量：可有幣別前綴（TWD$、NT$、NTD、TWD、新台幣）、千分位與不換行空白，括號或負號表示負數
_AMOUNT = re.compile(r'(?P<open>\()?\s*(?P<sign>-)?\s*(?P<digits>\d[\d,]*(?:\.\d+)?)\s*(?P<close>\))?')
_CURRENCY = r'(?:TWD\$?|NT\$|NTD|新台幣)?'


def parse_amount(raw: Any) -> Optional[float]:
    """金額或數量 -> 數字；已經是數字就直接用。認不得或不是有限數回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        m = _AMOUNT.search(str(raw))
        if not m:
            return None
        value = float(m.group('digits').replace(',', ''))
        if m.group('sign') or (m.group('open') and m.group('close')):
            value = -value
    return value if math.isfinite(value) else None


def amount_after(text: str, label: str) -> Optional[float]:
    """text 裡第一個符合 label（正規表示式）的標籤之後緊接的金額；標籤後只容許空白與幣別。找不到回 None。"""
    m = re.search(label + r'\s*' + _CURRENCY + r'\s*(\(?-?\d[\d,]*(?:\.\d+)?\)?)', text)
    return parse_amount(m.group(1)) if m else None


def checked_net_assets(net_assets: Optional[float], units: Optional[float] = None,
                       nav: Optional[float] = None) -> Optional[float]:
    """
    解析自我檢查後回傳淨資產（整數值回 int）；淨資產缺就回 None。

    同一份揭露同時有單位數與單位淨值時，要求 |淨資產 ÷ 單位數 − 單位淨值| ≤ NAV_TOLERANCE，
    不過就丟 ValueError，由 attach_fund_net_assets 記 WARNING 且不放規模。
    """
    if net_assets is None:
        return None
    if units and nav:
        implied = net_assets / units
        if abs(implied - nav) > NAV_TOLERANCE:
            raise ValueError(
                f"net assets {net_assets:,.2f} / units {units:,.0f} = {implied:.4f} "
                f"differs from NAV per unit {nav} by more than {NAV_TOLERANCE}"
            )
    return int(net_assets) if float(net_assets).is_integer() else float(net_assets)


def attach_fund_net_assets(holdings: List[Dict[str, Any]], label: str,
                           reader: Callable[[], Optional[float]]) -> List[Dict[str, Any]]:
    """
    呼叫 reader() 取基金淨資產價值，取到就放進每一列持股的 FUND_NET_ASSETS_KEY，回傳同一個 list。

    reader() 回 None（來源內容沒有這個欄位或日期對不上）或丟任何例外，都只記一行 WARNING、
    原樣回傳持股：規模是附帶資料，解析壞掉不可以影響持股。沒有持股時不呼叫 reader()。
    """
    if not holdings:
        return holdings
    try:
        value = reader()
    except Exception as e:  # 規模是附帶資料，任何失敗都不能擋住持股
        logger.warning(f"{label}: fund net assets not attached, parsing failed: {e}")
        return holdings
    if value is None:
        logger.warning(f"{label}: fund net assets not found in the source content; not attached")
        return holdings
    for row in holdings:
        row[FUND_NET_ASSETS_KEY] = value
    return holdings
