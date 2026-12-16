"""
後備類班次的把關（scripts/backup_gate.py）：可以起跑的時段、交易日、時區，以及命令列的結束碼。

每個時刻都明確給定，不看現在幾點；只有最後一個測試不帶 --now，它不看結論，只確認工作流程實際走的那條路
走得通。守衛步驟在安裝相依套件之前就執行這支程式，所以命令列另有一組用 -S（不載入 site-packages）跑。
"""
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from src.trading_calendar import is_trading_day

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "backup_gate.py"

# scripts/ 不是套件：照檔案路徑載入
_SPEC = importlib.util.spec_from_file_location("backup_gate", GATE)
backup_gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backup_gate)

SCRIPT = os.fspath(GATE.relative_to(ROOT))  # 工作流程的呼叫方式：python3 scripts/backup_gate.py
SKIP, CONTINUE = 10, 0                      # 命令列的結束碼
TAIPEI = timezone(timedelta(hours=8))
TIMEOUT = 60


def utc(text):
    """'2026-12-15 10:41' → 帶 UTC 時區的 datetime。"""
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@contextmanager
def local_timezone(name):
    """
    把這個行程的本地時區暫時換成 name（POSIX 的 TZ 寫法），離開時還原；交出有沒有換成。
    沒有 time.tzset 的平台（Windows）不換。
    """
    if not hasattr(time, "tzset"):
        yield False
        return
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield True
    finally:
        if previous is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = previous
        time.tzset()


def run_python(*args, cwd=ROOT, **extra_env):
    """
    用跑測試的這個 python 開子行程。輸出固定 UTF-8；拿掉 PYTHONPATH，
    不讓外面的設定替子行程找到套件或 repo 根目錄。
    """
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", **extra_env)
    env.pop("PYTHONPATH", None)
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=TIMEOUT)


def run_gate(now, *python_options, cwd=ROOT, **extra_env):
    """照工作流程的寫法執行把關程式，起跑時刻（UTC）用 --now 指定。"""
    return run_python(*python_options, SCRIPT, "--now", now, cwd=cwd, **extra_env)


