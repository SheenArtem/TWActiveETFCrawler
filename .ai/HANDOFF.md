# Handoff（TWActiveETFCrawler）

最後更新為 2026-12-07。12/02 那一輪（[PR #13](https://github.com/SheenArtem/TWActiveETFCrawler/pull/13)）的逐項證據在本檔的 Git 版本 `348445f`，11 月之前各批在 `5c51725` 與 `.ai/archive/`。

## 目前狀態

- 資料稽核與專案整理在 [PR #14](https://github.com/SheenArtem/TWActiveETFCrawler/pull/14)（基底 `b50a99d`）。12/07 已同意在測試與臨時分支每日試跑通過後合併，再用存檔回補 00401A 的 12/04。
  1. 摩根 00401A：PCF 裡沒有代號且市值為 0 的權利列改成略過並記警告。主線的舊程式每天都被這種列擋下整份。
  2. 基金規模：改取各投信清單的「基金淨資產價值」，隨持股寫進新表 `fund_assets`，Yahoo 來源已移除。規模連續 3 個持股資料日沒有新值，停更警報也會變紅。
  3. 除權調整：配股、分割另列，不計入異動、增減持與熱門股。每日班次在 commit 前回頭重判前 3 份報表（`pinned_reports.py --rejudge`），補固定晚一天的來源造成的漏判。歷史日報重生 17 份（78 筆純調整、4 筆除權後再買賣），其餘 183 份逐位元組不變。
  4. 研究頁「比較兩期」扣掉中間的除權：事件放在 `docs/reports_index.json` 各日的 `adjustments`（17 天、82 筆）。
  5. scraper 列篩選改用 `market_of()`；富邦仍是「代號以數字開頭」。
  6. 開發機封存完整歷史，repo 資料庫保留最近 365 天且不超過 48 MiB，界線前每檔留最後一份快照當基準。只有開發機兆豐排程會在副本驗證後清理。12/07 首次封存與 `b50a99d` 逐列相同（183,158 列、202 個資料日）。路徑與規則見 [資料封存](guides/data-archive.md)。
- 本機核對用的是暫存腳本，不是專案測試：12/04 實抓 26/26 檔都帶規模，與「持股 × 收盤價 ÷ 權重」反推值的比在 0.9994～1.0005；除權判定與獨立參考實作逐筆相同（82 筆，含索引事件）；`pinned_reports.py --control all` 200 份逐位元組相同；`render_report_pages.py --check` 通過；封存與清理以 origin 資料庫的副本實跑（同步後逐列相同、清理後界線起的報表仍可重現）。
- `1ee6360` 的 [Tests](https://github.com/SheenArtem/TWActiveETFCrawler/actions/runs/47731247402) 通過，[臨時分支每日流程](https://github.com/SheenArtem/TWActiveETFCrawler/actions/runs/47731373397) 的抓取、除權重判與停更檢查皆已執行成功。測試異動見 `0256810`。
- 手動查核工具與 1 月紀錄已整理到 `scripts/diagnostics/`，入口與排程見 [README](../README.md)。已核對 9 支工具的語法、模組路徑、文件連結與工作流程入口。整理提交的測試結果可在 PR 的檢查頁查閱。
- 正式排程涵蓋 26/26 檔：18:25 主班次，加上 19:10、22:10 開發機兆豐回補。主班次完成後、兆豐補入前，網站可能短暫標出該檔沿用前次資料。
- 行情的價、量、金額和漲跌都使用證交所指定交易日的 ETF 收盤表，行情日放在 `quote_date`。不比價的漲跌為 `null`。
- 摩根 00401A 只納入 PCF 分類為 Equity 的明細，權重採公告值；公告未提供時，用股票市值占基金淨資產的百分比，先取小數四位，再取兩位。歷史來源與精度見資料來源指南。
- 截至 12/04，26 檔各自在庫的首末資料日之間沒有交易日缺口，只有 00401A 停在 12/03。摩根只提供最新一份 PCF，修正合併前每過一個交易日就多缺一天，連續 3 個交易日沒資料班次會變紅（約 12/08）。第一金兩檔與 00988A 固定晚一天是正常的。

## 下一步

- 合併這個分支（以最新的 `origin/main` 為基礎）。合併後第一個寫入規模的動作會自己建 `fund_assets` 表，第一個班次寫入各檔規模、重產行情檔。
- 補 00401A 缺的日子：12/04 的清單已存成 JSON（`%LOCALAPPDATA%\TWActiveETFCrawler\captures\morgan_req_2026-12-04_captured_20261207_0755.json`，55 列，含規模；正式 scraper 的輸出，欄位同 `insert_holdings()` 的輸入）。合併後用它回補（已在副本預演：55 列經 `insert_holdings()` 全數寫入，再跑 `pinned_reports.py --etf 00401A --from 2026-12-04`；那天股數與 12/03 相同、變動 0 筆）。回補的列要把 `created_at` 改記成實際抓取的時刻（UTC 12/06 23:55）：早退守衛數的是當天首次寫入的檔數，照寫入當下記的話，摩根當晚若晚發布，後備班次會誤以為這檔已經抓過。之後每缺一天都要在當天存檔或回補，來源不留舊檔。
- 上線後第一個交易日的主班次看：log 有沒有 `fund net assets not attached`（聯博、國泰的規模要多發一個請求，18:25 當下是否已發布還沒驗證）、行情檔 26 檔的 `aum_date`（00996A 的規模由開發機回補帶入，行情檔要到下一個班次才更新）、`Re-judge` 那一步的輸出。合併前若中間隔了超過 3 份報表，手動跑一次 `pinned_reports.py --rejudge <N>` 讓索引補上除權事件。
- 開發機的排程合併後會自己開始封存（專用 clone 同步到新版後的下一次執行）。封存失敗只會讓排程結束碼變 1，不擋兆豐回補；紀錄在 `%LOCALAPPDATA%\TWActiveETFCrawler\megafill\logs`。
- 聯博官網事後產生的部分歷史檔仍會缺列，若再回補，需比對當日公告的留存版本、相鄰日與行情。[歷史來源與驗算口徑](guides/data-sources.md)
- 依 2026-11-27 使用者指示，維持現有 26 檔。待擴充的台股型有 00413A、00419A，海外或上櫃型有 00412A、00420A、00411A、00998A。
- 兆豐 00996A 與封存檔都依賴這台開發機（台灣出口 IP、本機磁碟）。排程名稱 `TWActiveETFCrawler-MegaBackfill`。長期出口方案尚待決定；換電腦時封存檔要一起搬。
- 網站改版的 8 位讀者可用性試用仍待安排。整站計畫與競品資料在 [UI/UX 指南](guides/ui-ux-redesign-v2.md)。颱風臨時休市要手動記在 `src/trading_calendar.py`，2027 年度國定假日已收錄。

## 限制與驗證邊界

- 測試依 2026-09-26 的決定只在 GitHub Actions 執行，環境是 Python 3.11；這台開發機只有 3.14，不要用 3.12 以後才有的語法。本機可執行來源核對、資料庫回補及報表重生。改 scraper 或 workflow 時可在臨時分支執行每日流程，避免在正式分支手動產生盤中或未齊的日報。
- `fund_assets` 表上線前，本機不要用 `Database()` 開 repo 的 `data/etf_holdings.db`：會補建資料表、改動這個二進位檔。用副本或唯讀連線；`pinned_reports.py`、`regenerate_reports.py` 與 `archive_holdings.py sync` 都是唯讀開來源。不要在開發用的工作目錄對它跑 `archive_holdings.py prune`。
- SQLite 是二進位檔，每個班次（含週末）都會改它。回補要先取得最新 `origin/main`，留意台北 18:25 主班、19:10 和 22:10 兩次開發機排程、以及 UTC 晚上的後備班。單一來源用 `daily_update_<來源>(generate_report=False)` 再產生合併日報。
- 重生用 `scripts/pinned_reports.py` 固定每支 ETF 原發布時的資料日，異動資料庫前先跑 `--control all`。只有文字精度有異動時使用 `--rewrite-text`，保留原發布時間。repo 資料庫清理過之後，早於保留範圍的報表要加 `--db <封存檔>`。歷史資料的回補口徑及來源限制詳見 [資料來源](guides/data-sources.md) 與 [日期對齊](guides/date-alignment.md)。
- 國泰仍使用請求日期，若發現整批日期錯位，要在事故當日 UTC 日內處理。上櫃歷史收盤價可用櫃買中心 `/www/zh-tw/afterTrading/otc`，日期參數為 YYYY/MM/DD、類型為 EW。歷次救援的原始查詢方式及限制記在各指南。
