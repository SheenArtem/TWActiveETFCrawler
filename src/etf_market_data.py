"""
ETF 市場資料模組 - 從證交所及 Yahoo Finance 取得 ETF 基金規模、市價、成交金額等資訊
"""
import json
import os
import re
import requests
import time
import urllib3
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from tempfile import mkstemp
from typing import Dict, List, Any
from loguru import logger
from fake_useragent import UserAgent

from .trading_calendar import last_trading_day

# Yahoo 基金概況請求沿用既有的憑證處理。
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class ETFMarketDataFetcher:
    """從 TWSE 取得 ETF 市場資料（市價、成交金額、漲跌等）"""

    TWSE_DAILY_QUOTES_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"

    def __init__(self, output_dir: Path = None):
        self.output_dir = output_dir or Path("docs")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ua = UserAgent()

    def _get_headers(self) -> dict:
        return {
            "User-Agent": self.ua.random,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "https://www.twse.com.tw/",
        }

    def fetch_stock_day_all(self, quote_day: date | None = None) -> Dict[str, Dict[str, Any]]:
        """取證交所指定交易日的 ETF 收盤行情，所有價量取自同一張表。"""
        if quote_day is None:
            # 與 main.py 班次同一天。Runner 的 UTC 晚班可能在台灣隔日清晨才執行。
            quote_day = datetime.now().date()
        target = last_trading_day(quote_day)
        requested = target.strftime("%Y%m%d")
        response = requests.get(
            self.TWSE_DAILY_QUOTES_URL,
            params={"date": requested, "type": "0099P", "response": "json"},
            headers=self._get_headers(),
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("stat") != "OK" or payload.get("date") != requested:
            raise ValueError(f"TWSE has no dated closing report for {target}: "
                             f"{payload.get('stat')} (date={payload.get('date')})")
        source_date = datetime.strptime(payload["date"], "%Y%m%d").date().isoformat()
        fields = {"證券代號", "證券名稱", "成交股數", "成交金額", "成交筆數", "開盤價",
                  "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差"}
        table = next((t for t in payload.get("tables", [])
                      if fields.issubset(t.get("fields", []))), None)
        if not table or not table.get("data"):
            raise ValueError(f"TWSE ETF closing table is missing for {source_date}")

        def number(value, parse=float):
            text = str(value).strip().replace(",", "")
            return None if text in ("", "--", "---") else parse(text)

        quotes = {}
        for cells in table["data"]:
            row = dict(zip(table["fields"], cells, strict=True))
            close = number(row["收盤價"])
            sign = re.sub(r"<[^>]+>", "", row["漲跌(+/-)"]).strip()
            # 證交所 X 表示不比價，無成交亦無收盤漲跌。
            change = None
            if close is not None and sign in ("+", "-", ""):
                delta = number(row["漲跌價差"])
                if delta is not None:
                    change = -delta if sign == "-" else delta
            quotes[row["證券代號"]] = {
                "name": row["證券名稱"], "quote_date": source_date,
                "open": number(row["開盤價"]), "high": number(row["最高價"]),
                "low": number(row["最低價"]), "close": close, "change": change,
                "trade_volume": number(row["成交股數"], int),
                "trade_value": number(row["成交金額"], int),
                "transaction": number(row["成交筆數"], int),
            }
        logger.info(f"Fetched TWSE ETF closing quotes for {source_date}: {len(quotes)}")
        return quotes

    def fetch_yahoo_fund_size(self, etf_codes: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        從 Yahoo Finance TW 的 profile 頁面爬取 ETF 基金規模 (totalAssets)

        Yahoo Finance 的 profile 頁面 HTML 中內嵌了 totalAssets 欄位，
        可透過簡單的 HTTP GET + regex 擷取，無需 Playwright。

        Args:
            etf_codes: ETF 代碼列表

        Returns:
            Dict[str, Dict]: ETF 代碼 -> {total_assets, total_assets_date}
        """
        results = {}
        yahoo_url = "https://tw.stock.yahoo.com/quote/{code}/profile"

        logger.info(f"Fetching fund size from Yahoo Finance for {len(etf_codes)} ETFs")

        for i, code in enumerate(etf_codes):
            try:
                url = yahoo_url.format(code=code)
                resp = requests.get(
                    url,
                    headers={
                        "User-Agent": self.ua.random,
                        "Accept": "text/html,application/xhtml+xml",
                        "Accept-Language": "zh-TW,zh;q=0.9",
                    },
                    timeout=15,
                    verify=False,
                )
                resp.raise_for_status()
                html = resp.text

                # 擷取 totalAssets（基金總資產，單位：元）
                m_assets = re.search(r'"totalAssets":"([^"]+)"', html)
                total_assets = 0
                if m_assets:
                    try:
                        total_assets = float(m_assets.group(1))
                    except ValueError:
                        pass

                # 擷取 totalAssetsDate（資產日期）
                m_date = re.search(r'"totalAssetsDate":"([^"]+)"', html)
                assets_date = ""
                if m_date:
                    assets_date = m_date.group(1).replace("\\u002F", "/")

                if total_assets > 0:
                    results[code] = {
                        "total_assets": total_assets,
                        "total_assets_billion": round(total_assets / 1e8, 2),  # 億元
                        "total_assets_date": assets_date,
                    }
                    logger.debug(
                        f"{code}: totalAssets={total_assets/1e8:.2f} 億 ({assets_date})"
                    )

                # 禮貌性延遲，避免被封鎖
                if i < len(etf_codes) - 1:
                    time.sleep(0.5)

            except Exception as e:
                logger.warning(f"Failed to fetch Yahoo Finance data for {code}: {e}")

        logger.info(f"Fetched fund size for {len(results)}/{len(etf_codes)} ETFs from Yahoo Finance")
        return results

    def get_etf_market_data(self, tracked_etf_codes: List[str]) -> List[Dict[str, Any]]:
        """
        取得追蹤中的 ETF 逐檔收盤行情與基金規模，各自附來源日期。
        回傳清單以基金規模、成交金額降序排列。
        """
        tracked = sorted(set(tracked_etf_codes))
        if not tracked:
            return []
        quotes = self.fetch_stock_day_all()
        if not any(code in quotes for code in tracked):
            raise ValueError("TWSE closing report contains none of the tracked ETFs")
        fund_sizes = self.fetch_yahoo_fund_size(tracked)
        result = []
        for code in tracked:
            quote = quotes.get(code, {})
            close = quote.get("close")
            change = quote.get("change")
            previous = close - change if close is not None and change is not None else None
            volume = quote.get("trade_volume")
            value = quote.get("trade_value")
            size = fund_sizes.get(code, {})
            result.append({
                "etf_code": code, "etf_name": quote.get("name", code),
                "quote_date": quote.get("quote_date"),
                "open": quote.get("open"), "price": close, "change": change,
                "change_pct": round(change / previous * 100, 2) if previous else None,
                "trade_value": value,
                "trade_value_billion": round(value / 1e8, 2) if value is not None else None,
                "trade_volume": volume,
                "trade_volume_lots": volume // 1000 if volume is not None else None,
                "high": quote.get("high"), "low": quote.get("low"),
                "aum": size.get("total_assets", 0),
                "aum_billion": size.get("total_assets_billion", 0),
                "aum_date": size.get("total_assets_date", ""),
            })
        result.sort(key=lambda row: (row["aum_billion"], row["trade_value"] or 0), reverse=True)

        logger.info(f"Compiled market data for {len(result)} tracked ETFs")
        return result

    def save_market_data(self, tracked_etf_codes: List[str], etf_info_dict: Dict[str, str] = None) -> Path:
        """
        取得並儲存 ETF 市場資料為 JSON

        Args:
            tracked_etf_codes: 追蹤中的 ETF 代碼列表
            etf_info_dict: ETF 代碼 -> 名稱 對照（用於補充名稱）

        Returns:
            Path: JSON 檔案路徑
        """
        market_data = self.get_etf_market_data(tracked_etf_codes)

        # 用 etf_info_dict 補充名稱
        if etf_info_dict:
            for item in market_data:
                code = item["etf_code"]
                if code in etf_info_dict and (
                    not item.get("etf_name") or item["etf_name"] == code
                ):
                    item["etf_name"] = etf_info_dict[code]

        output = {
            # tz-aware UTC 轉台北，主機是否為 UTC 都正確(本機 UTC+8 用舊式 now()+8h 會多加 8h 變隔日)。
            "update_time": datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            "etf_count": len(market_data),
            "data": market_data,
        }

        output_file = self.output_dir / "etf_market_data.json"
        descriptor, name = mkstemp(dir=self.output_dir, prefix=".etf-market-data-", suffix=".tmp")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as f:
                json.dump(output, f, ensure_ascii=False, indent=2, allow_nan=False)
            temporary.replace(output_file)
        finally:
            temporary.unlink(missing_ok=True)

        logger.info(f"ETF market data saved to {output_file}")
        return output_file
