"""
第一金（FSITC）兩支 WebAPI 的連線逾時與重試：Get_hd（持股）與 Get_BuySellA（基金規模）共用 FSITCScraper._post_api。

2026-12-15 兩個班次的 Get_hd 對 00994A 與 00408A 都卡在 10 秒讀取逾時；當時只呼叫一次、沒有重試，
兩檔當天因此沒有資料。這裡確認的是機制：逾時、連線中斷或暫時性的狀態碼會再試，試完仍失敗才照原本的方式放棄。
12-15 那種情況下多等或重試到底拿不拿得到資料，沒有驗證過，這些測試也證明不了。

全部離線、也不會真的等：scraper.session.post 換成依網址照劇本回應的替身，time.sleep 換成只記秒數的替身，
MAX_RETRIES 一律 patch 成固定值（不看環境變數）。回應是真的 requests.Response，內容是線上的形狀 {"d": "<JSON 字串>"}。

範例資料：
- BUYSELL_ROWS 的內容與 tests/test_fund_net_assets_parsers.py 的 BUYSELL 相同（該檔註明節錄自 2026-12-04 實際抓到的
  內容、數字未改）：查 00994A（fundid 182）12/04 的 Get_BuySellA，sdate 是 PCF 適用日 12/04，基準日 12/03 寫在標籤裡。
- HD_ROWS 的五列取自 test_duplicate_guard.py 的第一金範例（該檔註明是 2026-11-26 查 00408A 的實際回應節錄：
  兩列股票＋尾端三列彙總），只把 fundid、sdate 換成 182、2026-12-03，讓兩支回應講的是同一檔基金、同一個基準日。
"""
import io
import json
import re
import unittest
from contextlib import contextmanager
from http import HTTPStatus
from unittest.mock import Mock, call, patch

import requests
from loguru import logger
from urllib3.exceptions import ProtocolError

from src import fsitc_scraper
from src.fsitc_scraper import FSITCScraper
from src.fund_net_assets import FUND_NET_ASSETS_KEY

HD_URL = FSITCScraper.API_URL
BUYSELL_URL = FSITCScraper.BUYSELL_API_URL

ETF_CODE = '00994A'          # FUND_ID_MAP 對到 fundid 182
REQUEST_DATE = '2026-12-04'  # 請求日：第一金的日期參數是 PCF 適用日
DATA_DATE = '2026-12-03'     # 回應的 sdate：持股真正的資料日期
PAYLOAD = {'pStrFundID': '182', 'pStrDate': REQUEST_DATE}  # 兩支 API 的參數相同

RETRIES = 3             # 測試裡固定的 MAX_RETRIES
ATTEMPTS = RETRIES + 1  # 最多嘗試幾次
BACKOFF = [2, 4, 8]     # 第 k 次重試之前等 2 ** k 秒


def hd_row(group, a, b, c, d):
    return {'fundid': '182', 'sdate': DATA_DATE, 'group': group, 'A': a, 'B': b, 'C': c, 'D': d, 'E': ''}


# 股票列的 group 是 1；尾端三列彙總的 group 是 4／5、A 欄不是股票代號，不是持股
HD_ROWS = [hd_row('1', '2330', '台積電', '6.20', '34,500'),
           hd_row('1', '1216', '統一', '0.13', '20,000'),
           hd_row('4', '現金/存款', 'TWD 319,562,130', '26.69', ''),
           hd_row('5', '股票', '77.17%', '1', ''),
           hd_row('5', '其他+負債', '26.69%', '5', '')]
# HD_ROWS 應該解析出的持股：(代號, 股數, 權重, date, source_dated)
PARSED = [('2330', 34500, 6.2, DATA_DATE, True), ('1216', 20000, 0.13, DATA_DATE, True)]

BUYSELL_ROWS = [{'fundid': '182', 'sdate': REQUEST_DATE, 'A': label, 'B': value} for label, value in (
    ('基金淨資產價值(元)', 'TWD 3,121,660,399'),
    ('每受益權單位淨資產價值(元)-台幣交易', '13.53'),
    ('已發行受益權單位總數-台幣交易', '230,690,000'),
    ('與前日已發行單位差異數-台幣交易', '-500,000'),
    ('2026-12-03 每基數申購總價金差額(元)', '-315,314'),
    ('2026-12-03 每基數實際申購總價金(元)', '6,774,686'),
)]
# 3,121,660,399 ÷ 230,690,000 ＝ 13.5318，公告 13.53：過得了 checked_net_assets 的自我檢查
FUND_NET_ASSETS = 3121660399


