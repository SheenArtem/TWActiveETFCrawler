"""
基金規模解析：各 scraper 從已抓到的申購買回清單內容讀「基金淨資產價值」。

正例都節錄自 2026-12-04 實際抓到的來源內容（數字未改），另各附一個欄位不存在的樣本（回 None）。
全部離線：要連網的地方都換成替身。
"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import openpyxl
import pandas as pd
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError

from src.abfunds_scraper import ABFundsScraper
from src.allianz_scraper import AllianzScraper
from src.capital_scraper import CapitalScraper
from src.cathay_scraper import CathayRequestError, CathayScraper
from src.ctbc_scraper import CTBCScraper
from src.ezmoney_scraper import EZMoneyScraper
from src.fhtrust_scraper import FHTrustScraper
from src.fsitc_scraper import FSITCScraper
from src.fubon_scraper import FubonScraper
from src.fund_net_assets import (FUND_NET_ASSETS_KEY, attach_fund_net_assets, checked_net_assets,
                                 parse_amount)
from src.kgi_scraper import KGIScraper
from src.megafunds_scraper import MegaFundsScraper
from src.morgan_scraper import MorganScraper
from src.nomura_scraper import NomuraScraper
from src.sinopac_scraper import SinoPacScraper
from src.tsit_scraper import TSITScraper


def soup(html):
    return BeautifulSoup(html, 'html.parser')


def xlsx_bytes(rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    output = io.BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


class SharedHelpersTest(unittest.TestCase):
    def test_parse_amount_accepts_currency_prefixes_separators_and_negative_forms(self):
        cases = {'TWD$20,610,920,008': 20610920008, 'TWD$ 5,063,266,993': 5063266993,
                 'NT$\xa010.23': 10.23, '新台幣 3,612,663,824': 3612663824, 'NTD 8.47': 8.47,
                 '(7,000,000)': -7000000, '-14,500,000': -14500000, '16767587047': 16767587047,
                 4338635374.31195: 4338635374.31195}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(parse_amount(raw), expected)
        for raw in (None, '', '—', True, float('nan'), float('inf')):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_amount(raw))

    def test_self_check_uses_units_and_nav_per_unit(self):
        # 規格例：凱基 12/03 21,548,335,686 ÷ 2,654,739,000 ＝ 8.1169，公告 8.12
        self.assertEqual(checked_net_assets(21548335686.0, 2654739000, 8.12), 21548335686)
        self.assertIsInstance(checked_net_assets(21548335686.0, 2654739000, 8.12), int)
        self.assertEqual(checked_net_assets(4338635374.31195), 4338635374.31195)
        self.assertIsNone(checked_net_assets(None, 2654739000, 8.12))
        with self.assertRaises(ValueError):
            checked_net_assets(21548335686, 2654739000, 8.13)

    def test_attach_never_changes_the_holdings_when_reading_fails(self):
        rows = [{'stock_code': '2330', 'shares': 1}, {'stock_code': '2454', 'shares': 2}]
        self.assertIs(attach_fund_net_assets(rows, 'X', lambda: 1 / 0), rows)
        self.assertEqual(rows, [{'stock_code': '2330', 'shares': 1}, {'stock_code': '2454', 'shares': 2}])
        attach_fund_net_assets(rows, 'X', lambda: None)
        self.assertNotIn(FUND_NET_ASSETS_KEY, rows[0])
        attach_fund_net_assets(rows, 'X', lambda: checked_net_assets(21548335686, 2654739000, 8.13))
        self.assertNotIn(FUND_NET_ASSETS_KEY, rows[0])
        attach_fund_net_assets(rows, 'X', lambda: 20610920008)
        self.assertEqual([r[FUND_NET_ASSETS_KEY] for r in rows], [20610920008, 20610920008])
        reader = Mock()
        self.assertEqual(attach_fund_net_assets([], 'X', reader), [])
        reader.assert_not_called()


class PageSourcesTest(unittest.TestCase):
    """凱基／台新／永豐／富邦／兆豐：同一張網頁上的文字。"""

    def test_kgi(self):
        # 原始碼的中文是 &#x...; 字元參照，BeautifulSoup 解碼後相同
        html = ('<ul class="w-100 list-style-striped Redemption">'
                '<li><span>每申購基數之預收申購總價金(元)</span> <span>TWD$4,299,000</span></li>'
                '<li><span>基金淨資產價值(元)</span> <span>TWD$20,610,920,008</span></li>'
                '<li><span>已發行受益權單位總數</span> <span>2,640,239,000</span></li>'
                '<li><span>與前日已發行單位差異數</span> <span>-14,500,000</span></li>'
                '<li><span>(2026/12/04)每受益權單位淨資產價值(元)</span> <span>TWD$7.81</span></li></ul>')
        self.assertEqual(KGIScraper._parse_fund_net_assets(soup(html)), 20610920008)
        missing = html.replace('基金淨資產價值(元)</span> <span>TWD$20,610,920,008', '</span> <span>')
        self.assertIsNone(KGIScraper._parse_fund_net_assets(soup(missing)))

    def test_tsit(self):
        html = ('<table class="table table-striped listNo"><tbody>'
                '<tr><th>基金淨資產價值(元)</th><td>TWD 2,047,041,473</td></tr>'
                '<tr><th>每申購基數之預收申購總價金(元)</th><td>TWD 7,240,000</td></tr>'
                '<tr><th>每受益權單位淨資產價值(元)</th><td>TWD 13.15</td></tr>'
                '<tr><th> 已發行受益權單位總數 </th><td> 155,643,000 </td></tr>'
                '<tr><th>與前日已發行單位差異數</th><td>(7,000,000)</td></tr></tbody></table>')
        self.assertEqual(TSITScraper._parse_fund_net_assets(soup(html)), 2047041473)
        self.assertIsNone(TSITScraper._parse_fund_net_assets(soup('<table><tr><th>股數</th></tr></table>')))

    def test_sinopac_reads_the_block_under_the_data_date(self):
        html = ('<p class="cash_p" style="text-align:right">資料日期：2026/12/04</p>'
                '<div class="cash_box"><div class="cash_title-s">基金資產</div>'
                '<table class="tab_sh tab_sh-w tab_fu-09"><tbody>'
                '<tr><td width="50%">基金淨資產價值(元)</td><td width="50%">NT$&nbsp;2,120,498,626</td></tr>'
                '<tr><td>基金在外流通單位數</td><td>207,360,000</td></tr>'
                '<tr><td>基金每單位淨值(元)</td><td>NT$&nbsp;10.23</td></tr></tbody></table></div>')
        self.assertEqual(SinoPacScraper._parse_fund_net_assets(soup(html)), 2120498626)
        self.assertIsNone(SinoPacScraper._parse_fund_net_assets(soup(html.replace('資料日期', '查詢日期'))))
        self.assertIsNone(SinoPacScraper._parse_fund_net_assets(soup('<p>資料日期：2026/12/04</p>')))

    def test_fubon(self):
        html = ('<p class="f13 txt_black_A5A5 tar"> 資料日期：2026/12/04 </p>'
                '<div class="f16 txt_black_333"><ul>'
                '<li><p>基金淨資產(新台幣)</p><p>20,088,223,767</p></li>'
                '<li><p>基金在外流通單位數(單位)</p><p>2,905,745,000</p></li>'
                '<li><p>基金每單位淨值(新台幣)</p><p>6.91</p></li></ul></div>')
        self.assertEqual(FubonScraper._parse_fund_net_assets(soup(html)), 20088223767)
        self.assertIsNone(FubonScraper._parse_fund_net_assets(soup('<p>資料日期：2026/12/04</p>')))

    def test_mega_ignores_the_disclaimer_wording(self):
        html = ('<h3 class="announcement-title"> 2026/12/07 現金 申購買回清單公告 </h3>'
                '<div class="announcement-list">'
                '<div class="ann-item"><div class="ann-title">基金淨資產價值(元)</div>'
                '<div class="ann-content">TWD$ 5,063,266,993</div></div>'
                '<div class="ann-item"><div class="ann-title">已發行受益權單位總數</div>'
                '<div class="ann-content">488,899,000</div></div>'
                '<div class="ann-item"><div class="ann-title">每受益權單位淨資產價值(元)</div>'
                '<div class="ann-content">TWD$ 10.3600</div></div>'
                '<div class="ann-item"><div class="ann-title">2026/12/04 每基數實際申購總價金(元) </div>'
                '<div class="ann-content">TWD$ 5,188,412</div></div></div>'
                '<p>投資於TLAC Bond之總金額，不得超過本基金淨資產價值之百分之三十（30%）</p>')
        self.assertEqual(MegaFundsScraper._parse_fund_net_assets(soup(html)), 5063266993)
        backfill_page = ('<p>查詢日期 2026/09/29 2026/09/24 每基數實際申購總價金(元) TWD$ 6,654,001</p>'
                         '<p>不得超過本基金淨資產價值之百分之三十（30%）</p>')
        self.assertIsNone(MegaFundsScraper._parse_fund_net_assets(soup(backfill_page)))

    def test_allianz_page_text(self):
        text = ('交易須知\n資料日期 : 2026/12/04\n基金資產\n基金淨值資產價值\nTWD$ 9,209,770,575\n'
                '基金每單位淨值\n12.67\n基金在外流通單位數\n726,958,000\n股票\nTWD$9,025,081,606\n')
        self.assertEqual(AllianzScraper._parse_fund_net_assets(text), 9209770575)
        self.assertIsNone(AllianzScraper._parse_fund_net_assets('資料日期 : 2026/12/04\n股票 (97.97%)\n'))


class FileAndApiSourcesTest(unittest.TestCase):
    """摩根／聯博／群益／野村／復華／中信／第一金／國泰／統一。"""

    def test_morgan_pcf_header_row(self):
        fund_row = {'Record Type': 'H', 'Valuation Date': '20261207', 'Estimated NAV': 4338635374.31195,
                    'Estimated NAV per Share': 11.55752041, 'Outstanding Shares': 375395000.0,
                    'NAV Date': '20261204'}
        self.assertEqual(MorganScraper._parse_fund_net_assets(fund_row), 4338635374.31195)
        self.assertIsNone(MorganScraper._parse_fund_net_assets({'NAV Date': '20261204'}))

    AB_PCF = [
        ['TW00000404A5 聯博台灣動能收益50主動式ETF (本基金配息來源可能為收益平準金)'],
        ['2026/12/07 申購買回清單公告'],
        ['基金淨資產價值 (2026/12/04)', '新台幣 3,612,663,824', '每申購/買回基數之受益權單位數', '500,000'],
        ['預收申購總價金(元)', '新台幣 4,460,000', '每申購/買回基數約當市值(元)', '新台幣 4,047,394'],
        ['已發行受益權單位總數 (2026/12/04)', '446,295,000',
         '每申購/買回基數實際申購總價金(元) (2026/12/04)', '新台幣 4,056,441'],
        ['與前日已發行單位差異數', '3,000,000', '每申購/買回基數總價金差異額(元) (2026/12/04)', '新台幣 -513,559'],
        ['每受益權單位淨資產價值(元) (2026/12/04)', '新台幣 8.09'],
        ['2026/12/04 基金持股權重'],
    ]

    def test_ab_pcf_file_must_carry_the_holdings_date(self):
        content = xlsx_bytes(self.AB_PCF)
        self.assertEqual(ABFundsScraper._parse_fund_net_assets(content, '2026-12-04'), 3612663824)
        with self.assertRaises(ValueError):
            ABFundsScraper._parse_fund_net_assets(content, '2026-12-03')
        holdings_file = xlsx_bytes([['2026/12/04 基金持股權重'], ['基金資產'], ['股票', '3,210,553,160.00', '88.87%']])
        self.assertIsNone(ABFundsScraper._parse_fund_net_assets(holdings_file, '2026-12-04'))

    def test_ab_holdings_get_the_size_from_the_next_trading_days_pcf_and_survive_its_failure(self):
        holdings_xlsx = xlsx_bytes([['2026/12/04 基金持股權重'], ['股票'],
                                    ['代碼', '名稱', '股數', '市值', '權重(%)'],
                                    ['2330', '台灣積體電路製造', '356,000', '804,560,000.00', '22.27%']])
        response = Mock(content=holdings_xlsx,
                        headers={'content-disposition': 'attachment; filename=2026-12-04-Portfolio-Holding.xlsx'})
        scraper = ABFundsScraper()
        scraper._download_xls = lambda etf_code, share_class_id: response
        asked = []
        scraper._download_pcf_xls = lambda share_class_id, announcement: (asked.append(announcement),
                                                                          xlsx_bytes(self.AB_PCF))[1]
        rows = scraper.get_etf_holdings('00404A', '2026-12-04')
        self.assertEqual(asked, ['2026-12-07'])  # 12/04 是週五，公告日是下一個交易日
        self.assertEqual([(r['stock_code'], r['date'], r[FUND_NET_ASSETS_KEY]) for r in rows],
                         [('2330', '2026-12-04', 3612663824)])

        def unavailable(share_class_id, announcement):
            raise requests.exceptions.HTTPError('404 Client Error')
        scraper._download_pcf_xls = unavailable
        rows = scraper.get_etf_holdings('00404A', '2026-12-04')
        self.assertEqual([(r['stock_code'], r['shares'], r['weight']) for r in rows], [('2330', 356000, 22.27)])
        self.assertNotIn(FUND_NET_ASSETS_KEY, rows[0])

    def test_capital_buyback_pcf(self):
        payload = {'data': {'pcf': {'date1': '2026-12-07', 'date2': '2026-12-04', 'nav': 42650738945.0,
                                    'navFormat': '42,650,738,945', 'totUnit': 2464436000.0, 'pUnit': 17.31,
                                    'pUnitFormat': '17'}, 'stocks': []}}
        self.assertEqual(CapitalScraper._parse_fund_net_assets(payload), 42650738945)
        self.assertIsNone(CapitalScraper._parse_fund_net_assets({'data': {'pcf': {'date2': '2026-12-04'}}}))

    def test_nomura_fund_asset(self):
        block = {'FundAsset': {'Aum': '16767587047', 'Units': '873730000', 'Nav': '19.19', 'NavDate': '2026/12/04'}}
        self.assertEqual(NomuraScraper._parse_fund_net_assets(block), 16767587047)
        self.assertIsNone(NomuraScraper._parse_fund_net_assets({'FundAsset': {'NavDate': '2026/10/22'}}))
        self.assertIsNone(NomuraScraper._parse_fund_net_assets({'FundAsset': None}))

    def test_fhtrust_excel_header(self):
        layout = [['復華台灣新星主動式ETF基金（證劵代碼：00418A）', None], [None, None], ['日期: 2026/12/04', None],
                  ['基金資產淨值', None], ['8,837,609,193', None], ['基金在外流通單位數', None], ['951,618,000', None],
                  ['基金每單位淨值', None], [9.29, None], [None, None], ['證券代號', '證券名稱']]
        self.assertEqual(FHTrustScraper._parse_fund_net_assets(pd.DataFrame(layout)), 8837609193)
        self.assertIsNone(FHTrustScraper._parse_fund_net_assets(pd.DataFrame([layout[2], layout[10]])))

    def test_ctbc_excel_header(self):
        layout = [[None, None], ['中國信託台灣收益成長主動式ETF證券投資信託基金(股票代號 :00406A)', None],
                  ['基金資產', None], ['資料日期', '2026/12/04'], ['基金淨資產(台幣)', '187,244,336,538'],
                  ['基金在外流通單位數(單位)', '26,877,062,000'], ['基金每單位淨值(台幣)', '6.97'], [None, None],
                  ['序號', '股票代碼']]
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        work = Path(temporary.name)
        full, missing = work / 'ctbc.xlsx', work / 'ctbc_missing.xlsx'
        pd.DataFrame(layout).to_excel(full, index=False, header=False)
        pd.DataFrame(layout[:4] + layout[7:]).to_excel(missing, index=False, header=False)
        self.assertEqual(CTBCScraper._parse_fund_net_assets(full), 187244336538)
        self.assertIsNone(CTBCScraper._parse_fund_net_assets(missing))

    BUYSELL = [{'fundid': '182', 'sdate': '2026-12-04', 'A': '基金淨資產價值(元)', 'B': 'TWD 3,121,660,399'},
               {'fundid': '182', 'sdate': '2026-12-04', 'A': '每受益權單位淨資產價值(元)-台幣交易', 'B': '13.53'},
               {'fundid': '182', 'sdate': '2026-12-04', 'A': '已發行受益權單位總數-台幣交易', 'B': '230,690,000'},
               {'fundid': '182', 'sdate': '2026-12-04', 'A': '與前日已發行單位差異數-台幣交易', 'B': '-500,000'},
               {'fundid': '182', 'sdate': '2026-12-04', 'A': '2026-12-03 每基數申購總價金差額(元)', 'B': '-315,314'},
               {'fundid': '182', 'sdate': '2026-12-04', 'A': '2026-12-03 每基數實際申購總價金(元)', 'B': '6,774,686'}]

    def test_fsitc_base_date_comes_from_the_label_not_sdate(self):
        # 查 12/04：Get_hd 的持股 sdate 是 12/03；Get_BuySellA 的 sdate 是適用日 12/04
        self.assertEqual(FSITCScraper._parse_fund_net_assets(self.BUYSELL, '2026-12-03'), 3121660399)
        with self.assertRaises(ValueError):
            FSITCScraper._parse_fund_net_assets(self.BUYSELL, '2026-12-04')
        self.assertIsNone(FSITCScraper._parse_fund_net_assets([{'fundid': '', 'sdate': '', 'type': '', 'A': ''}],
                                                              '2026-12-03'))

    def test_cathay_assets_must_match_the_request_date(self):
        payload = {'result': {'preDate': '2026/12/04', 'fundNav': '30,258,846,206',
                              'fundOutstandingShares': '2,539,140,000', 'fundPerNav': '11.92'},
                   'returnCode': '2000', 'success': True}
        self.assertEqual(CathayScraper._parse_fund_net_assets(payload, '2026-12-04'), 30258846206)
        with self.assertRaises(ValueError):  # 未來日 12/07 靜默回 12/04 的資產
            CathayScraper._parse_fund_net_assets(payload, '2026-12-07')
        saturday = {'result': None, 'returnCode': '4005', 'success': False, 'returnMessage': '查無資料'}
        self.assertIsNone(CathayScraper._parse_fund_net_assets(saturday, '2026-12-05'))

    def test_cathay_holdings_keep_working_when_the_assets_date_differs(self):
        stocks = {'result': [{'stockCode': '2330', 'stockName': '台積電', 'volumn': '1,641,000', 'weights': '12.26'}],
                  'success': True}
        assets = {'result': {'preDate': '2026/12/03', 'fundNav': '31,404,560,545',
                             'fundOutstandingShares': '2,540,640,000', 'fundPerNav': '12.36'}, 'success': True}
        scraper = CathayScraper()
        scraper._random_delay = lambda: None

        def get_json(url):
            return assets if 'GetETFAssets' in url else stocks

        with patch.object(scraper, '_get_json', side_effect=get_json):
            same_day = scraper.get_etf_holdings('00400A', '2026-12-03')
            other_day = scraper.get_etf_holdings('00400A', '2026-12-04')
        self.assertEqual(same_day[0][FUND_NET_ASSETS_KEY], 31404560545)
        self.assertEqual([(r['stock_code'], r['shares'], r['date']) for r in other_day], [('2330', 1641000, '2026-12-04')])
        self.assertNotIn(FUND_NET_ASSETS_KEY, other_day[0])

    def test_cathay_latest_data_date_is_the_assets_base_date(self):
        # 2026-12-16 中午實抓：查當天（還沒發布）時，GetETFAssets 回的是前一個交易日 12/15 的資產
        published = {'result': {'preDate': '2026/12/15', 'fundNav': '25,455,408,407',
                                'fundOutstandingShares': '2,515,140,000', 'fundPerNav': '10.12'}, 'success': True}
        saturday = {'result': None, 'returnCode': '4005', 'success': False, 'returnMessage': '查無資料'}
        scraper = CathayScraper()
        scraper._random_delay = lambda: None

        with patch.object(scraper, '_get_json', return_value=published) as get_json:
            self.assertEqual(scraper.get_latest_data_date('00400A', '2026-12-16'), '2026-12-15')
        self.assertIn('GetETFAssets?FundCode=EA&SearchDate=2026-12-16', get_json.call_args.args[0])
        with patch.object(scraper, '_get_json', return_value=saturday):
            self.assertIsNone(scraper.get_latest_data_date('00400A', '2026-12-05'))
        with patch.object(scraper, '_get_json', side_effect=CathayRequestError('HTTP 403')):  # 被前端擋：不往外丟
            self.assertIsNone(scraper.get_latest_data_date('00400A', '2026-12-16'))

    def test_cathay_backfill_can_tell_a_closed_day_from_no_answer(self):
        # 本機回補只可以跳過休市的日子：兩支 API 都說「查無資料」（2026-12-16 實測 10-23 颱風休市）。
        # 其他都算沒問到，要丟例外。每日班次（get_etf_holdings）照舊不往外丟，回空陣列或不帶規模的持股
        stocks = {'result': [{'stockCode': '2330', 'stockName': '台積電', 'volumn': '1,641,000', 'weights': '12.26'}],
                  'success': True}
        assets = {'result': {'preDate': '2026/12/03', 'fundNav': '31,404,560,545',
                             'fundOutstandingShares': '2,540,640,000', 'fundPerNav': '12.36'}, 'success': True}
        day_before = {'result': {**assets['result'], 'preDate': '2026/12/02'}, 'success': True}
        closed = {'result': None, 'returnCode': '4005', 'success': False, 'returnMessage': '查無資料'}
        busy = {'result': None, 'success': False, 'returnMessage': '系統忙碌'}
        empty = {'result': None, 'success': True}
        blocked = CathayRequestError('HTTP 503')
        scraper = CathayScraper()
        scraper._random_delay = lambda: None

        def ask(method, stock_answer, asset_answer):
            def get_json(url):
                answer = asset_answer if 'GetETFAssets' in url else stock_answer
                if isinstance(answer, Exception):
                    raise answer
                return answer

            with patch.object(scraper, '_get_json', side_effect=get_json):
                return getattr(scraper, method)('00400A', '2026-12-03')

        confirmed = ask('get_confirmed_holdings', stocks, assets)
        self.assertEqual(confirmed, ask('get_etf_holdings', stocks, assets))
        self.assertEqual(confirmed[0][FUND_NET_ASSETS_KEY], 31404560545)
        self.assertEqual(ask('get_confirmed_holdings', closed, closed), [])
        self.assertNotIn(FUND_NET_ASSETS_KEY, ask('get_confirmed_holdings', stocks, day_before)[0])
        for case, stock_answer, asset_answer, daily_rows in (
                ('holdings request failed', blocked, assets, 0),
                ('assets request failed', stocks, blocked, 1),
                ('only the holdings API says no data', closed, assets, 0),
                ('only the assets API says no data', stocks, closed, 1),
                ('holdings: no data, assets: no answer', closed, blocked, 0),
                ('both refused with another message', busy, busy, 0),
                ('holdings API has no result', empty, assets, 0),
                ('assets API has no result', stocks, empty, 1),
                ('rows without stock codes', {'result': [{'stockCode': ''}], 'success': True}, assets, 0)):
            with self.subTest(case=case):
                with self.assertRaises(CathayRequestError):
                    ask('get_confirmed_holdings', stock_answer, asset_answer)
                self.assertEqual(len(ask('get_etf_holdings', stock_answer, asset_answer)), daily_rows)

    def test_cathay_request_retries_only_what_may_recover(self):
        timeout = PlaywrightError('APIRequestContext.get: Timeout 30000ms exceeded.\nCall log:\n  - GET')

        def get_json(*answers):
            """依序給 answers（(HTTP 狀態碼, 內容)，或連線時丟出的例外），回傳 (結果或例外, 實際送了幾次)。"""
            client, manager = Mock(), MagicMock()
            client.get.side_effect = [
                answer if isinstance(answer, Exception)
                else Mock(status=answer[0], ok=answer[0] == 200, json=Mock(side_effect=[answer[1]])) for answer in answers]
            manager.__enter__.return_value.request.new_context.return_value = client
            with patch('src.cathay_scraper.sync_playwright', return_value=manager), \
                    patch('src.cathay_scraper.time.sleep'), patch('src.cathay_scraper.MAX_RETRIES', 2):
                try:
                    outcome = CathayScraper()._get_json('https://example.invalid/')
                except CathayRequestError as e:
                    outcome = e
            client.dispose.assert_called_once_with()
            return outcome, client.get.call_count

        recovered = {'success': True}
        for hiccup in timeout, (503, None):
            with self.subTest(hiccup=hiccup):
                self.assertEqual(get_json(hiccup, (200, recovered)), (recovered, 2))
        for answers, sent in (([timeout] * 3, 3), ([(503, None)] * 3, 3), ([(403, None)], 1), ([(404, None)], 1),
                              ([(200, ValueError('not JSON'))], 1), ([(200, ['not an object'])], 1)):
            with self.subTest(answers=answers):
                outcome, count = get_json(*answers)
                self.assertIsInstance(outcome, CathayRequestError)
                self.assertEqual(count, sent)
                self.assertNotIn('\n', str(outcome))  # 會寫進排程的紀錄，只留一行

    def test_ezmoney_excel_header(self):
        layout = [['資料日期：115/12/04', None, None, None], [None] * 4, ['基金資產', None, None, None],
                  ['淨資產', 'NTD 125,362,483,310', None, None], ['流通在外單位數', '14,796,019,000', None, None],
                  ['每單位淨值', 'NTD 8.47', None, None], [None] * 4, ['項目', '金額', '權重', None],
                  ['股票', 'NTD 105,968,734,800', '84.53%', None], [None] * 4,
                  ['股票代號', '股票名稱', '股數', '持股權重']]
        self.assertEqual(EZMoneyScraper._parse_fund_net_assets(pd.DataFrame(layout)), 125362483310)
        self.assertIsNone(EZMoneyScraper._parse_fund_net_assets(pd.DataFrame([layout[0], layout[-1]])))

    def test_ezmoney_api_fallback_requires_the_same_tran_date(self):
        pcf = [{'PCFName': '基金淨資產價值(元)', 'Amount': 125362483310.0, 'TranDate': '2026-12-04T00:00:00',
                'PostDate': '2026-12-07T00:00:00', 'PCFCode': 'NAV'},
               {'PCFName': '已發行受益權單位總數', 'Amount': 14796019000.0, 'TranDate': '2026-12-04T00:00:00',
                'PCFCode': 'OUT_UNIT'},
               {'PCFName': '每受益權單位淨資產價值(元)', 'Amount': 8.47, 'TranDate': '2026-12-04T00:00:00',
                'PCFCode': 'P_UNIT'}]
        self.assertEqual(EZMoneyScraper._parse_pcf_fund_net_assets(pcf, '2026-12-04'), 125362483310)
        # /Date(ms)/ 是台北午夜：1796313600000 ＝ 台北 2026-12-04（00981A 的回應）
        epoch = [dict(item, TranDate='/Date(1796313600000)/') for item in pcf]
        self.assertEqual(EZMoneyScraper._parse_pcf_fund_net_assets(epoch, '2026-12-04'), 125362483310)
        with self.assertRaises(ValueError):
            EZMoneyScraper._parse_pcf_fund_net_assets(pcf, '2026-12-03')
        self.assertIsNone(EZMoneyScraper._parse_pcf_fund_net_assets(
            [{'FundCode': '49YTW', 'TranDate': '/Date(1790092800000)/'}], '2026-09-23'))


if __name__ == '__main__':
    unittest.main()
