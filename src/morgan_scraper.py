"""
摩根投信 ETF 爬蟲模組
直接下載 J.P. Morgan AM 在 AEM DAM 上發佈的 PCF (申購買回清單) Excel，
採用股票明細與 NAV Date，權重取自同日投信「基金資產 - 股票」公告。
"""
import io
import random
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

import openpyxl
import requests
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import REQUEST_DELAY_MIN, REQUEST_DELAY_MAX, MAX_RETRIES
from .fund_net_assets import attach_fund_net_assets, checked_net_assets, parse_amount
from .stock_markets import market_of, normalize_code


# 摩根投信 ETF 與其 ISIN (CUSIP) 對照表
# PCF Excel URL 規則：
#   https://am.jpmorgan.com/content/dam/jpm-am-aem/asiapacific/tw/zh/
#   regulatory/etf-supplement/jpm_apac_tw_etf_pcf_updates_<ETF>_<ISIN>.xlsx
MORGAN_ETF_CODES = {
    '00401A': 'TW00000401A1',  # 主動摩根台灣鑫收
}

PCF_URL_TEMPLATE = (
    'https://am.jpmorgan.com/content/dam/jpm-am-aem/asiapacific/tw/zh/'
    'regulatory/etf-supplement/jpm_apac_tw_etf_pcf_updates_{etf_code}_{isin}.xlsx'
)
PRODUCT_PAGE_TEMPLATE = (
    'https://am.jpmorgan.com/tw/zh/asset-management/twetf/products/'
    'jpmorgan-taiwan-taiwan-equity-high-income-active-etf-{isin_lower}'
)
HISTORY_URL = 'https://am.jpmorgan.com/FundsMarketingHandler/excel'