def http_response(url, status, rows=None):
    """
    真的 requests.Response：json()、text、raise_for_status() 與真假值的行為都跟線上拿到的一樣，只有內容由測試給。

    rows 是 d 裡面那個 JSON 字串的內容；不給就是一頁錯誤訊息。
    """
    response = requests.Response()
    response.status_code = status
    response.reason = HTTPStatus(status).phrase
    response.url = url
    response.encoding = 'utf-8'
    if rows is None:
        body = f'<html><body>{status} {response.reason}</body></html>'
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
    else:
        body = json.dumps({'d': json.dumps(rows, ensure_ascii=False)}, ensure_ascii=False)
        response.headers['Content-Type'] = 'application/json; charset=utf-8'
    response.raw = io.BytesIO(body.encode('utf-8'))
    response.content  # 非串流的 session.post 回來時，內容已經讀完了
    return response


def raises(error_type, message):
    """劇本的一步：這一次呼叫丟出 error_type（每次都是新的例外物件）。"""
    return lambda url: error_type(message)


def answers(status, rows=None):
    """劇本的一步：這一次呼叫回傳狀態碼 status 的回應（每次都是新的回應物件）。"""
    return lambda url: http_response(url, status, rows)


def body_cut_off(url):
    """
    劇本的一步：標頭收到了，內容傳到一半連線就斷。例外由 requests 讀內容時自己換成 ChunkedEncodingError，
    不在這裡指定類別：它換成別的類別時，測試要看得出來。
    """
    response = requests.Response()
    response.raw = Mock(**{'stream.side_effect': ProtocolError(
        'Connection broken: IncompleteRead(512 bytes read, 3584 more expected)')})
    return response.content


# 2026-12-15 的失敗就是這一種：讀取逾時（read timeout=10）
READ_TIMEOUT = raises(requests.ReadTimeout,
                      "HTTPSConnectionPool(host='www.fsitc.com.tw', port=443): Read timed out. (read timeout=10)")
CONNECTION_LOST = raises(requests.ConnectionError,
                         "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))")
HD_OK = answers(200, HD_ROWS)
BUYSELL_OK = answers(200, BUYSELL_ROWS)


class Run:
    """一次離線執行：一個新的 FSITCScraper、兩支 API 各自的劇本，以及執行後留下的紀錄。"""

    def __init__(self, get_hd, buysell):
        self.scraper = FSITCScraper()
        self.scripts = {HD_URL: list(get_hd), BUYSELL_URL: list(buysell)}
        self.urls = []      # 依呼叫順序：每一次 session.post 打到的網址
        self.outcomes = []  # 依呼叫順序：那一次丟出的例外或回傳的回應
        self.post = None    # session.post 的替身（offline() 放進來）
        self.sleep = None   # time.sleep 的替身（offline() 放進來）

    def respond(self, url=None, **kwargs):
        """session.post 的替身：依網址照劇本一步一步回應，劇本的最後一步重複用到結束。"""
        self.urls.append(url)
        script = self.scripts[url]
        outcome = (script.pop(0) if len(script) > 1 else script[0])(url)
        self.outcomes.append(outcome)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def count(self, url):
        """打到 url 幾次（含重試）。"""
        return self.urls.count(url)

    def slept(self):
        """依序等了幾秒。"""
        return [made.args[0] for made in self.sleep.call_args_list]


@contextmanager
def offline(get_hd=(HD_OK,), buysell=(BUYSELL_OK,), max_retries=RETRIES):
    """
    一個新的 FSITCScraper，不連網、也不會真的等。with 區塊內 scraper.session.post 照劇本回應、
    time.sleep 只記秒數、MAX_RETRIES 固定成 max_retries；沒給劇本的那一支 API 每次都正常回應。
    """
    run = Run(get_hd, buysell)
    with (patch.object(run.scraper.session, 'post', side_effect=run.respond) as post,
          patch('src.fsitc_scraper.time.sleep') as sleep,
          patch('src.fsitc_scraper.MAX_RETRIES', max_retries)):
        run.post, run.sleep = post, sleep
        yield run
    # get_etf_holdings() 會把替身丟的例外吞掉，所以認不得的網址要在這裡講清楚
    strangers = [url for url in run.urls if url not in run.scripts]
    if strangers:
        raise AssertionError(f'替身只認得 Get_hd 與 Get_BuySellA，卻被呼叫了 {strangers}')


