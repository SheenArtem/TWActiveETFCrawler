import io
import unittest
from unittest.mock import patch

import openpyxl

from src.morgan_scraper import MorganScraper


class MorganPCFTest(unittest.TestCase):
    def parse(self, *, nav=4393084001.51815, classification='Constituent Type', extra_rows=()):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(['Record Type', 'NAV Date', 'Valuation Date', 'Estimated NAV',
                      'Estimated Total Market Value'])
        sheet.append(['H', 20261201, 20261202, nav, 4304471484])
        sheet.append(['Record Type', classification, 'Constituent Ticker',
                      'Constituent Description', 'Shares or PAR Amount', 'Market Value Base'])
        sheet.append(['D', 'Equity', '2330', 'TSMC', 388000, 884640000])
        for row in extra_rows:
            sheet.append(row)
        output = io.BytesIO()
        book.save(output)
        book.close()
        with patch.object(MorganScraper, '_download_pcf', return_value=output.getvalue()):
            return MorganScraper().get_etf_holdings('00401A', '2026-12-02')

    def test_issuer_weight_and_derivatives_with_tickers(self):
        rows = self.parse(extra_rows=[
            ['D', 'Future', '6669.PLC', 'TAIEX FUTURES', 28, 257829600],
            ['D', 'Option', '1234', 'INDEX OPTION', 5, 28000],
        ])
        self.assertEqual([(r['stock_code'], r['shares'], r['weight'], r['date'], r['source_dated'])
                          for r in rows], [('2330', 388000, 20.14, '2026-12-01', True)])

    def test_unusable_nav_or_classification_rejects_snapshot(self):
        for nav in (None, 0, -1, 'NaN', 'invalid'):
            with self.subTest(nav=nav):
                self.assertEqual(self.parse(nav=nav), [])
        self.assertEqual(self.parse(classification=None), [])
        self.assertEqual(self.parse(extra_rows=[['D', None, '2454', 'MTK', 1, 2000]]), [])

    def test_invalid_equity_rejects_whole_snapshot(self):
        for ticker, shares, value in [(None, 1, 10), ('2454', None, 10), ('2454', 1, None)]:
            with self.subTest(ticker=ticker, shares=shares, value=value):
                self.assertEqual(self.parse(extra_rows=[['D', 'Equity', ticker, 'MTK', shares, value]]), [])
