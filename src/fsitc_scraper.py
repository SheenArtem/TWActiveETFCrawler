"""
第一金投信 (FSITC) 爬蟲

【資料來源原則的已知例外】原則在 AGENTS.md，完整理由見 .ai/guides/data-sources.md。
本專案優先採用官網下載檔案，但第一金官網沒有任何持股檔案可下載
（2026-08-05 實測：「檔案下載」區只有公開說明書/月報 PDF，
「申購買回清單」是頁面內分頁、由 API 動態渲染，無匯出按鈕）。

不改成解析網頁 DOM 的原因：網頁上的「資料日期」是查詢輸入框的值（今天），
不是資料實際日期；只有 API 回傳的 sdate 是真正的資料日期。
改走 DOM 會失去可靠日期來源，使 commit ce87043 修掉的日期錯位問題回歸。

已知風險：此 API 的欄位是 A/B/C/D 這種無語意代號，改版時容易無聲失效；
若日後官網提供檔案下載，或在 DOM 明確標示資料日期，應改回原則路徑。

回應尾端有三列不是持股的彙總列，A 欄是「現金/存款」「股票」「其他+負債」
（B/C 欄是金額、占比與排序值），要用 market_of() 跳過。2026-11-27 以前沒有過濾，
這三列被當成持股寫進 DB，權重合計因此長期落在 101–117%。

基金規模：Get_hd 的持股沒有基金淨資產價值，所以用同樣的參數再呼叫同一支 WebAPI 的
Get_BuySellA（申購買回清單上半部，A 欄標籤、B 欄值）。它的 sdate 是 PCF 適用日、不是基準日；
基準日寫在「YYYY-MM-DD 每基數…」標籤裡，等於持股的 sdate 才採用。2026-12-04 實測查 12/04：
Get_hd 的 sdate 是 12/03，Get_BuySellA 標「2026-12-03 每基數實際申購總價金(元)」，兩者一致。

連線逾時與重試（2026-12-16）：Get_hd 與 Get_BuySellA 都經過 _post_api()，共用同一套逾時與重試。
連線逾時 10 秒、讀取逾時 30 秒；連線中斷、逾時或 HTTP 429/500/502/503/504 就重試，
最多重試 MAX_RETRIES 次（預設 3），重試前依序等 2、4、8 秒。
依據：GitHub Actions 2026-10-20～12-16 的 83 個實際抓取的班次、166 次 Get_hd 呼叫，162 次成功，
回應時間中位數 0.62 秒、99 百分位 6.23 秒、最大 8.97 秒（12-10），已逼近原本的 10 秒上限；
最慢的都是每班的第一個請求（00994A）。失敗的 4 次全在 2026-12-15：10:27Z 的主班次與
10:43Z 的另一個班次，每班 00994A 與 00408A 各一次，都是 10 秒讀取逾時；當時 Get_hd 只呼叫一次、
沒有重試，兩檔當天沒有資料。
2026-12-16 從開發機實測：改動前的寫法在 13:01 兩檔都在 10 秒逾時（錯誤與 12-15 相同）；
13:03～14:31 把讀取逾時放寬到 120 秒取樣 36 次，有 5 次要 11.0～16.1 秒才回應，都是 HTTP 200、內容完整；
15:54 用現在的逾時實抓，00994A 的 Get_hd 花 12.5 秒拿到資料，沒有用到重試。
所以讀取逾時取 30 秒（實測最慢 16.1 秒的近兩倍）。12-15 當下是不是同一種情況無法重現，沒有驗證過。
限制：來源長時間不回應時重試救不了（單次呼叫連重試最多撐約 134 秒），要等之後的班次再試。
"""
import json
import re
import requests
import pandas as pd
from datetime import datetime
from typing import List, Dict, Any, Optional
from loguru import logger
from src.config import MAX_RETRIES
from src.utils import get_user_agent
from src.stock_markets import market_of, normalize_code
from src.fund_net_assets import attach_fund_net_assets, checked_net_assets, parse_amount
import time
import random

# 兩支 WebAPI 呼叫共用的逾時與重試條件（用在 _post_api），依據見檔案開頭「連線逾時與重試」
REQUEST_TIMEOUT = (10, 30)  # requests 的 (連線逾時, 讀取逾時)，單位秒
RETRY_STATUSES = {429, 500, 502, 503, 504}  # 回應是這些 HTTP 狀態碼時重試

