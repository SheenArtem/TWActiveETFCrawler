"""
重生已發布的報表：只有指定的 ETF 用 DB 現在的內容，其他 ETF 固定在發布當時的資料日期。

什麼時候用：事後補進或修正了某幾檔 ETF 的持股（本機回補兆豐、來源停更後回補、歷史日期改標），
要讓那幾天的報表反映出來。不能整份重生：固定落後一天的來源（第一金、00988A）事後 DB 已經補齊，
整份重生會把它們在舊報表裡的資料日期一起往前推，原本那一天的變動就不在任何報表裡了
（見 .ai/guides/date-alignment.md「整串平移」）。

做法：每個報表日期開一個暫存 DB，指定的 ETF 放不晚於報表日期的列，其他 ETF 只放不晚於發布時
data_date 的列，再走現行的產生器；各檔的資料日期與變動列都取自暫存 DB。除權調整的判定（跨 ETF）例外：
以來源 DB 的現況為準、不受上述上限影響，同一資料日別檔的資料晚到（例如固定晚一天的第一金）就會改判。
寫回之前逐檔核對：沒指定的 ETF，持股與變動必須與發布版相同。
唯一允許的差別是現行規則本身：自上一份報表以來沒有新資料的 ETF 不重列變動、改列在 stale_etfs
（2026-11-27 以前發布的報表會把同一批變動再列一次；重生時那一批必須與發布版逐項相同才會拿掉）；
以及除權調整的判定：只差在這裡的記成 note、照常寫回（--control 仍要求逐位元組相同，所以晚到的資料
還沒重判之前，--control 會指出那一份）。

內容有變的報表，更新時間改成重生的時間；內容沒變的不寫回（索引 reports_index.json 裡那一天的除權調整事件
例外：它是研究頁用的衍生資料，與重生結果不同就補上）。

repo 的資料庫只保留最近一段（scripts/archive_holdings.py 會把較早的移到本機封存檔）。釘住的資料日期早於
保留範圍的報表會被跳過並說明原因；要重生或對照它們，用 --db 指到封存檔（見 .ai/guides/data-archive.md）。

用法：
    # 兆豐補了 11-25、11-26 的持股之後
    python scripts/pinned_reports.py --etf 00996A --from 2026-11-25

    # 對照：不指定 ETF，全部固定。重生出來的四個檔必須與發布版逐位元組相同，用來確認這台機器
    # 與現行程式重現得出線上的報表（改 DB 之前先跑一次；all＝全部已發布的報表）
    python scripts/pinned_reports.py --control 2026-11-24 2026-11-25
    python scripts/pinned_reports.py --control all

    # 某檔的資料日期不動，但那一天的內容在 DB 裡修過（例如刪掉不該存在的列、改了名稱對照表）
    python scripts/pinned_reports.py --refresh 00994A --from 2026-08-05 --to 2026-10-22

    # 以發布時的持股重畫 TXT 與 Markdown；只改文字格式時保留發布時間
    python scripts/pinned_reports.py --rewrite-text --from 2026-02-04

    # 補一份當天沒有產生的報表（每檔取不晚於那一天的最新資料）
    python scripts/pinned_reports.py --create 2026-05-26

    # 每日班次的一步：最新一份之前的 3 份（REJUDGE_REPORTS；可給 N）全部固定、以 DB 現況重判除權調整，
    # 只差在判定的寫回；有其他差異的不寫回、印成 ::warning::
    python scripts/pinned_reports.py --rejudge
    python scripts/pinned_reports.py --rejudge 10 --dry-run

    # 只檢查、不寫回
    python scripts/pinned_reports.py --etf 00996A --from 2026-11-25 --dry-run

結束碼：0 全部通過；1 有報表沒通過核對（那一份與它之後的都不會寫回），或有報表早於來源 DB 的保留範圍
而沒有處理。--rejudge 一律是 0。
"""
import argparse
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loguru import logger  # noqa: E402

