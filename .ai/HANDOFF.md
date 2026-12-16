# Handoff（TWActiveETFCrawler）

最後更新為 2026-12-16。PR #14、#15（資料稽核、基金規模、除權調整、本機封存、00401A 回補）的逐項說明在本檔的 Git 版本 `fbed9fb`，12/02 那一輪在 `348445f`，11 月之前各批在 `5c51725` 與 `.ai/archive/`。

## 目前狀態

- **國泰 00400A 自 12/11 起在 runner 上抓不到。** `cwapi.cathaysite.com.tw` 前面的 Akamai 對 `requests` 與 curl 一律回 403。12/16 實測：開發機用 Playwright 的 `request` 連線加新版 Chrome 的 User-Agent 可取得資料，同樣的連線在 runner 仍是 403（臨時分支的 run `49711914489`，分支已刪）。12/11、12/14、12/15 的持股已從開發機回補：171 筆持股、3 筆基金規模，三份日報已重生。**每天自動補的程式還沒進 main**，在分支 `fix/cathay-akamai-block`：比照兆豐，由開發機的同一個排程補。
- **第一金 00408A、00994A 的 12/14 持股已回補**：79 筆持股、2 筆基金規模，12/15 日報已重生，兩檔的資料日期由 12/11 改為 12/14。起因是 12/15 兩個班次的 `Get_hd` 都在 10 秒逾時；12/16 上午開發機也間歇逾時，是第一金網站不穩，而 `Get_hd` 沒有重試。
- 兩次回補的新列，`created_at` 都是實際寫入時間（UTC 12/16 03:28 與 04:10）。回補前後 `pinned_reports.py --control all` 的 207 份日報都逐位元組相同，`render_report_pages.py --check` 通過，停更檢查沒有任何一檔達到門檻。這些是本機核對，不是專案測試。
- 基金規模上線後行情檔 26 檔都有 `aum_date`，每日班次的除權重判與開發機的封存同步都正常。封存紀錄在 `%LOCALAPPDATA%\TWActiveETFCrawler\megafill\logs`。
- GitHub `schedule` 後備班次的延遲已到 15～22 小時：12/15 那班 10:41Z 起跑，緊接在主班次之後；10:00Z 前起跑的會被守衛跳過。
- 正式排程涵蓋 26/26 檔：18:25 主班次，加上 19:10、22:10 開發機兆豐回補。主班次完成後、兆豐補入前，網站可能短暫標出該檔沿用前次資料。
- 行情的價、量、金額和漲跌都使用證交所指定交易日的 ETF 收盤表，行情日放在 `quote_date`。不比價的漲跌為 `null`。
- 摩根 00401A 只納入 PCF 分類為 Equity 的明細，權重採公告值；公告未提供時，用股票市值占基金淨資產的百分比，先取小數四位，再取兩位。歷史來源與精度見資料來源指南。摩根只提供最新一份 PCF，12/04 的存檔在 `%LOCALAPPDATA%\TWActiveETFCrawler\captures\`。
- 第一金兩檔與 00988A 固定晚一天是正常的。手動查核工具與 1 月紀錄在 `scripts/diagnostics/`，入口與排程見 [README](../README.md)。

## 下一步

- 國泰：先確認 `fix/cathay-akamai-block` 的 PR 已合併。合併後，開發機的排程從第二次執行起每天補 00400A（第一次仍跑舊的排程腳本），紀錄檔會出現「回補 國泰 00400A」。合併之前 00400A 不會更新，12/16 起的缺日等排程補；連續 3 個交易日沒補到，班次會因停更警報變紅。
- 第一金：再逾時就隔天補。用 `pStrDate`＝持股日的下一個交易日 D 取得持股，寫入後只重生 D 那份日報（`pinned_reports.py --etf 00408A --etf 00994A --from D --to D`）；帶到更早的日報會把固定晚一天的資料日期往前推。是否替 `Get_hd` 加重試與較長逾時，待使用者決定。
- 摩根若有新缺日，當天就要存檔，來源不留舊檔。
- 聯博官網事後產生的部分歷史檔仍會缺列，若再回補，需比對當日公告的留存版本、相鄰日與行情。[歷史來源與驗算口徑](guides/data-sources.md)
- 依 2026-11-27 使用者指示，維持現有 26 檔。待擴充的台股型有 00413A、00419A，海外或上櫃型有 00412A、00420A、00411A、00998A。
- 兆豐 00996A 與封存檔都依賴這台開發機（台灣出口 IP、本機磁碟）。排程名稱 `TWActiveETFCrawler-MegaBackfill`。長期出口方案尚待決定；換電腦時封存檔要一起搬。
- 網站改版的 8 位讀者可用性試用仍待安排。整站計畫與競品資料在 [UI/UX 指南](guides/ui-ux-redesign-v2.md)。颱風臨時休市要手動記在 `src/trading_calendar.py`，2027 年度國定假日已收錄。

## 限制與驗證邊界

- 測試依 2026-09-26 的決定只在 GitHub Actions 執行，環境是 Python 3.11；這台開發機只有 3.14，不要用 3.12 以後才有的語法。本機可執行來源核對、資料庫回補及報表重生。改 scraper 或 workflow 時可在臨時分支執行每日流程，避免在正式分支手動產生盤中或未齊的日報。
- 在本機查 repo 資料庫時用副本或唯讀連線。`pinned_reports.py`、`regenerate_reports.py` 與 `archive_holdings.py sync` 都是唯讀開來源。不要在開發用的工作目錄對它跑 `archive_holdings.py prune`。
- SQLite 是二進位檔，每個班次（含週末）都會改它。回補要先取得最新 `origin/main`，留意台北 18:25 主班、19:10 和 22:10 兩次開發機排程、以及起跑時間不固定的 GitHub 後備班。單一來源用 `daily_update_<來源>(generate_report=False)` 再產生合併日報。
- 重生用 `scripts/pinned_reports.py` 固定每支 ETF 原發布時的資料日，異動資料庫前先跑 `--control all`。只有文字精度有異動時使用 `--rewrite-text`，保留原發布時間。repo 資料庫清理過之後，早於保留範圍的報表要加 `--db <封存檔>`。歷史資料的回補口徑及來源限制詳見 [資料來源](guides/data-sources.md) 與 [日期對齊](guides/date-alignment.md)。
- 國泰仍使用請求日期，若發現整批日期錯位，要在事故當日 UTC 日內處理。上櫃歷史收盤價可用櫃買中心 `/www/zh-tw/afterTrading/otc`，日期參數為 YYYY/MM/DD、類型為 EW。歷次救援的原始查詢方式及限制記在各指南。
