"""
國泰投信 ETF 爬蟲模組
透過官網內部 JSON API GetETFDetailStockList 抓取持股明細。

走 API 的原因與已知風險：
- 官網為前端 SPA，無獨立 PCF 檔案下載網址；頁面「匯出 Excel」亦在前端由同一支
  `GetETFDetailStockList` JSON 組裝而成。
- 此 endpoint 帶 `SearchDate` 參數，回傳每檔的 `stockCode` / `stockName` /
  `volumn`(股數) / `weights`(權重%)，市值未提供一律寫 0；非交易日或未來日回
  `success=False`、`result=None`。
- **已知風險（唯一仍依賴寫入層重複防護的來源）**：對「已到當日交易日但尚未產出當日持股」
  的查詢會靜默回傳前一交易日的持股，且回應中無任何日期欄位可辨識。因此不可標記
  `source_dated`，必須由 `Database._reject_duplicate_snapshots` 攔截未更新的重複快照。

基金規模：持股 API 沒有基金淨資產價值，另呼叫同一家的 `GetETFAssets`（同樣的 FundCode／SearchDate，
不需要瀏覽器）。它回 `preDate`（基金資產的基準日）與 `fundNav`（基金淨資產，元），等於持股日期
（請求日期）才採用。2026-12-04 實測：SearchDate=12/03 回 preDate 12/03、12/04 回 12/04、
未來日 12/07 靜默回 12/04、週六 12/05 回 success=false。
"""
import random
import re
import time
from typing import List, Dict, Any, Optional

import requests
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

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


class CathayScraper:
    """國泰投信網站 ETF 爬蟲"""

    def __init__(self):
        self.session = self._create_session()

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        import urllib3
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

    def _headers(self) -> Dict[str, str]:
        return {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
            'Origin': 'https://www.cathaysite.com.tw',
            'Referer': 'https://www.cathaysite.com.tw/',
        }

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
        """
        fund_code = self._get_fund_code(etf_code)
        if not fund_code:
            return []

        url = f"{API_BASE}{STOCKLIST_ENDPOINT}?FundCode={fund_code}&SearchDate={date}"
        logger.info(f"Cathay: fetching {etf_code} (FundCode={fund_code}) for {date}")
        self._random_delay()
        try:
            r = self.session.get(url, headers=self._headers(), timeout=30, verify=False)
            r.raise_for_status()
            data = r.json()
        except requests.exceptions.RequestException as e:
            logger.error(f"Cathay: request failed for {etf_code} on {date}: {e}")
            return []
        except ValueError as e:
            logger.error(f"Cathay: JSON parse failed for {etf_code} on {date}: {e}")
            return []

        if not data.get('success'):
            logger.warning(f"Cathay: API non-success for {etf_code} on {date}: {data.get('returnMessage')}")
            return []

        stock_list = data.get('result')
        if not stock_list:
            # 非交易日或當日尚無資料, result 為 null
            logger.info(f"Cathay: no holdings for {etf_code} on {date} (non-trading day?)")
            return []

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

        attach_fund_net_assets(holdings, f"Cathay {etf_code}",
                               lambda: self._fetch_fund_net_assets(fund_code, date))
        logger.info(f"Cathay: parsed {len(holdings)} holdings for {etf_code} on {date}")
        return holdings

    def _fetch_fund_net_assets(self, fund_code: str, date: str) -> Optional[float]:
        """基金規模：以同樣的 FundCode／SearchDate 呼叫 GetETFAssets，取 preDate＝date 的基金淨資產。"""
        url = f"{API_BASE}{ASSETS_ENDPOINT}?FundCode={fund_code}&SearchDate={date}"
        self._random_delay()
        r = self.session.get(url, headers=self._headers(), timeout=30, verify=False)
        r.raise_for_status()
        return self._parse_fund_net_assets(r.json(), date)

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
        m = re.fullmatch(r'(20\d{2})[/\-](\d{1,2})[/\-](\d{1,2})', str(result.get('preDate') or '').strip())
        base_date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None
        if base_date != data_date:
            raise ValueError(f"GetETFAssets preDate {result.get('preDate')!r} differs from holdings date {data_date}")
        return checked_net_assets(
            net_assets,
            parse_amount(result.get('fundOutstandingShares')),
            parse_amount(result.get('fundPerNav')),
        )