from src.database import Database  # noqa: E402
from src.holdings_analyzer import HoldingsAnalyzer  # noqa: E402
from src.report_manager import ReportManager  # noqa: E402
from src.report_generator import REPORT_SCHEMA_VERSION  # noqa: E402
from src.report_page import render_report_page  # noqa: E402

DB_PATH = ROOT / "data" / "etf_holdings.db"
DOCS_DIR = ROOT / "docs"
REPORTS_DIR = ROOT / "reports"

# 07-30 以前發布的報表沒有 market 欄位（前端從代號判斷單位）。比對內容時不看這個欄位。
IGNORED_KEYS = {"market"}

# --rejudge 預設回頭重判的報表份數（最新一份之前）。固定晚一天的來源（第一金、00988A）影響的是前一份報表，
# 多留兩份給來源多晚幾天的情形。
REJUDGE_REPORTS = 3


def published_dates(docs_dir: Path = DOCS_DIR) -> List[str]:
    """docs/data_YYYY-MM-DD.json 的所有日期，由舊到新。"""
    return sorted(
        m.group(1) for p in Path(docs_dir).glob("data_*.json")
        if (m := re.fullmatch(r"data_(\d{4}-\d{2}-\d{2})\.json", p.name))
    )


def _strip(value):
    """拿掉比對時不看的欄位（遞迴）。"""
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in IGNORED_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _by_etf(items: Optional[list]) -> Dict[str, dict]:
    return {e["etf_code"]: e for e in (items or [])}


def _adjustment_only_difference(published: Optional[dict], regenerated: Optional[dict]) -> bool:
    """
    一檔 ETF 的變動清單是否只差在除權調整的判定。

    判定跨 ETF：同一資料日其他 ETF 的持股事後補進來，這一檔的列就可能改判（見 .ai/guides/share-adjustments.md）。
    added、removed 與其他欄位都要相同（total_changes 隨判定改變，不看）；modified 與 adjusted 合起來，
    每檔股票的（代號、調整前的前期數量、本期數量）兩邊都要相同，而且至少有一邊帶除權調整。
    """
    if not published or not regenerated:
        return False

    def carries_adjustment(entry):
        return bool(entry.get("adjusted")) or any("adjustment_ratio" in row for row in entry.get("modified") or [])

    def positions(entry):
        rows = [*(entry.get("modified") or []), *(entry.get("adjusted") or [])]
        return Counter((row.get("stock_code"), row.get("unadjusted_old_lots", row.get("old_lots")), row.get("new_lots"))
                       for row in rows)

    def others(entry):
        return {k: v for k, v in _strip(entry).items() if k not in ("total_changes", "modified", "adjusted")}

    return ((carries_adjustment(published) or carries_adjustment(regenerated))
            and others(published) == others(regenerated) and positions(published) == positions(regenerated))


def _data_dates(payload: dict) -> Dict[str, str]:
    return {e["etf_code"]: e["data_date"] for e in payload.get("etf_holdings", []) if e.get("data_date")}


def _lf(text: str) -> bytes:
    return text.replace("\r\n", "\n").encode("utf-8")


def _build_temp_db(path: Path, source_db: Path, caps: Dict[str, Optional[str]]):
    """暫存 DB：etf_list 全部照抄，每檔 ETF 只放不晚於 caps[etf] 的持股（None＝不放）。來源 DB 以唯讀掛上。"""
    Database(str(path))
    con = sqlite3.connect(str(path), uri=True)
    try:
        con.execute("ATTACH DATABASE ? AS src", (f"file:{quote(Path(source_db).resolve().as_posix())}?mode=ro",))
        con.execute("INSERT INTO etf_list SELECT * FROM src.etf_list")
        for etf_code, cap in caps.items():
            if cap:
                con.execute(
                    "INSERT INTO holdings (id, etf_code, stock_code, stock_name, shares, market_value, weight, date, created_at) "
                    "SELECT id, etf_code, stock_code, stock_name, shares, market_value, weight, date, created_at "
                    "FROM src.holdings WHERE etf_code=? AND date<=? ORDER BY id",
                    (etf_code, cap),
                )
        con.commit()
        con.execute("DETACH DATABASE src")
    finally:
        con.close()


