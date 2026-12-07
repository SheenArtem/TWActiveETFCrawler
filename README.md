# 台灣主動式 ETF 持股追蹤系統

[![Daily ETF Scraper](https://github.com/SheenArtem/TWActiveETFCrawler/actions/workflows/daily-scraper.yml/badge.svg)](https://github.com/SheenArtem/TWActiveETFCrawler/actions/workflows/daily-scraper.yml)

自動追蹤台灣主動式 ETF 的每日持股變化，直接從各家投信官網抓取數據，使用 SQLite 本地資料庫儲存，並透過 GitHub Actions 實現雲端自動化執行。

## 持股觀測站

首頁可按股票或 ETF 查詢當日、近 5 期與近 20 期的持股調整。從股票或基金明細可加入本機追蹤、比較兩檔基金或比對前後兩期的持股。歷史報表列出各基金實際的持股日與比較基準。

從專案根目錄執行 `python -m http.server 8000 --bind 127.0.0.1 --directory docs`，以瀏覽器開啟 [本機觀測站](http://127.0.0.1:8000/) 即可使用隨專案保存的報表。

## ✨ 功能特色

- ✅ **多家投信支援**：EZMoney、野村、群益、復華、中信、第一金、台新、安聯、國泰、摩根、富邦、聯博、兆豐、凱基、永豐
- ✅ **每日自動抓取**：主觸發是 Cloudflare Workers Cron（台北 18:25），GitHub Actions 另有較晚的後備班次（cron 設 UTC 13:00；GitHub 的排程會延遲，2026-11 實測落在隔日台北 03:54–06:57）
- ✅ **兆豐由開發機補**：兆豐官網擋 GitHub runner 的 IP，00996A 改由開發機的 Windows 排程每天補進來（[做法](.ai/guides/data-sources.md)）
- ✅ **變動追蹤**：自動偵測並報告成分股變動（新增/移除/持股變化）
- ✅ **沒有新資料會講明**：來源當天沒更新的 ETF，報表與首頁會標出它停在哪一天，舊的變動不會被當成當天的再列一次
- ✅ **持股單位顯示**：以台灣習慣的「張」為單位（1張 = 1000股）；海外成分股標「千股」
- ✅ **SQLite 資料庫**：查詢快速，資料完整保存
- ✅ **防封鎖機制**：隨機延遲、User-Agent 輪換
- ✅ **持股永久保留**：完整歷史存在開發機的封存檔；repo 裡的資料庫保留最近一年，較早的先封存再移出（[做法](.ai/guides/data-archive.md)）
- ✅ **完整日誌**：詳細記錄執行狀況和錯誤

## 📊 支援的投信 ETF

目前追蹤 **26 檔**：25 檔純台股主動式 ETF，加上 1 檔全球型 00988A 主動統一全球創新
（2026-09-03 加入；其餘海外股票型、債券型不在範圍）。上市的純台股主動式 ETF 還有兩檔沒追蹤：
00413A 主動玉山關鍵科技、00419A 主動施羅德AI台股（2026-11-27 盤點；這兩家投信還沒有 scraper）。
00988A 約四分之三權重是海外股票，
成分股代號沿用來源的 Bloomberg 格式「代號 市場」（如 `SNDK US`、`6981 JP`），報表上以「千股」計
（台股仍是「張」，兩者都是 1000 股）。

ETF 名稱一律採**證交所官方簡稱**，唯一來源是 [`src/etf_names.py`](src/etf_names.py)；
下表若與該檔不一致，以該檔為準。

| 投信 | CLI 參數 | 追蹤的 ETF |
|------|----------|------------|
| 統一投信 (EZMoney) | `--ezmoney` | 00981A 主動統一台股增長、00403A 主動統一升級50、00988A 主動統一全球創新（全球型，含海外成分股） |
| 野村投信 | `--nomura` | 00980A 主動野村臺灣優選、00985A 主動野村台灣50、00999A 主動野村臺灣高息 |
| 群益投信 | `--capital` | 00982A 主動群益台灣強棒、00992A 主動群益科技創新、00415A 主動群益核心50 |
| 復華投信 | `--fhtrust` | 00991A 主動復華未來50、00418A 主動復華台灣新星 |
| 中信投信 | `--ctbc` | 00995A 主動中信台灣卓越、00406A 主動中信台灣收益 |
| 第一金投信 | `--fsitc` | 00994A 主動第一金台股優、00408A 主動第一金優股息 |
| 台新投信 | `--tsit` | 00987A 主動台新優勢成長、00416A 主動台新臺灣中小 |
| 安聯投信 | `--allianz` | 00984A 主動安聯台灣高息、00993A 主動安聯台灣 |
| 國泰投信 | `--cathay` | 00400A 主動國泰動能高息 |
| 摩根投信 | `--morgan` | 00401A 主動摩根台灣鑫收 |
| 富邦投信 | `--fubon` | 00405A 主動富邦台灣龍耀 |
| 聯博投信 | `--abfunds` | 00404A 主動聯博動能50 |
| 兆豐投信 | `--megafunds` | 00996A 主動兆豐台灣豐收 |
| 凱基投信 | `--kgi` | 00407A 主動凱基台灣 |
| 永豐投信 | `--sinopac` | 00410A 主動永豐科技趨勢 |

各投信的資料取得方式（下載檔案／網頁 DOM／API）、資料日期來源與已知陷阱，
整理在 [`.ai/guides/data-sources.md`](.ai/guides/data-sources.md)。

## 🚀 快速開始

### 1. Clone 專案

```bash
git clone https://github.com/SheenArtem/TWActiveETFCrawler.git
cd TWActiveETFCrawler
```

### 2. 安裝依賴

```bash
pip install -r requirements.txt
playwright install chromium  # 部分投信需要
```

### 3. 執行更新

```bash
# 更新所有投信 ETF
python main.py --all

# 只更新特定投信（完整參數見上表或 python main.py --help）
python main.py --ezmoney
python main.py --nomura
python main.py --ctbc

# 查看資料庫統計
python main.py --stats
```

## 📈 成分股變動追蹤

系統會自動分析並報告每日的成分股變動：

```
============================================================
=== 2026-01-27 ETF成分股變動報告 ===
============================================================

【00981A - 主動統一台股增長】
  新增成分股 (1):
    └─ 2330 台積電 (權重: 8.50%, 持股: 50.00張)
  
  權重與持股變動 (2):
    ├─ 2412 中華電
    │  權重: 2.50% → 4.80% (▲2.30%)
    │  持股: 80.00張 → 150.00張 (▲70.00張)
    │
    └─ 2882 國泰金
       權重: 3.10% → 2.30% (▼0.80%)
       持股: 200.00張 → 150.00張 (▼50.00張)

總計：處理 1 個ETF，發現 3 筆變動
============================================================
```

### 配置變動追蹤

在 `.env` 檔案中調整設定：

```bash
# 變動追蹤設定
ENABLE_CHANGE_TRACKING=True        # 啟用/停用變動追蹤
WEIGHT_CHANGE_THRESHOLD=0.5        # 權重變動閾值（%）
SAVE_CHANGE_REPORTS=True           # 是否儲存報告檔案
REPORTS_DIR=reports                # 報告儲存目錄
```

**變動偵測規則：**
- 任何股數變化（即使只有 1 股）都會被偵測
- 權重變化 >= 0.5% 會特別標註
- 報告會同時顯示權重和持股（張數）的變化
- 配股、分割造成的股數變動（同一資料日有兩家以上投信的 ETF 以相同比例變動）標成「除權調整」另列，不計入增持、減持、變動筆數與熱門調整股票

## 🤖 GitHub Actions 自動化

系統已配置每天早上 6:00（台北時間）自動執行。

### 設定步驟

1. **Fork 或 Push 到 GitHub**

2. **啟用 GitHub Actions**
   - 進入專案 Settings → Actions → General
   - 選擇 "Read and write permissions"
   - 勾選 "Allow GitHub Actions to create and approve pull requests"
   - 點擊 Save

3. **手動測試**
   - 進入 Actions 標籤
   - 選擇 "Daily ETF Scraper"
   - 點擊 "Run workflow"

## 📁 專案結構

```
TWActiveETFCrawler/
├── .github/workflows/
│   └── daily-scraper.yml       # GitHub Actions 工作流程
├── src/
│   ├── config.py               # 配置管理
│   ├── database.py             # 資料庫管理
│   ├── holdings_analyzer.py    # 變動分析模組（新）
│   ├── stock_markets.py        # 成分股代號慣例（台股／海外 Bloomberg 代號）與報表單位
│   ├── ezmoney_scraper.py      # EZMoney 爬蟲
│   ├── nomura_scraper.py       # 野村投信爬蟲
│   ├── capital_scraper.py      # 群益投信爬蟲
│   ├── fhtrust_scraper.py      # 復華投信爬蟲
│   ├── ctbc_scraper.py         # 中信投信爬蟲
│   ├── fsitc_scraper.py        # 第一金投信爬蟲
│   ├── tsit_scraper.py         # 台新投信爬蟲
│   ├── allianz_scraper.py      # 安聯投信爬蟲
│   ├── cathay_scraper.py       # 國泰投信爬蟲
│   ├── morgan_scraper.py       # 摩根投信爬蟲（PCF xlsx）
│   ├── fubon_scraper.py        # 富邦投信爬蟲（基金資產頁 HTML）
│   ├── abfunds_scraper.py      # 聯博投信爬蟲（持股 xlsx）
│   ├── megafunds_scraper.py    # 兆豐投信爬蟲（申購買回清單 WebForms postback）
│   ├── kgi_scraper.py          # 凱基投信爬蟲（申購買回清單 partial view）
│   ├── sinopac_scraper.py      # 永豐投信爬蟲（現金申購買回清單 SSR）
│   └── utils.py                # 工具函數
├── scripts/
│   ├── check_stale_sources.py        # 每日班次最後一步：來源停更就讓班次失敗
│   ├── pinned_reports.py             # 重生已發布的報表（只有指定的 ETF 用新資料）
│   ├── regenerate_reports.py         # 名稱或版面改了之後重畫全部報表
│   ├── backfill_megafunds.py         # 從開發機補兆豐 00996A 並重生受影響的報表
│   ├── local_megafunds_job.ps1       # 開發機排程跑的那一支（同步、回補、commit、push）
│   ├── setup_local_megafunds_job.ps1 # 建立專用 clone 與 Windows 排程
│   └── update_trading_calendar.py    # 證交所休市日清單更新
├── data/
│   └── etf_holdings.db         # SQLite 資料庫
├── logs/                       # 日誌檔案
├── reports/                    # 變動報告（新）
├── main.py                     # 主程式
├── requirements.txt
└── README.md
```

## 💾 資料庫結構

### ETF 清單表 (etf_list)

| 欄位 | 類型 | 說明 |
|------|------|------|
| etf_code | TEXT | ETF 代碼（主鍵）|
| etf_name | TEXT | ETF 名稱 |
| issuer | TEXT | 發行投信 |
| listing_date | TEXT | 上市日期 |
| last_updated | TEXT | 最後更新時間 |

### 持股明細表 (holdings)

| 欄位 | 類型 | 說明 |
|------|------|------|
| id | INTEGER | 自動編號（主鍵）|
| etf_code | TEXT | ETF 代碼 |
| stock_code | TEXT | 股票代碼 |
| stock_name | TEXT | 股票名稱 |
| shares | INTEGER | 持股數量（股）|
| market_value | REAL | 市值 |
| weight | REAL | 權重（%）|
| date | TEXT | 日期 (YYYY-MM-DD) |
| created_at | TEXT | 建立時間 |

## 📖 使用範例

### Python 查詢

```python
from src.database import Database
from src.config import DB_FULL_PATH

db = Database(DB_FULL_PATH)

# 查詢最新持股
holdings = db.get_holdings_by_date('2026-01-26', '00981A')
for h in holdings[:5]:
    lots = round(h['shares'] / 1000, 2)
    print(f"{h['stock_code']} {h['stock_name']}: {h['weight']:.2f}%, {lots:.2f}張")
```

### 匯出為 CSV

```python
import pandas as pd
from src.database import Database
from src.config import DB_FULL_PATH

db = Database(DB_FULL_PATH)
holdings = db.get_holdings_by_date('2026-01-26', '00981A')

df = pd.DataFrame(holdings)
df['張數'] = (df['shares'] / 1000).round(2)
df.to_csv('00981A_holdings.csv', index=False, encoding='utf-8-sig')
```

### 分析變動

```python
from src.holdings_analyzer import HoldingsAnalyzer
from src.database import Database
from src.config import DB_FULL_PATH

db = Database(DB_FULL_PATH)
analyzer = HoldingsAnalyzer(db)

# 偵測今天的變動
changes_dict = analyzer.detect_all_changes('2026-01-27')
if changes_dict:
    report = analyzer.generate_report(changes_dict, '2026-01-27')
    print(report)
```

## ⚙️ 配置說明

在 `.env` 檔案中可配置：

```bash
# 資料庫設定
DB_PATH=data/etf_holdings.db

# 爬蟲設定
REQUEST_DELAY_MIN=1.0
REQUEST_DELAY_MAX=3.0
MAX_RETRIES=3

# 日誌設定
LOG_LEVEL=INFO
LOG_PATH=logs/etf_crawler.log

# 變動追蹤設定
ENABLE_CHANGE_TRACKING=True
WEIGHT_CHANGE_THRESHOLD=0.5
SAVE_CHANGE_REPORTS=True
REPORTS_DIR=reports
```

## 🔧 添加新的 ETF

### 1. 確認投信類型

查看該 ETF 是由哪家投信發行，找到對應的 scraper 檔案。

### 2. 編輯對應的 scraper

例如要添加 EZMoney 的新 ETF：

```python
# 編輯 src/ezmoney_scraper.py
EZMONEY_ETF_CODES = {
    '00981A': '49YTW',  # 現有
    '00XXX': 'XXXXX',   # 新增（需找出 fundCode）
}
```

### 3. 執行測試

```bash
python main.py --ezmoney
```

## 📋 執行時間說明

- **GitHub Actions**：每天台北時間早上 06:00 執行
- **資料更新時間**：
  - EZMoney ETF：當日下午 18:00 後更新（當日資料）
  - 其他投信 ETF：通常 T+1 更新（前一交易日資料）

## ❓ 常見問題

### Q: 為什麼沒有變動報告？

A: 如果兩天之間沒有任何成分股變動（新增/移除/股數變化），系統會顯示「無變動」。

### Q: 資料從哪裡來？

持股資料取自各家投信官網。行情檔 `docs/etf_market_data.json` 的開高低收、成交股數、成交金額與漲跌取自證交所的 ETF 每日收盤表，`quote_date` 是該筆行情的交易日。當日缺行情的 ETF 仍列在檔內，行情欄位為 `null`。無成交的價格與證交所標記「不比價」的漲跌也以 `null` 表示。基金規模（`aum`、`aum_billion`）取自各投信申購買回清單上的「基金淨資產價值」，與持股同一份揭露一起抓取並存進資料庫；`aum_date` 是清單自己標示的基準日，也就是該檔持股的資料日期，可能早於 `quote_date`。讀不到規模的 ETF，`aum` 與 `aum_billion` 為 0、`aum_date` 為空字串。

### Q: 資料庫會不會太大？

A: 持股資料永久保留，分兩處存放。完整歷史在開發機的封存檔（預設 `%LOCALAPPDATA%\TWActiveETFCrawler\archive\etf_holdings_archive.db`），由每天補兆豐的那個排程順便同步；repo 裡的 `data/etf_holdings.db` 保留最近 365 天，而且檔案不超過 48 MiB（超過就再往後移出），較早的資料要先確認封存檔裡有一模一樣的列才會移出。GitHub 單一檔案超過 50 MiB 會警告、超過 100 MiB 會拒絕推送，所以上限訂在警告門檻之下；2026-12 時資料庫約 30 MiB（18.3 萬列、202 個交易日），以追蹤 26 檔的寫入量估算每年約增加 49 MiB，所以實際留在 repo 的大約是最近 11～12 個月。每日班次不清理任何資料，清理只在開發機做：開發機長期關機時 repo 的資料庫只會繼續長大，不會遺失資料。規則、查詢較早資料的方法與封存檔遺失時的救法見 [資料封存指南](.ai/guides/data-archive.md)。

### Q: 可以在本地執行嗎？

A: 可以！執行 `python main.py --all` 即可手動更新所有 ETF。

## ⚠️ 注意事項

- 本專案僅供學習研究使用
- 請遵守各投信網站使用規範
- 不保證資料完整性和正確性
- 投資決策請以官方資料為準

## 📄 授權

MIT License

## 🤝 貢獻

歡迎提交 Issue 或 Pull Request！

## 👤 作者

[SheenArtem](https://github.com/SheenArtem)

---

⭐ 如果這個專案對您有幫助，歡迎給個星星！
