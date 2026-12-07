"""本機封存（scripts/archive_holdings.py）：同步、清理與防呆。全部用暫存目錄裡的暫存資料庫。"""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from src.database import Database

# scripts/ 不是套件：照檔案路徑載入
_SPEC = importlib.util.spec_from_file_location(
    "archive_holdings", Path(__file__).resolve().parent.parent / "scripts" / "archive_holdings.py")
archive_holdings = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(archive_holdings)

LATEST = date(2026, 6, 30)
ETFS = ("00981A", "00403A")
STOCKS = (("2330", 1000, 9.5), ("2454", 500, 4.2))
ORDER = {"etf_list": "etf_code", "holdings": "id", "fund_assets": "etf_code, date"}
NO_CHANGE = {"etf_list": 0, "holdings": 0, "fund_assets": 0}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def query(path, sql, params=()):
    with closing(sqlite3.connect(str(path))) as con:
        return con.execute(sql, params).fetchall()


def execute(path, sql, params=()):
    with closing(sqlite3.connect(str(path))) as con:
        con.execute(sql, params)
        con.commit()


def tables(path):
    return {row[0] for row in query(path, "SELECT name FROM sqlite_master WHERE type='table'")}


def columns(path, table):
    return [row[1] for row in query(path, f"PRAGMA table_info({table})")]


def table_rows(path, table):
    """整張表（全部欄位、順序固定）；沒有這張表回 None。"""
    if table not in tables(path):
        return None
    return query(path, f"SELECT * FROM {table} ORDER BY {ORDER[table]}")


def groups_before(path, cutoff, table="holdings"):
    """date < cutoff 留下的 (etf_code, date, 列數)，依 etf_code、date 排序。"""
    return query(path, f"SELECT etf_code, date, COUNT(*) FROM {table} WHERE date < ? "
                       f"GROUP BY etf_code, date ORDER BY etf_code, date", (cutoff,))