def source_etfs(source_db: Path) -> List[str]:
    """來源 DB 的 etf_list 代號（唯讀開檔，不建表）。"""
    con = sqlite3.connect(f"file:{quote(Path(source_db).resolve().as_posix())}?mode=ro", uri=True)
    try:
        return [row[0] for row in con.execute("SELECT etf_code FROM etf_list ORDER BY etf_code")]
    finally:
        con.close()


def pruned_before(source_db: Path) -> Optional[str]:
    """
    來源 DB 清理後留下的記號：早於這一天的持股已移到本機封存檔（scripts/archive_holdings.py），
    只留每檔最後一份當比較基準。沒清過回 None。
    """
    con = sqlite3.connect(f"file:{quote(Path(source_db).resolve().as_posix())}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM archive_state WHERE key='pruned_before'").fetchone()
    except sqlite3.OperationalError:
        return None  # 沒清過：這張表在第一次清理時才建立
    finally:
        con.close()
    return row[0] if row else None


def _sync_index_adjustments(docs_dir: Path, entry: dict, write: bool) -> bool:
    """
    內容沒變的報表：索引裡那一天的除權調整事件（adjustments）與重生結果不同時，只換這個欄位。
    回傳兩邊是否不同；write=False 時只回報、不寫檔。

    事件是研究頁「比較兩期」用的衍生資料（見 ReportManager._update_reports_index），報表的四個檔都不含它，
    所以報表沒變時也可能要補。索引的其他欄位照發布版留著。
    """
    index_path = docs_dir / "reports_index.json"
    if not index_path.exists():
        return False
    index = json.loads(index_path.read_text(encoding="utf-8"))
    outdated = [row for row in index
                if row.get("date") == entry["date"] and row.get("adjustments") != entry.get("adjustments")]
    for row in outdated:
        row.pop("adjustments", None)
        if entry.get("adjustments"):
            row["adjustments"] = entry["adjustments"]
    if outdated and write:
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return bool(outdated)


def _with_timestamps_of(new_markdown: str, published_markdown: str, update_time: str) -> str:
    """保留 Markdown 原有的發布時間。缺少原檔時使用同一份 JSON 的更新時間。"""
    for pattern in (r"^> 最後更新：(.+)$", r"^- 報告生成時間：(.+)$"):
        old = re.search(pattern, published_markdown, flags=re.M)
        new = re.search(pattern, new_markdown, flags=re.M)
        if new:
            stamp = old.group(1) if old else update_time
            new_markdown = new_markdown[:new.start(1)] + stamp + new_markdown[new.end(1):]
    return new_markdown