def fetch(**script):
    """照劇本呼叫一次公開入口 get_etf_holdings()，回傳 (持股, 實際資料日期, 這次執行的紀錄)。"""
    with offline(**script) as run:
        holdings, actual_date = run.scraper.get_etf_holdings(ETF_CODE, REQUEST_DATE)
    return holdings, actual_date, run


def as_rows(holdings):
    return [(row['stock_code'], row['shares'], row['weight'], row['date'], row['source_dated']) for row in holdings]


class HoldingsRequestTest(unittest.TestCase):
    """Get_hd（持股）：都從公開入口 get_etf_holdings() 進去。"""

    def test_read_timeout_then_success_returns_the_holdings(self):
        # T1 回歸案例，重現 2026-12-15 的失敗條件：Get_hd 讀取逾時。再試一次就有資料時，當天不可以空手而回
        holdings, actual_date, run = fetch(get_hd=[READ_TIMEOUT, HD_OK])
        # 尾端三列彙總不是持股；每一列的 date 取回應的 sdate、source_dated 是 True；實際日期等於 sdate
        self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
        self.assertEqual(run.count(HD_URL), 2)
        self.assertEqual(run.slept(), [2])

    def test_timeout_on_every_attempt_gives_up_after_max_retries(self):
        # T2：每一次都逾時時，要試滿 MAX_RETRIES + 1 次（中間依序等 2、4、8 秒）才放棄；
        # 放棄時照原本的方式回空清單與請求日、不丟例外
        holdings, actual_date, run = fetch(get_hd=[READ_TIMEOUT])
        self.assertEqual((holdings, actual_date), ([], REQUEST_DATE))
        self.assertEqual(run.count(HD_URL), ATTEMPTS)
        self.assertEqual(run.slept(), BACKOFF)

    def test_retryable_status_then_success_returns_the_holdings(self):
        # T3：503 這類暫時性的狀態碼（RETRY_STATUSES 的五個）要再試，不可以直接當成沒有資料
        for status in (503, 429, 500, 502, 504):
            with self.subTest(status=status):
                holdings, actual_date, run = fetch(get_hd=[answers(status), HD_OK])
                self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
                self.assertEqual(run.count(HD_URL), 2)
                self.assertEqual(run.slept(), [2])

    def test_connection_error_then_success_returns_the_holdings(self):
        # T3：連線被切斷也要再試，不管是還沒收到回應就斷，還是內容傳到一半才斷
        for cut, step in (('before the response', CONNECTION_LOST), ('in the middle of the body', body_cut_off)):
            with self.subTest(cut=cut):
                holdings, actual_date, run = fetch(get_hd=[step, HD_OK])
                self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
                self.assertEqual(run.count(HD_URL), 2)
                self.assertEqual(run.slept(), [2])

    def test_404_and_other_statuses_outside_the_retry_list_are_not_retried(self):
        # T4：404 這類不在 RETRY_STATUSES 裡的狀態碼重試也沒用：只呼叫一次、不等，照原本的方式回空清單與請求日。
        # 501 雖然是 5xx，但不在清單裡，一樣不重試
        for status in (404, 400, 403, 501):
            with self.subTest(status=status):
                holdings, actual_date, run = fetch(get_hd=[answers(status)])
                self.assertEqual((holdings, actual_date), ([], REQUEST_DATE))
                self.assertEqual(run.count(HD_URL), 1)
                self.assertEqual(run.slept(), [])

    def test_503_on_every_attempt_gives_up_after_max_retries(self):
        # T5：服務一直回 503 時，試滿 MAX_RETRIES + 1 次後照原本的方式回空清單與請求日、不丟例外
        holdings, actual_date, run = fetch(get_hd=[answers(503)])
        self.assertEqual((holdings, actual_date), ([], REQUEST_DATE))
        self.assertEqual(run.count(HD_URL), ATTEMPTS)
        self.assertEqual(run.slept(), BACKOFF)

    def test_attempts_follow_max_retries_read_at_call_time(self):
        # T8：MAX_RETRIES 要在呼叫當下才讀：patch 成 0 就只試 1 次、不等。把 import 當時的值（預設 3）存起來會在這裡露出來。
        # 再用 1 對照（試 2 次）：只測 0 的話，完全不重試的程式（改動前的 Get_hd）也會過
        for max_retries, attempts, pauses in ((0, 1, []), (1, 2, [2])):
            with self.subTest(MAX_RETRIES=max_retries):
                holdings, actual_date, run = fetch(get_hd=[READ_TIMEOUT], max_retries=max_retries)
                self.assertEqual((holdings, actual_date), ([], REQUEST_DATE))
                self.assertEqual(run.count(HD_URL), attempts)
                self.assertEqual(run.slept(), pauses)

    def test_negative_max_retries_still_makes_one_attempt(self):
        # MAX_RETRIES 被設成負數時當成 0：兩支 API 都至少要試一次，不可以一次都沒呼叫
        holdings, actual_date, run = fetch(max_retries=-1)
        self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
        self.assertEqual([row.get(FUND_NET_ASSETS_KEY) for row in holdings], [FUND_NET_ASSETS] * 2)
        self.assertEqual((run.count(HD_URL), run.count(BUYSELL_URL)), (1, 1))
        self.assertEqual(run.slept(), [])


