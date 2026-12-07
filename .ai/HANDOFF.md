# Handoff（TWActiveETFCrawler）

最後更新為 2026-12-07。12/02 那一輪（[PR #13](https://github.com/SheenArtem/TWActiveETFCrawler/pull/13)）的逐項證據在本檔的 Git 版本 `348445f`，11 月之前各批在 `5c51725` 與 `.ai/archive/`。

## 目前狀態

- 資料稽核與專案整理已在 `64ec168` 合併到 `main`。[PR #14](https://github.com/SheenArtem/TWActiveETFCrawler/pull/14)
  1. 摩根 00401A：PCF 裡沒有代號且市值為 0 的權利列改成略過並記警告。先前這種列會擋下整份清單。
  2. 基金規模：改取各投信清單的「基金淨資產價值」，隨持股寫進新表 `fund_assets`，Yahoo 來源已移除。規模連續 3 個持股資料日沒有新值，停更警報也會變紅。
  3. 除權調整：配股、分割另列，不計入異動、增減持與熱門股。每日班次在 commit 前回頭重判前 3 份報表（`pinned_reports.py --rejudge`），補固定晚一天的來源造成的漏判。歷史日報重生 17 份（78 筆純調整、4 筆除權後再買賣），其餘 183 份逐位元組不變。
  4. 研究頁「比較兩期」扣掉中間的除權：事件放在 `docs/reports_index.json` 各日的 `adjustments`（17 天、82 筆）。
  5. scraper 列篩選改用 `market_of()`；富邦仍是「代號以數字開頭」。
  6. 開發機封存完整歷史，repo 資料庫保留最近 365 天且不超過 48 MiB，界線前每檔留最後一份快照當基準。只有開發機兆豐排程會在副本驗證後清理。12/07 首次封存與 `b50a99d` 逐列相同（183,158 列、202 個資料日）。路徑與規則見 [資料封存](guides/data-archive.md)。
- 本機核對用的是暫存腳本，不是專案測試：12/04 實抓 26/26 檔都帶規模，與「持股 × 收盤價 ÷ 權重」反推值的比在 0.9994～1.0005；除權判定與獨立參考實作逐筆相同（82 筆，含索引事件）；`pinned_reports.py --control all` 200 份逐位元組相同；`render_report_pages.py --check` 通過；封存與清理以 origin 資料庫的副本實跑（同步後逐列相同、清理後界線起的報表仍可重現）。
- PR #14 的[整理提交測試](https://github.com/SheenArtem/TWActiveETFCrawler/actions/runs/47734520375)與[合併後主線測試](https://github.com/SheenArtem/TWActiveETFCrawler/actions/runs/47734716921)均通過。先前的[臨時分支每日流程](https://github.com/SheenArtem/TWActiveETFCrawler/actions/runs/47731373397)已實跑抓取、除權重判與停更檢查。
- 手動查核工具與 1 月紀錄在 `scripts/diagnostics/`，入口與排程見 [README](../README.md)。
- 正式排程涵蓋 26/26 檔：18:25 主班次，加上 19:10、22:10 開發機兆豐回補。主班次完成後、兆豐補入前，網站可能短暫標出該檔沿用前次資料。
- 行情的價、量、金額和漲跌都使用證交所指定交易日的 ETF 收盤表，行情日放在 `quote_date`。不比價的漲跌為 `null`。
- 摩根 00401A 只納入 PCF 分類為 Equity 的明細，權重採公告值；公告未提供時，用股票市值占基金淨資產的百分比，先取小數四位，再取兩位。歷史來源與精度見資料來源指南。
- 00401A 已用 12/04 存檔補入 55 筆持股及 1 筆基金規模，首次寫入時間按存檔標記為 UTC 12/06 23:55。回補前 200 份日報均可逐位元組重現。重生後，12/04 摩根較 12/03 的股數變動為 0 筆，另外 25 檔與原版相同，全日仍為 69 筆變動。存檔在 `%LOCALAPPDATA%\TWActiveETFCrawler\captures\morgan_req_2026-12-04_captured_20261207_0755.json`。摩根只提供最新一份 PCF。第一金兩檔與 00988A 固定晚一天是正常的。

## 下一步

- 上線後第一個交易日的主班次看：log 有沒有 `fund net assets not attached`（聯博、國泰的規模要多發一個請求，18:25 當下是否已發布還沒驗證）、摩根是否取得當日清單、行情檔 26 檔的 `aum_date`（00996A 的規模由開發機回補帶入，行情檔要到下一個班次才更新）、`Re-judge` 那一步的輸出。摩根若有新缺日，當天就要存檔，來源不留舊檔。
- 開發機的排程合併後會自己開始封存（專用 clone 同步到新版後的下一次執行）。封存失敗只會讓排程結束碼變 1，不擋兆豐回補；紀錄在 `%LOCALAPPDATA%\TWActiveETFCrawler\megafill\logs`。
- 聯博官網事後產生的部分歷史檔仍會缺列，若再回補，需比對當日公告的留存版本、相鄰日與行情。[歷史來源與驗算口徑](guides/data-sources.md)
- 依 2026-11-27 使用者指示，維持現有 26 檔。待擴充的台股型有 00413A、00419A，海外或上櫃型有 00412A、00420A、00411A、00998A。
- 兆豐 00996A 與封存檔都依賴這台開發機（台灣出口 IP、本機磁碟）。排程名稱 `TWActiveETFCrawler-MegaBackfill`。長期出口方案尚待決定；換電腦時封存檔要一起搬。
- 網站改版的 8 位讀者可用性試用仍待安排。整站計畫與競品資料在 [UI/UX 指南](guides/ui-ux-redesign-v2.md)。颱風臨時休市要手動記在 `src/trading_calendar.py`，2027 年度國定假日已收錄。

## 限制與驗證邊界

- 測試依 2026-09-26 的決定只在 GitHub Actions 執行，環境是 Python 3.11；這台開發機只有 3.14，不要用 3.12 以後才有的語法。本機可執行來源核對、資料庫回補及報表重生。改 scraper 或 workflow 時可在臨時分支執行每日流程，避免在正式分支手動產生盤中或未齊的日報。
- 在本機查 repo 資料庫時用副本或唯讀連線。`pinned_reports.py`、`regenerate_reports.py` 與 `archive_holdings.py sync` 都是唯讀開來源。不要在開發用的工作目錄對它跑 `archive_holdings.py prune`。
- SQLite 是二進位檔，每個班次（含週末）都會改它。回補要先取得最新 `origin/main`，留意台北 18:25 主班、19:10 和 22:10 兩次開發機排程、以及 UTC 晚上的後備班。單一來源用 `daily_update_<來源>(generate_report=False)` 再產生合併日報。
- 重生用 `scripts/pinned_reports.py` 固定每支 ETF 原發布時的資料日，異動資料庫前先跑 `--control all`。只有文字精度有異動時使用 `--rewrite-text`，保留原發布時間。repo 資料庫清理過之後，早於保留範圍的報表要加 `--db <封存檔>`。歷史資料的回補口徑及來源限制詳見 [資料來源](guides/data-sources.md) 與 [日期對齊](guides/date-alignment.md)。
- 國泰仍使用請求日期，若發現整批日期錯位，要在事故當日 UTC 日內處理。上櫃歷史收盤價可用櫃買中心 `/www/zh-tw/afterTrading/otc`，日期參數為 YYYY/MM/DD、類型為 EW。歷次救援的原始查詢方式及限制記在各指南。
