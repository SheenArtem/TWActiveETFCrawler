"""
聯博投信 (AllianceBernstein) ETF 爬蟲模組

聯博官網 ETF「申購買回清單」頁面的資料由 webapi.alliancebernstein.com 提供，
且官方提供「基金持股權重」xlsx 下載 (法規必揭、最穩定的資料點)，故沿用與
[[morgan_scraper]] 相同的「下載檔案 -> openpyxl 解析」策略。

xlsx 下載端點 (從官網 clientlib JS 反推)：
  https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor/<shareClassId>/xls?type=holdings&prec=2
回傳 content-disposition: attachment; filename=YYYY-MM-DD-Portfolio-Holding.xlsx，
檔案資料日期即取自該檔名。網址加 &date=YYYY-MM-DD 可取歷史檔（回補用，scraper 只取最新一份）。

檔案版面會變（2026-11-11 改版後 scraper 連續 12 個交易日找不到股票表）：
- 股票表頭的權重欄從「權重」變成「權重(%)」，所以表頭只比對欄名開頭，不要求完全相等。
- 「代碼」欄從 ISIN（TW0002330008）變成台股代號（2330），兩種都要收。
- 2026-12-17 起股票明細移除「市值」欄，權重移到第四欄。按表頭讀取，缺少的市值留空。
- 伺服器產檔約 22 秒才回應，逾時不能設太短。

基金規模：持股 xlsx 沒有「基金淨資產價值」，所以另外下載同一個端點的
申購買回清單 xlsx（`xls?type=pcf-data&date=<公告日>&prec=2`，公告日＝PCF 適用日＝持股基準日的下一個交易日，
不帶 date 回 404）。檔內「基金淨資產價值 (YYYY/MM/DD)」自己標了基準日，等於持股資料日期才採用。
2026-12-04 實測 date=2026-12-07 的檔案標 (2026/12/04)、date=2026-12-04 的標 (2026/12/03)。

注意 (與 src/allianz_scraper.py 的「安聯 Allianz」不同公司)：本檔為「聯博 AllianceBernstein」。
"""
import io
import re
import random
import time
from datetime import date as date_type
from typing import List, Dict, Any, Optional, Tuple

import openpyxl
import requests
import urllib3
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import REQUEST_DELAY_MIN, REQUEST_DELAY_MAX, MAX_RETRIES
from .fund_net_assets import attach_fund_net_assets, checked_net_assets, parse_amount
from .stock_markets import TW_MARKET, market_of, normalize_code
from .trading_calendar import next_trading_day


# 聯博投信 ETF 與其 shareClassId 對照表
AB_ETF_CODES = {
    '00404A': 'TW00000404A5',  # 聯博台灣動能收益50主動式ETF
}

XLS_URL_TEMPLATE = (
    'https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor/'
    '{share_class_id}/xls?type=holdings&prec=2'
)
# 申購買回清單 xlsx（基金規模用）：date 是公告日（PCF 適用日），檔內標示的基準日是前一個交易日
PCF_XLS_URL_TEMPLATE = (
    'https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor/'
    '{share_class_id}/xls?type=pcf-data&date={announcement}&prec=2'
)
PCF_PAGE_TEMPLATE = 'https://www.abfunds.com.tw/zh-tw/etfs/pcf.{share_class_id}.html'

# 「代碼」欄是 ISIN 的舊版面才用得到：非台股 ISIN (KY/海外註冊但於台灣掛牌) 無法由 ISIN
# 還原台股代號，需人工對照。未列入者會在解析時 WARN，並暫以原始值當代號存入 (避免遺漏導致權重不齊)。
AB_ISIN_OVERRIDE = {
    'KYG9721M1033': '2637',  # 慧洋-KY
}