def regenerate(
    report_dates: Iterable[str],
    target_etfs: Iterable[str] = (),
    db_path: Path = DB_PATH,
    docs_dir: Path = DOCS_DIR,
    reports_dir: Path = REPORTS_DIR,
    write: bool = True,
    target_ranges: Optional[Dict[str, tuple]] = None,
    refresh_etfs: Iterable[str] = (),
    create_missing: bool = False,
    keep_going: bool = False,
    rewrite_text: bool = False,
) -> List[dict]:
    """
    重生 report_dates 這幾份報表（由舊到新處理）。

    各檔的資料日期與變動列取自暫存 DB（沒指定的 ETF 只放到發布時的 data_date）。除權調整的判定以
    來源 DB（db_path）的現況為準、不受這個上限影響：同一資料日別檔晚到的資料會讓受影響的列改判。

    Args:
        report_dates: 報表日期（YYYY-MM-DD）。
        target_etfs: 要用 DB 現在內容的 ETF（取不晚於報表日期的最新資料）；其餘固定在發布時的 data_date。
            空集合＝對照模式。
        write: 核對通過時是否寫回 docs/、reports/ 與 reports_index.json。
        target_ranges: 選填，{etf: (起, 迄)}：該檔只在這段報表日期內當成指定的 ETF，其餘日期照樣固定
            （起、迄可為 None）。
        refresh_etfs: 資料日期照樣固定在發布時的值，但那一天的內容在 DB 裡修過（例如刪掉不該存在的列），
            允許與發布版不同。固定落後一天的來源要修內容時用這個，不要放進 target_etfs（那會把
            它的資料日期往前推）。
        create_missing: 沒有發布過的日期是否補產生（每檔取不晚於那一天的最新資料）。預設略過。
        keep_going: 有一份沒通過核對時是否繼續處理後面的日期（盤點用）。預設停下來：後面的報表
            要拿前一份的資料日期判斷哪些 ETF 沒有新資料。
        rewrite_text: 資料相同時也更新格式已變的 TXT／Markdown，沿用發布時的時間戳。

    Returns:
        每份報表一筆：{date, status, problems, notes, changed, identical_bytes, summary}。status 為
        'unchanged'（內容與發布版相同，沒寫回）、'written'、'created'、'verified'（write=False 時
        通過核對、內容會變）、'failed'（沒寫回）、'skipped'。來源 DB 清理過、這份報表要用到已移出的資料時，
        另帶 outside_db=True（狀態是 'skipped'，note 說明改用本機封存檔）。內容沒變的報表不寫回四個檔，
        但索引裡那一天的除權調整事件與重生結果不同時會記一行 note，write=True 時同步過去。
    """
    docs_dir, reports_dir, db_path = Path(docs_dir), Path(reports_dir), Path(db_path)
    adjustment_db = Database(str(db_path), read_only=True)   # 除權調整的判定情境：來源 DB 的現況
    kept_from = pruned_before(db_path)                        # 來源 DB 清理過的話，只有這一天之後的持股
    targets = set(target_etfs)
    refresh = set(refresh_etfs)
    target_ranges = target_ranges or {}
    known_dates = set(published_dates(docs_dir))          # 已發布的＋這次補產生的
    new_data_dates: Dict[str, Dict[str, str]] = {}        # 這次處理過的報表 -> 各 ETF 的資料日期
    results = []
    work = Path(tempfile.mkdtemp(prefix="pinned_reports_"))
    failed_at = None
    try:
        for report_date in sorted(set(report_dates)):
            result = {"date": report_date, "status": "skipped", "problems": [], "notes": [], "changed": False,
                      "identical_bytes": None, "summary": None}
            results.append(result)
            if failed_at and not keep_going:
                result["notes"].append(f"{failed_at} 那一份沒通過核對，這一份沒有處理")
                continue
            published_json = docs_dir / f"data_{report_date}.json"
            creating = not published_json.exists()
            if creating and not create_missing:
                result["notes"].append("沒有發布過這一天的報表")
                continue

            published = {} if creating else json.loads(published_json.read_text(encoding="utf-8"))
            report_schema = REPORT_SCHEMA_VERSION if creating else published.get("report_schema_version", 1)
            pub_holdings = _by_etf(published.get("etf_holdings"))
            pub_changes = _by_etf(published.get("detailed_changes"))
            pub_stale = _by_etf(published.get("stale_etfs"))

            def is_target(etf_code: str) -> bool:
                if creating:
                    return True
                if etf_code not in targets:
                    return False
                first, last = target_ranges.get(etf_code, (None, None))
                return (first is None or first <= report_date) and (last is None or report_date <= last)

            if creating:
                caps = {code: report_date for code in source_etfs(db_path)}
            else:
                caps = {code: entry.get("data_date") for code, entry in pub_holdings.items()}
                caps.update({code: report_date for code in targets if is_target(code)})

            # 清理過的來源 DB 重現不了太早的報表。清理時每檔留著界線前的最後一份快照當比較基準，
            # 所以釘住的資料日期全部不早於界線就能重現；只要有一檔更早，它的基準已經不在了
            oldest = min((cap for cap in caps.values() if cap), default=None)
            if kept_from and oldest and oldest < kept_from:
                result["outside_db"] = True
                result["notes"].append(f"來源 DB 只保留 {kept_from} 之後的持股，這份報表要用到更早的資料；"
                                       f"改用 --db <本機封存檔>（見 .ai/guides/data-archive.md）")
                continue

            # 上一份報表各 ETF 的資料日期：這次剛處理過就用新的，否則讀發布版
            earlier = sorted(d for d in known_dates if d < report_date)
            previous_data_dates: Dict[str, str] = {}
            if earlier:
                previous = earlier[-1]
                previous_data_dates = new_data_dates.get(previous) or _data_dates(
                    json.loads((docs_dir / f"data_{previous}.json").read_text(encoding="utf-8")))

            out_root = work / report_date
            out_docs, out_reports = out_root / "docs", out_root / "reports"
            out_docs.mkdir(parents=True)
            out_reports.mkdir(parents=True)
            _build_temp_db(out_root / "temp.db", db_path, caps)
            manager = ReportManager(Database(str(out_root / "temp.db")), out_reports, out_docs)
            manager.analyzer = HoldingsAnalyzer(manager.db, adjustment_db=adjustment_db)
            etf_names = {e["etf_code"]: e["etf_name"] for e in manager.db.get_active_etfs()}
            changes = manager.analyzer.detect_changes_batch(list(etf_names), report_date)
            manager.generate_all_reports(changes, report_date, append_txt=False,
                                         previous_data_dates=previous_data_dates,
                                         previous_report_date=earlier[-1] if earlier else None,
                                         report_schema=report_schema, complete_changes=True)

            new_json = out_docs / f"data_{report_date}.json"
            if not new_json.exists():
                result.update(status="failed", problems=["這一天沒有可發布的持股報表。"])
                failed_at = failed_at or report_date
                shutil.rmtree(out_root, ignore_errors=True)
                continue
            data = json.loads(new_json.read_text(encoding="utf-8"))
            new_holdings = _by_etf(data.get("etf_holdings"))
            new_changes = _by_etf(data.get("detailed_changes"))
            new_stale = _by_etf(data.get("stale_etfs"))
            # 沒有套「沒有新資料就不重列」時的變動清單：舊規則發布的報表要拿它來對
            unfiltered = _by_etf(manager.html_generator.generate_dashboard_data(
                changes, report_date, etf_names, data.get("etf_holdings"),
                report_schema=report_schema)["detailed_changes"]) if new_stale else {}

            problems, notes = [], []
            for code in sorted(set(pub_holdings) | set(new_holdings) | set(pub_changes) | set(new_changes)
                               | set(pub_stale) | set(new_stale)):
                holdings_same = _strip(pub_holdings.get(code)) == _strip(new_holdings.get(code))
                changes_same = _strip(pub_changes.get(code)) == _strip(new_changes.get(code))
                stale_same = pub_stale.get(code) == new_stale.get(code)
                if holdings_same and changes_same and stale_same:
                    continue
                old_h, new_h = pub_holdings.get(code) or {}, new_holdings.get(code) or {}
                old_c, new_c = pub_changes.get(code) or {}, new_changes.get(code) or {}
                if is_target(code) or code in refresh:
                    notes.append(
                        f"{code}: 資料日期 {old_h.get('data_date')} -> {new_h.get('data_date')}，"
                        f"變動 {old_c.get('total_changes', 0)} -> {new_c.get('total_changes', 0)} 筆，"
                        f"持股 {len(old_h.get('holdings', []))} -> {len(new_h.get('holdings', []))} 檔"
                        + ("，沒有新資料" if code in new_stale else "")
                    )
                elif holdings_same and stale_same and _adjustment_only_difference(old_c, new_c):
                    # 持股與標示都沒變，只差在除權調整的判定：同一資料日的其他 ETF 資料有增減
                    notes.append(f"{code}: 除權調整的判定因其他 ETF 的資料而改變（除權調整 "
                                 f"{len(old_c.get('adjusted') or [])} -> {len(new_c.get('adjusted') or [])} 筆，"
                                 f"變動 {old_c.get('total_changes', 0)} -> {new_c.get('total_changes', 0)} 筆）")
                elif (holdings_same and code in new_stale and code not in pub_stale and code not in new_changes
                      and _strip(pub_changes.get(code)) == _strip(unfiltered.get(code))):
                    # 舊規則發布的報表：這檔自上一份報表以來沒有新資料，卻把同一批變動再列了一次
                    repeated = old_c.get('total_changes', 0)
                    notes.append(f"{code}: 沒有新資料（資料日期 {new_h.get('data_date')}），"
                                 + (f"不再重列 {repeated} 筆變動" if repeated else "補上標示"))
                else:
                    problems.append(f"{code} 沒有指定卻與發布版不同（持股相同={holdings_same}、"
                                    f"變動相同={changes_same}、沒有新資料的標示相同={stale_same}）")

            new_html = out_docs / f"report_{report_date}.html"
            new_md = out_reports / f"changes_{report_date}.md"
            new_txt = out_reports / f"changes_{report_date}.txt"
            pairs = [(new_json, published_json), (new_html, docs_dir / f"report_{report_date}.html"),
                     (new_md, reports_dir / f"changes_{report_date}.md"),
                     (new_txt, reports_dir / f"changes_{report_date}.txt")]
            fresh = {src: _lf(src.read_text(encoding="utf-8")) for src, _ in pairs}
            if report_schema < 2:
                # 暫存輸出目錄沒有已發布的日期對照與快照。
                fresh[new_html] = _lf(render_report_page(data, docs_dir))

            text_updates = {}
            if not creating:
                # 逐位元組比對：把時間戳換回發布版的值再比
                kept = dict(data, update_time=published.get("update_time", data["update_time"]))
                published_md = pairs[2][1].read_text(encoding="utf-8") if pairs[2][1].exists() else ""
                comparable = {
                    new_json: _lf(json.dumps(kept, ensure_ascii=False, indent=2)),
                    new_html: _lf(render_report_page(kept, docs_dir)),
                    new_md: _lf(_with_timestamps_of(new_md.read_text(encoding="utf-8"), published_md,
                                                    kept["update_time"])),
                    new_txt: fresh[new_txt],
                }
                differing = {src for src, dst in pairs
                             if not dst.exists() or comparable[src] != dst.read_bytes().replace(b"\r\n", b"\n")}
                result["identical_bytes"] = not differing
                if rewrite_text:
                    text_updates = {dst: comparable[src] for src, dst in pairs
                                    if src in (new_txt, new_md) and src in differing}
            result.update(problems=problems, notes=notes,
                          summary=(published.get("summary"), data.get("summary")))
            if problems:
                result["status"] = "failed"
                failed_at = failed_at or report_date
                shutil.rmtree(out_root, ignore_errors=True)
                continue

            new_data_dates[report_date] = _data_dates(data)
            content_same = (not creating and not notes
                            and _strip(published.get("summary")) == _strip(data.get("summary")))
            if content_same:
                # 報表沒變，索引裡的除權調整事件仍可能要補：它是另外衍生的，四個檔都不含
                entry = json.loads((out_docs / "reports_index.json").read_text(encoding="utf-8"))[0]
                if _sync_index_adjustments(docs_dir, entry, write):
                    notes.append("索引的除權調整事件" + ("已更新" if write else "與重生結果不同，寫回時會更新")
                                 + "（報表本身沒變）")
                if text_updates:
                    notes.append("更新文字格式並保留發布時間：" + "、".join(p.name for p in text_updates))
                    if write:
                        for dst, content in text_updates.items():
                            dst.write_bytes(content)
                    result.update(status="written" if write else "verified", changed=True)
                else:
                    result["status"] = "unchanged"
            elif not write:
                result.update(status="verified", changed=True)
            else:
                for src, dst in pairs:
                    dst.write_bytes(fresh[src])
                entry = json.loads((out_docs / "reports_index.json").read_text(encoding="utf-8"))[0]
                index_path = docs_dir / "reports_index.json"
                index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else []
                merged = sorted([row for row in index if row["date"] != report_date] + [entry],
                                key=lambda row: row["date"], reverse=True)
                if merged != index:
                    index_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8",
                                          newline="\n")
                result.update(status="created" if creating else "written", changed=True)
            # 補產生的這一份是後面報表的「上一份」；試跑時沒寫檔，資料日期從 new_data_dates 拿
            known_dates.add(report_date)
            shutil.rmtree(out_root, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return results


def rejudge_recent(
    count: int = REJUDGE_REPORTS,
    db_path: Path = DB_PATH,
    docs_dir: Path = DOCS_DIR,
    reports_dir: Path = REPORTS_DIR,
    write: bool = True,
) -> List[dict]:
    """
    以來源 DB 的現況回頭重判最新一份已發布報表之前的 count 份（每日班次的一步）。

    最新一份是每日班次剛用現況產生的，不動。其餘全部固定在發布時的資料日期，只有除權調整的判定會跟著
    晚到的資料改變：只差在判定的照常寫回；有其他差異的（那一份釘住的資料在發布後被改過）記成 failed、
    不寫回，也不擋其他份（keep_going）。

    Returns:
        regenerate() 的結果清單；已發布的報表不足時處理現有的，沒有可處理的回空清單。
    """
    dates = published_dates(docs_dir)[:-1][-count:] if count > 0 else []
    if not dates:
        return []
    return regenerate(dates, db_path=db_path, docs_dir=docs_dir, reports_dir=reports_dir, write=write,
                      keep_going=True)


def print_results(results: List[dict]) -> bool:
    """印出每份報表的結果；全部通過回 True。"""
    ok = True
    for r in results:
        line = f"{r['date']}: {r['status']}"
        if r.get("summary"):
            line += f"  摘要 {r['summary'][0]} -> {r['summary'][1]}"
        if r["status"] == "unchanged":
            line += f"  四個檔逐位元組相同={r['identical_bytes']}"
        print(line)
        for note in r.get("notes", []):
            print(f"    {note}")
        for problem in r.get("problems", []):
            print(f"    !! {problem}")
        if r["status"] == "failed":
            ok = False
    return ok


def print_outside(results: List[dict]) -> int:
    """
    早於來源 DB 保留範圍、因此沒處理的報表有幾份；有的話印一行怎麼補做。重生是要求「這幾份都要處理」的，
    呼叫端拿這個數字讓結束碼不是 0，免得只重生了一半卻看起來成功。
    """
    outside = sum(1 for r in results if r.get("outside_db"))
    if outside:
        print(f"{outside} 份報表早於來源 DB 的保留範圍，沒有處理：同一個指令加 --db <本機封存檔> 再跑一次"
              f"（見 .ai/guides/data-archive.md）")
    return outside


def main() -> int:
    parser = argparse.ArgumentParser(description="重生已發布的報表：只有指定的 ETF 用 DB 現在的內容，其他固定在發布當時的資料日期")
    parser.add_argument("--etf", action="append", default=[], help="要用 DB 現在內容的 ETF 代號（可重複）")
    parser.add_argument("--refresh", action="append", default=[],
                        help="資料日期不動、但內容在 DB 裡修過的 ETF 代號（可重複）")
    parser.add_argument("--rewrite-text", action="store_true", help="逐檔來源日期固定時也更新 TXT／Markdown 格式")
    parser.add_argument("--from", dest="first", help="第一個報表日期（含）")
    parser.add_argument("--to", dest="last", help="最後一個報表日期（含），預設到最新一份")
    parser.add_argument("--control", nargs="+", metavar="DATE",
                        help="對照模式：這幾份報表（或 all）全部固定在發布時的資料日期，重生結果必須與發布版逐位元組相同")
    parser.add_argument("--create", nargs="+", metavar="DATE", help="補產生當天沒有發布的報表")
    parser.add_argument("--rejudge", nargs="?", type=int, const=REJUDGE_REPORTS, metavar="N",
                        help=f"每日班次用：最新一份之前的 N 份報表（預設 {REJUDGE_REPORTS}）以 DB 現況重判除權調整，"
                             "只差在判定的寫回；其他差異不寫回、印成 ::warning::，結束碼一律 0")
    parser.add_argument("--db", default=str(DB_PATH), help="來源 DB（預設 data/etf_holdings.db）")
    parser.add_argument("--dry-run", action="store_true", help="只核對、不寫回")
    args = parser.parse_args()
    logger.remove()

    if args.rejudge is not None:
        mixed = [flag for flag, used in (("--control", args.control), ("--create", args.create), ("--etf", args.etf),
                                         ("--refresh", args.refresh), ("--rewrite-text", args.rewrite_text)) if used]
        if mixed:
            parser.error(f"--rejudge 不能與 {'、'.join(mixed)} 一起用")
        results = rejudge_recent(args.rejudge, db_path=Path(args.db), write=not args.dry_run)
        if not results:
            print("沒有可重判的報表")
        print_results(results)
        for r in results:
            if r["status"] == "failed":
                # 不是除權調整造成的差異。這個模式是每日班次的一步，不能因為舊報表對不上而讓班次失敗：
                # 印成 GitHub Actions 的警告，結束碼照樣是 0。
                print(f"::warning::{r['date']} 的報表沒有寫回：重判時與發布版的差異不只是除權調整的判定，"
                      f"那一份釘住的資料在發布後被改過。看過差異後用 python scripts/pinned_reports.py "
                      f"--refresh <ETF> --from {r['date']} 重生。差異：{'；'.join(r['problems'])}")
        return 0

    if args.control:
        dates = published_dates() if args.control == ["all"] else args.control
        results = regenerate(dates, db_path=Path(args.db), write=False, keep_going=True)
        print_results(results)
        # 清理過的來源 DB 對不了太早的報表：那幾份不算沒過，但要講明沒有對照
        checked = [r for r in results if not r.get("outside_db")]
        outside = len(results) - len(checked)
        mismatched = [r["date"] for r in checked if r["status"] != "unchanged" or not r["identical_bytes"]]
        if mismatched:
            print(f"對照沒過：{mismatched}（重生結果與發布版不同）")
            return 1
        if outside:
            print(f"另有 {outside} 份早於來源 DB 的保留範圍，沒有對照；要對照請加 --db <本機封存檔>")
        if not checked:
            return 1
        print(f"對照通過：{len(checked)} 份報表重生後與發布版逐位元組相同")
        return 0

    if args.create:
        existing = [d for d in args.create if d in published_dates()]
        if existing:
            parser.error(f"這幾天已經有報表：{existing}（--create 只補沒有發布過的日期）")
        results = regenerate(args.create, db_path=Path(args.db), write=not args.dry_run, create_missing=True)
        ok = print_results(results)
        return 0 if ok and not print_outside(results) else 1

    if not (args.etf or args.refresh or args.rewrite_text) or not args.first:
        parser.error("要給 --etf、--refresh 或 --rewrite-text，以及 --from（或用 --control、--create、--rejudge）")
    dates = [d for d in published_dates() if d >= args.first and (not args.last or d <= args.last)]
    results = regenerate(dates, args.etf, db_path=Path(args.db), write=not args.dry_run,
                         refresh_etfs=args.refresh, rewrite_text=args.rewrite_text)
    ok = print_results(results)
    return 0 if ok and not print_outside(results) else 1


if __name__ == "__main__":
    sys.exit(main())
