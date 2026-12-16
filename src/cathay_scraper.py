"""
國泰投信 ETF 爬蟲模組
透過官網內部 JSON API GetETFDetailStockList 抓取持股明細。

走 API 的原因與已知風險：
- 官網為前端 SPA，無獨立 PCF 檔案下載網址；頁面「匯出 Excel」亦在前端由同一支
  `GetETFDetailStockList` JSON 組裝而成。
- 此 endpoint 帶 `SearchDate` 參數，回傳每檔的 `stockCode` / `stockName` /
  `volumn`(股數) / `weights`(權重%)，市值未提供一律寫 0；休市的日子回
  `success=False`、`returnMessage=查無資料`、`result=None`。
- **已知風險（唯一仍依賴寫入層重複防護的來源）**：對「已到當日交易日但尚未產出當日持股」
  的查詢會靜默回傳前一交易日的持股（當日發布之後查次一交易日也一樣），且回應中無任何日期欄位
  可辨識。因此不可標記 `source_dated`，必須由 `Database._reject_duplicate_snapshots` 攔截
  未更新的重複快照。

連線方式與已知風險（2026-12-16）：
- API 前面的 Akamai 自 2026-12-11 起對 `requests` 與 curl 一律回 403（Access Denied），換 User-Agent
  也一樣。改用 Playwright 內建的 HTTP 連線（`playwright.request`，不開瀏覽器），User-Agent 取 Playwright
  自帶的 Desktop Chrome 字串，會跟著 Playwright 的版本更新。實測標頭至少要有 `Accept-Language`
  或 `Origin`＋`Referer`（只帶 `Accept` 是 403），版本號太舊（`Chrome/120`）也會被擋。
  這是對方前端的判斷規則，隨時可能再變。
- 同一種連線在 GitHub runner 上仍然是 403（依來源網路擋，與兆豐相同），每日班次抓不到這一家，
  改由開發機的排程每天補（scripts/backfill_cathay.py）。診斷紀錄與維護方式見
  .ai/guides/data-sources.md「國泰：API 被 Akamai 擋」。

基金規模：持股 API 沒有基金淨資產價值，另呼叫同一家的 `GetETFAssets`（同樣的 FundCode／SearchDate，
不需要瀏覽器）。它回 `preDate`（基金資產的基準日）與 `fundNav`（基金淨資產，元），等於持股日期
（請求日期）才採用。2026-12-04 實測：SearchDate=12/03 回 preDate 12/03、12/04 回 12/04、
未來日 12/07 靜默回 12/04、週六 12/05 回 success=false。2026-12-16 中午實測：查當天（還沒發布）
回 preDate 12/15，查次一交易日 12/17 回 success=false；當晚 12/16 發布之後再查 12/17，靜默回 12/16。
"""
import random
import re
import time
from typing import List, Dict, Any, Optional

from loguru import logger
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from .config import REQUEST_DELAY_MIN, REQUEST_DELAY_MAX, MAX_RETRIES
from .fund_net_assets import attach_fund_net_assets, checked_net_assets, parse_amount


# 國泰投信 ETF 代碼對照表
# key = 證交所代碼 (00400A)
# value = 國泰自家 FundCode (例如 EA)
# 查法：呼叫 https://cwapi.cathaysite.com.tw/api/ETF/GetETFList
CATHAY_ETF_CODES = {
    '00400A': 'EA',  # 主動國泰動能高息
}

API_BASE = 'https://cwapi.cathaysite.com.tw'
STOCKLIST_ENDPOINT = '/api/ETF/GetETFDetailStockList'
ASSETS_ENDPOINT = '/api/ETF/GetETFAssets'  # 基金資產（基金規模用）

# User-Agent 另外取 Playwright 自帶的 Desktop Chrome 字串（見 _get_json）
REQUEST_HEADERS = {
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
    'Origin': 'https://www.cathaysite.com.tw',
    'Referer': 'https://www.cathaysite.com.tw/',
}
REQUEST_TIMEOUT_MS = 30000
RETRY_STATUSES = {429, 500, 502, 503, 504}
# 來源沒有這一天時兩支 API 都回 success=false 加這個 returnMessage。2026-12-16 實測：週日 12-13、補假 10-26、
# 颱風休市 10-23 都是
NO_DATA_MESSAGE = '查無資料'


class CathayRequestError(Exception):
    """國泰 API 沒有回可用的 JSON：被前端擋、連線失敗或 HTTP 錯誤。"""


