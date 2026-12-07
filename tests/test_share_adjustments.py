"""
除權調整（配股、分割）：判定規則的正反例與四種輸出的呈現。規則與門檻的由來見 .ai/guides/share-adjustments.md。

判定跨 ETF：同一資料日、兩家以上投信的 ETF 以相同比例變動。這裡用暫存資料庫走正式的
HoldingsAnalyzer 與 ReportManager，不用假的資料庫。重生報表時判定改讀來源資料庫（adjustment_db，
以 Database(read_only=True) 開）的情形也在這裡。
"""
import gc
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from src.database import Database
from src.holdings_analyzer import HoldingsAnalyzer
from src.report_manager import ReportManager

BEFORE, AFTER = "2026-08-31", "2026-09-01"   # 相鄰的兩個交易日
NAMES = {"2330": "台積電", "2885": "元大金", "6669": "緯穎"}


def build(root, issuers, positions):
    """
    issuers：{ETF: 投信}。positions：{ETF: {股票: (前一日股數, 當日股數[, 前一日權重, 當日權重])}}，
    股數 None 表示那一天沒有持有。
    """
    db = Database(str(Path(root) / "holdings.db"))
    db.insert_etf_list([dict(etf_code=code, etf_name=f"基金{code}", issuer=issuer) for code, issuer in issuers.items()])
    rows = []
    for code, stocks in positions.items():
        for stock, values in stocks.items():
            old, new, old_weight, new_weight = (*values, 1.0, 1.0)[:4]
            for day, shares, weight in ((BEFORE, old, old_weight), (AFTER, new, new_weight)):
                if shares is not None:
                    rows.append(dict(etf_code=code, stock_code=stock, stock_name=NAMES.get(stock, stock),
                                     shares=shares, weight=weight, date=day, source_dated=True))
    db.insert_holdings(rows)
    return db


# 元大金 ×1.04：00981A 整張（2,500,000 → 2,600,000）、00982A 有零股差額（123,456 → 128,394），
# 00993A 除權後又賣出 774,000 股（2,634,000 → 1,965,360，調整後基準 2,739,360）。
ODD_LOT = {"00981A": "統一", "00982A": "群益"}
WITH_TRADE = {
    "00981A": {"2885": (2_500_000, 2_600_000, 2.0, 2.0), "2330": (100_000, 120_000, 9.0, 9.5)},
    "00982A": {"2885": (123_456, 128_394)},
    "00993A": {"2885": (2_634_000, 1_965_360, 4.0, 3.0)},
}
WITH_TRADE_ISSUERS = {"00981A": "統一", "00982A": "群益", "00993A": "元大"}


