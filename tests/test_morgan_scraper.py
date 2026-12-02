import io
import unittest
from unittest.mock import patch

import openpyxl

from src.morgan_scraper import MorganScraper


class MorganPCFTest(unittest.TestCase):
    def parse(self, *, nav=4393084001.51815, classification='Constituent Type', extra_rows=(), published=None):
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
        with (patch.object(MorganScraper, '_download_pcf', return_value=output.getvalue()),
              patch.object(MorganScraper, '_download_equity_sheet', return_value=published)):
            return MorganScraper().get_etf_holdings('00401A', '2026-12-02')

    @staticmethod
    def published(date='2026-12-01', code='2330', shares='388,000'):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = '基金資產 - 股票'
        sheet.append([f'基金資產 - 股票 ({date})'])
        sheet.append(['股票代碼', '股數', '金額', '權重(%)'])
        sheet.append([code, shares, '884,640,000', '20.13%'])
        output = io.BytesIO()
        book.save(output)
        book.close()
        return output.getvalue()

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

    def test_issuer_display_rounds_the_percentage_to_four_places_first(self):
        rows = self.parse(nav=3910246727, extra_rows=[['D', 'Equity', '2382', 'QUANTA', 256000, 76835000]])
        self.assertEqual(rows[1]['weight'], 1.97)

    def test_published_weights_require_matching_date_stocks_and_amounts(self):
        self.assertEqual(self.parse(published=self.published())[0]['weight'], 20.13)
        for source in (self.published(date='2026-11-30'), self.published(code='2454'),
                       self.published(shares='390,000'), b'not an xlsx'):
            with self.subTest(size=len(source)):
                self.assertEqual(self.parse(published=source), [])

    def test_invalid_equity_rejects_whole_snapshot(self):
        for ticker, shares, value in [(None, 1, 10), ('2454', None, 10), ('2454', 1, None)]:
            with self.subTest(ticker=ticker, shares=shares, value=value):
                self.assertEqual(self.parse(extra_rows=[['D', 'Equity', ticker, 'MTK', shares, value]]), [])