class SkipReasonTest(unittest.TestCase):
    """skip_reason()：先看時段，時段內才看交易日。回傳字串是跳過的原因，None 是繼續。"""

    def assert_skipped(self, reason, *fragments):
        """要跳過：回傳的是原因（字串），而且每個片段都在裡面。"""
        self.assertIsInstance(reason, str, "應該跳過，卻判定可以繼續")
        for fragment in fragments:
            self.assertIn(fragment, reason)

    def assert_asked_about(self, calendar, day):
        """日曆只被問一次，問的是 day，而且給的是 datetime.date（不是 datetime）。"""
        calendar.assert_called_once()
        (asked,), _ = calendar.call_args
        self.assertIs(type(asked), date)
        self.assertEqual(asked, day)

    def test_two_real_landings_outside_the_window_are_skipped(self):
        # 實際發生過的兩個落點：2026-12-15 10:41Z（主班次結束後 12 分鐘就整班重抓）、
        # 2026-12-08 23:58Z（跑到一半會跨過 00:00Z）。兩天都是交易日，擋得下來只能靠時段。
        for landing, started, bound in (("2026-12-15 10:41", "10:41", "11:30"),
                                        ("2026-12-08 23:58", "23:58", "23:30")):
            with self.subTest(landing=landing):
                moment = utc(landing)
                self.assertTrue(is_trading_day(moment.date()))
                self.assert_skipped(backup_gate.skip_reason(moment, is_trading_day), started, bound)

    def test_window_starts_at_1130_and_ends_before_2330(self):
        # 邊界：11:30 整可以起跑，23:30 整不行。00:40 是 2026-11-24 那次跨日事故的起跑時刻（請求日期變成還沒收盤的下一天）。
        # 11:05 在主班次之後，但開發機的第一次回補（11:10Z）還沒把兆豐與國泰補進來，起跑了一定整班重抓。
        for moment, started, bound in (("2026-12-16 11:29:59", "11:29", "11:30"),
                                       ("2026-12-16 23:30:00", "23:30", "23:30"),
                                       ("2026-11-24 00:40:00", "00:40", "11:30"),
                                       ("2026-12-16 03:00:00", "03:00", "11:30"),
                                       ("2026-12-16 11:05:00", "11:05", "11:30")):
            with self.subTest(skipped=moment):
                self.assert_skipped(backup_gate.skip_reason(utc(moment), is_trading_day), started, bound)
        for moment in ("2026-12-16 11:30:00", "2026-12-16 23:29:59"):
            with self.subTest(allowed=moment):
                self.assertIsNone(backup_gate.skip_reason(utc(moment), is_trading_day))

    def test_non_trading_days_are_skipped_inside_the_window(self):
        # 非交易日沒有新資料：後備類的班次會整班重抓，只產生一個改時間戳的資料庫 commit。用真的日曆，14:10Z 在時段內。
        for day, kind in (("2026-12-12", "週六"), ("2026-12-25", "平日的休市日")):
            with self.subTest(day=day, kind=kind):
                self.assert_skipped(backup_gate.skip_reason(utc(f"{day} 14:10"), is_trading_day), day, "交易日")
        self.assertIsNone(backup_gate.skip_reason(utc("2026-12-16 14:10"), is_trading_day))

    def test_calendar_is_not_asked_outside_the_window(self):
        # 時段先於日曆：時段外不問日曆，原因也是時段（這裡的日曆一問就回「不是交易日」）。
        # 不用「一被呼叫就丟例外」的寫法：日曆丟出的例外會被當成交易日接住，丟了反而看不出有沒有被呼叫。
        for moment, bound in (("2026-12-12 03:00", "11:30"), ("2026-12-15 10:41", "11:30"),
                              ("2026-12-16 23:30", "23:30"), ("2026-12-08 23:58", "23:30")):
            with self.subTest(moment=moment):
                calendar = Mock(return_value=False)
                reason = backup_gate.skip_reason(utc(moment), calendar)
                calendar.assert_not_called()
                self.assert_skipped(reason, bound)

    def test_calendar_error_counts_as_a_trading_day(self):
        # 日曆出錯（含載入失敗的 ImportError）就當成交易日繼續：這一關只是省資源，日曆壞了不可以讓後備永遠不跑。
        for error in (RuntimeError("calendar is broken"), ImportError("calendar is missing")):
            with self.subTest(error=type(error).__name__):
                calendar = Mock(side_effect=error)
                with redirect_stderr(io.StringIO()):  # 提示印在 stderr，不讓它混進測試輸出
                    reason = backup_gate.skip_reason(utc("2026-12-16 14:10"), calendar)
                self.assertIsNone(reason)
                self.assertTrue(calendar.called, "時段內應該問過日曆")

    def test_times_with_an_offset_are_converted_to_utc(self):
        # 有時區資訊的先換算成 UTC：台北 22:10（開發機觸發後備的那一次）是 14:10Z；台北隔天 07:40 是前一天的 23:40Z。
        self.assertIsNone(backup_gate.skip_reason(datetime(2026, 12, 16, 22, 10, tzinfo=TAIPEI), is_trading_day))
        self.assert_skipped(backup_gate.skip_reason(datetime(2026, 12, 17, 7, 40, tzinfo=TAIPEI), is_trading_day),
                            "23:40", "23:30")
        # 問日曆的也是 UTC 的日期：台北 12-17 03:00 還在 12-16（19:00Z）。
        calendar = Mock(return_value=True)
        self.assertIsNone(backup_gate.skip_reason(datetime(2026, 12, 17, 3, 0, tzinfo=TAIPEI), calendar))
        self.assert_asked_about(calendar, date(2026, 12, 16))

    def test_naive_time_is_utc_not_local_time(self):
        # 沒有時區資訊的當成 UTC。runner 的本地時區本來就是 UTC，要先把本地時區換成 UTC+8，
        # 「誤當成本地時間」才會差 8 小時、結論相反。
        with local_timezone("CST-8") as switched:
            if switched:  # 確認真的換了：這時把 14:10 當成本地時間，會變成 06:10Z
                self.assertEqual(datetime(2026, 12, 16, 14, 10).astimezone(timezone.utc).hour, 6)
            calendar = Mock(return_value=True)
            self.assertIsNone(backup_gate.skip_reason(datetime(2026, 12, 16, 14, 10), calendar))
            self.assert_asked_about(calendar, date(2026, 12, 16))
            self.assert_skipped(backup_gate.skip_reason(datetime(2026, 12, 16, 3, 0), is_trading_day),
                                "03:00", "11:30")