class ShareAdjustmentRuleTest(unittest.TestCase):
    def detect(self, issuers, positions):
        with tempfile.TemporaryDirectory() as temp:
            found = HoldingsAnalyzer(build(temp, issuers, positions)).detect_changes_batch(list(issuers), AFTER)
        return {code: {c.stock_code: c for c in changes} for code, changes in found.items()}

    def assert_adjusted(self, change, ratio):
        self.assertEqual(change.change_type, "ADJUSTED")
        self.assertAlmostEqual(change.adjustment_ratio, ratio, places=9)
        self.assertIsNone(change.unadjusted_old_shares)

    def assert_trade(self, change, change_type):
        self.assertEqual(change.change_type, change_type)
        self.assertIsNone(change.adjustment_ratio)
        self.assertIsNone(change.unadjusted_old_shares)

    def test_same_ratio_with_an_odd_lot_difference_is_an_adjustment(self):
        found = self.detect(ODD_LOT, {"00981A": {"2885": (2_634_000, 2_739_360)},
                                      "00982A": {"2885": (1_000_000, 1_040_000)}})
        for code in ODD_LOT:
            self.assert_adjusted(found[code]["2885"], 1.04)
        # 純調整保留原始的前後股數
        self.assertEqual((found["00981A"]["2885"].old_shares, found["00981A"]["2885"].new_shares),
                         (2_634_000, 2_739_360))

    def test_whole_lot_trades_with_the_same_ratio_stay_trades(self):
        found = self.detect(ODD_LOT, {"00981A": {"2885": (20_000, 23_000)}, "00982A": {"2885": (100_000, 115_000)}})
        for code in ODD_LOT:
            self.assert_trade(found[code]["2885"], "SHARES_UP")

    def test_one_issuer_or_a_blank_issuer_is_not_enough(self):
        positions = {"00981A": {"2885": (2_634_000, 2_739_360)}, "00982A": {"2885": (1_000_000, 1_040_000)}}
        for issuers in ({"00981A": "統一", "00982A": "統一"}, {"00981A": "統一", "00982A": " "}):
            with self.subTest(issuers=issuers):
                found = self.detect(issuers, positions)
                for code in issuers:
                    self.assert_trade(found[code]["2885"], "SHARES_UP")

    def test_less_than_half_of_the_holders_is_not_an_adjustment(self):
        issuers = {"00981A": "統一", "00982A": "群益", "00983A": "元大", "00984A": "安聯", "00985A": "野村"}
        positions = {"00981A": {"2885": (2_634_000, 2_739_360)}, "00982A": {"2885": (1_000_000, 1_040_000)},
                     **{code: {"2885": (500_000, 500_000)} for code in ("00983A", "00984A", "00985A")}}
        found = self.detect(issuers, positions)
        self.assertEqual(sorted(found), ["00981A", "00982A"])
        for code in ("00981A", "00982A"):
            self.assert_trade(found[code]["2885"], "SHARES_UP")

    def test_a_one_share_difference_is_not_an_adjustment(self):
        found = self.detect(ODD_LOT, {"00981A": {"2885": (100_000, 100_001)}, "00982A": {"2885": (300_000, 300_001)}})
        for code in ODD_LOT:
            self.assert_trade(found[code]["2885"], "SHARES_UP")

    def test_whole_multiple_split_is_recognised_by_unchanged_weights(self):
        # 一股拆十股：股數放大十倍、都是整張，但市值占比不變
        split = {"00981A": {"6669": (20_000, 200_000, 2.0, 2.1)}, "00982A": {"6669": (5_000, 50_000, 1.0, 0.95)}}
        found = self.detect(ODD_LOT, split)
        for code in ODD_LOT:
            self.assert_adjusted(found[code]["6669"], 10)
        # 同樣的股數，權重也跟著放大十倍：是真的買進
        bought = {"00981A": {"6669": (20_000, 200_000, 2.0, 20.0)}, "00982A": {"6669": (5_000, 50_000, 1.0, 10.0)}}
        found = self.detect(ODD_LOT, bought)
        for code in ODD_LOT:
            self.assert_trade(found[code]["6669"], "SHARES_UP")

    def test_trade_after_an_adjustment_is_measured_from_the_adjusted_basis(self):
        found = self.detect(WITH_TRADE_ISSUERS, WITH_TRADE)
        self.assert_adjusted(found["00981A"]["2885"], 1.04)
        self.assert_adjusted(found["00982A"]["2885"], 1.04)
        self.assert_trade(found["00981A"]["2330"], "SHARES_UP")
        sold = found["00993A"]["2885"]
        self.assertEqual(sold.change_type, "SHARES_DOWN")
        self.assertEqual((sold.old_shares, sold.new_shares, sold.shares_diff), (2_739_360, 1_965_360, -774_000))
        self.assertEqual((sold.unadjusted_old_shares, sold.unadjusted_old_lots), (2_634_000, 2634.0))
        self.assertEqual(sold.old_lots, 2739.36)
        self.assertAlmostEqual(sold.lots_diff, -774.0)
        self.assertAlmostEqual(sold.adjustment_ratio, 1.04, places=9)

    def test_unchanged_holders_are_left_alone(self):
        issuers = {"00981A": "統一", "00982A": "群益", "00983A": "元大"}
        found = self.detect(issuers, {"00981A": {"2885": (2_634_000, 2_739_360)},
                                      "00982A": {"2885": (1_000_000, 1_040_000)},
                                      "00983A": {"2885": (500_000, 500_000), "2330": (10_000, 11_000)}})
        self.assert_adjusted(found["00981A"]["2885"], 1.04)
        self.assert_adjusted(found["00982A"]["2885"], 1.04)
        # 沒變的那一檔可能前一天就調整過了，不替它算出差額
        self.assertEqual(sorted(found["00983A"]), ["2330"])

    def test_a_remainder_that_is_not_whole_lots_stays_a_plain_trade(self):
        positions = dict(WITH_TRADE, **{"00993A": {"2885": (2_634_000, 2_000_123)}})
        found = self.detect(WITH_TRADE_ISSUERS, positions)
        self.assert_adjusted(found["00982A"]["2885"], 1.04)
        sold = found["00993A"]["2885"]
        self.assert_trade(sold, "SHARES_DOWN")
        self.assertEqual((sold.old_shares, sold.shares_diff), (2_634_000, -633_877))

    def test_single_fund_entry_point_agrees_and_compare_holdings_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            db = build(temp, WITH_TRADE_ISSUERS, WITH_TRADE)
            analyzer = HoldingsAnalyzer(db)
            single = {c.stock_code: c for c in analyzer.detect_changes("00993A", AFTER)}
            adjusted = {c.stock_code: c for c in analyzer.detect_changes("00981A", AFTER)}
            raw = analyzer.compare_holdings(db.get_holdings_by_date(BEFORE, "00981A"),
                                            db.get_holdings_by_date(AFTER, "00981A"))
        self.assertEqual((single["2885"].change_type, single["2885"].old_shares, single["2885"].shares_diff),
                         ("SHARES_DOWN", 2_739_360, -774_000))
        self.assert_adjusted(adjusted["2885"], 1.04)
        for change in raw:
            self.assert_trade(change, "SHARES_UP")

    def test_the_determination_follows_data_written_after_an_earlier_call(self):
        with tempfile.TemporaryDirectory() as temp:
            db = build(temp, ODD_LOT, {"00981A": {"2885": (2_634_000, 2_739_360)}})
            analyzer = HoldingsAnalyzer(db)
            alone = analyzer.detect_changes_batch(list(ODD_LOT), AFTER)
            # 另一家投信的 ETF 晚一點才寫進來：同一個分析器下一次呼叫要重新判定
            db.insert_holdings([dict(etf_code="00982A", stock_code="2885", stock_name="元大金", shares=shares,
                                     weight=1.0, date=day, source_dated=True)
                                for day, shares in ((BEFORE, 1_000_000), (AFTER, 1_040_000))])
            together = analyzer.detect_changes_batch(list(ODD_LOT), AFTER)
        self.assertIs(analyzer.adjustment_db, db)   # 沒指定 adjustment_db：判定與變動列讀同一個資料庫
        self.assert_trade(alone["00981A"][0], "SHARES_UP")
        self.assert_adjusted(together["00981A"][0], 1.04)
        self.assert_adjusted(together["00982A"][0], 1.04)

    def test_the_determination_reads_adjustment_db_while_the_rows_come_from_db(self):
        # 發布當下的資料庫：另一家投信 00982A 的當日持股還沒進來。事後的資料庫兩家都有；它的 00981A 台積電
        # 是 150,000，只用來確認變動列不從它讀。
        published = {"00981A": {"2885": (2_634_000, 2_739_360), "2330": (100_000, 120_000)},
                     "00982A": {"2885": (1_000_000, None)}}
        later = {"00981A": {"2885": (2_634_000, 2_739_360), "2330": (100_000, 150_000)},
                 "00982A": {"2885": (1_000_000, 1_040_000)}}
        with tempfile.TemporaryDirectory() as temp:
            db = build(Path(temp) / "published", ODD_LOT, published)
            current = build(Path(temp) / "current", ODD_LOT, later)
            alone = HoldingsAnalyzer(db).detect_changes_batch(list(ODD_LOT), AFTER)
            rejudged = HoldingsAnalyzer(db, adjustment_db=current).detect_changes_batch(list(ODD_LOT), AFTER)
        alone = {code: {c.stock_code: c for c in changes} for code, changes in alone.items()}
        rejudged = {code: {c.stock_code: c for c in changes} for code, changes in rejudged.items()}
        self.assert_trade(alone["00981A"]["2885"], "SHARES_UP")
        self.assert_adjusted(rejudged["00981A"]["2885"], 1.04)
        # 變動列仍取自 db：00982A 在 db 裡沒有當日持股、不會出現；00981A 的台積電是 db 的 120,000
        self.assertEqual(sorted(rejudged), ["00981A"])
        self.assert_trade(rejudged["00981A"]["2330"], "SHARES_UP")
        self.assertEqual(rejudged["00981A"]["2330"].new_shares, 120_000)


