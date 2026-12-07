"""Exchange closing quotes retain a single source date through the public JSON."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from src.etf_market_data import ETFMarketDataFetcher


FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價",
          "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差"]
ROWS = [
    ["00981A", "主動統一台股增長", "423,352,139", "73,650", "9,897,819,133",
     "24.21", "24.22", "22.67", "22.90", "<p style= color:green>-</p>", "0.58"],
    ["00406A", "主動中信台灣收益", "934,545,438", "141,269", "6,562,021,361",
     "7.26", "7.27", "6.84", "6.86", "<p>X</p>", "0.00"],
    ["00625K", "無成交", "0", "0", "0", "--", "--", "--", "--", "<p> </p>", "0.00"],
]


def daily_report(day):
    return {"stat": "OK", "date": day, "tables": [
        {}, {"fields": ["指數"], "data": [["1,000"]]}, {"fields": FIELDS, "data": ROWS}, {},
    ]}


class ClosingQuotesTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.output = Path(work.name) / "etf_market_data.json"
        self.fetcher = ETFMarketDataFetcher(Path(work.name))
        # 基金規模由資料庫供應（Database.get_latest_fund_assets 的形狀）
        self.sizes = {"00981A": {"date": "2026-12-02", "net_assets": 297500000000.0}}
        self.clock = self.enterContext(patch("src.etf_market_data.datetime", wraps=datetime))
        self.clock.now.return_value = datetime(2026, 12, 2, 19, tzinfo=timezone(timedelta(hours=8)))

    def test_published_prices_volume_and_value_share_the_closing_date(self):
        def exchange_response(url, **kwargs):
            if "STOCK_DAY_ALL" in url:
                # The OpenData feed still contains 12/1 when the live quote already shows 12/2.
                body = [{"Code": "00981A", "Name": "主動統一台股增長", "Date": "1151201",
                         "ClosingPrice": "23.48", "Change": "0.44", "OpeningPrice": "23.26",
                         "HighestPrice": "24.03", "LowestPrice": "23.07",
                         "TradeVolume": "445216838", "TradeValue": "10485008889"}]
            elif "getStockInfo" in url:
                body = {"msgArray": [{"c": "00981A", "d": "20261202", "z": "22.90", "y": "23.48"}]}
            else:
                self.assertEqual(url, ETFMarketDataFetcher.TWSE_DAILY_QUOTES_URL)
                self.assertEqual(kwargs["params"]["date"], "20261202")
                body = daily_report("20261202")
            return Mock(json=lambda: body)

        codes = ["00981A", "00406A", "00625K", "00499A"]
        with patch("src.etf_market_data.requests.get", side_effect=exchange_response):
            self.fetcher.save_market_data(codes, {"00499A": "尚無行情"}, self.sizes)
        payload = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(payload["etf_count"], len(codes))
        rows = {row["etf_code"]: row for row in payload["data"]}
        actual = rows["00981A"]
        expected = {"quote_date": "2026-12-02", "open": 24.21, "price": 22.90,
                    "high": 24.22, "low": 22.67, "change": -0.58, "change_pct": -2.47,
                    "trade_volume": 423352139, "trade_volume_lots": 423352,
                    "trade_value": 9897819133, "trade_value_billion": 98.98,
                    "aum": 297500000000, "aum_billion": 2975, "aum_date": "2026/12/02"}
        self.assertEqual({key: actual[key] for key in expected}, expected)
        # 沒有規模的 ETF 維持 0／空字串；排序仍以規模在前
        self.assertEqual({key: rows["00406A"][key] for key in ("aum", "aum_billion", "aum_date")},
                         {"aum": 0, "aum_billion": 0, "aum_date": ""})
        self.assertEqual(payload["data"][0]["etf_code"], "00981A")
        self.assertIsNone(rows["00406A"]["change"])  # 交易所標記 X（不比價）
        self.assertIsNone(rows["00406A"]["change_pct"])
        self.assertEqual(rows["00625K"]["trade_volume"], 0)
        self.assertIsNone(rows["00625K"]["price"])
        self.assertEqual(rows["00499A"]["etf_name"], "尚無行情")
        self.assertIsNone(rows["00499A"]["quote_date"])
        self.assertIsNone(rows["00499A"]["trade_value"])

    def test_mislabeled_or_unavailable_response_preserves_published_file(self):
        self.output.write_bytes(b'{"update_time": "previous edition"}')
        for body in (daily_report("20261201"), {"stat": "no data"}, {"stat": "OK", "date": "20261202"}):
            with self.subTest(body=body), patch("src.etf_market_data.requests.get",
                                               return_value=Mock(json=lambda: body)):
                with self.assertRaises(ValueError):
                    self.fetcher.save_market_data(["00981A"])
                self.assertEqual(self.output.read_bytes(), b'{"update_time": "previous edition"}')

    def test_weekend_requests_fridays_dated_report(self):
        self.clock.now.return_value = datetime(2026, 12, 5, 19, tzinfo=timezone(timedelta(hours=8)))
        with patch("src.etf_market_data.requests.get",
                   return_value=Mock(json=lambda: daily_report("20261204"))) as exchange:
            quotes = self.fetcher.fetch_stock_day_all()
        self.assertEqual(exchange.call_args.kwargs["params"]["date"], "20261204")
        self.assertEqual(quotes["00981A"]["quote_date"], "2026-12-04")

    def test_delayed_runner_uses_the_same_utc_day_as_the_holdings_job(self):
        instant = datetime(2026, 12, 2, 21, tzinfo=timezone.utc)
        # Ubuntu runner local time is UTC. In Taipei this instant is 12/3 at 05:00.
        def runner_now(tz=None):
            return instant.replace(tzinfo=None) if tz is None else instant.astimezone(tz)
        self.clock.now.side_effect = runner_now
        with patch("src.etf_market_data.requests.get",
                   return_value=Mock(json=lambda: daily_report("20261202"))) as exchange:
            self.fetcher.fetch_stock_day_all()
        self.assertEqual(exchange.call_args.kwargs["params"]["date"], "20261202")

    def test_interrupted_write_preserves_published_file(self):
        self.output.write_bytes(b'{"update_time": "previous edition"}')

        def interrupted_dump(data, stream, **kwargs):
            stream.write('{"update_time":')
            raise OSError("interrupted write")

        with patch.object(self.fetcher, "get_etf_market_data", return_value=[]), \
             patch("src.etf_market_data.json.dump", side_effect=interrupted_dump):
            with self.assertRaises(OSError):
                self.fetcher.save_market_data(["00981A"])
        self.assertEqual(self.output.read_bytes(), b'{"update_time": "previous edition"}')
        self.assertEqual(list(self.output.parent.glob("*.tmp")), [])
