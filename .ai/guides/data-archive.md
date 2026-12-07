# 持股資料庫的本機封存與保留範圍

**什麼時候讀：** 改資料庫的保存方式、封存或清理的規則、repo 資料庫的保留範圍；要查或重生早於 repo 保留範圍的持股。

工具是 `scripts/archive_holdings.py`（`sync`／`prune`／`status`，用法在檔頭），測試在 `tests/test_archive_holdings.py`。
同步規則、保留天數與大小上限以那支腳本為準。

## 為什麼分成兩份

`data/etf_holdings.db` 每天由 GitHub Actions 的班次與開發機的排程提交進 repo。持股要永久保留，但 GitHub 單一檔案上限
100 MB（超過 50 MB 就警告），資料庫每年約長 50 MB，追蹤的 ETF 還在增加。所以分成兩份：

| 哪一份 | 內容 |
| --- | --- |
| 本機封存檔 | 開發機上的完整歷史。永遠是 repo 資料庫的超集合，只增不減 |
| repo 資料庫 | 只留最近一段（預設 365 天，而且檔案不超過 48 MiB），加上每檔 ETF 在界線前的最後一份快照 |

清理只在開發機做（封存檔在那裡）。GitHub Actions 的班次不知道封存檔，也不刪任何資料。

## 封存檔在哪裡、怎麼換位置

- 預設位置：`%LOCALAPPDATA%\TWActiveETFCrawler\archive\etf_holdings_archive.db`
  （沒有 `LOCALAPPDATA` 的環境：`~/.local/share/TWActiveETFCrawler/archive/etf_holdings_archive.db`）。
  第一次 `sync` 或 `prune` 時建立。
- 手動跑 `archive_holdings.py`：`--archive <路徑>`；沒給時讀環境變數 `TWETF_ARCHIVE_DB`，再沒有才用預設位置。
- 開發機的排程（`scripts/local_megafunds_job.ps1`）一律明確傳 `--archive <ArchiveDir>\etf_holdings_archive.db`，
  不看 `TWETF_ARCHIVE_DB`；`-ArchiveDir` 預設就是上面的目錄。排程的引數由 `scripts/setup_local_megafunds_job.ps1` 註冊、
  不帶 `-ArchiveDir`，重跑 setup 會蓋回預設，所以封存檔最好就放在預設目錄。
- 封存目錄不在 `megafill` 資料夾裡：移除排程、刪掉 `megafill` 不會連帶刪掉封存檔，要不要刪由使用者決定。
- `python scripts/archive_holdings.py status` 印出兩邊的列數、日期範圍、檔案大小、`pruned_before` 與 `archive_removed` 筆數（只讀）。

## 同步（`sync`）

- 整個同步在封存檔的單一交易裡完成，中途失敗時封存檔不變。可以重複執行：內容沒變時不新增、不移走，檔案位元組也不變。
  來源一律唯讀開啟。
- **鏡像範圍**：封存檔裡 `date >= 來源的 pruned_before` 的列（來源沒清過＝全部），加上 `(etf_code, date)` 群組還在來源的列。
  範圍內，封存檔與來源逐列相同（全部欄位，含 `id`、`created_at`）；範圍外的是已經從 repo 清掉的歷史，原封不動。
  - `holdings` 的 `id` 也要一模一樣：`get_holdings_by_date()` 以 `weight DESC` 排序，權重相同時的先後取決於 rowid，
    重生歷史報表要逐位元組相同。
  - `etf_list` 以來源為準，封存檔多出來的代號保留。來源沒有 `fund_assets` 表（舊資料庫）時跳過這張表。
- **封存檔從不丟資料**：範圍內封存檔有、來源沒有一模一樣的列（來源事後修正或刪除了），先整列（JSON，鍵是欄位名）
  記進 `archive_removed`，才從正式表移走。`etf_list` 的 `last_updated` 每次抓取都會更新，所以同步常會把 `etf_list`
  的舊列記進 `archive_removed`，這是正常的。
- 防呆（中止、封存檔不變；確定要以這個來源為準才加 `--allow-large-change`）：
  - 封存檔記的 `source_max_created_at`（上次同步看過的來源 `holdings` 最新 `created_at`）比這次來源的還新：
    來源比封存檔看過的還舊，多半是拿到舊的 clone。
  - 一次要從封存檔移走的 `holdings`＋`fund_assets` 超過 `MAX_REMOVED_ROWS`（5000）列：來源可能壞了或拿錯檔。
    `etf_list` 不算在內。
- `--source` 與 `--archive` 對調一律擋下，沒有放行開關：來源有 `archive_removed` 表，或封存檔看起來是 repo 的資料庫
  （有 `pruned_before`，或有持股卻沒有 `archive_removed` 表）。