class CathayScraper:
    """國泰投信網站 ETF 爬蟲"""

    def _get_json(self, url: str) -> Dict[str, Any]:
        """
        GET 一個國泰 API 網址，回傳解析後的 JSON；拿不到就丟 CathayRequestError。

        每次呼叫自己開、自己關 Playwright：同一個執行緒同一時間只能有一個 sync_playwright，
        其他投信的 scraper 也會開，不能留著不關。連線錯誤與 429／5xx 重試 MAX_RETRIES 次；
        403 是被前端擋，重試沒有用。
        """
        with sync_playwright() as p:
            client = p.request.new_context(
                user_agent=p.devices['Desktop Chrome']['user_agent'],
                extra_http_headers=REQUEST_HEADERS,
            )
            try:
                problem = ''
                for attempt in range(MAX_RETRIES + 1):
                    if attempt:
                        time.sleep(2 ** attempt)
                    try:
                        response = client.get(url, timeout=REQUEST_TIMEOUT_MS)
                    except PlaywrightError as e:
                        problem = (str(e).splitlines() or [type(e).__name__])[0]
                        continue
                    if response.status in RETRY_STATUSES:
                        problem = f"HTTP {response.status}"
                        continue
                    if response.status == 403:
                        raise CathayRequestError(
                            "HTTP 403: blocked by the site's front end (expected on GitHub runners; "
                            "the dev machine's scheduled job fills this ETF)"
                        )
                    if not response.ok:
                        raise CathayRequestError(f"HTTP {response.status}")
                    try:
                        data = response.json()
                    except ValueError as e:
                        raise CathayRequestError(f"response is not JSON: {e}") from e
                    if not isinstance(data, dict):
                        raise CathayRequestError(f"response is not a JSON object: {type(data).__name__}")
                    return data
                raise CathayRequestError(f"{problem} (gave up after {MAX_RETRIES} retries)")
            finally:
                client.dispose()

    def _random_delay(self):
        time.sleep(random.uniform(REQUEST_DELAY_MIN, REQUEST_DELAY_MAX))

    def get_all_mappings(self) -> Dict[str, str]:
        return CATHAY_ETF_CODES.copy()

    def _get_fund_code(self, etf_code: str) -> Optional[str]:
        fc = CATHAY_ETF_CODES.get(etf_code)
        if not fc:
            logger.warning(f"Cathay: ETF {etf_code} not in mapping")
        return fc

    def get_etf_holdings(self, etf_code: str, date: str) -> List[Dict[str, Any]]:
        """
        傳入 date 作為 SearchDate 查詢該日持股 (YYYY-MM-DD)。
        非交易日 API result 為 null, 回傳空陣列。

        每日班次用，沒問到時也回空陣列。本機回補要分得出「那天休市」與「沒問到」，用 get_confirmed_holdings()。
        """
        fund_code = self._get_fund_code(etf_code)
        if not fund_code:
            return []

        logger.info(f"Cathay: fetching {etf_code} (FundCode={fund_code}) for {date}")
        try:
            data = self._ask(STOCKLIST_ENDPOINT, fund_code, date)
        except CathayRequestError as e:
            logger.error(f"Cathay: request failed for {etf_code} on {date}: {e}")
            return []

        if not data.get('success'):
            logger.warning(f"Cathay: API non-success for {etf_code} on {date}: {data.get('returnMessage')}")
            return []

        stock_list = data.get('result')
        if not stock_list:
            # 非交易日或當日尚無資料, result 為 null
            logger.info(f"Cathay: no holdings for {etf_code} on {date} (non-trading day?)")
            return []

        holdings = self._parse_stock_list(stock_list, etf_code, date)
        attach_fund_net_assets(holdings, f"Cathay {etf_code}", lambda: self._parse_fund_net_assets(
            self._ask(ASSETS_ENDPOINT, fund_code, date), date))
        logger.info(f"Cathay: parsed {len(holdings)} holdings for {etf_code} on {date}")
        return holdings

    def get_confirmed_holdings(self, etf_code: str, date: str) -> List[Dict[str, Any]]:
        """
        本機回補用：date（YYYY-MM-DD）的持股，持股與基金資產兩支 API 都問到了才回。

        回傳空陣列只有一個意思：兩支都明講「查無資料」，那天休市。任何一支連不上、被擋、沒有內容，或只有一支
        說查無資料，一律丟 CathayRequestError：回補會跳過休市的日子，跳過的日子之後不會再回頭補
        （見 scripts/backfill_cathay.py）。基金資產的基準日不是 date、或規模的數字對不起來時，照樣回持股，但不帶基金規模。
        """
        fund_code = CATHAY_ETF_CODES[etf_code]
        stocks = self._ask(STOCKLIST_ENDPOINT, fund_code, date)
        assets = self._ask(ASSETS_ENDPOINT, fund_code, date)
        if all(not answer.get('success') and answer.get('returnMessage') == NO_DATA_MESSAGE
               for answer in (stocks, assets)):
            return []
        for name, answer in (('holdings', stocks), ('assets', assets)):
            if not answer.get('success') or not answer.get('result'):
                raise CathayRequestError(f"{name} API has no result: success={answer.get('success')}, "
                                         f"message={answer.get('returnMessage')}")
        holdings = self._parse_stock_list(stocks['result'], etf_code, date)
        if not holdings:
            raise CathayRequestError("holdings API has no usable rows")
        attach_fund_net_assets(holdings, f"Cathay {etf_code}", lambda: self._parse_fund_net_assets(assets, date))
        return holdings

    @staticmethod
    def _parse_stock_list(stock_list: List[Dict[str, Any]], etf_code: str, date: str) -> List[Dict[str, Any]]:
        """持股 API 的 `result` 轉成持股列；沒有股票代號的列不收。"""
        holdings = []
        for row in stock_list:
            stock_code = (row.get('stockCode') or '').strip()
            stock_name = (row.get('stockName') or '').strip()
            if not stock_code:
                continue
            try:
                shares = int(float(str(row.get('volumn') or '0').replace(',', '')))
            except (TypeError, ValueError):
                shares = 0
            try:
                weight = float(str(row.get('weights') or '0').replace('%', '').replace(',', ''))
            except (TypeError, ValueError):
                weight = 0.0
            holdings.append({
                'etf_code': etf_code,
                'stock_code': stock_code,
                'stock_name': stock_name,
                'shares': shares,
                'market_value': 0,   # API 未提供
                'weight': weight,
                'date': date,
            })
        return holdings

    def get_latest_data_date(self, etf_code: str, date: str) -> Optional[str]:
        """
        來源已經發布到哪一個基準日（YYYY-MM-DD）：以 SearchDate=date 查 GetETFAssets，回它的 `preDate`。

        date 當天還沒發布時會是前一個交易日（2026-12-16 中午實測：查 12/16 回 12/15）。
        連不上、被擋，或 date 查無資料（非交易日）時回 None。本機回補用它決定要補到哪一天。
        """
        fund_code = self._get_fund_code(etf_code)
        if not fund_code:
            return None
        try:
            return self._base_date(self._ask(ASSETS_ENDPOINT, fund_code, date))
        except CathayRequestError as e:
            logger.error(f"Cathay: request failed for the latest data date of {etf_code}: {e}")
            return None

    def _ask(self, endpoint: str, fund_code: str, date: str) -> Dict[str, Any]:
        """隔一小段時間後，以 FundCode／SearchDate 查一支 API，回傳解析後的 JSON；拿不到就丟 CathayRequestError。"""
        self._random_delay()
        return self._get_json(f"{API_BASE}{endpoint}?FundCode={fund_code}&SearchDate={date}")

    @staticmethod
    def _base_date(payload: Dict[str, Any]) -> Optional[str]:
        """GetETFAssets 回應的 `result.preDate`（YYYY/MM/DD）轉成 YYYY-MM-DD；沒有或認不得回 None。"""
        result = (payload or {}).get('result')
        if not isinstance(result, dict):
            return None
        m = re.fullmatch(r'(20\d{2})[/\-](\d{1,2})[/\-](\d{1,2})', str(result.get('preDate') or '').strip())
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None

    @staticmethod
    def _parse_fund_net_assets(payload: Dict[str, Any], data_date: str) -> Optional[float]:
        """
        GetETFAssets 回應 `result.fundNav`（基金淨資產，元，例如 "30,258,846,206"）。

        `result.preDate`（YYYY/MM/DD）是這組數字的基準日，必須等於持股日期 data_date，
        否則丟 ValueError（不採用）：未來日或當日未更新時它會靜默回較早的基準日。
        用同層的 `fundOutstandingShares` 與 `fundPerNav` 自我檢查。

        Returns:
            基金淨資產價值（元）；回應沒有 result 或 fundNav 時回 None
        """
        result = (payload or {}).get('result')
        if not isinstance(result, dict):
            return None
        net_assets = parse_amount(result.get('fundNav'))
        if net_assets is None:
            return None
        if CathayScraper._base_date(payload) != data_date:
            raise ValueError(f"GetETFAssets preDate {result.get('preDate')!r} differs from holdings date {data_date}")
        return checked_net_assets(
            net_assets,
            parse_amount(result.get('fundOutstandingShares')),
            parse_amount(result.get('fundPerNav')),
        )