class ShareAdjustmentReportTest(unittest.TestCase):
    def publish(self, temp, issuers, positions, **kwargs):
        db = build(temp, issuers, positions)
        docs, reports = Path(temp) / "docs", Path(temp) / "reports"
        manager = ReportManager(db, reports, docs)
        manager.generate_all_reports(manager.analyzer.detect_changes_batch(list(issuers), AFTER), AFTER, **kwargs)
        return (json.loads((docs / f"data_{AFTER}.json").read_text(encoding="utf-8")),
                (reports / f"changes_{AFTER}.txt").read_text(encoding="utf-8"),
                (reports / f"changes_{AFTER}.md").read_text(encoding="utf-8"),
                (docs / f"report_{AFTER}.html").read_text(encoding="utf-8"),
                json.loads((docs / "reports_index.json").read_text(encoding="utf-8")))

    def test_adjustments_are_listed_but_never_counted(self):
        with tempfile.TemporaryDirectory() as temp:
            data, txt, md, html, index = self.publish(temp, WITH_TRADE_ISSUERS, WITH_TRADE)
        details = {e["etf_code"]: e for e in data["detailed_changes"]}

        # JSON：純調整另列、不計入任何統計；只有純調整的 00982A 仍在 detailed_changes
        self.assertEqual(data["summary"], {"total_etfs": 2, "total_changes": 2})
        self.assertEqual([(r["etf_code"], r["count"]) for r in data["change_distribution"]],
                         [("00981A", 1), ("00993A", 1)])
        self.assertEqual(sorted((s["stock_code"], s["total_adjustments"], s["net_change"]) for s in data["hot_stocks"]),
                         [("2330", 1, 20.0), ("2885", 1, -774.0)])
        self.assertEqual(details["00981A"]["total_changes"], 1)
        self.assertEqual([row["stock_code"] for row in details["00981A"]["modified"]], ["2330"])
        self.assertEqual(details["00981A"]["adjusted"], [{"stock_code": "2885", "stock_name": "元大金", "market": "TW",
                                                          "old_lots": 2500.0, "new_lots": 2600.0, "ratio": 1.04}])
        self.assertEqual((details["00982A"]["total_changes"], details["00982A"]["modified"]), (0, []))
        self.assertEqual([(r["old_lots"], r["new_lots"], r["ratio"]) for r in details["00982A"]["adjusted"]],
                         [(123.456, 128.394, 1.04)])
        self.assertNotIn("adjusted", details["00993A"])
        rebased = details["00993A"]["modified"][0]
        self.assertEqual({k: rebased[k] for k in ("old_lots", "new_lots", "diff", "direction",
                                                  "adjustment_ratio", "unadjusted_old_lots")},
                         {"old_lots": 2739.36, "new_lots": 1965.36, "diff": -774.0, "direction": "down",
                          "adjustment_ratio": 1.04, "unadjusted_old_lots": 2634.0})
        self.assertEqual((index[0]["etf_count"], index[0]["total_changes"], sorted(index[0]["etfs"])),
                         (2, 2, ["00981A", "00993A"]))
        # 索引另帶除權調整事件（研究頁比較兩期用）：純調整與調整後再買賣的列都在，一般買賣（2330）不在
        self.assertEqual(index[0]["adjustments"],
                         [{"etf": code, "date": AFTER, "stock": "2885", "ratio": 1.04}
                          for code in ("00981A", "00982A", "00993A")])

        # TXT
        self.assertIn("  除權調整 (1，不計入增減):\n    └─ 2885 元大金 持股: 2500.00張 → 2600.00張 (×1.04)", txt)
        self.assertIn("    └─ 2885 元大金 持股: 123.456張 → 128.394張 (×1.04)", txt)
        self.assertIn("    └─ 2885 元大金 持股: 2739.36張 → 1965.36張 (▼774.00張)（已排除除權調整 ×1.04，調整前 2634.00張）",
                      txt)
        self.assertIn("總計：處理 2 個ETF，發現 2 筆變動；另有 2 筆除權調整，不計入變動", txt)

        # Markdown
        self.assertIn("**本日共 2 檔 ETF 發生 2 筆變動**（另有 2 筆除權調整，不計入）", md)
        self.assertIn("<b>00982A</b> 基金00982A (0 筆變動，1 筆除權調整)", md)
        self.assertIn("### 🔄 除權調整（不計入增減）", md)
        self.assertIn("| 2885 | 元大金 | 2,500張 | 2,600張 | ×1.04 |", md)
        self.assertIn("| 2885 | 元大金 | 📉 | 2,739.36張（已排除除權調整 ×1.04，調整前 2,634張） | 1,965.36張 | -774張 |", md)
        self.assertIn("- 🔄 除權調整：", md)

        # 靜態日報
        self.assertIn("<li><span>除權調整</span><strong>2 筆</strong></li>", html)
        self.assertIn("判定為股數調整，不計入增持、減持與熱門調整股票", html)
        self.assertIn('×1.04 <small class="muted">不計入增減</small>', html)
        self.assertIn('2,739.36 張 <small class="muted">除權調整前 2,634 張 · ×1.04</small>', html)
        only = re.search(r'<details class="fund report-fund" id="etf-00982A">.*?</details>', html, re.S).group(0)
        self.assertIn("0 筆異動 · 1 筆除權調整", only)
        self.assertIn("<table", only)
        self.assertNotIn("兩期持股數量相同", only)

    def test_legacy_edition_keeps_two_decimal_lots(self):
        with tempfile.TemporaryDirectory() as temp:
            data = self.publish(temp, WITH_TRADE_ISSUERS, WITH_TRADE, report_schema=1)[0]
        details = {e["etf_code"]: e for e in data["detailed_changes"]}
        self.assertEqual(data["summary"], {"total_etfs": 2, "total_changes": 2})
        self.assertEqual([(r["old_lots"], r["new_lots"], r["ratio"]) for r in details["00982A"]["adjusted"]],
                         [(123.46, 128.39, 1.04)])
        rebased = details["00993A"]["modified"][0]
        self.assertEqual((rebased["old_lots"], rebased["diff"], rebased["direction"], rebased["unadjusted_old_lots"]),
                         (2739.36, -774.0, "down", 2634.0))

    def test_index_events_carry_the_data_date_and_the_unrounded_ratio(self):
        # 報表日比持股資料日晚一天（來源落後）：事件的日期是該檔的持股資料日。比例是判定用的那一個
        # （原股數最大的 00981A：1,283,950 / 1,234,567），不是報表上取到 6 位小數的 1.04。
        report_date = "2026-09-02"
        positions = {"00981A": {"2885": (1_234_567, 1_283_950)}, "00982A": {"2885": (500_000, 520_000)}}
        with tempfile.TemporaryDirectory() as temp:
            db = build(temp, ODD_LOT, positions)
            docs = Path(temp) / "docs"
            manager = ReportManager(db, Path(temp) / "reports", docs)
            manager.generate_all_reports(manager.analyzer.detect_changes_batch(list(ODD_LOT), report_date),
                                         report_date, report_schema=1)
            data = json.loads((docs / f"data_{report_date}.json").read_text(encoding="utf-8"))
            index = json.loads((docs / "reports_index.json").read_text(encoding="utf-8"))
        self.assertEqual([e["adjusted"][0]["ratio"] for e in data["detailed_changes"]], [1.04, 1.04])
        self.assertEqual((index[0]["date"], index[0]["etf_count"], index[0]["total_changes"], index[0]["etfs"]),
                         (report_date, 0, 0, []))
        self.assertEqual(index[0]["adjustments"],
                         [{"etf": code, "date": AFTER, "stock": "2885", "ratio": 1.0400002592}
                          for code in ("00981A", "00982A")])

    def test_a_report_without_adjustments_carries_no_new_fields(self):
        positions = {"00981A": {"2885": (20_000, 23_000), "2330": (100_000, 120_000)},
                     "00982A": {"2885": (100_000, 115_000)}}
        with tempfile.TemporaryDirectory() as temp:
            data, txt, md, html, index = self.publish(temp, ODD_LOT, positions)
        self.assertEqual(data["summary"], {"total_etfs": 2, "total_changes": 3})
        self.assertEqual((index[0]["etf_count"], index[0]["total_changes"]), (2, 3))
        self.assertEqual(set(index[0]), {"date", "etf_count", "total_changes", "etfs"})
        for entry in data["detailed_changes"]:
            self.assertEqual(set(entry), {"etf_code", "etf_name", "data_date", "total_changes",
                                          "added", "removed", "modified"})
            for row in entry["modified"]:
                self.assertEqual(set(row), {"stock_code", "stock_name", "market", "old_lots", "new_lots",
                                            "diff", "direction"})
        for text in (txt, md, html):
            self.assertNotIn("除權調整", text)
        self.assertNotIn("🔄", md)