def make_source(path, first, last, fund_assets=True, etfs=ETFS, skip=None):
    """
    first～last 每個日曆天：每檔 ETF 各兩檔股票與一筆規模；skip(etf, day) 為真的那天那檔沒有資料（週末、停更、下市）。
    created_at 是資料日期當天，id 照日期先後。
    """
    Database(str(path))
    holdings, sizes = [], []
    day = first
    while day <= last:
        offset, stamp = (day - first).days, f"{day} 10:00:00"
        for etf in etfs:
            if skip and skip(etf, day):
                continue
            for code, shares, weight in STOCKS:
                holdings.append((etf, code, code, shares + offset, 0.0, weight, day.isoformat(), stamp))
            sizes.append((etf, day.isoformat(), 1e10 + offset, stamp))
        day += timedelta(days=1)
    with closing(sqlite3.connect(str(path))) as con:
        con.executemany("INSERT INTO etf_list (etf_code, etf_name, issuer, listing_date, last_updated) "
                        "VALUES (?, ?, 'issuer', '', '2026-06-30 21:00:00')", [(etf, f"基金{etf}") for etf in etfs])
        con.executemany("INSERT INTO holdings (etf_code, stock_code, stock_name, shares, market_value, weight, date, "
                        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", holdings)
        if fund_assets:
            con.executemany("INSERT INTO fund_assets (etf_code, date, net_assets, created_at) VALUES (?, ?, ?, ?)", sizes)
        else:
            con.execute("DROP TABLE fund_assets")  # 還沒有基金規模表的舊資料庫
        con.commit()


def add_holding(path, day, etf="00981A", code="2330"):
    execute(path, "INSERT INTO holdings (etf_code, stock_code, stock_name, shares, market_value, weight, date, created_at) "
                  "VALUES (?, ?, ?, 1, 0.0, 9.5, ?, ?)", (etf, code, code, day.isoformat(), f"{day} 10:00:00"))


class ArchiveHoldingsTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        (self.work / "repo").mkdir()
        self.source_db = self.work / "repo" / "etf_holdings.db"
        self.archive_db = self.work / "archive" / "etf_holdings_archive.db"  # 上層目錄還不存在：sync 要自己建

    def assertMirrors(self, archive_db, source_db, names=("etf_list", "holdings", "fund_assets")):
        for table in names:
            self.assertEqual(table_rows(archive_db, table), table_rows(source_db, table), table)

    def test_first_sync_copies_every_row_and_a_second_sync_changes_nothing(self):
        make_source(self.source_db, LATEST - timedelta(days=9), LATEST)
        source_before = sha(self.source_db)
        first = archive_holdings.sync(self.source_db, self.archive_db)
        self.assertEqual(first["added"], {"etf_list": 2, "holdings": 40, "fund_assets": 20})
        self.assertEqual(first["removed"], NO_CHANGE)
        self.assertMirrors(self.archive_db, self.source_db)  # 逐列相同，含 id 與 created_at

        archive_before = sha(self.archive_db)
        second = archive_holdings.sync(self.source_db, self.archive_db)
        self.assertEqual(second["added"], NO_CHANGE)
        self.assertEqual(second["removed"], NO_CHANGE)
        self.assertEqual(query(self.archive_db, "SELECT COUNT(*) FROM archive_removed"), [(0,)])
        self.assertEqual(sha(self.archive_db), archive_before)
        self.assertEqual(sha(self.source_db), source_before)
        # 封存檔不可以有 pruned_before：那是 repo 資料庫清理過的記號，報表工具看到就不用這個資料庫
        self.assertEqual(query(self.archive_db, "SELECT key, value FROM archive_state"),
                         [("source_max_created_at", f"{LATEST} 10:00:00")])

    def test_corrected_row_and_deleted_group_follow_the_source(self):
        make_source(self.source_db, LATEST - timedelta(days=9), LATEST)
        archive_holdings.sync(self.source_db, self.archive_db)
        before = table_rows(self.archive_db, "holdings")
        corrected_day, deleted_day = (LATEST - timedelta(days=3)).isoformat(), (LATEST - timedelta(days=5)).isoformat()
        old_row = query(self.source_db, "SELECT * FROM holdings WHERE etf_code='00981A' AND stock_code='2330' AND date=?",
                        (corrected_day,))[0]
        group = query(self.source_db, "SELECT * FROM holdings WHERE etf_code='00403A' AND date=? ORDER BY id",
                      (deleted_day,))
        old_size = query(self.source_db, "SELECT * FROM fund_assets WHERE etf_code='00403A' AND date=?", (deleted_day,))[0]
        execute(self.source_db, "UPDATE holdings SET shares = shares + 7 WHERE id = ?", (old_row[0],))
        execute(self.source_db, "DELETE FROM holdings WHERE etf_code='00403A' AND date=?", (deleted_day,))
        execute(self.source_db, "DELETE FROM fund_assets WHERE etf_code='00403A' AND date=?", (deleted_day,))

        result = archive_holdings.sync(self.source_db, self.archive_db)
        self.assertEqual(result["removed"], {"etf_list": 0, "holdings": 3, "fund_assets": 1})
        self.assertEqual(result["added"], {"etf_list": 0, "holdings": 1, "fund_assets": 0})
        self.assertMirrors(self.archive_db, self.source_db)
        holding_columns, size_columns = columns(self.source_db, "holdings"), columns(self.source_db, "fund_assets")
        removed = [(table, json.loads(row)) for table, row in
                   query(self.archive_db, "SELECT table_name, row_json FROM archive_removed")]
        self.assertCountEqual(removed, [("holdings", dict(zip(holding_columns, row))) for row in [old_row] + group]
                              + [("fund_assets", dict(zip(size_columns, old_size)))])
        # 其他列原封不動（id、created_at 都一樣）
        after = table_rows(self.archive_db, "holdings")
        self.assertEqual([row for row in after if row[0] != old_row[0]],
                         [row for row in before if row[0] != old_row[0] and row not in group])

    def test_source_without_fund_assets_table(self):
        make_source(self.source_db, LATEST - timedelta(days=4), LATEST, fund_assets=False)
        result = archive_holdings.sync(self.source_db, self.archive_db)
        self.assertEqual(result["added"]["fund_assets"], 0)
        self.assertEqual(table_rows(self.archive_db, "fund_assets"), [])
        self.assertMirrors(self.archive_db, self.source_db, ("etf_list", "holdings"))
        self.assertNotIn("fund_assets", tables(self.source_db))  # 來源唯讀，不會被補建這張表

    def test_prune_waits_for_a_full_batch_and_keeps_each_etfs_last_snapshot(self):
        keep = 366  # LATEST 往前 366 天是星期日：界線落在沒有資料的日子
        cutoff_day = LATEST - timedelta(days=keep)
        self.assertEqual(cutoff_day.isoweekday(), 7)
        boundary = cutoff_day - timedelta(days=archive_holdings.PRUNE_BATCH_DAYS)
        friday = cutoff_day - timedelta(days=2)
        stopped = cutoff_day - timedelta(days=10)

        def skip(etf, day):
            # 只有平日有資料；00403A 界線前的星期四、五停更；00999A 在 stopped 之後沒有資料（下市）
            return (day.isoweekday() > 5 or (etf == "00403A" and friday - timedelta(days=1) <= day <= friday)
                    or (etf == "00999A" and day > stopped))

        make_source(self.source_db, boundary, LATEST, etfs=ETFS + ("00999A",), skip=skip)
        untouched = sha(self.source_db)
        result = archive_holdings.prune(self.source_db, self.archive_db, keep_days=keep)
        self.assertFalse(result["pruned"])
        self.assertIsNone(result["cutoff"])
        self.assertEqual(sha(self.source_db), untouched)

        add_holding(self.source_db, boundary - timedelta(days=1))  # 再早一天：超過 keep + PRUNE_BATCH_DAYS
        everything, sizes = table_rows(self.source_db, "holdings"), table_rows(self.source_db, "fund_assets")
        max_id = max(row[0] for row in everything)
        cutoff = cutoff_day.isoformat()
        result = archive_holdings.prune(self.source_db, self.archive_db, keep_days=keep)
        self.assertTrue(result["pruned"])
        self.assertEqual((result["cutoff"], result["pruned_before"]), (cutoff, cutoff))
        # 來源剩 date >= cutoff，加上每檔在界線前的最後一份快照與最後一筆規模：界線是星期日，00981A 留星期五；
        # 00403A 停更，留它自己的最後一份（星期三）；00999A 界線後完全沒有資料，仍留它的最後一份
        last = {"00981A": friday.isoformat(), "00403A": (friday - timedelta(days=2)).isoformat(),
                "00999A": stopped.isoformat()}
        baselines = [(etf, last[etf], len(STOCKS)) for etf in sorted(last)]
        self.assertEqual(groups_before(self.source_db, cutoff), baselines)
        self.assertEqual(groups_before(self.source_db, cutoff, "fund_assets"), [(etf, day, 1) for etf, day, _ in baselines])
        self.assertEqual(result["baselines"]["holdings"], baselines)
        kept = [row for row in everything if row[7] >= cutoff or row[7] == last[row[1]]]
        kept_sizes = [row for row in sizes if row[1] >= cutoff or row[1] == last[row[0]]]
        self.assertEqual(table_rows(self.source_db, "holdings"), kept)
        self.assertEqual(table_rows(self.source_db, "fund_assets"), kept_sizes)
        self.assertEqual(result["pruned_rows"], {"holdings": len(everything) - len(kept),
                                                 "fund_assets": len(sizes) - len(kept_sizes)})
        self.assertEqual(query(self.source_db, "SELECT key, value FROM archive_state"), [("pruned_before", cutoff)])
        self.assertLess(result["source_bytes_after"], result["source_bytes_before"])
        self.assertEqual(table_rows(self.archive_db, "holdings"), everything)  # 封存檔仍有全部列
        self.assertEqual(table_rows(self.archive_db, "fund_assets"), sizes)

        # 清理後照常能用 Database() 寫入，id 接續原本的序號
        Database(str(self.source_db)).insert_holdings([{
            "etf_code": "00981A", "stock_code": "2317", "stock_name": "鴻海", "shares": 10, "market_value": 0,
            "weight": 1.0, "date": (LATEST + timedelta(days=3)).isoformat(), "source_dated": True}])
        new_id = query(self.source_db, "SELECT id FROM holdings WHERE stock_code='2317'")[0][0]
        self.assertGreater(new_id, max_id)

        # 再同步：早於 pruned_before 的列是已經清掉的歷史（基準快照還在來源，照常比對），不會被移進 archive_removed
        result = archive_holdings.sync(self.source_db, self.archive_db)
        self.assertEqual(result["removed"], NO_CHANGE)
        self.assertEqual(result["added"]["holdings"], 1)
        self.assertEqual(query(self.archive_db, "SELECT COUNT(*) FROM archive_removed"), [(0,)])
        self.assertEqual(query(self.archive_db, "SELECT COUNT(*) FROM holdings WHERE date < ?", (cutoff,)),
                         [(sum(row[7] < cutoff for row in everything),)])

    def test_a_later_cutoff_deletes_the_old_baselines_and_keeps_the_new_ones(self):
        stopped = LATEST - timedelta(days=170)  # 00999A 這天之後就沒有資料
        make_source(self.source_db, LATEST - timedelta(days=200), LATEST, etfs=ETFS + ("00999A",),
                    skip=lambda etf, day: etf == "00999A" and day > stopped)
        everything, sizes = table_rows(self.source_db, "holdings"), table_rows(self.source_db, "fund_assets")
        first = archive_holdings.prune(self.source_db, self.archive_db, keep_days=150)
        old_cutoff, old_last = (LATEST - timedelta(days=150)).isoformat(), (LATEST - timedelta(days=151)).isoformat()
        self.assertEqual(first["cutoff"], old_cutoff)
        self.assertEqual(groups_before(self.source_db, old_cutoff), [
            ("00403A", old_last, len(STOCKS)), ("00981A", old_last, len(STOCKS)), ("00999A", stopped.isoformat(), len(STOCKS))])

        second = archive_holdings.prune(self.source_db, self.archive_db, keep_days=100)
        new_cutoff, new_last = (LATEST - timedelta(days=100)).isoformat(), (LATEST - timedelta(days=101)).isoformat()
        self.assertTrue(second["pruned"])
        self.assertEqual((second["cutoff"], second["pruned_before"]), (new_cutoff, new_cutoff))
        # 舊的基準快照（old_last）已不是界線前最晚的一組，刪掉；00999A 之後沒有資料，它的那一份繼續留著
        last = {"00403A": new_last, "00981A": new_last, "00999A": stopped.isoformat()}
        self.assertEqual(groups_before(self.source_db, new_cutoff),
                         [(etf, last[etf], len(STOCKS)) for etf in sorted(last)])
        self.assertEqual(table_rows(self.source_db, "holdings"),
                         [row for row in everything if row[7] >= new_cutoff or row[7] == last[row[1]]])
        self.assertEqual(table_rows(self.source_db, "fund_assets"),
                         [row for row in sizes if row[1] >= new_cutoff or row[1] == last[row[0]]])
        # 封存檔始終有全部列；刪的都是封存檔已經有的列，archive_removed 沒有因此增加
        self.assertEqual(table_rows(self.archive_db, "holdings"), everything)
        self.assertEqual(table_rows(self.archive_db, "fund_assets"), sizes)
        self.assertEqual(query(self.archive_db, "SELECT COUNT(*) FROM archive_removed"), [(0,)])
        result = archive_holdings.sync(self.source_db, self.archive_db)
        self.assertEqual((result["added"], result["removed"]), (NO_CHANGE, NO_CHANGE))
        self.assertEqual(query(self.archive_db, "SELECT COUNT(*) FROM archive_removed"), [(0,)])

    def test_pruning_again_with_the_same_cutoff_changes_nothing(self):
        make_source(self.source_db, LATEST - timedelta(days=200), LATEST)
        first = archive_holdings.prune(self.source_db, self.archive_db, keep_days=150)
        self.assertTrue(first["pruned"])
        source_before, archive_before = sha(self.source_db), sha(self.archive_db)
        again = archive_holdings.prune(self.source_db, self.archive_db, keep_days=150)
        self.assertEqual((again["pruned"], again["cutoff"], again["pruned_before"]), (False, None, first["cutoff"]))
        self.assertIn("不需要清", again["message"])
        self.assertEqual(sha(self.source_db), source_before)  # 留著的基準快照不會讓它重寫檔案、VACUUM
        self.assertEqual(sha(self.archive_db), archive_before)

        # 界線前除了基準快照沒有別的列（00999A 早就沒有資料，00981A 界線後才開始）：同樣不需要清、不寫檔
        lone_db, lone_day = self.work / "repo" / "lone.db", LATEST - timedelta(days=300)

        def skip(etf, day):
            return day != lone_day if etf == "00999A" else day < LATEST - timedelta(days=100)

        make_source(lone_db, lone_day, LATEST, etfs=("00981A", "00999A"), skip=skip)
        before = sha(lone_db)
        result = archive_holdings.prune(lone_db, self.work / "lone_archive.db", keep_days=150)
        self.assertEqual((result["pruned"], result["cutoff"]), (False, None))
        self.assertEqual(result["plan"]["rows"], {"holdings": 0, "fund_assets": 0})
        self.assertEqual(result["plan"]["baselines"]["holdings"], [("00999A", lone_day.isoformat(), len(STOCKS))])
        self.assertEqual(sha(lone_db), before)
        self.assertNotIn("archive_state", tables(lone_db))

    def test_prune_leaves_a_young_source_untouched(self):
        make_source(self.source_db, LATEST - timedelta(days=200), LATEST)
        before = sha(self.source_db)
        result = archive_holdings.prune(self.source_db, self.archive_db)
        self.assertFalse(result["pruned"])
        self.assertIsNone(result["cutoff"])
        self.assertEqual(sha(self.source_db), before)
        self.assertNotIn("archive_state", tables(self.source_db))
        self.assertMirrors(self.archive_db, self.source_db)  # 同步照做

    def test_size_limit_prunes_regardless_of_days_but_never_inside_min_keep_days(self):
        make_source(self.source_db, LATEST - timedelta(days=199), LATEST)  # 200 天：天數的條件不成立
        refused_db = self.work / "repo" / "refused.db"
        shutil.copyfile(self.source_db, refused_db)
        mib = self.source_db.stat().st_size / 2 ** 20
        total = len(table_rows(self.source_db, "holdings"))

        # 上限設成目前大小的 0.8 倍：保留的列數不超過總列數 × 0.8 × SIZE_TARGET
        result = archive_holdings.prune(self.source_db, self.archive_db, max_mb=mib * 0.8)
        self.assertTrue(result["pruned"])
        cutoff, budget = result["cutoff"], total * 0.8 * archive_holdings.SIZE_TARGET
        kept = query(self.source_db, "SELECT COUNT(*) FROM holdings WHERE date >= ?", (cutoff,))[0][0]
        self.assertLessEqual(kept, budget + 1e-6)
        self.assertGreater(kept + len(ETFS) * len(STOCKS), budget - 1e-6)  # 再多留一天就超過
        self.assertLessEqual(cutoff, (LATEST - timedelta(days=archive_holdings.MIN_KEEP_DAYS)).isoformat())
        day_before = (date.fromisoformat(cutoff) - timedelta(days=1)).isoformat()  # 每天都有資料：基準快照是界線前一天
        self.assertEqual(groups_before(self.source_db, cutoff), [(etf, day_before, len(STOCKS)) for etf in sorted(ETFS)])

        # 上限小到要清進最近 MIN_KEEP_DAYS 天：拒絕，來源不變
        before = sha(refused_db)
        with self.assertRaisesRegex(archive_holdings.ArchiveError, "MIN_KEEP_DAYS"):
            archive_holdings.prune(refused_db, self.work / "refused_archive.db", max_mb=mib * 0.3)
        self.assertEqual(sha(refused_db), before)
        self.assertNotIn("archive_state", tables(refused_db))

    def test_delete_step_refuses_when_the_archive_does_not_match(self):
        make_source(self.source_db, LATEST - timedelta(days=420), LATEST)
        original = table_rows(self.source_db, "holdings")
        archive_holdings.sync(self.source_db, self.archive_db)
        cutoff = (LATEST - timedelta(days=archive_holdings.KEEP_DAYS)).isoformat()
        victim = query(self.archive_db, "SELECT id, shares FROM holdings WHERE date < ? ORDER BY id LIMIT 1", (cutoff,))[0]
        execute(self.archive_db, "UPDATE holdings SET shares = shares + 1 WHERE id = ?", (victim[0],))

        before = sha(self.source_db)
        with self.assertRaisesRegex(archive_holdings.ArchiveError, "對不上"):
            archive_holdings._delete_archived(self.source_db, self.archive_db, cutoff)
        self.assertEqual(sha(self.source_db), before)
        self.assertNotIn("archive_state", tables(self.source_db))

        # 經由 prune()：先同步把那一列修回來（改過的版本記在 archive_removed），清理照常
        result = archive_holdings.prune(self.source_db, self.archive_db)
        self.assertTrue(result["pruned"])
        self.assertEqual(result["removed"]["holdings"], 1)
        removed = [json.loads(row) for (row,) in query(self.archive_db, "SELECT row_json FROM archive_removed")]
        self.assertEqual([(row["id"], row["shares"]) for row in removed], [(victim[0], victim[1] + 1)])
        self.assertEqual(table_rows(self.archive_db, "holdings"), original)

    def test_a_failed_prune_leaves_the_source_file_untouched(self):
        make_source(self.source_db, LATEST - timedelta(days=420), LATEST)
        before = sha(self.source_db)
        work_db = self.source_db.with_name(self.source_db.name + ".tmp")
        # 刪除、VACUUM、驗證都在工作副本上做，全部通過才換上去：不論哪一步失敗，來源一個位元組都沒變，工作副本也不留
        for step, error in (("_verify_pruned", archive_holdings.ArchiveError("驗證沒過")),
                            ("_delete_archived", sqlite3.OperationalError("disk I/O error"))):
            with patch.object(archive_holdings, step, side_effect=error):
                with self.assertRaises(archive_holdings.ArchiveError):
                    archive_holdings.prune(self.source_db, self.archive_db)
            self.assertEqual(sha(self.source_db), before, step)
            self.assertFalse(work_db.exists(), step)
        # 換上去的那一步被拒（Windows 上別的程式一時開著來源）：隔一下再試，一直被拒才放棄，來源同樣不變
        real_replace, refused = os.replace, []

        def refuse_twice(work, source):
            if len(refused) < 2:
                refused.append(work)
                raise PermissionError(13, "Access is denied")
            real_replace(work, source)

        with patch.object(archive_holdings.time, "sleep") as sleep:
            with patch.object(archive_holdings.os, "replace", side_effect=PermissionError(13, "Access is denied")):
                with self.assertRaisesRegex(archive_holdings.ArchiveError, "來源不變"):
                    archive_holdings.prune(self.source_db, self.archive_db)
            self.assertEqual(sleep.call_count, archive_holdings.REPLACE_ATTEMPTS - 1)
            self.assertEqual(sha(self.source_db), before)
            self.assertFalse(work_db.exists())
            self.assertNotIn("archive_state", tables(self.source_db))
            self.assertMirrors(self.archive_db, self.source_db)  # 同步在清理之前，已經做完

            # 之後照常清得掉：被拒兩次後成功；上一次中斷時留下的工作副本不礙事
            work_db.write_bytes(b"left over from an interrupted run")
            with patch.object(archive_holdings.os, "replace", side_effect=refuse_twice):
                result = archive_holdings.prune(self.source_db, self.archive_db)
        self.assertEqual(len(refused), 2)
        self.assertTrue(result["pruned"])
        self.assertFalse(work_db.exists())
        self.assertEqual(query(self.source_db, "SELECT value FROM archive_state WHERE key='pruned_before'"),
                         [((LATEST - timedelta(days=archive_holdings.KEEP_DAYS)).isoformat(),)])

    def test_stale_source_stops_sync_unless_allowed(self):
        make_source(self.source_db, LATEST - timedelta(days=9), LATEST - timedelta(days=1))
        stale_db = self.work / "repo" / "stale.db"
        shutil.copyfile(self.source_db, stale_db)
        add_holding(self.source_db, LATEST)  # 來源後來多了最晚寫入的一列
        archive_holdings.sync(self.source_db, self.archive_db)

        before = sha(self.archive_db)
        with self.assertRaisesRegex(archive_holdings.ArchiveError, "還舊"):
            archive_holdings.sync(stale_db, self.archive_db)
        self.assertEqual(sha(self.archive_db), before)

        result = archive_holdings.sync(stale_db, self.archive_db, allow_large_change=True)
        self.assertEqual(result["removed"]["holdings"], 1)
        self.assertMirrors(self.archive_db, stale_db)

    def test_removing_too_many_rows_stops_sync_unless_allowed(self):
        make_source(self.source_db, LATEST - timedelta(days=9), LATEST)
        archive_holdings.sync(self.source_db, self.archive_db)
        execute(self.source_db, "DELETE FROM holdings WHERE date = ?", ((LATEST - timedelta(days=5)).isoformat(),))

        before = sha(self.archive_db)
        with patch.object(archive_holdings, "MAX_REMOVED_ROWS", 3):
            with self.assertRaisesRegex(archive_holdings.ArchiveError, "超過上限"):
                archive_holdings.sync(self.source_db, self.archive_db)
            self.assertEqual(sha(self.archive_db), before)
            result = archive_holdings.sync(self.source_db, self.archive_db, allow_large_change=True)
        self.assertEqual(result["removed"]["holdings"], len(ETFS) * len(STOCKS))
        self.assertMirrors(self.archive_db, self.source_db)

    def test_dry_run_reports_the_cutoff_and_changes_nothing(self):
        make_source(self.source_db, LATEST - timedelta(days=420), LATEST)
        archive_holdings.sync(self.source_db, self.archive_db)
        source_before, archive_before = sha(self.source_db), sha(self.archive_db)
        cutoff = (LATEST - timedelta(days=archive_holdings.KEEP_DAYS)).isoformat()

        result = archive_holdings.prune(self.source_db, self.archive_db, dry_run=True)
        self.assertFalse(result["pruned"])
        self.assertEqual(result["cutoff"], cutoff)
        # 每天都有資料：各檔的基準快照是界線前一天，不算在要刪的列裡
        day_before = (LATEST - timedelta(days=archive_holdings.KEEP_DAYS + 1)).isoformat()
        self.assertEqual(result["baselines"]["holdings"], [(etf, day_before, len(STOCKS)) for etf in sorted(ETFS)])
        self.assertEqual(result["pruned_rows"], {
            "holdings": query(self.source_db, "SELECT COUNT(*) FROM holdings WHERE date < ?", (day_before,))[0][0],
            "fund_assets": query(self.source_db, "SELECT COUNT(*) FROM fund_assets WHERE date < ?", (day_before,))[0][0]})
        self.assertGreater(result["pruned_rows"]["holdings"], 0)
        self.assertEqual(sha(self.source_db), source_before)
        self.assertEqual(sha(self.archive_db), archive_before)
        self.assertNotIn("archive_state", tables(self.source_db))

    def test_command_line_writes_the_result_file_and_status_is_read_only(self):
        make_source(self.source_db, LATEST - timedelta(days=9), LATEST)
        result_file = self.work / "last-archive.json"
        common = ["--source", str(self.source_db), "--archive", str(self.archive_db)]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(archive_holdings, "logger"), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(archive_holdings.main(["status"] + common), 0)  # 封存檔還不存在：說明並回 0
            self.assertFalse(self.archive_db.parent.exists())
            self.assertEqual(archive_holdings.main(["sync"] + common + ["--result-file", str(result_file)]), 0)
            synced = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(archive_holdings.main(["prune"] + common + ["--keep-days", "30",
                                                                         "--result-file", str(result_file)]), 1)
            failed = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(archive_holdings.main(["status"] + common), 0)
        required = {"ok", "action", "added", "removed", "pruned", "pruned_before", "pruned_rows",
                    "source_bytes_before", "source_bytes_after", "message"}
        self.assertLessEqual(required, set(synced))
        self.assertEqual((synced["ok"], synced["action"], synced["pruned"]), (True, "sync", False))
        self.assertEqual(synced["added"]["holdings"], 40)
        self.assertLessEqual(required, set(failed))
        self.assertEqual((failed["ok"], failed["action"], failed["pruned"]), (False, "prune", False))
        self.assertIn("MIN_KEEP_DAYS", failed["message"])
        self.assertIn("MIN_KEEP_DAYS", err.getvalue())  # 失敗訊息印到 stderr
        self.assertIn("archive_removed 0", out.getvalue())

    def test_default_archive_location(self):
        with patch.dict(os.environ):
            os.environ.pop("LOCALAPPDATA", None)
            os.environ.pop("TWETF_ARCHIVE_DB", None)
            self.assertEqual(archive_holdings.default_archive_db(), Path.home() / ".local" / "share"
                             / "TWActiveETFCrawler" / "archive" / "etf_holdings_archive.db")
            os.environ["LOCALAPPDATA"] = str(self.work)
            self.assertEqual(archive_holdings.default_archive_db(),
                             self.work / "TWActiveETFCrawler" / "archive" / "etf_holdings_archive.db")
            os.environ["TWETF_ARCHIVE_DB"] = str(self.work / "elsewhere.db")
            self.assertEqual(archive_holdings.default_archive_db(), self.work / "elsewhere.db")


if __name__ == "__main__":
    unittest.main()