class CommandLineTest(unittest.TestCase):
    """命令列：工作流程只看結束碼（0 繼續、10 跳過；其他當成把關壞了，讓班次失敗）與 stdout 的那一行。"""

    def message(self, result, code):
        """結束碼要是 code，stdout 要剛好一行（空白行不算）；回傳那一行。"""
        detail = f"結束碼 {result.returncode}；stdout={result.stdout!r}；stderr={result.stderr!r}"
        self.assertEqual(result.returncode, code, detail)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, detail)
        return lines[0]

    def test_exit_code_and_reason_line(self):
        # 非交易日與時段外：結束碼 10、stdout 是原因；可以繼續：結束碼 0。第三個時刻不帶秒數，兩種寫法都要收。
        self.assertIn("2026-12-12", self.message(run_gate("2026-12-12T14:10:00"), SKIP))
        self.message(run_gate("2026-12-16T14:10:00"), CONTINUE)
        self.assertIn("11:30", self.message(run_gate("2026-12-16T10:41"), SKIP))

    def test_runs_without_third_party_packages(self):
        # 守衛步驟在安裝相依套件之前執行，用的是 runner 內建的 python3，沒有 loguru；-S 不載入 site-packages，等於那個環境。
        # 非交易日照樣擋得下來，才證明日曆真的載入了，不是走「日曆出錯就繼續」。
        if run_python("-S", "-c", "import loguru").returncode == 0:
            self.skipTest("這個環境的 python 加了 -S 還是 import 得到 loguru，模擬不出沒有第三方套件的環境")
        saturday = self.message(run_gate("2026-12-12T14:10:00", "-S"), SKIP)
        self.assertIn("2026-12-12", saturday)
        self.assertIn("交易日", saturday)
        self.assertIn("2026-12-25", self.message(run_gate("2026-12-25T14:10:00", "-S"), SKIP))
        self.message(run_gate("2026-12-16T14:10:00", "-S"), CONTINUE)

    def test_now_argument_is_utc_whatever_the_local_timezone(self):
        # --now 給的是 UTC。開發機的本地時區是 UTC+8，事後查問題時被當成本地時間就差 8 小時、結論相反。
        self.message(run_gate("2026-12-16T14:10:00", TZ="CST-8"), CONTINUE)
        self.assertIn("11:30", self.message(run_gate("2026-12-16T03:00", TZ="CST-8"), SKIP))

    def test_missing_calendar_counts_as_a_trading_day(self):
        # 日曆載入失敗（這裡把程式複製到沒有 src/ 的目錄）：當成交易日繼續，stderr 留一行提示；
        # 時段的規則不靠日曆，照常擋下。
        with tempfile.TemporaryDirectory() as bare:
            copy = Path(bare) / SCRIPT
            copy.parent.mkdir(parents=True)
            shutil.copyfile(GATE, copy)
            saturday = run_gate("2026-12-12T14:10:00", cwd=bare)
            self.message(saturday, CONTINUE)
            self.assertTrue(saturday.stderr.strip(), "日曆載入失敗要在 stderr 留提示")
            self.assertIn("11:30", self.message(run_gate("2026-12-12T03:00", cwd=bare), SKIP))

    def test_runs_without_the_now_argument(self):
        # 工作流程的呼叫不帶 --now，用的是現在的時刻；前面的測試都沒有走到那一支。結論隨執行當下而定，
        # 所以不看結論，只確認走得通：結束碼是 0 或 10（當掉是 1、參數錯誤是 2），stdout 剛好一行。
        # 這一支壞了的話，每一班後備都會被當成「把關壞了」而失敗。-S 那一次等於守衛步驟的環境。
        for options in ((), ("-S",)):
            with self.subTest(options=options):
                result = run_python(*options, SCRIPT)
                self.assertIn(result.returncode, (CONTINUE, SKIP),
                              f"結束碼 {result.returncode}；stdout={result.stdout!r}；stderr={result.stderr!r}")
                self.message(result, result.returncode)


if __name__ == "__main__":
    unittest.main()
