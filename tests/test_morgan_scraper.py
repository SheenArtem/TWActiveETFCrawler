import io
import unittest
from unittest.mock import patch

import openpyxl

from src.morgan_scraper import MorganScraper


class MorganPCFTest(unittest.TestCase):
    def parse(self, *, nav=4393084001.51815, classification='Constituent Type', extra_rows=(),
              published=None, nav_date=20261201, valuation_date=20261202,
              equity=('D', 'Equity', '2330', 'TSMC', 388000, 884640000)):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(['Record Type', 'NAV Date', 'Valuation Date', 'Estimated NAV',
                      'Estimated Total Market Value'])
        sheet.append(['H', nav_date, valuation_date, nav, 4304471484])
        sheet.append(['Record Type', classification, 'Constituent Ticker',
                      'Constituent Description', 'Shares or PAR Amount', 'Market Value Base'])
        sheet.append(equity)
        for row in extra_rows:
            sheet.append(row)
        output = io.BytesIO()
        book.save(output)
        book.close()
        with (patch.object(MorganScraper, '_download_pcf', return_value=output.getvalue()),
              patch.object(MorganScraper, '_download_equity_sheet', return_value=published)):
            return MorganScraper().get_etf_holdings('00401A', MorganScraper._parse_valuation_date(valuation_date))

    @staticmethod
    def published(date='2026-12-01', code='2330', shares='388,000', value='884,640,000', weight='20.13%'):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = '基金資產 - 股票'
        sheet.append([f'基金資產 - 股票 ({date})'])
        sheet.append(['股票代碼', '股數', '金額', '權重(%)'])
        sheet.append([code, shares, value, weight])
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

    def test_split_adjusted_shares_require_matching_stock_value_and_nav_weight(self):
        # 2026-08-07 寶雅，兩份投信檔的股數差十倍，市值與公告權重一致。
        pcf = dict(nav=2992413651, nav_date=20260807, valuation_date=20260810,
                   equity=('D', 'Equity', '5904', 'POYA', 270000, 19440000))
        sheet = dict(date='2026-08-07', code='5904', shares='27,000', value='19,440,000', weight='0.65%')
        rows = self.parse(**pcf, published=self.published(**sheet))
        self.assertEqual([(r['shares'], r['weight'], r['date']) for r in rows], [(270000, 0.65, '2026-08-07')])
        for mismatch in ({'weight': '0.64%'}, {'value': '19,430,000'}):
            with self.subTest(mismatch=mismatch):
                self.assertEqual(self.parse(**pcf, published=self.published(**(sheet | mismatch))), [])

    def test_invalid_equity_rejects_whole_snapshot(self):
        for ticker, shares, value in [(None, 1, 10), ('2454', None, 10), ('2454', 1, None),
                                      (None, 1, None), ('RTS', 1, 0)]:
            with self.subTest(ticker=ticker, shares=shares, value=value):
                self.assertEqual(self.parse(extra_rows=[['D', 'Equity', ticker, 'MTK', shares, value]]), [])

    def test_unlisted_rights_without_ticker_or_value_are_left_out(self):
        # 2026-12-04 智邦配股權利：沒有任何代號、市值 0，官方股票分頁也不列這一列。
        rights = ['D', 'Equity', None, 'ACCTON TECHNOLOGY CORP RTS (JAN2027)', 33, 0]
        self.assertEqual([(r['stock_code'], r['weight']) for r in self.parse(extra_rows=[rights])],
                         [('2330', 20.14)])
        self.assertEqual([(r['stock_code'], r['weight'])
                          for r in self.parse(extra_rows=[rights], published=self.published())],
                         [('2330', 20.13)])
