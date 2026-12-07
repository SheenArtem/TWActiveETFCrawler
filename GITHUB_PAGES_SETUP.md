# GitHub Pages 設定指南

持股觀測站的發布目錄是 `docs/`。每日報表的網頁與 JSON 以報表日期命名，每檔 ETF 的實際持股日列在報表內。

## 啟用 GitHub Pages

1. 確認 `main` 分支包含 `docs/index.html`、`docs/assets/` 與報表資料。
2. 在 GitHub 儲存庫開啟 **Settings → Pages**，選擇從分支發布，分支選 `main`，目錄選 `/docs`，然後儲存。
3. 部署完成後，從 Pages 設定頁開啟網站。之後每日工作流程將新的報表提交到 `main` 時，網站會隨之更新。[每日工作流程](.github/workflows/daily-scraper.yml)

## 報表檔案

| 位置 | 用途 |
| --- | --- |
| `docs/index.html`、`docs/assets/` | 觀測站首頁、互動查詢程式與樣式 |
| `docs/reports_index.json` | 已發布的報表日期索引 |
| `docs/report_YYYY-MM-DD.html`、`docs/data_YYYY-MM-DD.json` | 單日報表頁與對應資料 |
| `docs/etf_market_data.json` | ETF 行情與基金規模 |
| `reports/changes_YYYY-MM-DD.txt`、`reports/changes_YYYY-MM-DD.md` | 可直接閱讀的純文字與 Markdown 日報 |

## 本機預覽與版面維護

在專案根目錄啟動靜態伺服器，即可瀏覽工作目錄中的觀測站。

```bash
python -m http.server 8000 --bind 127.0.0.1 --directory docs
```

開啟 [本機觀測站](http://127.0.0.1:8000/)。

共用版面在 [HTML 範本](src/templates/site.html)，樣式與互動程式在 [網站資源目錄](docs/assets/)。修改共用版面後，執行 `python scripts/render_report_pages.py`，會依已發布的 JSON 重生首頁與每日 HTML。加上 `--check` 可比對現有頁面。[頁面產生工具](scripts/render_report_pages.py)

## 網站沒有更新時

先在 `main` 檢查 [報表索引](docs/reports_index.json) 與對應日期的 JSON。若缺少新報表，查看每日抓取的執行紀錄。若資料已提交，再檢查 Pages 的發布分支、目錄與部署結果。