class FundSizeRequestTest(unittest.TestCase):
    """Get_BuySellA（基金規模）：規模是附帶資料，拿不到也不可以影響持股。"""

    def test_timeout_then_success_attaches_the_fund_size(self):
        # T6：Get_BuySellA 走同一套重試：逾時一次、再試就成功時，每一列都帶正確的基金規模
        holdings, actual_date, run = fetch(buysell=[READ_TIMEOUT, BUYSELL_OK])
        self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
        self.assertEqual([row.get(FUND_NET_ASSETS_KEY) for row in holdings], [FUND_NET_ASSETS] * 2)
        self.assertEqual((run.count(HD_URL), run.count(BUYSELL_URL)), (1, 2))
        self.assertEqual(run.slept(), [2])

    def test_timeout_on_every_attempt_leaves_the_holdings_without_fund_size(self):
        # T6：Get_BuySellA 每一次都逾時時，持股照樣回傳、每一列都不帶規模、不丟例外
        holdings, actual_date, run = fetch(buysell=[READ_TIMEOUT])
        self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
        self.assertEqual([FUND_NET_ASSETS_KEY in row for row in holdings], [False, False])
        self.assertEqual((run.count(HD_URL), run.count(BUYSELL_URL)), (1, ATTEMPTS))
        self.assertEqual(run.slept(), BACKOFF)

    def test_503_then_success_attaches_the_fund_size(self):
        # Get_BuySellA 回 503 也要再試；改動前只重試例外，一次 503 就讓當天的規模缺一筆
        holdings, actual_date, run = fetch(buysell=[answers(503), BUYSELL_OK])
        self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
        self.assertEqual([row.get(FUND_NET_ASSETS_KEY) for row in holdings], [FUND_NET_ASSETS] * 2)
        self.assertEqual((run.count(HD_URL), run.count(BUYSELL_URL)), (1, 2))
        self.assertEqual(run.slept(), [2])

    def test_http_errors_leave_the_holdings_without_fund_size(self):
        # 一直回 503（試滿次數後由 raise_for_status() 丟 HTTPError）或回 404（不重試）：都只是沒有規模，持股不受影響
        for status, attempts, pauses in ((503, ATTEMPTS, BACKOFF), (404, 1, [])):
            with self.subTest(status=status):
                holdings, actual_date, run = fetch(buysell=[answers(status)])
                self.assertEqual((as_rows(holdings), actual_date), (PARSED, DATA_DATE))
                self.assertEqual([FUND_NET_ASSETS_KEY in row for row in holdings], [False, False])
                self.assertEqual((run.count(HD_URL), run.count(BUYSELL_URL)), (1, attempts))
                self.assertEqual(run.slept(), pauses)