class MorganScraper:
    """摩根投信 ETF 爬蟲 (透過 PCF xlsx)"""

    def __init__(self):
        self.session = self._create_session()
        self.download_dir = Path('downloads/morgan')
        self.download_dir.mkdir(parents=True, exist_ok=True)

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

    def _headers(self, isin: str) -> Dict[str, str]:
        return {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            ),
            'Accept': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*',
            'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
            'Referer': PRODUCT_PAGE_TEMPLATE.format(isin_lower=isin.lower()),
        }

    def _random_delay(self):
        delay = random.uniform(REQUEST_DELAY_MIN, REQUEST_DELAY_MAX)
        time.sleep(delay)

    def get_all_mappings(self) -> Dict[str, str]:
        return MORGAN_ETF_CODES.copy()

    def _download_pcf(self, etf_code: str, isin: str) -> Optional[bytes]:
        url = PCF_URL_TEMPLATE.format(etf_code=etf_code, isin=isin)
        logger.info(f"Downloading Morgan PCF: {url}")
        self._random_delay()
        try:
            r = self.session.get(url, headers=self._headers(isin), timeout=30)
            r.raise_for_status()
            if not r.content or r.content[:2] != b'PK':
                logger.error(f"{etf_code}: response is not a valid xlsx (magic={r.content[:4]!r})")
                return None
            # 同步存一份做備查
            save_path = self.download_dir / f'{etf_code}_pcf.xlsx'
            save_path.write_bytes(r.content)
            logger.debug(f"Saved PCF to {save_path}")
            return r.content
        except requests.exceptions.RequestException as e:
            logger.error(f"Morgan PCF download failed for {etf_code}: {e}")
            return None

    def _download_equity_sheet(self, isin: str, announcement: str) -> Optional[bytes]:
        params = {'type': 'm12_pcf', 'cusip': isin, 'country': 'tw', 'role': 'twetf',
                  'locale': 'zh-TW', 'date': announcement}
        try:
            response = self.session.get(HISTORY_URL, params=params, headers=self._headers(isin), timeout=30)
            response.raise_for_status()
            return response.content
        except requests.RequestException as exc:
            logger.warning(f"Morgan: equity worksheet unavailable for {announcement}: {exc}")
            return None

    @staticmethod
    def _published_weights(content: bytes, data_date: str, holdings: List[Dict[str, Any]]) -> Dict[str, Decimal]:
        """核對同日投信公告；股數若逢調整，以相同市值及 NAV 權重交叉確認。"""
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        try:
            rows = iter(wb['基金資產 - 股票'].values)
            if next(rows)[0] != f'基金資產 - 股票 ({data_date})':
                raise ValueError(f'equity worksheet date differs from {data_date}')
            header = next((r for r in rows if '股票代碼' in r), ())
            for col in ('股票代碼', '股數', '金額', '權重(%)'):
                if col not in header:
                    raise ValueError(f'missing equity worksheet column {col}')
            expected = {r['stock_code']: r for r in holdings}
            published = {}
            for values in rows:
                if not any(v is not None for v in values):
                    continue
                row = dict(zip(header, values))
                code = normalize_code(row['股票代碼'])
                if code not in expected or code in published:
                    raise ValueError(f'unexpected or duplicate equity worksheet ticker {code}')
                shares = Decimal(str(row['股數']).replace(',', ''))
                market_value = Decimal(str(row['金額']).replace(',', ''))
                raw_weight = str(row['權重(%)']).strip()
                if not raw_weight.endswith('%'):
                    raise ValueError(f'unrecognized published weight for {code}')
                weight = Decimal(raw_weight[:-1])
                # 歷史分頁的金額列印至整元，PCF 保留小數。
                if (not shares.is_finite() or shares < 0 or shares != shares.to_integral_value()
                        or not market_value.is_finite()
                        or abs(market_value - Decimal(str(expected[code]['market_value']))) > Decimal('0.5')
                        or not weight.is_finite() or weight < 0):
                    raise ValueError(f'equity worksheet data differs for {code}')
                if shares != expected[code]['shares']:
                    if weight != Decimal(str(expected[code]['weight'])):
                        raise ValueError(f'equity worksheet shares and NAV weight both differ for {code}')
                    logger.warning(
                        f"Morgan {data_date} {code}: daily PCF shares {expected[code]['shares']} "
                        f"differ from published worksheet shares {shares}; market value and weight agree"
                    )
                published[code] = weight
            if published.keys() != expected.keys() or len(published) != len(holdings):
                raise ValueError('equity worksheet and daily PCF contain different sets of stocks')
            return published
        finally:
            wb.close()

    @staticmethod
    def _is_zero(raw: Any) -> bool:
        """欄位是明確的數值 0 才算；空白、文字與 NaN 都不算。"""
        try:
            return Decimal(str(raw)) == 0
        except InvalidOperation:
            return False

    @staticmethod
    def _parse_valuation_date(raw: Any) -> str:
        """將 PCF 欄位日期 (YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD / datetime) 轉成 YYYY-MM-DD。"""
        if raw is None:
            return ''
        if hasattr(raw, 'strftime'):
            return raw.strftime('%Y-%m-%d')
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)
        s = str(raw).strip()
        if not s:
            return ''
        if len(s) == 8 and s.isdigit():
            candidate = f'{s[0:4]}-{s[4:6]}-{s[6:8]}'
        else:
            m = re.fullmatch(r'(20\d{2})[/\-](\d{1,2})[/\-](\d{1,2})', s)
            if not m:
                return ''
            candidate = f'{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}'
        try:
            datetime.strptime(candidate, '%Y-%m-%d')
        except ValueError:
            return ''
        return candidate

    @classmethod
    def _extract_data_date(
        cls,
        fund_row: Optional[Dict[str, Any]],
        fallback: str,
        etf_code: str = '',
    ) -> Tuple[str, bool]:
        """
        從 PCF 表頭列 (Record Type='H') 取得持股實際基準日。

        摩根 PCF 同時提供兩個日期欄位：
        - `NAV Date`：持股／淨值基準日（即真正的資料日期，例如 20261022）。
          直接採用並標記 `source_dated=True`。即使遇上未列入日曆的臨時颱風假，
          或當日 PCF 尚未更新，寫入日期仍停留在真實持股日（UPSERT 不刷新既有
          `created_at`），不會把舊檔夾成請求日而產生假報表。
        - `Valuation Date`：次一交易日的申購買回適用日（前瞻日，例如 20261027）。
          僅在 `NAV Date` 缺漏時作退路：VD > 請求日視為當日新檔夾回請求日並標
          `source_dated=True`；VD <= 請求日視為舊檔，不標 `source_dated`。
        """
        row = fund_row or {}
        label = f"Morgan {etf_code}".strip()

        nav_date = cls._parse_valuation_date(row.get('NAV Date'))
        if nav_date:
            if nav_date != fallback:
                logger.info(
                    f"{label}: PCF NAV Date is {nav_date} (request date {fallback}); "
                    f"storing as {nav_date}"
                )
            return nav_date, True

        valuation_date = cls._parse_valuation_date(row.get('Valuation Date'))
        if not valuation_date:
            logger.warning(
                f"{label}: neither NAV Date nor Valuation Date found in PCF header; "
                f"falling back to {fallback} without source_dated"
            )
            return fallback, False
        if valuation_date > fallback:
            logger.warning(
                f"{label}: NAV Date missing, falling back to Valuation Date {valuation_date} > "
                f"request date {fallback}; clamping to {fallback}"
            )
            return fallback, True

        logger.warning(
            f"{label}: NAV Date missing and Valuation Date {valuation_date} <= "
            f"request date {fallback}; source likely not updated yet, duplicate guard stays active"
        )
        return valuation_date, False

    def get_etf_holdings(self, etf_code: str, date: str) -> List[Dict[str, Any]]:
        """
        從 PCF xlsx 解析持股清單。

        實際 date 優先取 xlsx 表頭的 `NAV Date`（持股基準日），缺漏時才退回
        `Valuation Date` 前瞻日夾回邏輯。
        """
        isin = MORGAN_ETF_CODES.get(etf_code)
        if not isin:
            logger.error(f"Morgan: ETF {etf_code} not in mapping")
            return []

        content = self._download_pcf(etf_code, isin)
        if not content:
            return []

        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        except Exception as e:
            logger.error(f"Morgan: cannot parse xlsx for {etf_code}: {e}")
            return []

        try:
            rows = list(wb.worksheets[0].values)
        finally:
            wb.close()
        if len(rows) < 4:
            logger.warning(f"Morgan: xlsx for {etf_code} has too few rows ({len(rows)})")
            return []

        # 第 1 列：fund-level 欄位名
        # 第 2 列：fund-level 資料 (Record Type='H')
        # 第 3 列：constituent 欄位名
        # 第 4 列起：D 列含股票、期貨、選擇權等標的。
        fund_header = rows[0]
        fund_data = rows[1]
        fund_row = dict(zip(fund_header, fund_data))
        actual_date, source_dated = self._extract_data_date(fund_row, date, etf_code)
        try:
            net_assets = Decimal(str(fund_row.get('Estimated NAV')))
            if not net_assets.is_finite() or net_assets <= 0:
                raise ValueError
        except (InvalidOperation, ValueError):
            logger.error(f"Morgan: missing or invalid Estimated NAV in PCF for {etf_code}")
            return []

        cons_header = rows[2]
        required = ('Constituent Type', 'Constituent Ticker', 'Constituent Description',
                    'Shares or PAR Amount', 'Market Value Base', 'Record Type')
        for k in required:
            if k not in cons_header:
                logger.error(f"Morgan: missing column '{k}' in PCF xlsx for {etf_code}")
                return []

        holdings = []
        for line, raw in enumerate(rows[3:], start=4):
            row = dict(zip(cons_header, raw))
            if row.get('Record Type') != 'D':
                continue
            kind = str(row.get('Constituent Type') or '').strip()
            if not kind:
                logger.error(f"Morgan: missing Constituent Type in PCF row {line} for {etf_code}")
                return []
            if kind.casefold() != 'equity':
                continue
            ticker = row.get('Constituent Ticker')
            if isinstance(ticker, float) and ticker.is_integer():
                ticker = int(ticker)
            stock_code = normalize_code(ticker)
            if not stock_code and self._is_zero(row.get('Market Value Base')):
                # 尚未掛牌的配股權利：沒有任何代號、市值為 0，官方股票分頁也不列（2026-12-04
                # 智邦 RTS 33 股）。只略過這一列；股票全集仍由下方的股票分頁核對把關。
                logger.warning(
                    f"Morgan: skipping PCF row {line} for {etf_code}: equity without ticker and "
                    f"with zero market value ({str(row.get('Constituent Description') or '').strip()}, "
                    f"{row.get('Shares or PAR Amount')} shares)"
                )
                continue
            if market_of(stock_code) is None:
                logger.error(f"Morgan: invalid equity ticker in PCF row {line} for {etf_code}")
                return []
            try:
                shares = Decimal(str(row.get('Shares or PAR Amount')))
                market_value = Decimal(str(row.get('Market Value Base')))
                if (not shares.is_finite() or shares < 0 or shares != shares.to_integral_value()
                        or not market_value.is_finite() or market_value < 0):
                    raise ValueError
                # 投信百分比先取小數四位才顯示兩位（例如 1.454962% 公告為 1.46%）。
                percent = (market_value * 100 / net_assets).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
                weight = percent.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            except (InvalidOperation, ValueError):
                logger.error(f"Morgan: invalid equity amounts in PCF row {line} for {etf_code}")
                return []
            holdings.append({
                'etf_code': etf_code,
                'stock_code': stock_code,
                'stock_name': str(row.get('Constituent Description') or '').strip(),
                'shares': int(shares),
                'market_value': float(market_value),
                'weight': float(weight),
                'date': actual_date,
                'source_dated': source_dated,
            })

        announcement = self._parse_valuation_date(fund_row.get('Valuation Date'))
        if source_dated and announcement and holdings:
            equity_sheet = self._download_equity_sheet(isin, announcement)
            if equity_sheet is not None:
                try:
                    published = self._published_weights(equity_sheet, actual_date, holdings)
                except Exception as exc:
                    logger.error(f"Morgan: invalid published equity worksheet for {etf_code}: {exc}")
                    return []
                for holding in holdings:
                    holding['weight'] = float(published[holding['stock_code']])

        attach_fund_net_assets(holdings, f"Morgan {etf_code}", lambda: self._parse_fund_net_assets(fund_row))
        logger.info(
            f"Morgan: parsed {len(holdings)} holdings for {etf_code} on {actual_date} "
            f"(source_dated={source_dated})"
        )
        return holdings

    @staticmethod
    def _parse_fund_net_assets(fund_row: Dict[str, Any]):
        """
        基金規模：PCF 第 2 列（Record Type='H'）的 `Estimated NAV`，就是基金淨資產（元），
        與持股同一份 PCF、同一個 NAV Date。用同一列的 `Outstanding Shares` 與
        `Estimated NAV per Share` 自我檢查（兩者缺一就不檢查）。

        Returns:
            基金淨資產價值（元）；表頭沒有 Estimated NAV 時回 None
        """
        return checked_net_assets(
            parse_amount(fund_row.get('Estimated NAV')),
            parse_amount(fund_row.get('Outstanding Shares')),
            parse_amount(fund_row.get('Estimated NAV per Share')),
        )
