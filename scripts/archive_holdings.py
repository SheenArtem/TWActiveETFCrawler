r"""
持股資料庫的本機完整封存，與 repo 資料庫的保留範圍。

為什麼需要：data/etf_holdings.db 每天提交進 repo，持股資料要永久保留，但 GitHub 單一檔案上限 100 MB（超過 50 MB
就警告），資料庫每年約長 50 MB。所以完整的歷史在開發機留一份「封存檔」，repo 裡的資料庫只留最近一段（KEEP_DAYS 天，
另有大小上限 MAX_DB_MB）：較早的列先確認封存檔裡有一模一樣的一列，才從 repo 的資料庫刪掉；但每檔 ETF 在界線前的
最後一份快照（基準快照）留著，界線後的第一份快照才有「同一檔的前一個資料日」可以比較。清理只在開發機做；
GitHub Actions 的班次完全不知道這件事，也不刪任何資料。規則與理由見 .ai/guides/data-archive.md。

封存檔在哪裡：環境變數 TWETF_ARCHIVE_DB；沒設時是 %LOCALAPPDATA%\TWActiveETFCrawler\archive\etf_holdings_archive.db
（沒有 LOCALAPPDATA 的環境：~/.local/share/TWActiveETFCrawler/archive/etf_holdings_archive.db）。它永遠是 repo 資料庫的
超集合，完整歷史只增不減：來源事後修正或刪除、要從封存檔正式表移走或覆蓋的列，先整列記進它的 archive_removed 表。

用法（--source 預設 data/etf_holdings.db，--archive 預設見上）：
    # 讓封存檔包含 repo 資料庫的全部內容；只寫封存檔
    python scripts/archive_holdings.py sync [--source PATH] [--archive PATH] [--allow-large-change] [--result-file PATH]

    # 先同步，再把 repo 資料庫清到保留範圍；大多數日子「不需要清」，來源檔案不變
    python scripts/archive_holdings.py prune [--keep-days N] [--max-mb N] [--dry-run] [其餘選項同 sync]
    #   --dry-run：照常同步封存檔，只回報 repo 資料庫會清到哪一天、幾列，不動它
    #   清理在來源旁邊的工作副本（<來源檔名>.tmp）上做完、驗證過，才一次換上去：中途失敗時來源檔案不變

    # 兩邊的列數、日期範圍、檔案大小（只讀）
    python scripts/archive_holdings.py status [--source PATH] [--archive PATH]

    開發機的排程（scripts/local_megafunds_job.ps1）每次在回補兆豐之前跑 prune。--result-file 另寫一份 JSON
    （ok、action、added、removed、pruned、pruned_before、pruned_rows、source_bytes_before、source_bytes_after、message）
    給排程讀，失敗時也寫。

防呆（加 --allow-large-change 才放行）：封存檔上次同步看過的來源比這次的還新（多半是拿到舊的 clone）；
一次同步要從封存檔移走超過 MAX_REMOVED_ROWS 列（來源可能壞了或拿錯檔）。其他對不上的情況一律中止、什麼都不寫。

用封存檔重生較早的報表：repo 資料庫在 pruned_before 之前只剩各檔的基準快照。一份報表釘住的各檔資料日期都不早於
pruned_before 時，repo 資料庫就能重生；有一檔更早，工具改用 --db 指到封存檔（都是唯讀開檔）：
    python scripts/pinned_reports.py --control all --db <封存檔>
    python scripts/pinned_reports.py --refresh 00994A --from 2026-08-05 --to 2026-10-22 --db <封存檔>

封存檔遺失時：repo 的 Git 歷史裡每個 commit 都有當時完整的 repo 資料庫，用 git show <commit>:data/etf_holdings.db
取出成檔案（PowerShell 5.1 的 > 會弄壞二進位檔，改用 cmd /c 或 Git Bash）。清掉的列還在「那次清理的前一個 commit」裡：
用 git log --grep=清到 -- data/etf_holdings.db 找出清理的 commit，依時間先後對每一個的前一版（<commit>~1）各跑一次
sync --source <取出的檔案> --archive <新的封存檔>，最後再對現在的 data/etf_holdings.db 跑一次 sync。
要在完整的 clone 做：排程的專用 clone 是淺層 clone，沒有歷史。

結束碼：0 = 成功（含「不需要清」）；1 = 失敗（原因印在 stderr）。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loguru import logger  # noqa: E402

from src.database import Database  # noqa: E402

KEEP_DAYS = 365          # repo 資料庫保留最近幾個日曆天（以資料庫裡最新的持股日期為準，不看系統時鐘）
MAX_DB_MB = 48           # repo 資料庫檔案的大小上限（MiB）；超過就再往後清，不論 KEEP_DAYS（GitHub 超過 50 MiB 警告、100 MiB 拒收）
MIN_KEEP_DAYS = 90       # 無論如何至少保留這麼多天；算出來的界線比這個更晚就拒絕執行
PRUNE_BATCH_DAYS = 31    # 可清的資料累積超過這麼多天才動手：清理會 VACUUM、整個二進位檔重寫，不要每天做
MAX_REMOVED_ROWS = 5000  # 一次同步要從封存檔移走的列數上限，超過就中止（來源可能壞了或拿錯檔），加 --allow-large-change 才做
SIZE_TARGET = 0.9        # 超過大小上限時，以列數估算清到上限的這個比例：清完留約一個月的成長空間，不會之後天天碰到上限
REPLACE_ATTEMPTS = 10    # 清理後的版本換上去時被拒（Windows 上別的程式一時開著來源）最多試幾次，每次隔 1 秒

SOURCE_DB = ROOT / "data" / "etf_holdings.db"
MIB = 1024 * 1024

# 同步的表與判斷「同一列」用的主鍵。holdings 的 id 也要一模一樣：get_holdings_by_date() 以 weight DESC 排序，
# 權重相同時的先後取決於 rowid，重生歷史報表要逐位元組相同。
KEYS = {"etf_list": ("etf_code",), "holdings": ("id",), "fund_assets": ("etf_code", "date")}
# 以 (etf_code, date) 成組、清理時會刪的表
DATED = ("holdings", "fund_assets")


class ArchiveError(RuntimeError):
    """防呆擋下、對不上或驗證沒過。丟出時來源檔案不變。"""


def default_archive_db() -> Path:
    """封存檔的預設位置：環境變數 TWETF_ARCHIVE_DB；沒設時在 LOCALAPPDATA 底下（沒有這個變數的環境用 ~/.local/share）。"""
    configured = os.environ.get("TWETF_ARCHIVE_DB")
    if configured:
        return Path(configured)
    base = os.environ.get("LOCALAPPDATA")
    base_dir = Path(base) if base else Path.home() / ".local" / "share"
    return base_dir / "TWActiveETFCrawler" / "archive" / "etf_holdings_archive.db"


def _ro_uri(path: Path) -> str:
    """唯讀開檔的 SQLite URI（同 scripts/pinned_reports.py 的 source_etfs()）：檔案的位元組不會被改動。"""
    return f"file:{quote(Path(path).resolve().as_posix())}?mode=ro"


def _connect(path: Path, read_only: bool = False) -> sqlite3.Connection:
    """交易一律自己 BEGIN／COMMIT（isolation_level=None）；uri=True 讓 ATTACH 也能用唯讀 URI。"""
    return sqlite3.connect(_ro_uri(path) if read_only else str(path), uri=True, isolation_level=None)


def _rollback(con: sqlite3.Connection) -> None:
    if con.in_transaction:
        con.execute("ROLLBACK")


def _size(path: Path) -> Optional[int]:
    return path.stat().st_size if path.is_file() else None


def _copy_database(source_db: Path, target_db: Path) -> None:
    """用 SQLite 的備份 API 把整個資料庫照抄到 target_db（id、sqlite_sequence 都一樣）；來源唯讀開啟。"""
    source = _connect(source_db, read_only=True)
    try:
        target = _connect(target_db)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def _discard(path: Path) -> None:
    """刪掉工作副本；不存在或一時刪不掉都無妨（.gitignore 忽略 *.tmp，下一次清理會蓋掉）。"""
    try:
        path.unlink()
    except OSError:
        pass


def _replace(work_db: Path, source_db: Path) -> None:
    """
    os.replace()：同一個目錄裡改名，來源不是原樣，就是整份換成 work_db。Windows 上只要別的程式（防毒掃描、索引、
    開著資料庫的工具）一時開著來源就會被拒，多半一兩秒就放開：隔 1 秒再試，試滿 REPLACE_ATTEMPTS 次才放棄（丟例外）。
    """
    for attempt in range(1, REPLACE_ATTEMPTS + 1):
        try:
            os.replace(work_db, source_db)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS:
                raise
            time.sleep(1)


def _tables(con: sqlite3.Connection, schema: str) -> List[str]:
    return [row[0] for row in con.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type='table'")]


def _columns(con: sqlite3.Connection, schema: str, table: str) -> List[str]:
    return [row[1] for row in con.execute(f"PRAGMA {schema}.table_info({table})")]


def _state(con: sqlite3.Connection, schema: str, key: str) -> Optional[str]:
    """archive_state 裡的值；沒有這張表或這個鍵時是 None。"""
    if "archive_state" not in _tables(con, schema):
        return None
    row = con.execute(f"SELECT value FROM {schema}.archive_state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _same_row(table: str, columns: List[str], left: str, right: str) -> str:
    """SQL 條件：left 與 right 兩列一模一樣（主鍵用 =，其餘欄位用 IS：NULL 視為相等）。"""
    parts = []
    for column in columns:
        op = "=" if column in KEYS[table] else "IS"
        parts.append(f'{left}."{column}" {op} {right}."{column}"')
    return " AND ".join(parts)


def _in_scope(table: str, alias: str) -> str:
    """
    SQL 條件：封存檔（main）的列 alias 在「鏡像範圍」內，要與來源（src）逐列相同。

    holdings／fund_assets：date >= 來源的 pruned_before（參數 :pruned_before；沒有這個值時是 NULL＝全部），
    或 (etf_code, date) 群組存在於來源。範圍外的就是已經從 repo 清掉的歷史，原封不動。
    etf_list：代號存在於來源（封存檔多出來的代號保留）。
    """
    if table == "etf_list":
        return f"EXISTS (SELECT 1 FROM src.etf_list g WHERE g.etf_code = {alias}.etf_code)"
    return (f"(:pruned_before IS NULL OR {alias}.date >= :pruned_before OR EXISTS (SELECT 1 FROM src.{table} g "
            f"WHERE g.etf_code = {alias}.etf_code AND g.date = {alias}.date))")


def _stale(table: str, columns: List[str]) -> str:
    """SQL 片段（FROM 起）：鏡像範圍內、來源沒有一模一樣的列的封存檔列。"""
    return (f"FROM main.{table} a WHERE {_in_scope(table, 'a')} AND NOT EXISTS "
            f"(SELECT 1 FROM src.{table} s WHERE {_same_row(table, columns, 's', 'a')})")


def _missing(con: sqlite3.Connection, table: str, columns: List[str]) -> int:
    """來源（src）有、封存檔（main）沒有一模一樣的列數。"""
    return con.execute(f"SELECT COUNT(*) FROM src.{table} s WHERE NOT EXISTS "
                       f"(SELECT 1 FROM main.{table} a WHERE {_same_row(table, columns, 'a', 's')})").fetchone()[0]


def _summary(con: sqlite3.Connection, schema: str) -> dict:
    """各表列數（沒有這張表是 None），以及持股的日期範圍與 ETF 檔數。"""
    tables = _tables(con, schema)
    out = {table: (con.execute(f"SELECT COUNT(*) FROM {schema}.{table}").fetchone()[0] if table in tables else None)
           for table in KEYS}
    first, last, etfs = con.execute(
        f"SELECT MIN(date), MAX(date), COUNT(DISTINCT etf_code) FROM {schema}.holdings").fetchone()
    out.update(first_date=first, last_date=last, etfs=etfs)
    return out


def _check_pair(source_db: Path, archive_db: Path) -> None:
    """
    拿錯檔的防呆，在寫入任何東西之前唯讀檢查：來源要是 repo 的持股資料庫、不是封存檔；封存檔已存在時要真的是封存檔。
    兩者對調時，清理會從封存檔刪資料，所以寧可擋下。
    """
    if not source_db.is_file():
        raise ArchiveError(f"找不到來源資料庫：{source_db}")
    if archive_db.exists() and os.path.samefile(source_db, archive_db):
        raise ArchiveError(f"來源與封存檔是同一個檔案：{source_db}")
    con = _connect(source_db, read_only=True)
    try:
        tables = _tables(con, "main")
    finally:
        con.close()
    if not {"etf_list", "holdings"} <= set(tables):
        raise ArchiveError(f"{source_db} 沒有 etf_list／holdings 表，不是持股資料庫")
    if "archive_removed" in tables:
        raise ArchiveError(f"{source_db} 有 archive_removed 表，是封存檔、不是 repo 的資料庫（--source 與 --archive 對調了？）")
    if archive_db.exists():
        con = _connect(archive_db, read_only=True)
        try:
            tables = _tables(con, "main")
            has_rows = "holdings" in tables and con.execute("SELECT 1 FROM holdings LIMIT 1").fetchone() is not None
            pruned_before = _state(con, "main", "pruned_before")
        finally:
            con.close()
        # 封存檔的第一批持股與 archive_removed 表在同一個交易裡寫入；repo 的資料庫才有 pruned_before
        if pruned_before is not None or (has_rows and "archive_removed" not in tables):
            raise ArchiveError(f"{archive_db} 不是封存檔（看起來是 repo 的資料庫），不寫入")


def sync(source_db, archive_db, allow_large_change: bool = False) -> dict:
    """
    讓封存檔包含來源的全部內容。整個同步在封存檔的單一交易裡完成，中途失敗時封存檔不變；可重複執行。

    鏡像範圍（見 _in_scope）內，封存檔與來源逐列相同（全部欄位，含 id、created_at）：封存檔有、來源沒有一模一樣的列，
    整列記進 archive_removed 後從封存檔移走；來源有、封存檔沒有的照抄。範圍外的列原封不動。
    來源沒有 fund_assets 表（舊資料庫）時跳過這張表。

    Args:
        allow_large_change: 放行兩道防呆：封存檔的 source_max_created_at 比來源 holdings 的 MAX(created_at) 新
            （來源比封存檔看過的還舊）；要移走的列數（holdings＋fund_assets）超過 MAX_REMOVED_ROWS。

    Returns:
        {action, added, removed（各表列數）, source, archive（各表列數、日期範圍、檔案大小）, pruned_before,
        source_max_created_at, message}
    """
    source_db, archive_db = Path(source_db), Path(archive_db)
    _check_pair(source_db, archive_db)
    archive_db.parent.mkdir(parents=True, exist_ok=True)
    Database(str(archive_db))  # 不存在就建立，與正式資料庫同 schema（已存在時只補缺的表）
    con = _connect(archive_db)
    try:
        con.execute("ATTACH DATABASE ? AS src", (_ro_uri(source_db),))
        con.execute("BEGIN")
        try:
            result = _mirror(con, allow_large_change)
            con.execute("COMMIT")
        except BaseException:
            _rollback(con)
            raise
        check = [row[0] for row in con.execute("PRAGMA main.quick_check")]
        if check != ["ok"]:
            raise ArchiveError(f"同步後封存檔的 PRAGMA quick_check 不是 ok：{check[:5]}")
        result["source"] = _summary(con, "src")
        result["archive"] = _summary(con, "main")
    finally:
        con.close()
    result["source"]["bytes"] = source_db.stat().st_size
    result["archive"]["bytes"] = archive_db.stat().st_size
    added, removed, src, arc = result["added"], result["removed"], result["source"], result["archive"]
    result["message"] = (
        f"同步完成：持股新增 {added['holdings']:,}、移走 {removed['holdings']:,} 列；"
        f"基金規模新增 {added['fund_assets']:,}、移走 {removed['fund_assets']:,}；"
        f"ETF 清單新增 {added['etf_list']:,}、移走 {removed['etf_list']:,}（移走的舊列記在 archive_removed）。"
        f"封存檔 {arc['holdings']:,} 列持股、{arc['etfs']} 檔 ETF（{arc['first_date']}～{arc['last_date']}）；"
        f"來源 {src['holdings']:,} 列（{src['first_date']}～{src['last_date']}），"
        f"pruned_before {result['pruned_before'] or '無'}。")
    return result


def _mirror(con: sqlite3.Connection, allow_large_change: bool) -> dict:
    """sync() 交易內的工作：防呆、移走與照抄、驗證、更新 source_max_created_at。封存檔是 main，來源是 src。"""
    source_tables = _tables(con, "src")
    tables = [table for table in KEYS if table in source_tables]
    columns = {}
    for table in tables:
        columns[table] = _columns(con, "src", table)
        archived = _columns(con, "main", table)
        if columns[table] != archived:
            raise ArchiveError(f"{table} 的欄位兩邊不同（來源 {columns[table]}，封存檔 {archived}）：先更新這支腳本")
    params = {"pruned_before": _state(con, "src", "pruned_before")}

    seen = _state(con, "main", "source_max_created_at")
    newest = con.execute("SELECT MAX(created_at) FROM src.holdings").fetchone()[0]
    if seen is not None and (newest is None or newest < seen) and not allow_large_change:
        raise ArchiveError(
            f"中止：來源比封存檔上次同步看過的還舊（來源持股最新的 created_at 是 {newest}，封存檔看過 {seen}），"
            f"多半是拿到舊的 clone。確定要以這個來源為準，加 --allow-large-change。封存檔沒有變")

    counts = {table: con.execute(f"SELECT COUNT(*) {_stale(table, columns[table])}", params).fetchone()[0]
              for table in tables}
    large = sum(counts.get(table, 0) for table in DATED)
    if large > MAX_REMOVED_ROWS and not allow_large_change:
        raise ArchiveError(
            f"中止：這次同步要從封存檔移走 {large:,} 列（持股 {counts.get('holdings', 0):,}、"
            f"基金規模 {counts.get('fund_assets', 0):,}），超過上限 {MAX_REMOVED_ROWS:,}：來源可能壞了或拿錯檔。"
            f"確定要以這個來源為準，加 --allow-large-change（移走的列會記在 archive_removed）。封存檔沒有變")

    # 封存檔自己的兩張表。archive_state 不可以有 pruned_before：那是 repo 資料庫的標記，
    # scripts/build_report_baselines.py 看到它就拒絕這個資料庫。
    con.execute("CREATE TABLE IF NOT EXISTS main.archive_removed "
                "(table_name TEXT, row_json TEXT, removed_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    con.execute("CREATE TABLE IF NOT EXISTS main.archive_state (key TEXT PRIMARY KEY, value TEXT)")
    added = {table: 0 for table in KEYS}
    removed = {table: 0 for table in KEYS}
    for table in tables:
        cols = columns[table]
        rows = con.execute(f"SELECT a.rowid, {', '.join('a.' + c for c in cols)} {_stale(table, cols)}",
                           params).fetchall()
        # 封存檔從不丟資料：先整列記下來（JSON，鍵是欄位名），再移走
        con.executemany("INSERT INTO main.archive_removed (table_name, row_json) VALUES (?, ?)",
                        [(table, json.dumps(dict(zip(cols, row[1:])), ensure_ascii=False)) for row in rows])
        con.executemany(f"DELETE FROM main.{table} WHERE rowid = ?", [(row[0],) for row in rows])
        removed[table] = len(rows)
        try:
            cursor = con.execute(
                f"INSERT INTO main.{table} ({', '.join(cols)}) SELECT {', '.join('s.' + c for c in cols)} "
                f"FROM src.{table} s WHERE NOT EXISTS (SELECT 1 FROM main.{table} a WHERE {_same_row(table, cols, 'a', 's')}) "
                f"ORDER BY {', '.join('s.' + key for key in KEYS[table])}")
        except sqlite3.IntegrityError as error:
            # 撞到的只會是鏡像範圍外的列：來源重複使用了已清掉的 id，或資料庫被換掉了
            raise ArchiveError(f"來源的 {table} 與封存檔裡已清掉的歷史撞到主鍵或唯一鍵（{error}）：已 rollback，"
                               f"封存檔不變") from error
        added[table] = cursor.rowcount

    problems = []
    for table in tables:
        missing = _missing(con, table, columns[table])
        extra = con.execute(f"SELECT COUNT(*) {_stale(table, columns[table])}", params).fetchone()[0]
        if missing or extra:
            problems.append(f"{table} 來源有 {missing} 列在封存檔找不到一模一樣的、鏡像範圍內封存檔多 {extra} 列")
    if problems:
        raise ArchiveError("同步後的驗證沒過，已 rollback、封存檔不變：" + "；".join(problems))
    if newest is not None and newest != seen:
        con.execute("INSERT OR REPLACE INTO main.archive_state (key, value) VALUES ('source_max_created_at', ?)",
                    (newest,))
    return {"action": "sync", "added": added, "removed": removed, "pruned_before": params["pruned_before"],
            "source_max_created_at": newest}


def _baselines(con: sqlite3.Connection, schema: str, table: str, cutoff: str) -> List[tuple]:
    """
    基準快照：table 裡 date < cutoff 的 (etf_code, date) 群組中，每個 etf_code 日期最晚的那一組，
    回傳 [(etf_code, date, 列數)]，依 etf_code 排序（fund_assets 每組就是一列）。清理時整組留著：界線後每一檔的
    第一份快照都要拿「同一檔的前一個資料日」比較，而界線常落在沒有資料的日子，各檔的資料日也不一定對齊
    （固定晚一天、停更）。某檔在界線後完全沒有資料（下市、長期停更）時，它的基準快照就一直留著。
    """
    return con.execute(
        f"SELECT t.etf_code, t.date, COUNT(*) FROM {schema}.{table} t JOIN "
        f"(SELECT etf_code, MAX(date) AS last FROM {schema}.{table} WHERE date < ? GROUP BY etf_code) b "
        f"ON b.etf_code = t.etf_code AND b.last = t.date GROUP BY t.etf_code, t.date ORDER BY t.etf_code",
        (cutoff,)).fetchall()


def _kept_note(cutoff: str, baselines: Dict[str, List[tuple]]) -> str:
    """訊息用：界線前留下幾份基準快照。"""
    holdings, sizes = baselines["holdings"], baselines["fund_assets"]
    return (f"各檔在 {cutoff} 之前的最後一份快照留著當比較基準（持股 {len(holdings)} 檔 "
            f"{sum(group[2] for group in holdings):,} 列、基金規模 {len(sizes)} 列）")


def _plan(source_db: Path, keep_days: int, max_mb: float) -> dict:
    """
    算清理的界線 cutoff：保留 date >= cutoff，另留各檔在界線前的基準快照（_baselines()）。不需要清時 cutoff 是 None、
    reason 說明原因。只讀。

    基準日是來源 holdings 的 MAX(date)，不看系統時鐘。天數：最早的資料早於「基準日 − keep_days − PRUNE_BATCH_DAYS」
    才採用「基準日 − keep_days」；清理過的來源從 pruned_before 起找最早的資料（更早的只剩基準快照，算進去的話，
    停更的 ETF 一直留著的那一份會讓清理變成每天做）。大小：檔案超過 max_mb MiB 時不論天數都要清，由新到舊累計各日期的
    持股列數，保留的列數不超過 總列數 × (max_mb × SIZE_TARGET) ÷ 目前檔案 MiB（基準快照量很小，不扣）。
    兩者取較晚的；晚於「基準日 − MIN_KEEP_DAYS」就丟例外。界線不晚於 pruned_before，或扣掉基準快照之後沒有可刪的列：
    不需要清（不寫檔、不 VACUUM）。rows 是扣掉基準快照之後會刪的列數，baselines 是會留下的基準快照。
    """
    con = _connect(source_db, read_only=True)
    try:
        tables = _tables(con, "main")
        dated = [table for table in DATED if table in tables]
        pruned_before = _state(con, "main", "pruned_before")
        since = pruned_before or ""  # 文字比較：任何日期都 >= ""
        firsts = [con.execute(f"SELECT MIN(date) FROM {table} WHERE date >= ?", (since,)).fetchone()[0]
                  for table in dated]
        reference = con.execute("SELECT MAX(date) FROM holdings").fetchone()[0]
        size = source_db.stat().st_size
        plan = {"reference": reference, "earliest": min([d for d in firsts if d], default=None),
                "pruned_before": pruned_before, "days_cutoff": None, "size_cutoff": None, "cutoff": None,
                "rows": {table: 0 for table in DATED}, "baselines": {table: [] for table in DATED}, "reason": None}
        if reference is None:
            plan["reason"] = "來源沒有任何持股"
            return plan
        newest_day, earliest = date.fromisoformat(reference), plan["earliest"]
        candidates = []
        batch_before = (newest_day - timedelta(days=keep_days + PRUNE_BATCH_DAYS)).isoformat()
        if earliest is not None and earliest < batch_before:
            plan["days_cutoff"] = (newest_day - timedelta(days=keep_days)).isoformat()
            candidates.append(plan["days_cutoff"])
        if size > max_mb * MIB:
            total = con.execute("SELECT COUNT(*) FROM holdings").fetchone()[0]
            budget = total * (max_mb * SIZE_TARGET) / (size / MIB)
            kept, size_cutoff = 0, (newest_day + timedelta(days=1)).isoformat()  # 連最新一天都放不下：全部都得清
            for day, count in con.execute("SELECT date, COUNT(*) FROM holdings GROUP BY date ORDER BY date DESC"):
                if kept + count > budget:
                    break
                kept += count
                size_cutoff = day
            plan["size_cutoff"] = size_cutoff
            candidates.append(size_cutoff)
        if not candidates:
            since_note = f"；{pruned_before} 之前只剩基準快照，不算" if pruned_before else ""
            plan["reason"] = (f"最早的資料 {earliest} 不早於 {batch_before}（最新 {reference} 往前 {keep_days}＋"
                              f"{PRUNE_BATCH_DAYS} 天{since_note}），檔案 {size / MIB:.1f} MiB 沒有超過 {max_mb:g} MiB")
            return plan
        cutoff = max(candidates)
        floor = (newest_day - timedelta(days=MIN_KEEP_DAYS)).isoformat()
        if cutoff > floor:
            raise ArchiveError(
                f"拒絕清理：算出來的界線 {cutoff} 晚於 {floor}（最新 {reference} 往前 MIN_KEEP_DAYS {MIN_KEEP_DAYS} 天）；"
                f"檔案 {size / MIB:.1f} MiB、大小上限 {max_mb:g} MiB。來源沒有動")
        if pruned_before is not None and cutoff <= pruned_before:
            plan["reason"] = f"界線 {cutoff} 不晚於來源目前的 pruned_before {pruned_before}（只會往後），沒有東西可清"
            return plan
        for table in dated:
            baselines = _baselines(con, "main", table, cutoff)
            older = con.execute(f"SELECT COUNT(*) FROM {table} WHERE date < ?", (cutoff,)).fetchone()[0]
            plan["baselines"][table] = baselines
            plan["rows"][table] = older - sum(group[2] for group in baselines)
        if not any(plan["rows"].values()):
            plan["reason"] = f"界線 {cutoff} 之前除了各檔的最後一份快照（比較基準）沒有別的列，沒有東西可清"
            return plan
        plan["cutoff"] = cutoff
        return plan
    finally:
        con.close()


def _delete_archived(source_db: Path, archive_db: Path,
                     cutoff: str) -> Tuple[Dict[str, int], Dict[str, List[tuple]]]:
    """
    清理的刪除步驟：source_db（prune() 給的是來源的工作副本）以讀寫開啟、單一交易，封存檔唯讀 ATTACH。

    holdings 與 fund_assets 裡 date < cutoff 的列，各檔的基準快照（_baselines()）整組留著，其餘只刪封存檔有一模一樣的列
    （刪除條件本身就比對封存檔），再寫來源的 archive_state.pruned_before = cutoff：這天起的列都在，更早的只留各檔的
    基準快照；這個值只會往後。刪完 date < cutoff 留下的列不是剛好那些基準快照（多出來的是封存檔對不上的列），
    或界線晚於「最新日期 − MIN_KEEP_DAYS」：rollback、丟例外，來源不變。etf_list 不動。

    Returns:
        (各表刪了幾列, 各表留下的基準快照 [(etf_code, date, 列數)])
    """
    con = _connect(source_db)
    try:
        con.execute("ATTACH DATABASE ? AS arc", (_ro_uri(archive_db),))
        source_tables, archive_tables = _tables(con, "main"), _tables(con, "arc")
        con.execute("BEGIN")
        try:
            reference = con.execute("SELECT MAX(date) FROM main.holdings").fetchone()[0]
            floor = (date.fromisoformat(reference) - timedelta(days=MIN_KEEP_DAYS)).isoformat() if reference else None
            if floor is None or cutoff > floor:
                raise ArchiveError(f"拒絕清理：界線 {cutoff} 晚於 {floor}（最新 {reference} 往前 {MIN_KEEP_DAYS} 天）")
            current = _state(con, "main", "pruned_before")
            if current is not None and cutoff <= current:
                raise ArchiveError(f"界線 {cutoff} 沒有比來源目前的 pruned_before {current} 晚：這個值只會往後")
            deleted = {table: 0 for table in DATED}
            kept = {table: [] for table in DATED}
            for table in DATED:
                if table not in source_tables:
                    continue
                cols = _columns(con, "main", table)
                if table not in archive_tables or _columns(con, "arc", table) != cols:
                    raise ArchiveError(f"封存檔的 {table} 表不存在或欄位與來源不同，什麼都沒刪")
                kept[table] = _baselines(con, "main", table, cutoff)
                for etf_code, last, _ in kept[table]:  # 每檔只刪比它的基準快照更早的列
                    cursor = con.execute(
                        f"DELETE FROM main.{table} WHERE etf_code = ? AND date < ? AND EXISTS "
                        f"(SELECT 1 FROM arc.{table} a WHERE {_same_row(table, cols, 'a', table)})", (etf_code, last))
                    deleted[table] += cursor.rowcount
                left = con.execute(f"SELECT etf_code, date, COUNT(*) FROM main.{table} WHERE date < ? "
                                   f"GROUP BY etf_code, date ORDER BY etf_code, date", (cutoff,)).fetchall()
                if left != kept[table]:
                    extra = [f"{etf} {day} {count} 列" for etf, day, count in left if (etf, day, count) not in kept[table]]
                    raise ArchiveError(
                        f"{table} 刪完後早於 {cutoff} 還有 {sum(group[2] for group in left)} 列，各檔的基準快照只有 "
                        f"{sum(group[2] for group in kept[table])} 列（多出來的例如 {'、'.join(extra[:3])}）："
                        f"這些列在封存檔找不到一模一樣的，封存檔對不上，已 rollback，來源不變（先跑 sync 再清）")
            con.execute("CREATE TABLE IF NOT EXISTS main.archive_state (key TEXT PRIMARY KEY, value TEXT)")
            con.execute("INSERT OR REPLACE INTO main.archive_state (key, value) VALUES ('pruned_before', ?)", (cutoff,))
            con.execute("COMMIT")
        except BaseException:
            _rollback(con)
            raise
    finally:
        con.close()
    return deleted, kept


def _verify_pruned(source_db: Path, archive_db: Path, cutoff: str, deleted: Dict[str, int],
                   kept: Dict[str, List[tuple]]) -> None:
    """
    清完（prune() 給的 source_db 是 VACUUM 過的工作副本）再驗證一次：quick_check 是 ok、剩下的每一列封存檔都有、
    封存檔裡 date < cutoff 的列數不少於清理前來源的（剛刪掉的加上留下的基準快照）。通過後把封存檔的
    source_max_created_at 更新成清理後的值（剛刪掉的列可能是最晚寫入的那幾列，不更新的話下次同步會誤判成
    「來源比封存檔看過的還舊」）。
    """
    con = _connect(archive_db)
    try:
        con.execute("ATTACH DATABASE ? AS src", (_ro_uri(source_db),))
        con.execute("BEGIN")
        try:
            problems = []
            check = [row[0] for row in con.execute("PRAGMA src.quick_check")]
            if check != ["ok"]:
                problems.append(f"來源的 PRAGMA quick_check 不是 ok：{check[:5]}")
            source_tables = _tables(con, "src")
            for table in KEYS:
                if table in source_tables:
                    missing = _missing(con, table, _columns(con, "src", table))
                    if missing:
                        problems.append(f"來源的 {table} 有 {missing} 列在封存檔找不到一模一樣的")
            for table in DATED:
                expected = deleted[table] + sum(group[2] for group in kept[table])
                older = con.execute(f"SELECT COUNT(*) FROM main.{table} WHERE date < ?", (cutoff,)).fetchone()[0]
                if older < expected:
                    problems.append(f"封存檔 {table} 早於 {cutoff} 的只有 {older} 列，少於清理前來源的 {expected} 列"
                                    f"（剛刪掉 {deleted[table]} 列＋留下的基準快照）")
            if problems:
                raise ArchiveError("清理後的驗證沒過，清理後的版本沒有換上去、來源不變：" + "；".join(problems))
            newest = con.execute("SELECT MAX(created_at) FROM src.holdings").fetchone()[0]
            if newest is not None and newest != _state(con, "main", "source_max_created_at"):
                con.execute("INSERT OR REPLACE INTO main.archive_state (key, value) "
                            "VALUES ('source_max_created_at', ?)", (newest,))
            con.execute("COMMIT")
        except BaseException:
            _rollback(con)
            raise
    finally:
        con.close()


def prune(source_db, archive_db, keep_days: int = KEEP_DAYS, max_mb: float = MAX_DB_MB,
          dry_run: bool = False, allow_large_change: bool = False) -> dict:
    """
    先 sync()（含驗證；失敗就不清），再把 repo 資料庫清到保留範圍：date < cutoff 的 holdings 與 fund_assets，
    除了各檔的基準快照（界線前最晚的一組，見 _baselines()），只刪封存檔裡有一模一樣的列，寫 archive_state.pruned_before，
    commit 後 VACUUM，清完再驗證一次。界線見 _plan()。

    刪除、VACUUM 與驗證都在來源旁邊的工作副本（<來源檔名>.tmp，.gitignore 忽略 *.tmp）上做，全部通過才用 os.replace()
    一次換上去：任何一步失敗都丟 ArchiveError，來源檔案不變，不會停在刪了一半、或刪完還沒驗證的狀態。

    Args:
        keep_days: 保留最近幾個日曆天（不可小於 MIN_KEEP_DAYS）
        max_mb: repo 資料庫的大小上限（MiB，可以是小數）
        dry_run: 照常同步封存檔，只回報會清到哪一天、幾列，不動來源
        allow_large_change: 交給 sync() 的防呆開關

    Returns:
        {action, added, removed, sync, plan, dry_run, pruned, cutoff, pruned_before, pruned_rows（各表）,
        baselines（各表留下的基準快照 [(etf_code, date, 列數)]）, source_bytes_before, source_bytes_after,
        source（清理後的列數與日期範圍）, message}
    """
    source_db, archive_db = Path(source_db), Path(archive_db)
    if keep_days < MIN_KEEP_DAYS:
        raise ArchiveError(f"拒絕清理：保留天數 {keep_days} 小於 MIN_KEEP_DAYS（{MIN_KEEP_DAYS} 天）")
    if not max_mb > 0:
        raise ArchiveError(f"拒絕清理：大小上限要大於 0（{max_mb}）")
    synced = sync(source_db, archive_db, allow_large_change)
    size_before = source_db.stat().st_size
    plan = _plan(source_db, keep_days, max_mb)
    cutoff = plan["cutoff"]
    result = {"action": "prune", "added": synced["added"], "removed": synced["removed"], "sync": synced,
              "plan": plan, "dry_run": dry_run, "pruned": False, "cutoff": cutoff,
              "pruned_before": synced["pruned_before"], "pruned_rows": {table: 0 for table in DATED},
              "baselines": {table: [] for table in DATED}, "source_bytes_before": size_before,
              "source_bytes_after": size_before, "source": synced["source"]}
    if cutoff is None:
        result["message"] = f"{synced['message']}\n不需要清：{plan['reason']}。"
        return result
    rows = plan["rows"]
    if dry_run:
        result.update(pruned_rows=rows, baselines=plan["baselines"])
        result["message"] = (f"{synced['message']}\n試跑：會清到 {cutoff}（保留 {cutoff} 起），刪 {rows['holdings']:,} 列持股、"
                             f"{rows['fund_assets']:,} 列基金規模；{_kept_note(cutoff, plan['baselines'])}；來源沒有動。")
        return result

    work_db = source_db.with_name(source_db.name + ".tmp")
    try:
        _discard(work_db)  # 上一次中斷時留下的
        _copy_database(source_db, work_db)
        deleted, kept = _delete_archived(work_db, archive_db, cutoff)
        con = _connect(work_db)
        try:
            con.execute("VACUUM")
        finally:
            con.close()
        _verify_pruned(work_db, archive_db, cutoff, deleted, kept)
        con = _connect(work_db, read_only=True)
        try:
            remaining = _summary(con, "main")
        finally:
            con.close()
        _replace(work_db, source_db)  # 來源不是原樣，就是整份清理並驗證過的版本
    except ArchiveError:
        raise
    except Exception as error:
        raise ArchiveError(f"清理沒有完成，來源不變：{type(error).__name__}: {error}") from error
    finally:
        _discard(work_db)
    result.update(pruned=True, pruned_before=cutoff, pruned_rows=deleted, baselines=kept, source=remaining)
    result["source_bytes_after"] = source_db.stat().st_size
    result["message"] = (
        f"{synced['message']}\n已清到 {cutoff}：刪 {deleted['holdings']:,} 列持股、{deleted['fund_assets']:,} 列基金規模"
        f"（都已確認在封存檔），{_kept_note(cutoff, kept)}；"
        f"檔案 {size_before / MIB:.1f} → {result['source_bytes_after'] / MIB:.1f} MiB；"
        f"來源剩 {remaining['holdings']:,} 列（{remaining['first_date']}～{remaining['last_date']}）。")
    return result


def status(source_db: Path, archive_db: Path) -> int:
    """印出兩邊的列數、日期範圍、檔案大小、pruned_before 與封存檔 archive_removed 的筆數。只讀。"""
    def describe(summary: dict) -> str:
        fund = "沒有這張表" if summary["fund_assets"] is None else f"{summary['fund_assets']:,} 列"
        return (f"持股 {summary['holdings']:,} 列、{summary['etfs']} 檔 ETF（{summary['first_date']}～{summary['last_date']}）、"
                f"基金規模 {fund}、ETF 清單 {summary['etf_list']} 列")

    if not source_db.is_file():
        print(f"找不到來源資料庫：{source_db}", file=sys.stderr)
        return 1
    con = _connect(source_db, read_only=True)
    try:
        source = _summary(con, "main")
        pruned_before = _state(con, "main", "pruned_before")
    finally:
        con.close()
    print(f"來源 {source_db}：{describe(source)}；{source_db.stat().st_size / MIB:.1f} MiB；"
          f"pruned_before {pruned_before or '無（還沒清過）'}")
    if not archive_db.is_file():
        print(f"封存檔 {archive_db} 不存在：還沒同步過，第一次 sync 或 prune 會建立")
        return 0
    con = _connect(archive_db, read_only=True)
    try:
        archived = _summary(con, "main")
        removed = {}
        if "archive_removed" in _tables(con, "main"):
            removed = dict(con.execute("SELECT table_name, COUNT(*) FROM archive_removed GROUP BY table_name"))
        seen = _state(con, "main", "source_max_created_at")
    finally:
        con.close()
    detail = "、".join(f"{table} {count:,}" for table, count in sorted(removed.items()))
    print(f"封存檔 {archive_db}：{describe(archived)}；{archive_db.stat().st_size / MIB:.1f} MiB；"
          f"archive_removed {sum(removed.values()):,} 筆" + (f"（{detail}）" if detail else "")
          + f"；上次同步時來源持股最新的 created_at {seen or '無'}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="持股資料庫的本機完整封存，與 repo 資料庫的保留範圍（說明見檔頭）")
    commands = parser.add_subparsers(dest="command", required=True)
    subparsers = {
        "sync": commands.add_parser("sync", help="讓封存檔包含 repo 資料庫的全部內容（只寫封存檔）"),
        "prune": commands.add_parser("prune", help="先同步，再把 repo 資料庫清到保留範圍"),
        "status": commands.add_parser("status", help="兩邊的列數、日期範圍、檔案大小（只讀）"),
    }
    for sub in subparsers.values():
        sub.add_argument("--source", type=Path, default=SOURCE_DB, help="repo 的持股資料庫（預設 data/etf_holdings.db）")
        sub.add_argument("--archive", type=Path, help="封存檔（預設：環境變數 TWETF_ARCHIVE_DB，沒設時 "
                         "%%LOCALAPPDATA%%\\TWActiveETFCrawler\\archive\\etf_holdings_archive.db）")
    for name in ("sync", "prune"):
        subparsers[name].add_argument("--allow-large-change", action="store_true",
                                      help=f"放行防呆：來源比封存檔看過的還舊、一次移走超過 {MAX_REMOVED_ROWS} 列")
        subparsers[name].add_argument("--result-file", type=Path, help="結果另寫一份 JSON（UTF-8，給排程讀；失敗時也寫）")
    subparsers["prune"].add_argument("--keep-days", type=int, default=KEEP_DAYS,
                                     help=f"保留最近幾個日曆天（預設 {KEEP_DAYS}，不可小於 {MIN_KEEP_DAYS}）")
    subparsers["prune"].add_argument("--max-mb", type=float, default=MAX_DB_MB,
                                     help=f"repo 資料庫的大小上限（MiB，預設 {MAX_DB_MB}）")
    subparsers["prune"].add_argument("--dry-run", action="store_true",
                                     help="照常同步封存檔，只回報會清到哪一天、幾列，不動 repo 資料庫")
    args = parser.parse_args(argv)
    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    archive_db = args.archive or default_archive_db()
    if args.command == "status":
        return status(args.source, archive_db)

    result = {"ok": False, "action": args.command, "added": {}, "removed": {}, "pruned": False, "pruned_before": None,
              "pruned_rows": {table: 0 for table in DATED}, "source_bytes_before": _size(args.source),
              "source_bytes_after": None, "source_db": str(args.source), "archive_db": str(archive_db)}
    try:
        if args.command == "sync":
            result.update(sync(args.source, archive_db, args.allow_large_change))
        else:
            result.update(prune(args.source, archive_db, args.keep_days, args.max_mb, args.dry_run,
                                args.allow_large_change))
        result["ok"] = True
        print(result["message"])
    except Exception as error:  # 任何失敗都要寫結果檔：排程靠它決定 commit 訊息與結束碼
        result.update(ok=False, message=str(error) if isinstance(error, ArchiveError)
                      else f"{type(error).__name__}: {error}")
        print(f"失敗：{result['message']}", file=sys.stderr)
    result["source_bytes_after"] = _size(args.source)
    if args.result_file:
        args.result_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
