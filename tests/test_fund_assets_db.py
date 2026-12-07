"""基金規模（fund_assets）：Database.insert_holdings() 跟著持股寫入、把關，以及 get_latest_fund_assets()。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from loguru import logger

from src.database import Database


def rows(etf, date, size=None, items=(("2330", 1000, 9.5), ("2454", 500, 4.2)), source_dated=True):
    out = []
    for code, shares, weight in items:
        row = {"etf_code": etf, "stock_code": code, "stock_name": code, "shares": shares,
               "market_value": 0, "weight": weight, "date": date, "source_dated": source_dated}
        if size is not None:
            row["fund_net_assets"] = size
        out.append(row)
    return out


class FundAssetsTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.db = Database(str(Path(work.name) / "fund.db"))
        self.warnings = []
        handler = logger.add(lambda message: self.warnings.append(str(message)), level="WARNING")
        self.addCleanup(logger.remove, handler)

    def sizes(self, etf):
        conn = self.db.get_connection()
        try:
            return conn.execute("select date, net_assets from fund_assets where etf_code=? order by date",
                                (etf,)).fetchall()
        finally:
            conn.close()

    def holdings_count(self, etf, date):
        conn = self.db.get_connection()
        try:
            return conn.execute("select count(*) from holdings where etf_code=? and date=?", (etf, date)).fetchone()[0]
        finally:
            conn.close()

    def test_fund_size_is_written_with_the_holdings_and_return_value_is_unchanged(self):
        written = self.db.insert_holdings(rows("00981A", "2026-12-04", 286904134162))
        self.assertEqual(written, 2)
        self.assertEqual(self.holdings_count("00981A", "2026-12-04"), 2)
        self.assertEqual(self.sizes("00981A"), [("2026-12-04", 286904134162.0)])

    def test_rows_without_fund_size_write_holdings_only(self):
        self.assertEqual(self.db.insert_holdings(rows("00981A", "2026-12-04")), 2)
        self.assertEqual(self.sizes("00981A"), [])
        self.assertEqual(self.warnings, [])

    def test_group_rejected_by_the_duplicate_guard_writes_no_fund_size(self):
        with patch("src.database.REJECT_DUPLICATE_OF_PREVIOUS_DAY", True):
            self.db.insert_holdings(rows("00400A", "2026-12-03", 31404560545, source_dated=False))
            # 隔天內容逐列相同、日期來自請求日期：防護擋掉整組，規模也不能寫
            written = self.db.insert_holdings(rows("00400A", "2026-12-04", 30258846206, source_dated=False))
        self.assertEqual(written, 0)
        self.assertEqual(self.holdings_count("00400A", "2026-12-04"), 0)
        self.assertEqual(self.sizes("00400A"), [("2026-12-03", 31404560545.0)])

    def test_inconsistent_rows_in_a_group_are_not_written(self):
        mixed = rows("00403A", "2026-12-04", 125362483310)
        mixed[1]["fund_net_assets"] = 125362483311
        partial = rows("00403A", "2026-12-03", 129364693446)
        del partial[1]["fund_net_assets"]
        for group in (mixed, partial):
            with self.subTest(date=group[0]["date"]):
                self.assertEqual(self.db.insert_holdings(group), 2)  # 持股照寫
        self.assertEqual(self.sizes("00403A"), [])
        self.assertEqual(sum("inconsistent" in w for w in self.warnings), 2)

    def test_value_that_is_not_a_finite_amount_in_range_is_not_written(self):
        values = (float("nan"), float("inf"), -5e9, 0, 9_999_999, 1.0000001e13, "3612663824", True)
        for day, value in enumerate(values, start=10):
            with self.subTest(value=value):
                self.warnings.clear()
                self.assertEqual(self.db.insert_holdings(rows("00404A", f"2026-11-{day}", value)), 2)
                self.assertEqual(self.sizes("00404A"), [])
                self.assertEqual(len(self.warnings), 1)
        self.db.insert_holdings(rows("00404A", "2026-12-04", 1e7))  # 下限本身可以寫
        self.assertEqual(self.sizes("00404A"), [("2026-12-04", 1e7)])

    def test_jump_against_a_recent_value_is_not_written(self):
        self.db.insert_holdings(rows("00407A", "2026-12-01", 20_000_000_000))
        for value in (60_000_000_001, 6_666_666_666):  # 超過 3 倍、低於 1/3
            with self.subTest(value=value):
                self.warnings.clear()
                self.db.insert_holdings(rows("00407A", "2026-12-04", value))
                self.assertEqual(self.sizes("00407A"), [("2026-12-01", 20_000_000_000.0)])
                self.assertEqual(len(self.warnings), 1)
        self.db.insert_holdings(rows("00407A", "2026-12-04", 59_000_000_000))  # 3 倍以內照寫
        self.assertEqual(self.sizes("00407A")[-1], ("2026-12-04", 59_000_000_000.0))

    def test_value_older_than_seven_days_is_not_compared(self):
        self.db.insert_holdings(rows("00410A", "2026-11-26", 2_000_000_000))
        self.db.insert_holdings(rows("00410A", "2026-12-04", 21_000_000_000))  # 相隔 8 天：不比
        self.assertEqual(self.sizes("00410A"), [("2026-11-26", 2e9), ("2026-12-04", 2.1e10)])

    def test_rewrite_updates_the_value_and_keeps_created_at(self):
        self.db.insert_holdings(rows("00982A", "2026-12-04", 42650738945))
        conn = self.db.get_connection()
        conn.execute("update fund_assets set created_at='2026-12-04 10:25:00'")
        conn.commit()
        conn.close()
        self.db.insert_holdings(rows("00982A", "2026-12-04", 42650738946))
        conn = self.db.get_connection()
        try:
            got = conn.execute("select net_assets, created_at from fund_assets").fetchall()
        finally:
            conn.close()
        self.assertEqual(got, [(42650738946.0, "2026-12-04 10:25:00")])

    def test_latest_fund_size_respects_the_date_limit(self):
        for date, value in (("2026-12-02", 1.1e10), ("2026-12-03", 1.2e10), ("2026-12-04", 1.3e10)):
            self.db.insert_holdings(rows("00415A", date, value))
        self.db.insert_holdings(rows("00999A", "2026-12-02", 9.5e9))
        self.assertEqual(self.db.get_latest_fund_assets("2026-12-03"), {
            "00415A": {"date": "2026-12-03", "net_assets": 1.2e10},
            "00999A": {"date": "2026-12-02", "net_assets": 9.5e9},
        })
        self.assertEqual(self.db.get_latest_fund_assets("2026-12-04")["00415A"]["date"], "2026-12-04")
        self.assertEqual(self.db.get_latest_fund_assets("2026-12-01"), {})


if __name__ == "__main__":
    unittest.main()