class FSITCScraper:
    """第一金投信 (FSITC) 爬蟲"""
    
    BASE_URL = "https://www.fsitc.com.tw"
    API_URL = "https://www.fsitc.com.tw/WebAPI.aspx/Get_hd"
    # 申購買回清單的基金資產欄位（基金淨資產價值、單位數、單位淨值），基金規模用
    BUYSELL_API_URL = "https://www.fsitc.com.tw/WebAPI.aspx/Get_BuySellA"
    
    # 基金代碼映射 (ETF Code -> Fund ID)
    # 查法：官網首頁的 FundDetail.aspx?ID=<n> 的 n 即為此處 fund_id，
    #       開該頁確認基金全名（優「選」=00994A、優「股息」=00408A，名稱只差一字）
    FUND_ID_MAP = {
        "00994A": "182",  # 第一金台股趨勢優選主動式ETF基金
        "00408A": "183",  # 第一金台股趨勢優股息主動式ETF基金（2026/7/15 掛牌）
    }
    
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': get_user_agent(),
            'Content-Type': 'application/json; charset=utf-8',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'X-Requested-With': 'XMLHttpRequest',
            'Origin': 'https://www.fsitc.com.tw',
            'Referer': 'https://www.fsitc.com.tw/FundDetail.aspx'
        })

    def _post_api(self, url: str, payload: Dict[str, str]) -> requests.Response:
        """
        對第一金 WebAPI 發 POST，Get_hd 與 Get_BuySellA 共用：逾時用 REQUEST_TIMEOUT，失敗就重試。

        最多嘗試 MAX_RETRIES + 1 次（MAX_RETRIES 在呼叫當下才讀取；小於 0 當成 0，至少嘗試一次）。
        只有兩種情況會重試：
        - session.post 丟出 requests.ConnectionError、requests.Timeout 或 ChunkedEncodingError（連線中斷、
          連線或讀取逾時、內容傳到一半斷線；最後一種不是 ConnectionError 的子類別，所以要另外列）
        - 回應的狀態碼在 RETRY_STATUSES 裡
        第 k 次重試之前先等 2 ** k 秒（2、4、8…，沒有上限）；第一次嘗試之前、最後一次失敗之後都不等。
        每一次失敗的嘗試記一行 WARNING：哪一支 API、參數、第幾次／共幾次、原因。

        結束方式只有三種：
        a. 拿到狀態碼不在 RETRY_STATUSES 裡的回應：立刻回傳，不管是不是 200（例如 404 不重試，由呼叫端處理）
        b. 次數用完、最後一次是例外：把那個例外原樣丟出去
        c. 次數用完、最後一次是 RETRY_STATUSES 的回應：回傳那個回應，由呼叫端照非 200 處理
        其他例外（不是上面那三種）不攔，直接往外丟、不重試。

        最壞情況（預設 MAX_RETRIES=3、每次都等到讀取逾時）：4 × 30 秒加上中間等的 2 + 4 + 8 秒，
        約 134 秒才放棄；連線階段也慢的話更久（連線逾時每次 10 秒）。
        改成這樣之前，Get_hd 只試一次、10 秒就放棄。
        """
        api_name = url.rsplit('/', 1)[-1]
        attempts = max(MAX_RETRIES, 0) + 1
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                time.sleep(2 ** (attempt - 1))  # 第 k 次重試（第 k + 1 次嘗試）之前等 2 ** k 秒
            try:
                response = self.session.post(url, json=payload, timeout=REQUEST_TIMEOUT, verify=False)
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as e:
                logger.warning(f"FSITC {api_name} {payload}: attempt {attempt}/{attempts} failed: {type(e).__name__}: {e}")
                if attempt == attempts:
                    raise  # 結束方式 b
                continue
            if response.status_code not in RETRY_STATUSES:
                return response  # 結束方式 a
            logger.warning(f"FSITC {api_name} {payload}: attempt {attempt}/{attempts} failed: HTTP {response.status_code}")
        return response  # 結束方式 c：最後一次仍是 RETRY_STATUSES 的回應

    def get_etf_holdings(self, etf_code: str, date: str) -> tuple[List[Dict[str, Any]], str]:
        """
        獲取 ETF 持股明細
        
        Args:
            etf_code: ETF 代碼 (例如: 00994A)
            date: 日期 (YYYY-MM-DD)
            
        Returns:
            tuple: (持股明細列表, 實際數據日期)
        """
        fund_id = self.FUND_ID_MAP.get(etf_code)
        if not fund_id:
            logger.error(f"Unknown ETF code for FSITC: {etf_code}")
            return [], date
            
        holdings = []
        actual_date = date  # 默認使用請求日期
        try:
            # 準備請求數據
            payload = {
                "pStrFundID": fund_id,
                "pStrDate": date
            }
            
            logger.info(f"Fetching FSITC holdings for {etf_code} (ID: {fund_id}) on {date}")
            # Disable SSL verification due to certificate errors
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            
            response = self._post_api(self.API_URL, payload)
            
            if response.status_code == 200:
                try:
                    data = response.json()
                except Exception as e:
                    logger.error(f"Failed to parse JSON: {response.text[:200]}")
                    return [], date
                
                # 預期返回 {"d": "JSON string or HTML"} 或者直接是 JSON 結構
                result = data.get('d')
                
                if result is None:
                    # 如果沒有 d，嘗試直接使用 data (可能是 list 或其他結構)
                    # 檢查 data 是否為 list
                    if isinstance(data, list):
                        result = data
                    else:
                        logger.warning(f"Unexpected JSON structure: {data.keys() if isinstance(data, dict) else type(data)}")
                        return [], date
                
                # 如果 "d" 是 JSON 字串，需要再次解析
                import json
                if isinstance(result, str):
                    try:
                        # 嘗試解析 d 內容
                        if result.strip().startswith('<'): # HTML
                            holdings = self._parse_html_table(result, date)
                            # HTML格式無法提取實際日期，使用請求日期
                        else:
                            try:
                                inner_data = json.loads(result)
                                holdings, actual_date = self._parse_json_data(inner_data, date, etf_code)
                            except json.JSONDecodeError:
                                # 嘗試直接當作 HTML
                                holdings = self._parse_html_table(result, date, etf_code)
                                
                    except Exception as parse_e:
                        logger.error(f"Error parsing content: {parse_e}")
                else:
                    # 已經是 dict/list
                    holdings, actual_date = self._parse_json_data(result, date, etf_code)

                attach_fund_net_assets(holdings, f"FSITC {etf_code}",
                                       lambda: self._fetch_fund_net_assets(fund_id, date, actual_date))
                logger.info(f"Parsed {len(holdings)} holdings for {etf_code} (actual date: {actual_date})")
                
            else:
                logger.error(f"Failed to fetch data: HTTP {response.status_code}")
                
        except Exception as e:
            logger.error(f"Error fetching FSITC holdings: {e}")
            logger.exception(e)
            
        return holdings, actual_date
    
    def _parse_html_table(self, html_content: str, date: str, etf_code: str = None) -> List[Dict[str, Any]]:
        """解析 HTML 表格數據"""
        from bs4 import BeautifulSoup
        
        holdings = []
        try:
            soup = BeautifulSoup(html_content, 'html.parser')
            # 尋找表格行
            # 根據 explore，可能結構是 li > span
            rows = soup.find_all('li')
            
            for row in rows:
                spans = row.find_all('span')
                # 預期欄位: 股票代碼, 股票名稱, 持股權重, 股數
                # 需確認 span 順序
                # 通常：Code, Name, Weight, Shares
                
                if len(spans) >= 4:
                    try:
                        # 假設順序，需測試驗證
                        # span[0]: 代碼
                        # span[1]: 名稱
                        # span[2]: 權重
                        # span[3]: 股數
                        
                        code = normalize_code(spans[0].text)
                        name = spans[1].text.strip()
                        weight_str = spans[2].text.strip().replace('%', '')
                        shares_str = spans[3].text.strip().replace(',', '')
                        
                        # 只收股票代號（判定在 src/stock_markets.py）
                        if market_of(code) is not None:
                            holdings.append({
                                'etf_code': etf_code,
                                'stock_code': code,
                                'stock_name': name,
                                'shares': int(float(shares_str)) if shares_str else 0,
                                'weight': float(weight_str) if weight_str else 0.0,
                                'market_value': 0,
                                'date': date
                            })
                    except Exception as e:
                        logger.debug(f"Error parsing row: {e}")
                        continue
                        
        except Exception as e:
            logger.error(f"Error parsing HTML: {e}")
            
        return holdings

    def _parse_json_data(self, data: List[Dict], date: str, etf_code: str = None) -> tuple[List[Dict[str, Any]], str]:
        """解析 JSON 列表數據"""
        holdings = []
        # JSON keys mapping found:
        # A: StockCode
        # B: StockName
        # C: Weight (%)
        # D: Shares (with commas)
        # sdate: 實際數據日期 (YYYY-MM-DD)
        
        # 嘗試從第一筆數據中提取實際日期
        actual_date = date  # 默認使用傳入的日期
        # source_dated：只有真的讀到 sdate 才算來源日期。退回請求日期時必須維持
        # False，讓寫入層的日期錯位防護繼續生效（見 Database._reject_duplicate_snapshots）。
        source_dated = False
        if data and len(data) > 0:
            first_item = data[0]
            if 'sdate' in first_item and first_item['sdate']:
                actual_date = first_item['sdate']
                source_dated = True
                logger.info(f"Using actual date from API: {actual_date} (requested: {date})")
        
        for item in data:
            try:
                # 嘗試多種可能的 key
                code = item.get('A') or item.get('StockCode') or item.get('Code')
                name = item.get('B') or item.get('StockName') or item.get('Name')
                weight_val = item.get('C') or item.get('Rate') or item.get('Weight')
                shares_val = item.get('D') or item.get('Sheets') or item.get('Shares')

                # 不是股票代號的列（現金/存款、股票、其他+負債 三列彙總）不是持股
                if code and market_of(code) is None:
                    continue

                if code:
                    # 處理數據格式
                    shares = 0
                    if shares_val:
                        shares_str = str(shares_val).replace(',', '').strip()
                        if shares_str.replace('.', '').isdigit():
                            shares = int(float(shares_str))
                            
                    weight = 0.0
                    if weight_val:
                        weight_str = str(weight_val).replace('%', '').strip()
                        try:
                            weight = float(weight_str)
                        except ValueError:
                            pass
                            
                    holdings.append({
                        'etf_code': etf_code,
                        'stock_code': str(code).strip(),
                        'stock_name': str(name).strip(),
                        'shares': shares,
                        'weight': weight,
                        'market_value': 0,
                        'date': actual_date,  # 使用從API提取的實際日期
                        'source_dated': source_dated
                    })
            except Exception as e:
                logger.warning(f"Error parsing JSON item: {e}")
                
        return holdings, actual_date  # 返回holdings和實際使用的日期

    def _fetch_fund_net_assets(self, fund_id: str, request_date: str, data_date: str) -> Optional[float]:
        """
        基金規模：用與 Get_hd 相同的參數呼叫 Get_BuySellA，取基準日＝data_date 的基金淨資產價值。

        逾時與重試由 _post_api() 負責（與 Get_hd 同一套）。最後還是沒拿到正常回應時這裡丟例外
        （連線中斷、逾時，或 raise_for_status() 對 4xx／5xx 丟的 HTTPError），
        由 attach_fund_net_assets 記 WARNING：持股照常回傳，當天的規模缺一筆。
        """
        response = self._post_api(self.BUYSELL_API_URL, {"pStrFundID": fund_id, "pStrDate": request_date})
        response.raise_for_status()
        result = response.json().get('d')
        items = json.loads(result) if isinstance(result, str) else result
        return self._parse_fund_net_assets(items, data_date)

    @staticmethod
    def _parse_fund_net_assets(items: Any, data_date: str) -> Optional[float]:
        """
        Get_BuySellA 回應（[{sdate, A: 標籤, B: 值}, ...]）的「基金淨資產價值(元)」，例如「TWD 3,121,660,399」。

        項目的 sdate 是 PCF 適用日，不能當基準日；基準日取「YYYY-MM-DD 每基數…」標籤上的日期，
        必須唯一且等於持股資料日期 data_date，否則丟 ValueError（不採用）。
        用「已發行受益權單位總數…」與「每受益權單位淨資產價值(元)…」自我檢查。

        Returns:
            基金淨資產價值（元）；回應沒有這個欄位時回 None
        """
        fields = {str(i.get('A') or '').strip(): i.get('B') for i in items or [] if isinstance(i, dict)}

        def starting(prefix: str):
            return next((value for label, value in fields.items() if label.startswith(prefix)), None)

        net_assets = parse_amount(starting('基金淨資產價值(元)'))
        if net_assets is None:
            return None
        base_dates = set()
        for label in fields:
            m = re.match(r'(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\s*每基數', label)
            if m:
                base_dates.add(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")
        if base_dates != {data_date}:
            raise ValueError(f"PCF base dates {sorted(base_dates)} differ from holdings date {data_date}")
        return checked_net_assets(
            net_assets,
            parse_amount(starting('已發行受益權單位總數')),
            parse_amount(starting('每受益權單位淨資產價值(元)')),
        )

    def get_all_mappings(self) -> Dict[str, str]:
        """獲取所有支持的 ETF 代碼映射"""
        return self.FUND_ID_MAP