class SharedCallTest(unittest.TestCase):
    """兩支 API 共用的呼叫方式與失敗紀錄。"""

    def test_every_post_carries_the_shared_timeout_and_skips_certificate_checks(self):
        # T7：兩支 API 的每一次嘗試（含重試）都帶同一個 REQUEST_TIMEOUT 與 verify=False，讀取逾時要大於 10 秒。
        # 改動前每次都寫死 timeout=10：2026-12-15 就卡在這 10 秒，最慢的一次成功（12-10）也已經到 8.97 秒
        request_timeout = getattr(fsitc_scraper, 'REQUEST_TIMEOUT', None)
        self.assertIsNotNone(request_timeout, 'src.fsitc_scraper 沒有模組層級的 REQUEST_TIMEOUT')
        self.assertGreater(request_timeout[1], 10)
        _, _, run = fetch(get_hd=[READ_TIMEOUT, HD_OK], buysell=[READ_TIMEOUT, BUYSELL_OK])
        self.assertEqual((run.count(HD_URL), run.count(BUYSELL_URL)), (2, 2))
        for url, made in zip(run.urls, run.post.call_args_list):
            with self.subTest(url=url):
                self.assertEqual(made, call(url, json=PAYLOAD, timeout=request_timeout, verify=False))

    def test_each_failed_attempt_logs_one_warning_with_the_api_the_count_and_the_cause(self):
        # 每一次失敗的嘗試留一行 WARNING，寫明哪一支 API、第幾次／共幾次、原因（例外的類別與訊息，或狀態碼）：
        # 班次的紀錄只能靠這幾行分辨是逾時還是服務中斷。只檢查這些內容有沒有出現，不規定句子怎麼寫
        warnings = []
        handler = logger.add(lambda message: warnings.append(message.record['message']), level='WARNING',
                             filter=lambda record: record['level'].name == 'WARNING')
        self.addCleanup(logger.remove, handler)
        fetch(get_hd=[READ_TIMEOUT, answers(503), HD_OK], buysell=[READ_TIMEOUT, BUYSELL_OK])
        self.assertEqual(len(warnings), 3, warnings)
        expected = (('Get_hd', 1, ('ReadTimeout', 'Read timed out')),
                    ('Get_hd', 2, ('503',)),
                    ('Get_BuySellA', 1, ('ReadTimeout', 'Read timed out')))
        for line, (api, attempt, cause) in zip(warnings, expected):
            with self.subTest(line=line):
                for text in (api, *cause):
                    self.assertIn(text, line)
                self.assertLessEqual({str(attempt), str(ATTEMPTS)}, set(re.findall(r'\d+', line)),
                                     f'沒有寫明第 {attempt} 次／共 {ATTEMPTS} 次')


class PostApiExitsTest(unittest.TestCase):
    """直接呼叫 _post_api()：次數用完時是丟例外還是回傳回應，從 get_etf_holdings() 外面看都是空清單，分不出來，所以單獨確認。"""

    def test_response_outside_the_retry_list_is_returned_at_once(self):
        # 結束方式 a：不在 RETRY_STATUSES 裡的回應（不管是不是 200）立刻原樣交給呼叫端，由它照原本的方式處理
        for status in (200, 404):
            with self.subTest(status=status), offline(get_hd=[answers(status)]) as run:
                response = run.scraper._post_api(HD_URL, dict(PAYLOAD))
                self.assertIs(response, run.outcomes[0])
                self.assertEqual(response.status_code, status)
                self.assertEqual((run.count(HD_URL), run.slept()), (1, []))

    def test_last_exception_is_raised_unwrapped(self):
        # 結束方式 b：次數用完、最後一次是例外時，把那一個例外原樣丟出來（不包成別的型別）
        with offline(get_hd=[READ_TIMEOUT]) as run:
            with self.assertRaises(requests.ReadTimeout) as raised:
                run.scraper._post_api(HD_URL, dict(PAYLOAD))
        self.assertIs(raised.exception, run.outcomes[-1])
        self.assertEqual((run.count(HD_URL), run.slept()), (ATTEMPTS, BACKOFF))

    def test_last_retryable_response_is_returned(self):
        # 結束方式 c：次數用完、最後一次是 RETRY_STATUSES 的回應時，回傳那個回應（不丟例外），由呼叫端處理非 200
        with offline(get_hd=[answers(503)]) as run:
            response = run.scraper._post_api(HD_URL, dict(PAYLOAD))
        self.assertIs(response, run.outcomes[-1])
        self.assertEqual(response.status_code, 503)
        self.assertEqual((run.count(HD_URL), run.slept()), (ATTEMPTS, BACKOFF))

    def test_other_exceptions_are_raised_without_retrying(self):
        # 不是連線中斷或逾時的例外（例如轉址過多）重試也沒用：不攔、不等，直接往外丟
        with offline(get_hd=[raises(requests.TooManyRedirects, 'Exceeded 30 redirects.')]) as run:
            with self.assertRaises(requests.TooManyRedirects) as raised:
                run.scraper._post_api(HD_URL, dict(PAYLOAD))
        self.assertIs(raised.exception, run.outcomes[0])
        self.assertEqual((run.count(HD_URL), run.slept()), (1, []))


if __name__ == '__main__':
    unittest.main()