class ABFundsScraper:
    """聯博投信 ETF 爬蟲 (透過 holdings xlsx)"""

    def __init__(self):
        self.session = self._create_session()

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        retry = Retry(
            total=MAX_RETRIES,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        return session

    def _headers(self, share_class_id: str) -> Dict[str, str]:
        return {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*',
            'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
            'Referer': PCF_PAGE_TEMPLATE.format(share_class_id=share_class_id),
        }

    def _random_delay(self):
        time.sleep(random.uniform(REQUEST_DELAY_MIN, REQUEST_DELAY_MAX))

    def get_all_mappings(self) -> Dict[str, str]:
        return AB_ETF_CODES.copy()

    @staticmethod
    def _to_stock_code(raw: str) -> Optional[str]:
        """「代碼」欄 -> 台股代號；認不得時回 None。

        新版面直接是台股代號 (2330)；舊版面是 ISIN (TW000 + 4碼代號 + 檢查碼)，
        非台股 ISIN 查 override。
        """
        code = normalize_code(raw)
        if market_of(code) == TW_MARKET:
            return code
        if code.startswith('TW') and len(code) >= 9 and code[5:9].isdigit():
            return code[5:9]
        return AB_ISIN_OVERRIDE.get(code)

    @staticmethod
    def _to_int(raw: Any) -> int:
        try:
            return int(float(str(raw).replace(',', ''))) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _to_float(raw: Any) -> float:
        try:
            return float(str(raw).replace(',', '').replace('%', '')) if raw is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _download_xls(self, etf_code: str, share_class_id: str) -> Optional[requests.Response]:
        url = XLS_URL_TEMPLATE.format(share_class_id=share_class_id)
        logger.info(f"Downloading AB holdings xlsx: {url}")
        self._random_delay()
        try:
            r = self.session.get(url, headers=self._headers(share_class_id), timeout=60, verify=False)
            r.raise_for_status()
            if not r.content or r.content[:2] != b'PK':
                logger.error(f"{etf_code}: response is not a valid xlsx (magic={r.content[:4]!r})")
                return None
            return r
        except requests.exceptions.RequestException as e:
            logger.error(f"AB holdings xlsx download failed for {etf_code}: {e}")
            return None

    @staticmethod
    def _date_from_response(resp: requests.Response, fallback: str) -> Tuple[str, bool]:
        """回傳 (資料日期, 是否真的取自來源)。

        第二個值為 False 時代表 content-disposition 沒有日期、退回請求日期，
        呼叫端不可標記 source_dated（見 Database._reject_duplicate_snapshots）。
        """
        cd = resp.headers.get('content-disposition', '')
        m = re.search(r'(\d{4}-\d{2}-\d{2})', cd)
        return (m.group(1), True) if m else (fallback, False)

    def _download_pcf_xls(self, share_class_id: str, announcement: str) -> bytes:
        """下載某公告日（PCF 適用日，YYYY-MM-DD）的申購買回清單 xlsx；失敗丟例外，由呼叫端記 WARNING。"""
        url = PCF_XLS_URL_TEMPLATE.format(share_class_id=share_class_id, announcement=announcement)
        logger.info(f"Downloading AB PCF xlsx for fund net assets: {url}")
        self._random_delay()
        r = self.session.get(url, headers=self._headers(share_class_id), timeout=60, verify=False)
        r.raise_for_status()
        if not r.content or r.content[:2] != b'PK':
            raise ValueError(f"PCF response is not a valid xlsx (magic={r.content[:4]!r})")
        return r.content

    def _fetch_fund_net_assets(self, share_class_id: str, data_date: str) -> Optional[float]:
        """基金規模：下載持股資料日期下一個交易日公告的申購買回清單，取其中基準日＝data_date 的基金淨資產價值。"""
        announcement = next_trading_day(date_type.fromisoformat(data_date)).isoformat()
        content = self._download_pcf_xls(share_class_id, announcement)
        return self._parse_fund_net_assets(content, data_date) if content else None

    @staticmethod
    def _parse_fund_net_assets(content: bytes, data_date: str) -> Optional[float]:
        """
        申購買回清單 xlsx 的「基金淨資產價值 (YYYY/MM/DD)」右邊第一個非空儲存格（「新台幣 3,612,663,824」）。

        括號內的基準日必須等於持股資料日期 data_date，不同就丟 ValueError（不採用）。
        用同一份的「已發行受益權單位總數 (日期)」與「每受益權單位淨資產價值(元) (日期)」自我檢查。

        Returns:
            基金淨資產價值（元）；檔內沒有這個欄位時回 None
        """
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        try:
            rows = list(wb[wb.sheetnames[0]].iter_rows(values_only=True))
        finally:
            wb.close()

        dated = r'\s*\((20\d{2})/(\d{1,2})/(\d{1,2})\)'

        def field(label: str):
            for r in rows:
                cells = list(r)
                for i, cell in enumerate(cells):
                    m = re.fullmatch(label + dated, str(cell).strip()) if cell is not None else None
                    if m:
                        value = next((c for c in cells[i + 1:] if c is not None and str(c).strip()), None)
                        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", parse_amount(value)
            return None, None

        base_date, net_assets = field('基金淨資產價值')
        if base_date is None:
            return None
        if base_date != data_date:
            raise ValueError(f"PCF base date {base_date} differs from holdings date {data_date}")
        _, units = field('已發行受益權單位總數')
        _, nav = field(r'每受益權單位淨資產價值\(元\)')
        return checked_net_assets(net_assets, units, nav)

    def get_etf_holdings(self, etf_code: str, date: str) -> List[Dict[str, Any]]:
        """從 holdings xlsx 解析持股清單。

        傳入 date 僅為期望目標日；實際 date 取自下載檔名 (content-disposition)。
        """
        share_class_id = AB_ETF_CODES.get(etf_code)
        if not share_class_id:
            logger.error(f"AB: ETF {etf_code} not in mapping")
            return []

        resp = self._download_xls(etf_code, share_class_id)
        if not resp:
            return []

        actual_date, source_dated = self._date_from_response(resp, date)

        try:
            wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True, read_only=True)
        except Exception as e:
            logger.error(f"AB: cannot parse xlsx for {etf_code}: {e}")
            return []

        try:
            rows = list(wb[wb.sheetnames[0]].iter_rows(values_only=True))
        finally:
            wb.close()

        # 股票表有「股數」，期貨和選擇權用「口數」。新舊表頭的「權重(%)」和「權重」共用同一欄名。
        for header_idx, row in enumerate(rows):
            labels = [str(c).strip() if c is not None else '' for c in row]
            columns = ['權重' if label.startswith('權重') else label for label in labels]
            if {'代碼', '名稱', '股數', '權重'}.issubset(columns):
                break
        else:
            logger.warning(f"AB: stock holdings table not found for {etf_code} (xlsx structure changed?)")
            return []

        holdings = []
        for row_number, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
            if not any(value is not None and str(value).strip() for value in row):
                break  # 空列代表股票段結束 (後面是期貨/期權/債券段)
            fields = dict(zip(columns, row))
            if any(fields.get(key) is None or not str(fields[key]).strip() for key in ('代碼', '股數', '權重')):
                logger.warning(f"AB: {etf_code} incomplete stock row {row_number} on {actual_date}, skipping file")
                return []
            raw_code = str(fields['代碼']).strip()
            name = str(fields.get('名稱') or '').strip()
            shares = self._to_int(fields['股數'])
            market_value = self._to_float(fields['市值']) if fields.get('市值') is not None else None
            weight = self._to_float(fields['權重'])

            stock_code = self._to_stock_code(raw_code)
            if not stock_code:
                logger.warning(f"AB: {etf_code} unrecognized code '{raw_code}' ({name}); storing raw value as code")
                stock_code = raw_code

            holdings.append({
                'etf_code': etf_code,
                'stock_code': stock_code,
                'stock_name': name,
                'shares': shares,
                'market_value': market_value,
                'weight': weight,
                'date': actual_date,
                'source_dated': source_dated,
            })

        attach_fund_net_assets(holdings, f"AB {etf_code}",
                               lambda: self._fetch_fund_net_assets(share_class_id, actual_date))
        logger.info(f"AB: parsed {len(holdings)} holdings for {etf_code} on {actual_date}")
        return holdings