- 封存檔的 `archive_state` 只記 `source_max_created_at`，**不可以有 `pruned_before`**：那是 repo 資料庫清理過的記號，
  `pinned_reports.py` 會跳過、`build_report_baselines.py` 會拒絕帶這個記號的資料庫。

## 清理（`prune`）

先 `sync`（含驗證），同步失敗就不清。界線 `cutoff` 以來源最新的持股日期為基準，不看系統時鐘：

| 常數 | 預設 | 作用與理由 |
| --- | --- | --- |
| `KEEP_DAYS` | 365 | 保留最近幾個日曆天（`--keep-days`、排程的 `-KeepDays` 可改） |
| `PRUNE_BATCH_DAYS` | 31 | 最早的資料早於「最新 − KEEP_DAYS − 31 天」才清到「最新 − KEEP_DAYS」：清理會 VACUUM、整個二進位檔重寫並提交，不要每天做 |
| `MAX_DB_MB` | 48 | 檔案超過這麼多 MiB 就不論天數往後清，以列數估算清到上限的 90%（`SIZE_TARGET`，留約一個月的成長空間）。GitHub 對超過 50 MiB 的檔案會警告、100 MiB 拒收，所以上限訂在警告門檻之下 |
| `MIN_KEEP_DAYS` | 90 | 算出來的界線晚於「最新 − 90 天」、或 `--keep-days` 小於 90：拒絕，來源不動 |

- 天數與大小兩個界線取較晚的。清理過的來源從 `pruned_before` 起找「最早的資料」：更早的只剩基準快照，算進去的話，
  下市的 ETF 一直留著的那一份會讓清理變成每天做。
- 2026-12 的寫入量：26 檔到齊的一天約 1,226 列、每列約 170 bytes（含索引），365 天約 49 MiB。所以目前是大小上限先到，
  repo 資料庫實際保留約 11～12 個月；追蹤的 ETF 變多時保留的天數會跟著縮短，完整歷史仍在封存檔。
- **先封存、再刪**：刪除在單一交易裡做，封存檔唯讀 ATTACH 進來，只刪封存檔有一模一樣的列（刪除條件本身就比對封存檔，
  不只靠前面的同步）。刪完 `date < cutoff` 留下的列必須剛好是各檔的基準快照，多出任何一列就 rollback、丟例外。
- 刪完寫 `archive_state.pruned_before = cutoff`（只往後、不往前），commit 後 VACUUM，再驗證一次
  （`quick_check`、剩下的每一列封存檔都有），然後更新封存檔的 `source_max_created_at`。
- **在副本上做完才換上去**：上面的刪除、VACUUM 與驗證都在來源旁邊的工作副本（`etf_holdings.db.tmp`，`.gitignore` 忽略 `*.tmp`）上做，
  全部通過才用 `os.replace()` 一次換掉來源。任何一步失敗，來源檔案不變，不會停在刪了一半、或刪完還沒驗證的狀態；
  中斷時留下的工作副本，下一次清理會先刪掉。
  - Windows 上只要別的程式（防毒掃描、索引、開著資料庫的工具）一時開著來源，換檔就會被拒（`PermissionError`）：
    隔 1 秒再試，試滿 10 次才放棄。清理時不要用別的工具開著那個資料庫。
- 「不需要清」時來源檔案完全不動（連 `archive_state` 表都不建），大多數日子都是這樣。
- `--dry-run`：照常同步封存檔，只回報會清到哪一天、刪幾列、留哪些基準快照，不動來源。
- 清理後的 repo 資料庫照常給 `Database()` 寫入，`id` 接續原本的序號（`sqlite_sequence` 在 VACUUM 後仍在）。

### 每檔保留界線前的最後一份快照（基準快照）

- 規則：`holdings` 裡 `date < cutoff` 的群組中，每檔日期最晚的那一組整組留著；`fund_assets` 每檔留 `date < cutoff`
  最晚的那一列。其餘照常刪。
- 理由：報表的變動是「這一份快照」對「同一檔的前一個資料日」。界線通常不是資料日（週末、假日），各檔的資料日也不對齊
  （第一金、00988A 固定晚一天，也有停更好幾天的來源）。只留 `date >= cutoff` 的話，每一檔在界線後的第一份快照都沒有比較基準，
  界線後頭幾份報表就重生不出來。
- 下一次以更晚的界線清理時，舊的基準快照已不是界線前最晚的一組，照常刪掉（封存檔裡有）。界線後完全沒有資料的 ETF
  （下市、長期停更），它的基準快照一直留著。
- 所以 `pruned_before` 的意思是：來源自這一天起的列都在；更早的只有每檔最後一份。
- 「不需要清」以「扣掉基準快照之後還有沒有可刪的列」判斷：同一個界線再跑一次不會因為留著的基準快照而重寫檔案或 VACUUM。
- 大小上限的界線估算不扣基準快照（每檔一組，量很小）。

