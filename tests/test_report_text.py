import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts.pinned_reports import regenerate
from src.database import Database
from src.holdings_analyzer import HoldingChange, HoldingsAnalyzer
from src.report_manager import ReportManager


class ReportTextTest(unittest.TestCase):
    def test_one_share_changes_and_existing_whole_lot_formats(self):
        db = Mock()
        db.get_active_etfs.return_value = [{"etf_code": "00988A", "etf_name": "基金"}]
        analyzer = HoldingsAnalyzer(db)

        def positions(pairs):
            return [dict(stock_code=code, stock_name=code, shares=shares) for code, shares in pairs]

        old = positions([("2330", 35999), ("3308 HK", 1501), ("ABC US", 4), ("2408", 2000000)])
        new = positions([("2330", 36000), ("3308 HK", 1500), ("2317", 1), ("2408", 2001000)])
        changes = {"00988A": analyzer.compare_holdings(old, new)}
        txt = analyzer.generate_report(changes, "2026-11-04")
        md = analyzer.generate_markdown_report(changes, "2026-11-04")
        self.assertIn("35.999張 → 36.00張 (▲0.001張)", txt)
        self.assertIn("1.501千股 → 1.50千股 (▼0.001千股)", txt)
        self.assertIn("ABC US ABC US (昨日持股: 0.004千股)", txt)
        self.assertIn("2317 2317 (持股: 0.001張)", txt)
        self.assertIn("2000.00張 → 2001.00張 (▲1.00張)", txt)
        self.assertIn("| 2330 | 2330 | 📈 | 35.999張 | 36張 | +0.001張 |", md)
        self.assertIn("| 3308 HK | 3308 HK | 📉 | 1.501千股 | 1.5千股 | -0.001千股 |", md)
        self.assertIn("| ABC US | ABC US | 0.004千股 |", md)
        self.assertIn("| 2317 | 2317 | 0.001張 |", md)
        self.assertIn("| 2408 | 2408 | 📈 | 2,000張 | 2,001張 | +1張 |", md)

    def test_lots_only_caller(self):
        db = Mock()
        db.get_active_etfs.return_value = []
        change = HoldingChange("SHARES_DOWN", "3308 HK", "Stock", old_lots=1.51,
                               new_lots=1.5, lots_diff=-0.01)
        txt = HoldingsAnalyzer(db).generate_report({"00988A": [change]}, "2026-11-04")
        self.assertIn("1.51千股 → 1.50千股 (▼0.01千股)", txt)

    def test_refresh_only_text_preserves_legacy_edition_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db_path, docs, reports = root / "holdings.db", root / "docs", root / "reports"
            db = Database(str(db_path))
            etf = "00408A"
            day = "2026-11-04"
            db.insert_etf_list([dict(etf_code=etf, etf_name="基金")])
            for source_day, shares in [("2026-11-03", 35999), (day, 36000)]:
                db.insert_holdings([dict(etf_code=etf, stock_code="2330", stock_name="台積電",
                                         shares=shares, weight=5.0, date=source_day, source_dated=True)])
            manager = ReportManager(db, reports, docs)
            changes = manager.analyzer.detect_changes_batch([etf], day)
            manager.generate_all_reports(changes, day, report_schema=1)
            json_file, html, index = docs / f"data_{day}.json", docs / f"report_{day}.html", docs / "reports_index.json"
            published = {p: p.read_bytes() for p in (json_file, html, index)}
            legacy = json.loads(published[json_file])["detailed_changes"][0]["modified"][0]
            self.assertEqual((legacy["diff"], legacy["direction"]), (0, "down"))

            txt, md = reports / f"changes_{day}.txt", reports / f"changes_{day}.md"
            precise_txt = txt.read_text(encoding="utf-8")
            precise_md = re.sub(r"(?m)^((?:> 最後更新|- 報告生成時間)：).+$",
                                r"\g<1>2026-11-04 19:10:00", md.read_text(encoding="utf-8"))
            old_txt = precise_txt.replace("35.999張 → 36.00張 (▲0.001張)", "36.00張 → 36.00張 (▼0.00張)")
            old_md = precise_md.replace("📈 | 35.999張 | 36張 | +0.001張", "📉 | 36張 | 36張 | 0張")
            self.assertNotEqual(old_md, precise_md)
            self.assertNotEqual(old_txt, precise_txt)
            md.write_bytes(old_md.encode("utf-8"))
            txt.write_bytes(old_txt.encode("utf-8"))
            paths = dict(db_path=db_path, docs_dir=docs, reports_dir=reports)

            control = regenerate([day], write=False, **paths)[0]
            self.assertEqual((control["status"], control["identical_bytes"]), ("unchanged", False))
            preview = regenerate([day], rewrite_text=True, write=False, **paths)[0]
            self.assertEqual(preview["status"], "verified")
            self.assertEqual(md.read_bytes(), old_md.encode("utf-8"))
            self.assertEqual(txt.read_bytes(), old_txt.encode("utf-8"))
            fixed = regenerate([day], rewrite_text=True, **paths)[0]
            self.assertEqual(fixed["status"], "written")
            self.assertEqual(md.read_bytes(), precise_md.encode("utf-8"))
            self.assertEqual(txt.read_bytes(), precise_txt.encode("utf-8"))
            self.assertEqual({p: p.read_bytes() for p in published}, published)
            again = regenerate([day], rewrite_text=True, **paths)[0]
            self.assertEqual((again["status"], again["identical_bytes"]), ("unchanged", True))