class ReadOnlyDatabaseTest(unittest.TestCase):
    """重生報表以唯讀開來源資料庫當判定情境：檔案的位元組不可以被改動（上線前的資料庫沒有 fund_assets 表）。"""

    def test_read_only_open_never_changes_the_file(self):
        positions = {"00981A": {"2885": (2_634_000, 2_739_360)}, "00982A": {"2885": (1_000_000, 1_040_000)}}
        with tempfile.TemporaryDirectory() as temp:
            for name in ("current", "without_fund_assets"):
                with self.subTest(db=name):
                    path = Path(temp) / name / "holdings.db"
                    build(path.parent, ODD_LOT, positions)
                    if name == "without_fund_assets":
                        with closing(sqlite3.connect(path)) as con:
                            con.execute("DROP TABLE fund_assets")
                            con.commit()
                    before = path.read_bytes()
                    db = Database(str(path), read_only=True)
                    self.assertEqual([e["etf_code"] for e in db.get_active_etfs()], list(ODD_LOT))
                    self.assertEqual([(r["etf_code"], r["shares"]) for r in db.get_holdings_by_date(AFTER)],
                                     [("00981A", 2_739_360), ("00982A", 1_040_000)])
                    self.assertEqual(db.get_previous_trading_date(AFTER, "00982A"), BEFORE)
                    with self.assertRaises(sqlite3.OperationalError):
                        db.insert_etf_list([dict(etf_code="00983A", etf_name="基金00983A", issuer="元大")])
                    # 寫入失敗時那條連線沒有關，sqlite3 的連線要靠循環回收才釋放；Windows 刪不掉還開著的暫存檔
                    gc.collect()
                    with closing(db.get_connection()) as con:
                        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertEqual("fund_assets" in tables, name == "current")   # 不補建表
                    self.assertEqual(path.read_bytes(), before)
            Database(str(Path(temp) / "missing" / "holdings.db"), read_only=True)
            self.assertFalse((Path(temp) / "missing").exists())   # 不建目錄


if __name__ == "__main__":
    unittest.main()