## 排程在哪一步做

- `scripts/local_megafunds_job.ps1` 每一次嘗試在「同步到 `origin/main`」之後、`backfill_megafunds.py` 之前跑
  `archive_holdings.py prune`；結果另寫 `megafill\logs\last-archive.json`，輸出逐行寫進紀錄檔。
- 放在回補之前：封存檔只收已經在 `origin/main` 上的內容。這一次回補的列還沒 push，push 被拒重做時它們的 `id` 會變，
  先封存就會在 `archive_removed` 留下雜訊；它們下一次排程（當天 22:10）就進封存檔。
- 封存是附帶的：失敗只記一行 `!! 封存失敗：…`，照常回補、commit、push，最後結束碼是 1。封存失敗時 repo 資料庫不變
  （清理在副本上做完才換上去），下一次排程重做。
- 回補沒有寫出結果檔（python 中途當掉）時整次不提交，當次的清理也不提交，下一次排程重做。
- 有清理時的 commit：只有清理、沒有回補時，標題是 `data: 持股資料庫清到 <pruned_before>（較早的已存本機封存檔）`；
  有回補也有清理時，回補的 commit 內文多一行「repo 資料庫已清到 …」。
- 參數：`-ArchiveDir`、`-KeepDays`（0＝用腳本預設）、`-NoArchive`（整段跳過）。專用 clone 還沒有
  `scripts/archive_holdings.py` 時記一行後跳過，不算失敗。

## 查或重生早於保留範圍的資料

- 一份報表釘住的各檔資料日期全部不早於 `pruned_before`：repo 資料庫就能重生或對照（基準快照提供前一個資料日）。
- 只要有一檔更早：`pinned_reports.py` 跳過那一份並說明（判斷是「釘住的最早資料日期 < `pruned_before`」），
  `regenerate_reports.py` 跳過那幾份、結束碼 1。同一個指令加 `--db <封存檔>` 再跑：

  ```text
  python scripts/pinned_reports.py --control all --db <封存檔>
  python scripts/pinned_reports.py --refresh 00994A --from 2026-08-05 --to 2026-10-22 --db <封存檔>
  python scripts/regenerate_reports.py --db <封存檔>
  python scripts/build_report_baselines.py --db <封存檔>
  ```

- `build_report_baselines.py` 要用到最早的持股，清理過的 repo 資料庫一律被它拒絕，只能給封存檔。
- 這些工具都以唯讀開 `--db` 指到的檔案。自己查封存檔時也用唯讀開啟（SQLite URI `file:<路徑>?mode=ro`）。

## 封存檔遺失時

- 封存檔只有開發機這一份，工具不做備份。repo 的 Git 歷史裡每個 commit 都有當時完整的 repo 資料庫，
  清掉的列在「那次清理的前一個 commit」裡。
- 在完整的 clone 做（排程的專用 clone 是淺層 clone，沒有歷史）：
  1. `git log --grep=清到 -- data/etf_holdings.db` 找出清理的 commit（只清理的標題、有回補也有清理的內文都有「清到」）。
  2. 依時間先後，對每一個的前一版取出資料庫：`git show <commit>~1:data/etf_holdings.db`（PowerShell 5.1 的 `>`
     會弄壞二進位檔，用 `cmd /c` 或 Git Bash 轉向成檔案），各跑一次
     `python scripts/archive_holdings.py sync --source <取出的檔案> --archive <新的封存檔>`。
  3. 最後對現在的 `data/etf_holdings.db` 跑一次 `sync`，再用 `status` 確認。

## 換電腦

- 封存檔要跟著搬：早於 repo 保留範圍的持股只在它（和 Git 歷史）裡。
- 照 `.ai/guides/data-sources.md`「兆豐」一節在新電腦建立排程，把舊電腦的 `etf_holdings_archive.db` 複製到新電腦的
  `%LOCALAPPDATA%\TWActiveETFCrawler\archive\`，停掉舊電腦的排程，再跑一次 `status` 確認兩邊的列數與日期範圍。
- 沒搬就讓新電腦的排程先跑的話，它會從 repo 資料庫建一份新的封存檔，只有 repo 保留範圍內的資料；較早的照上一節從 Git 歷史補。

## 已知限制

- 只在開發機做。開發機長期關機時，repo 資料庫只會繼續長大、不會遺失資料；開機後第一次排程照常清到界線。
  關機久到資料庫接近 GitHub 的 100 MB 上限之前，要讓有封存檔的電腦跑一次 `prune`。
- 清理過之後，`pinned_reports.py --control all` 用 repo 資料庫時，早於保留範圍的報表會被跳過，對照它們要加 `--db <封存檔>`。
- 封存檔與 repo 資料庫的 schema 要一致：欄位不同時同步會中止，先更新 `archive_holdings.py`。
