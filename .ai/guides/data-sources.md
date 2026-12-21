# 資料來源指南

**什麼時候讀：** 改任何 scraper、新增投信來源、或懷疑某家投信的資料日期不對。

## 為什麼是「下載檔案 ＞ DOM ＞ API」

1. **首選：官網可下載的檔案。** 找 PCF（申購買回清單）、持股明細的 Excel／CSV 下載點，抓檔案下來直接解析。
   PCF 是法規必須每日揭露的資料，檔案格式與網址規則通常最穩定，而且檔案本身自帶明確的資料日期。
2. **次選：解析網頁 DOM。** 官網沒有檔案下載時，用 Playwright 開頁面、等資料渲染完成後解析表格。
   一併抓取網頁上顯示的「資料日期」，不要用請求日期當成資料日期。
3. **最後才考慮 API。** 投信自家的 JSON API 過去多次出問題：欄位改名、日期語意不一致
   （回傳次一交易日或舊資料）、無預警改版、需要 token 或特殊標頭。除非前兩條路都走不通，
   否則不要用；真的用了，要在 scraper 檔案開頭註明原因與已知風險。

**理由：** 這個專案踩過的雷幾乎都來自 API 的日期語意——摩根 PCF 的估值日是次一交易日，
第一金 API 的 `sdate` 與請求日不同，統一 API 的日期參數其實是 PCF 適用日，都造成過網頁顯示
未來日期或資料錯位。

## 各投信目前的取得方式

「防護」欄 = 是否受寫入層日期錯位防護攔截（見 `date-alignment.md`）；
跳過的那幾家由 scraper 標 `source_dated=True`。

| 投信 | 模組 | 方式 | 資料日期來源 | 防護 | 備註 |
| --- | --- | --- | --- | --- | --- |
| 中信 CTBC | `src/ctbc_scraper.py` | 網頁下載 Excel | ✅ Excel 內「資料日期」欄 | 跳過 | Playwright 點「下載EXCEL」；當日資料下午才更新。**持股頁必須開 `www.ctbcinvestments.com.tw`**：舊網域 `.com` 的頁面自 2026-11-04 起拿不到資料、沒有下載按鈕，見下方「中信：舊網域的頁面沒有資料」 |
| 摩根 Morgan | `src/morgan_scraper.py` | 下載 PCF xlsx | ✅ 表頭 `NAV Date`（持股基準日） | 跳過 | 以產品頁作 `Referer`。`NAV Date` 優先，缺漏時沿用 `Valuation Date`（次一交易日適用日）的備援規則。只收 `Constituent Type` 為 `Equity` 的 D 列；選擇權與期貨也可能帶股票代號。`Equity` 列若沒有任何代號且 `Market Value Base` 為 0，是尚未掛牌的配股權利（2026-12-04 智邦 `RTS` 33 股，官方股票分頁不列），只略過該列並記 WARNING；無代號而市值不為 0、或代號不是股票代號時仍整份跳過。權重優先採同日股票分頁，核對股票全集、各檔股數與整元市值。股數遇調整而不同時，市值和 PCF 算得的權重都與公告相符才保留 PCF 股數並記錄差異（2026-08-07 寶雅的兩份檔案分別列 270,000 股、27,000 股，均值 19,440,000 元、占 0.65%）。股票分頁尚未發布時，以 `Market Value Base` ÷ `Estimated NAV` × 100 先四捨五入至小數四位、再取兩位（如 1.454962% 公告為 1.46%）。淨資產或必要欄位缺漏、兩檔內容衝突時整份跳過。歷史股票與權重可在產品頁「歷史資料查詢下載」的 `/FundsMarketingHandler/excel?type=m12_pcf&cusip=<ISIN>&country=tw&role=twetf&locale=zh-TW&date=<公告日>` 核對。公告日是適用日，股票分頁標題才是持股基準日。2026-12-02 查詢時此下載僅保留最近約一個月 |
| 聯博 ABFunds | `src/abfunds_scraper.py` | 下載 holdings xlsx | ✅ content-disposition 檔名 | 跳過 | **版面會變**：2026-11-11 起股票表頭的權重欄從「權重」變成「權重(%)」、「代碼」欄從 ISIN（台股取 `isin[5:9]`）變成台股代號，舊解析器要求表頭完全相等，連續 12 個交易日找不到股票表；現在表頭只比對欄名開頭、兩種代碼都收。伺服器產檔約 22 秒才回應（逾時設 60 秒）。網址加 `&date=YYYY-MM-DD` 可取歷史檔（回補用），**但歷史檔可能缺列**：2026-11-10 ~ 11-17 的歷史檔只有 35～38 檔、股票權重合計約 65%（11-10 當天實抓寫進 DB 的是 53 檔，少掉的 15 檔在 11-18 全數存在；同一份資料的 JSON `…/holdings?date=` 也一樣缺、名稱還是亂碼）。檔案自己的摘要是由這些列加總的，對不出來；回補前要拿列數與權重合計跟相鄰的完整日比 |
| 統一 EZMoney | `src/ezmoney_scraper.py` | 下載 Excel（API 備援） | ✅ Excel 表頭（民國年）；API 備援用 `TranDate` | 跳過（兩條路徑） | **Excel 的股票表位置會變**：00981A 自 2026-07-31 起股票表前多了期貨段（5 欄），股票表頭從第 19 列移到第 22 列，所以解析器找「股票代號」表頭列、依欄名取欄。**API 的日期參數是 PCF 適用日（`PostDate`）**，回來的是前一交易日的持股（`TranDate`，與 Excel 表頭同）；`specificDate=False` 回最新一份，備援用這個。日期欄位有 `/Date(ms)/` 與 ISO 兩種格式、同一請求隨機出現。2026-07-31 ~ 09-24 的 00981A 就是 Excel 解析失敗＋API 拿請求日當資料日期，整串晚一個交易日（見 `date-alignment.md`「整串平移」），已改標回補。00988A（全球型）走同一條路徑：海外持股代號是 Bloomberg「代號 市場」，解析器兩種代號都收（見 `adding-an-etf.md`「含海外成分股的 ETF」）；它的持股比適用日早兩個交易日（適用日 09-29 那份是 09-23 的持股），所以固定落後一天。API 查假日或未發布日會回 `/Date(-62135596800000)/`（.NET 最小日期）、0 檔 |
| 富邦 Fubon | `src/fubon_scraper.py` | 解析網頁 DOM | ✅ 頁面「資料日期」 | 跳過 | SSR 直出表格；當日資料下午才更新 |
| 第一金 FSITC | `src/fsitc_scraper.py` | **API（原則的已知例外）** | ✅ API `sdate` | 跳過 | **日期參數是 PCF 適用日**：查 D 回前一交易日的持股（`sdate`），非交易日或未發布回 0 筆，所以固定落後一天；要補某天得查它的下一個交易日。見下方「已知例外」。回應尾端有三列彙總（A 欄是「現金/存款」「股票」「其他+負債」，`group` 為 4／5，股票列是 1）**不是持股**，用 `market_of()` 跳過；「股票」那列的 B 欄就是股票權重合計，可拿來對帳 |
| 台新 TSIT | `src/tsit_scraper.py` | 解析網頁 DOM | ✅ 黏在表頭文字裡：`2026/8/5每基數實際申購總價金(元)`，以「日期＋每基數」為錨 | 跳過 | **`#PUB_DATE` 是 PCF 適用日（下一交易日），絕不可當資料日期**（2026-08-05 實測值為未來日 08-06）。頁面出現多個不同日期時視為改版、保守退回。查歷史：對同一個網址 `POST` `DATA_DATE`＝適用日（另帶 `ETF_ID`、`MAX_DATE`、`FUND_TYPE=ALL`），回來的是前一交易日的持股 |
| 群益 Capital | `src/capital_scraper.py` | **buyback API（原則的已記錄例外）** | ✅ API `data.pcf.date2`＝持股基準日 | 跳過（API 路徑） | Excel 與頁面皆無資料日期，API 是唯一日期來源（與 Excel 同資料）；`date1` 是下一交易日的 PCF 適用日，勿用。API 失敗退回 Playwright+Excel 備援，備援不帶 source_dated、防護生效。查歷史：buyback 的 body 加 `date`＝適用日，`date2` 會是它的前一交易日 |
| 安聯 Allianz | `src/allianz_scraper.py` | 解析網頁 DOM | ✅ 頁面標「資料日期 : YYYY/MM/DD」 | 跳過 | 基金介紹頁供每日抓取。官網「申購買回清單」可依 ETF 與公告日期查歷史。資料日取 `CNavDt`，公告日取 `CPcfdate`，並核對 `CSecuritiesCode`，只讀「股票」表。12/02 以兩檔 9/14 的當日留存資料對照，150 筆股數、代號和權重均相符。[安聯歷史查詢](https://etf.allianzgi.com.tw/list-trade) |
| 野村 Nomura | `src/nomura_scraper.py` | API（SPA 無檔案下載） | ✅ API `FundAsset.NavDate`／股票表 `NavDate` | 跳過 | API 嚴格遵守 `SearchDate`（未發布／非交易日 `Table` 回空），且兩處皆帶 `NavDate`（`YYYY/MM/DD`）；2026-10-27 起改讀 `NavDate` 並標 `source_dated`（缺漏或不一致時退回請求日、維持防護） |
| 復華 FHTrust | `src/fhtrust_scraper.py` | 下載投資組合 Excel | ✅ Excel 表頭 `日期: YYYY/MM/DD` | 跳過 | URL 帶 `YYYYMMDD` 且嚴格遵守：未發布或非交易日回 12 bytes 純文字 `'查無資料'`（2026-10-27 起檢查 `PK` 檔頭，不存壞檔）；有效檔由第 3 列取 `日期:` 並標 `source_dated`，表頭依 `證券代號` 動態定位。網址裡的日期就是資料日期，查歷史直接換日期 |
| 國泰 Cathay | `src/cathay_scraper.py` | API | ❌ **無法取得** | 仍防護 | 見下方「國泰 API 無法信任日期」。2026-12-11 起 API 前面的 Akamai 擋 `requests` 與 curl（403），改用 Playwright 的 request 連線（不開瀏覽器）；同一種連線在 GitHub runner 上仍是 403，每日班次抓不到，**改由開發機的排程每天補**，見下方「國泰：API 被 Akamai 擋」 |
| 兆豐 Mega | `src/megafunds_scraper.py` | 解析網頁 DOM（WebForms postback） | ✅ 黏在金額欄位文字前：`2026/08/07 每基數實際申購總價金(元)`，以「日期＋每基數」為錨（同台新樣態） | 跳過 | 換基金要帶 `__VIEWSTATE` postback（`fund_id=23`＝00996A），**只能回送頁面實際有的 hidden**；頁面最顯眼的「查詢日期」是 PCF 適用日（下一營業日），絕不可用。`qdt` 填適用日（`YYYY/MM/DD`）可查歷史：`get_holdings_for_data_date()` 從基準日的下一個交易日找起，分得出「那天沒有開盤」與「沒問到」，規則見下方「兆豐的回補規則」（每日班次的 `get_etf_holdings()` 只取最新一份）。2026-09-21 起前端 Akamai 依來源 IP 擋 GitHub runner（整個網域 403，開發機正常），**改由開發機的排程每天補**，見下方「兆豐：GitHub runner 被 Akamai 依來源 IP 擋」 |
| 凱基 KGI | `src/kgi_scraper.py` | 解析網頁 DOM（partial view） | ✅ `(2026/08/07)每受益權單位淨資產價值` 括號內即基準日 | 跳過 | 持股表由 `/Fund/RedemptionVC` 回 HTML 片段（`fundID=J024`＝00407A）；hidden `#DataDate` 是適用日，絕不可用 |
| 永豐 SinoPac | `src/sinopac_scraper.py` | 解析網頁 DOM（SSR） | ✅ 頁面標「資料日期：YYYY/MM/DD」 | 跳過 | 官網**有** xlsx 下載卻不採用，見下方「已知例外：永豐的下載檔案拿不到最新」；`qdate`／`hDate` 是適用日，絕不可用；頁面同時輸出桌機版與手機版表格，只能取桌機版 |

## 基金規模

行情檔 `docs/etf_market_data.json` 的 `aum`（元）、`aum_billion`（億元）與 `aum_date` 來自各投信申購買回清單（PCF）上的
「基金淨資產價值」。scraper 從抓持股的同一份內容讀出，放進每一列持股的 `fund_net_assets`（元）；
`Database.insert_holdings()` 把實際寫入的 `(etf_code, date)` 群組 UPSERT 進 `fund_assets` 表（被日期錯位防護擋掉的群組不寫）；
`main.update_etf_market_data()` 以 `Database.get_latest_fund_assets(<最近一個交易日>)` 供應行情檔，所以 `aum_date` 就是持股的資料日期。

**來源原則：**

- 規模與持股必須是同一份揭露、同一個基準日，不另外帶日期。
- 抓持股的內容裡沒有這個欄位時，才對同一家投信的清單或 API 多發一個請求；條件是不需要瀏覽器、回應自己標了基準日，
  而且基準日等於持股的資料日期，不符就不放。
- 不用第三方網站、證交所的資料或 Yahoo 補。
- 讀取失敗只記一行 WARNING，持股照常回傳。共用的金額解析與自我檢查在 `src/fund_net_assets.py`：
  同一份內容有單位數與單位淨值時，`|淨資產 ÷ 單位數 − 單位淨值| > 0.006` 就不放。

**2026-12-04 查證的結論：**

- **Yahoo 股市的規模不能用，已移除。** 它的數字是「前一個基準日的單位淨值 ×（當日單位數 − 當日增減）」，卻標成當天：
  26 檔裡 21 檔與證交所 `all_etf.txt` 算出的 `(c − d) × h` 完全相同。
- **投信的申購買回清單才是原始出處，而且自己標了基準日。** 例：凱基 00407A 適用日 12/04 那張是
  `基金淨資產價值(元) TWD$21,548,335,686 … (2026/12/03)每受益權單位淨資產價值(元) TWD$8.12`。
- **當天晚上最新一張清單就有當天的淨資產。** scraper 抓持股的那份內容，同時帶有同一個基準日的官方規模
  （凱基 12/04 晚間：`TWD$20,610,920,008 … (2026/12/04)`）。
- **證交所 `all_etf.txt` 只做交叉核對，不能當正式來源。** 日期是隱含的，各投信更新時點也不同：
  12/04 17:00 那份裡永豐 00410A 的 `h` 已是 12/04 的淨值，其餘 25 檔還是 12/03。
  復華兩檔的單位數口徑與它不同（持股反推值對 `c × h` 是 1.0027／1.0077），比對時當例外。

**寫入前的把關（資料庫層）：** 下列情形不寫並記 WARNING。

- 不是有限正數，或小於 1e7、大於 1e13。
- 和 7 個日曆天內較早的一筆相比，比值不在 1/3～3 之間（較早那筆超過 7 天就不比）。
- 同一群組各列的值不一致。

產生行情檔時，沒有規模、或規模日期早於該檔最新持股日的 ETF，也會記 WARNING。

**停更警報：** 每日班次最後一步的 `scripts/check_stale_sources.py` 也看規模。某檔在最新規模日期之後又多了
3 個持股資料日（`STALE_TRADING_DAYS`，與持股停更同一個門檻）就讓班次失敗；從來沒有規模的 ETF 從整張表最早的規模日期起算。
`STALE_IGNORE` 裡的 ETF 兩種檢查都只印警告。

| 投信 | 模組 | 欄位或文字樣式 | 備註 |
| --- | --- | --- | --- |
| 凱基 KGI | `src/kgi_scraper.py` | `基金淨資產價值(元) TWD$20,610,920,008` | 與持股同一個 `/Fund/RedemptionVC` 片段；原始 HTML 的中文是數字字元參照（`&#x…;`），要用解析後的文字比對 |
| 台新 TSIT | `src/tsit_scraper.py` | `基金淨資產價值(元) TWD 2,047,041,473` | 與持股同一頁 |
| 永豐 SinoPac | `src/sinopac_scraper.py` | `基金淨資產價值(元) NT$…` | 與持股同一頁；只讀「資料日期：」之後的文字 |
| 富邦 Fubon | `src/fubon_scraper.py` | `基金淨資產(新台幣) …` | 與持股同一頁 |
| 兆豐 Mega | `src/megafunds_scraper.py` | `基金淨資產價值(元) TWD$…` | 錨點要含「(元)」：頁尾免責聲明也有「基金淨資產價值」字樣。`get_holdings_for_data_date()`（開發機回補）也帶 |
| 摩根 Morgan | `src/morgan_scraper.py` | PCF 第 2 列（`Record Type='H'`）的 `Estimated NAV` | 同一個 PCF，也就是算權重用的淨資產 |
| 聯博 ABFunds | `src/abfunds_scraper.py` | 申購買回清單 xlsx `基金淨資產價值 (YYYY/MM/DD)` 右邊的 `新台幣 …` | **多一個請求**：持股 xlsx 沒有總額。下載 `…/xls?type=pcf-data&date=<持股日的下一個交易日>&prec=2`，括號裡的基準日要等於持股日 |
| 群益 Capital | `src/capital_scraper.py` | buyback API 的 `data.pcf.nav` | 同一個回應；自我檢查用 `totUnit`、`pUnit`（`pUnitFormat` 只到整數，不能用）。Excel 備援不帶 |
| 野村 Nomura | `src/nomura_scraper.py` | `Entries.Data.FundAsset.Aum` | 同一個回應，與 `NavDate` 在同一個物件 |
| 復華 FHTrust | `src/fhtrust_scraper.py` | Excel 標籤 `基金資產淨值` 的下一列 | 同一個檔案；單位數與單位淨值也在各自標籤的下一列 |
| 中信 CTBC | `src/ctbc_scraper.py` | Excel 表頭區 `基金淨資產(台幣)` 右邊 | 同一個下載檔；暫存檔只在 Playwright 區塊內存在，所以在那裡讀。表格備援不帶 |
| 安聯 Allianz | `src/allianz_scraper.py` | 「資料日期 : YYYY/MM/DD」之後的 `基金淨值資產價值 TWD$…` | 頁面原文多一個「值」字，也接受 `基金淨資產價值`。同一個 DOM 頁面，不用需要 `x-xsrf-token` 的 `GetFundTradeInfo` |
| 第一金 FSITC | `src/fsitc_scraper.py` | `Get_BuySellA` 的 A 欄 `基金淨資產價值(元)`、B 欄 `TWD …` | **多一個請求**：`Get_hd` 沒有總額，用同樣的參數呼叫同一支 WebAPI 的 `Get_BuySellA`。它的 `sdate` 是適用日；基準日取標籤 `YYYY-MM-DD 每基數…`，要等於持股的 `sdate`。逾時與重試和 `Get_hd` 同一套，見下方「已知例外：第一金 FSITC 仍走 API」 |
| 國泰 Cathay | `src/cathay_scraper.py` | `GetETFAssets` 的 `result.fundNav` | **多一個請求**：股票清單 API 沒有總額。`preDate` 要等於持股日期（請求日）才採用；查還沒發布的日子時它可能靜默回較早的 `preDate`（實測見「國泰：API 被 Akamai 擋」），此時不放 |
| 統一 EZMoney | `src/ezmoney_scraper.py` | Excel「基金資產」區 `淨資產` 右邊的 `NTD …` | 與持股同一個檔案。API 備援：`pcf` 裡 `PCFCode='NAV'` 的 `Amount`，`TranDate` 要等於持股日 |

## 00401A 歷史權重的來源與精度

2026-12-02 回溯 5/26 至 12/02 原已留存的 128 日、7,715 筆股票。最近 24 份直接採摩根股票分頁的公告權重。其餘可用留存的 PCF、投信投顧公會月末淨資產，或投信單位淨值與證交所發行單位數核對。單位淨值有兩位小數時，先以正負 0.005 元計算分母上下界；只有兩端會得到同一公告權重才定值。這些來源可確定 7,088 筆。[摩根歷史單位淨值](https://am.jpmorgan.com/content/dam/jpm-am-aem/asiapacific/tw/zh/regulatory/etf-supplement/jpm_apac_tw_etf_historical_premium_discount_updates_00401A.xlsx) · [證交所發行股數查詢範例](https://www.twse.com.tw/rwd/zh/fund/MI_QFIIS?date=20260805&selectType=ALLBUT0999&response=json)

另外 627 筆採兩個獨立公開典藏補足精度。341 筆來自留存的摩根股票分頁欄位，286 筆來自逐日保存的四位權重。逐日核對股票全集、股票市值、可確認的官方權重，以及全檔各股權重能否同時符合該日淨資產區間。另補 6/24 與 7/02 各 65 筆股票，其市值以股數乘當日上市／上櫃收盤價還原，並以上述共同區間及相鄰交易日行情驗證日期。[投信股票分頁典藏版本](https://github.com/nctuwanglin/active-etf/tree/631e19a600af4e4ab2c23cdd3dd6bd23a5429354/data/history) · [四位權重典藏版本](https://github.com/Alibuda5566/tw-active-etf-tracker/tree/838ee874769b11c6455059fcb59bdfcdd357f73d/data/history/daily_holdings)

## 00404A 的持股欄位與歷史缺列

2026/12/17 起聯博股票明細只有「代碼、名稱、股數、權重(%)」四欄。依股票表頭定位各欄，舊檔有「市值」就照讀，新檔缺少個股市值時留空。基金資產摘要中的股票總市值不能當成單一持股的市值。回補時可用下一交易日公告的申購買回清單，核對同一基準日的股數、權重和基金規模。

聯博 2026 年 7 月、8 月及 11 月部分事後產生的歷史檔會漏列。11/11 的歷史檔僅列 35 檔、股票權重合計 64.32%，當日留存的完整清單有 50 檔。回補時依檔內基金代號及持股基準日定位當時的版本，逐檔比對投信 Excel 仍有的股數、兩位權重與市值。缺列須有當時留存的股數與權重，並以當日上市或上櫃收盤價、基金淨資產及相鄰快照交叉驗證。投信 Excel 的整股數可校正部分典藏將 JSON 浮點數截成整數造成的一股誤差。8/20 的快照需取 8/21 當日提交，後來同路徑的資料已更換。[聯博申購買回清單](https://www.abfunds.com.tw/zh-tw/etfs/pcf.TW00000404A5.html) · [8/18 當日留存](https://github.com/nctuwanglin/active-etf/blob/75f3ddd2364722f9d97fff72b129bb8c732d224d/data/history/2026-08-18.json) · [8/20 持股的存檔版本](https://github.com/Alibuda5566/tw-active-etf-tracker/blob/024552206aafc639a0ccb052c6b0dd0e011333fa/data/history/daily_holdings/2026-08-21.json)

## 已知例外：第一金 FSITC 仍走 API

2026-08-05 實測結果：

- 官網**沒有**任何持股檔案可下載。「檔案下載」區只有公開說明書／月報 PDF（`ViewFile.aspx`），
  「申購買回清單」是頁面內的分頁，資料由 `WebAPI.aspx/Get_hd` 等 API 動態渲染，沒有匯出按鈕。
- 網頁 DOM 上顯示的「資料日期」是**查詢輸入框的值（今天）**，不是資料實際日期。
  實測當天網頁顯示 2026-08-05，但資料實際是 2026-08-04。
- API 回傳的 `sdate` 才是真正的資料日期，這也是 commit `ce87043` 修掉日期錯位所依據的欄位。

**結論：** 改成解析網頁 DOM 會失去唯一可靠的資料日期來源，讓已修好的日期錯位 bug 回歸，
因此第一金維持走 API。若日後官網提供檔案下載或在 DOM 明確標示資料日期，應優先改回原則路徑。

**連線逾時與重試（2026-12-16）：** `Get_hd`（持股）與 `Get_BuySellA`（基金規模）共用 `FSITCScraper._post_api()`。

- **數值：** 連線逾時 10 秒、讀取逾時 30 秒。連線中斷、逾時或 HTTP 429／500／502／503／504 就重試，
  最多重試 `MAX_RETRIES` 次（預設 3），重試前依序等 2、4、8 秒。其他狀態碼不重試。
- **依據：** GitHub Actions 2026-10-20～12-16 的 83 個實際抓取的班次、166 次 `Get_hd` 呼叫，162 次成功。
  回應時間中位數 0.62 秒、90 百分位 1.61 秒、99 百分位 6.23 秒、最大 8.97 秒（12-10），已逼近原本的 10 秒上限；
  最慢的都是每班的第一個請求（00994A）。失敗的 4 次全在 2026-12-15：10:27Z 的主班次與 10:43Z 的另一個班次，
  每班 00994A 與 00408A 各一次，都是 10 秒讀取逾時。當時 `Get_hd` 只呼叫一次、沒有重試，兩檔當天沒有資料。
- **12-16 實測（開發機）：** 改動前的寫法在 13:01 兩檔都在 10 秒逾時，錯誤與 12-15 相同。13:03～14:31 把讀取逾時
  放寬到 120 秒取樣 36 次，5 次要 11.0～16.1 秒才回應，都是 HTTP 200、內容完整，其餘 31 次在 7 秒內。
  15:54 用現在的逾時實抓，00994A 的 `Get_hd` 花 12.5 秒拿到資料，沒有用到重試。讀取逾時因此取 30 秒。
- **限制：** 12-15 當下是不是同一種情況（只是慢、不是中斷）無法重現，沒有驗證過。來源長時間不回應時重試救不了
  （單次呼叫連重試最多撐約 134 秒），要等之後的班次再試。每一次失敗的嘗試都記一行 WARNING
  （哪一支 API、第幾次、原因），下次再發生時，從班次的 log 可以看出重試有沒有救回來。

## 已知例外：永豐的下載檔案拿不到最新，因此走 DOM

2026-08-09 實測。永豐 PCF 頁面的「資料下載」是表單送 `op=2`，確實回 xlsx
（`Content-Disposition: attachment; filename=Pcf-00410A-20260807.xlsx`），但它**只接受
早於今天的日期**：

| 送出的 `hDate` | 結果 |
| --- | --- |
| 2026-08-10（預設值，未來日） | 回 136 bytes 空白頁，沒有檔案 |
| 2026-08-07 | 回 xlsx，內文標「資料日期：2026/08/06」 |
| 2026-08-06 | 回 xlsx，內文標「資料日期：2026/08/05」 |

前端也內建同樣限制（`downloadPcf()` 在 `qdate >= today` 時直接 alert）。因為 `hDate` 是
**適用日**、內容基準日又比它早一個交易日，走檔案路徑每天只能拿到「前一交易日的前一交易日」，
永遠落後。網頁 SSR 沒有這個限制（預設就顯示最新一份），而且頁面自己標了「資料日期」，
與檔案內文逐字相同——日期可靠度一樣，資料新鮮度卻差一天，所以這裡走 DOM。

**檔名裡的日期是適用日，不是資料日期**（`Pcf-00410A-20260807.xlsx` 內文是 08/06），
日後若改走檔案，不可用檔名當資料日期。

## 三家新來源共通的「前瞻日」樣態

兆豐、凱基、永豐（2026-08-09 新增）的申購買回清單頁面，最顯眼的日期一律是
**PCF 適用日（下一營業日）**，不是持股基準日——與摩根 PCF 的估值日、群益的 `date1`
同款。三家各自的正確錨點見上表。這是本專案第 4～6 個同款案例（第 7 個是統一 API 的
日期參數，第 8 個是第一金 API 的日期參數），可以直接當成預設假設：
**投信 PCF 頁面或 API 上那個「日期」，先當它是適用日，除非明確寫「資料日期」或回應另帶持股日。**

**錨點不能跨投信照抄。** 台新與兆豐的「日期＋每基數」前面是基準日，但永豐頁面的排列
剛好相反——實測可見文字是 `（證劵代碼：00410A）2026/08/10 每申購基數之預收申購總價金(元)`，
那個日期是**適用日**。同一種文字樣態在不同投信代表不同語意，每家都要各自實測驗證。

## 國泰 API 無法信任日期

2026-08-05 實測：`GetETFDetailStockList?FundCode=EA&SearchDate=<date>`

- 傳 `2026-08-05`（當日資料尚未產出）→ 回傳與 `2026-08-04` **完全相同**的 52 筆，不做任何提示
- 傳 `2026-08-06`（未來日）→ `success=false`、`returnMessage=查無資料`

也就是說它對「已過去但當日資料未產出」的日期會**靜默回退到前一日**，而回應中沒有任何日期欄位
可以識破。因此國泰無法改用來源日期，只能靠寫入層防護攔截。

另一支 `GetETFAssets`（基金資產）回的 `preDate` 看得出來源已經發布到哪一天，本機回補用它決定補到哪一天
（見下一節）。但持股回應本身仍然沒有日期，所以防護照留。

## 國泰：API 被 Akamai 擋

runner 最後一次抓到國泰是 2026-12-10 的主班次。12-11 起每個班次打 `GetETFDetailStockList` 都拿到 403，
到 12-15 共 6 個班次。403 的內文是 Akamai 的「Access Denied」＋`Reference #18.…`，與兆豐那次相同。
和兆豐不同的是，開發機用原本的 `requests` 也是 403。

2026-12-16 的對照（runner 是臨時分支的 run `49711914489`，出口 Azure AS8075、加拿大；開發機是台灣 HiNet）：

| 測試（API 的請求都帶 scraper 那四個標頭） | runner | 開發機 |
| --- | --- | --- |
| `requests`（原本寫死的 Chrome/120，或新版 Chrome 的 User-Agent） | 403 | 403 |
| curl（新版 Chrome 的 User-Agent） | 403 | 403 |
| Playwright 的 request 連線（`playwright.request`，不開瀏覽器）＋Chrome/120 | 403 | 403 |
| Playwright 的 request 連線＋新版 Chrome 的 User-Agent | 403 | **200**（持股與 `GetETFAssets` 都拿得到） |
| Headless Chromium 開 `www.cathaysite.com.tw` 首頁 | 403 | 403 |

「新版 Chrome」是各自那台 Playwright 內建 Chromium 的版本：runner 是 160，開發機是 143。

開發機上另外試出來的條件（都是 Playwright 的 request 連線）：

- User-Agent 的版本號：Chrome/120 是 403；125、135、143、150、160 都是 200（121～124 沒試）。
- 標頭：新版 Chrome 的 User-Agent 再加上 `Accept-Language`，或加上 `Origin`＋`Referer`，就是 200；
  什麼都不加、或只加 `Accept`，是 403。scraper 四個都帶。
- `requests` 換過 Chrome 120／131／143、Firefox 與 python 預設的 User-Agent，全部 403。

兩個推論，都沒有再往下查證：

- 同一台開發機、同樣的 User-Agent 與標頭，`requests` 與 curl 是 403、Playwright 的 request 連線是 200，
  所以 Akamai 應該還看連線本身的特徵。
- 開發機另裝最新版 Playwright（1.66.0），用 runner 那次的 User-Agent（Chrome/160.0.8195.19）與同樣的標頭也是 200；
  同一種連線在 runner 上是 403，所以 runner 應該是依來源網路被擋，和兆豐一樣。兩邊的作業系統不同
  （runner 是 Linux、開發機是 Windows），這一點沒有單獨排除。

**API 對過去日期的行為（2026-12-16 在開發機實測）：**

- `GetETFDetailStockList` 的 `SearchDate` 給過去的交易日，回的是那一天的持股：12-09、12-10 與當天班次存進 DB 的
  逐列相同（股票、股數、權重），12-11、12-14、12-15 三天的內容各不相同。
- `GetETFAssets` 對已發布的交易日回 `preDate`＝查詢日。當天還沒發布時（12-16 中午查 12-16）`preDate` 回前一個
  交易日 12-15，同一時間持股也靜默回 12-15 的內容。查次一交易日 12-17 回 `success=false`；當晚 12-16 發布之後
  再查 12-17，兩支都靜默回 12-16 的內容。
- 休市的日子兩支都回 `success=false`、`returnMessage=查無資料`：週日 12-13、補假 10-26、颱風休市 10-23 都一樣。
  本機回補靠兩支都這樣說，分辨「那天休市」與「沒問到」。

### 現行做法：由補兆豐的排程一起補

每日班次照樣會試抓國泰、照樣拿到 403（log 有一行 ERROR，無害）。真正的資料由開發機補：補兆豐的那個排程
（`scripts/local_megafunds_job.ps1`）在兆豐之後接著跑 `scripts/backfill_cathay.py`。排程、專用 clone、紀錄與警報
見下一節的表格。`backfill_cathay.py` 的規則：

1. 用 `CathayScraper.get_latest_data_date()`（`GetETFAssets` 的 `preDate`）問來源已經發布到哪一天。問不到，
   或回的不是「不晚於最近一個交易日的交易日」，就什麼都不寫。
2. 補 DB 裡 00400A 最後一個資料日期之後、到那一天為止的每個交易日（上限 40 個交易日）。
3. 逐日查持股，只收帶著基金規模的那幾天：scraper 只有在同一天 `GetETFAssets` 的 `preDate` 等於那一天時才放規模，
   沒帶就當作來源沒有確認這一天。
4. 依日期先後寫入。國泰仍然不是來源日期（不標 `source_dated`），寫入層的重複防護照常生效：
   內容與前一個資料日逐列相同的那一天不寫。
   - **只有兩支 API 都明講「查無資料」的日子可以跳過**（臨時休市、交易日曆還沒補），後面的照補。
   - **其他補不到的情況一律停在那一天**（連不上、被擋、只有一支說查無資料、基準日對不上、寫入層不收），
     它和後面的日子都留到下一次，從那一天接著補。先寫了後面的，下一次就從更晚的日期補起：那一天再也不會補，停更檢查只看最新日期、也不會響；
     重複防護還會少了前一天可以比對，來源靜默回前一天的內容時就擋不住。
   - 有跳過或留到下一次的日子時結束碼是 1。同一天一直補不到，00400A 會停在前一天，落後 3 個交易日時每日班次變紅，
     原因看開發機的紀錄。
5. 用 `scripts/pinned_reports.py` 重生這幾天已發布的報表：只有 00400A 換成新資料，其他 ETF 固定在發布當時的資料日期。

- 開發機也開始拿到 403 時：先升級排程用的那個 Python 的 Playwright（`python -m pip install -U playwright`）。
  User-Agent 取 Playwright 自帶的 Desktop Chrome 字串，跟著 Playwright 的版本走（2026-12-16 開發機是 1.57.0、Chrome/143）。
  升級後還是 403，再重做上面的對照。這些條件是對方前端的判斷規則，隨時可能再變。
- 只想看要補哪幾天：在 repo 裡 `python scripts/backfill_cathay.py --dry-run`（會實際連國泰，不寫入）。
- 沒測過的：非雲端的海外 IP、Cloudflare Workers 的出口。

## 兆豐：GitHub runner 被 Akamai 依來源 IP 擋

`www.megafunds.com.tw` 以 CNAME 指到 Akamai（`edgekey.net`）。runner 最後一次成功是 2026-09-20 16:46Z，
09-21 10:27Z 起每次跑到兆豐都在第一個 GET 就拿到 403；這段期間我們的程式、runner 映像檔、套件版本都沒變。
2026-09-26 用臨時分支在 runner 上診斷（run `36238141227`：ubuntu 與 windows 各一，出口都是
Azure AS8075、美國）：

| 測試 | runner | 開發機（台灣 HiNet） |
| --- | --- | --- |
| requests（scraper 標頭／預設 UA） | 403 | 200 |
| curl（runner：OpenSSL 與 Schannel、HTTP/2 與 1.1；開發機：Schannel） | 403 | 200 |
| Playwright 真 Chromium | 403 | 200 |
| 首頁 `/`（requests） | 403 | 200 |
| `robots.txt`（requests） | 403 | 404（兆豐 IIS 自己的 404 頁） |
| 對照：證交所 | 200 | 200 |

403 的內文是 Akamai 的「Access Denied」＋`Reference #18.…`（連到 `errors.edgesuite.net`）；
連 `robots.txt` 都被擋，代表請求在 Akamai 邊緣就被拒、沒到兆豐主機。**換 client 結果不變、換網路結果就變**，
所以是依來源 IP 封鎖，改 UA、補標頭、改用 Playwright 都無效。

- 問題出在 GitHub 這一側：抓取是在 runner 上跑的。Cloudflare Workers 只負責準時觸發 `workflow_dispatch`，
  本身不抓任何投信（它的出口 IP 會不會被兆豐擋沒有測過）。
- 還沒分辨只擋雲端／Azure IP，還是擋所有非台灣 IP；這決定海外代理能不能用，台灣出口 IP 兩種情況都可行。
- 向兆豐詢問時附上 `Reference #`，他們可以用它查到是哪一條規則擋的。
- 正式班次的 log 只有狀態碼；要知道是誰擋的，得在 runner 上印出回應標頭與內文。
  找海外對照點前先確認它的出口 IP（例如打 `ipinfo.io/json`）：這次 agent 的網頁抓取工具實際走開發機的網路，
  一度被誤當成海外對照。

### 現行做法：開發機的排程每天補（2026-11-27 起）

每日班次照樣會試抓兆豐、照樣拿到 403（log 有一行 ERROR，無害）。真正的資料由開發機補；
同一個排程也補國泰 00400A（見上方「國泰：API 被 Akamai 擋」）：

| 項目 | 內容 |
| --- | --- |
| 排程 | Windows 工作排程器 `TWActiveETFCrawler-MegaBackfill`，每天 19:10 與 22:10（台北時間；主班次 18:25 跑完之後。錯過會在下次能跑時補跑；要登入著才會跑） |
| 跑什麼 | `scripts/local_megafunds_job.ps1`：等每日班次結束 → 專用 clone 同步到 `origin/main` → 封存（`scripts/archive_holdings.py prune`；失敗不擋回補，只讓結束碼變 1） → `scripts/backfill_megafunds.py` → `scripts/backfill_cathay.py` → 有變更就 commit、push 到 `main`（被拒就重新同步重做，最多三次） → UTC 13:00 以後（台北 21:00 以後，也就是 22:10 那一次）觸發當晚的後備班次（用 `gh` 對 `daily-scraper.yml` 送 `workflow_dispatch`，帶 `mode=backup`；一個 UTC 日最多一次）。兩支回補各補各的：其中一支回報失敗時，另一支補到的照樣 commit、push，結束碼是 1；任何一支中途當掉（沒有寫出結果檔）時，這一次整個不 commit，下一次排程重新同步後重做。commit 標題是「data: 本機回補兆豐 00996A <日期>、國泰 00400A <日期>」，只列有補到資料的來源 |
| 補哪幾天 | DB 裡 00996A 最後一個資料日期之後，到兆豐頁面最新基準日為止的每個交易日（規則見下方「兆豐的回補規則」）；00400A 同樣從 DB 最後一個資料日期補到國泰已發布的最新基準日（規則見「國泰：API 被 Akamai 擋」）。開發機關機幾天，下次開機會一次補齊（兩檔各自上限 40 個交易日） |
| 報表 | 用 `scripts/pinned_reports.py` 重生這幾天已發布的報表：只有補到的那一檔（00996A、00400A）換成新資料，其他 ETF 固定在發布當時的資料日期 |
| 本機封存 | `%LOCALAPPDATA%\TWActiveETFCrawler\archive\etf_holdings_archive.db` 存持股的完整歷史；repo 資料庫超過保留範圍時由封存那一步清理。不在 `megafill` 資料夾裡，移除排程不會刪到它。規則、重生較早報表與換電腦見 `.ai/guides/data-archive.md` |
| 專用 clone | `%LOCALAPPDATA%\TWActiveETFCrawler\megafill\repo`（淺層 clone，帶標記檔 `.megafill-clone`；job 只在有標記檔的目錄裡動作，因為它會 `git reset --hard`）。**不要在那裡開發** |
| 紀錄 | `%LOCALAPPDATA%\TWActiveETFCrawler\megafill\logs\megafill-YYYY-MM.log`；`Get-ScheduledTaskInfo -TaskName TWActiveETFCrawler-MegaBackfill` 看上次結果 |
| 建立／重建 | 在開發用的 repo 跑 `pwsh -File scripts/setup_local_megafunds_job.ps1`（重複執行是安全的；憑證用這台電腦既有的 git 與 gh 登入狀態） |
| 手動補 | `pwsh -File "$env:LOCALAPPDATA\TWActiveETFCrawler\megafill\repo\scripts\local_megafunds_job.ps1"`（台北 21:00 以後手動跑也會觸發一次後備班次，同一個 UTC 日已經觸發過就不會；不想觸發就加 `-NoDispatch`）；只想看要補哪幾天：在 repo 裡 `python scripts/backfill_megafunds.py --dry-run`、`python scripts/backfill_cathay.py --dry-run`。**這兩檔不要用 `main.py`（`--megafunds`、`--cathay`、`--all`）補**：它只寫最新的一天，寫了之後，中間還沒補到的日子就再也不會補，停更警報也會解除 |
| 移除 | `Unregister-ScheduledTask -TaskName TWActiveETFCrawler-MegaBackfill -Confirm:$false`，再刪掉 `megafill` 資料夾 |

- 主班次發布的當日報表會先把 00996A 與 00400A 列在「今日沒有新資料」，排程補完、重生報表後消失（約 45 分鐘）。
- 警報：每日班次最後一步的停更檢查不忽略 00996A 與 00400A。平常它們在那裡是落後 1 個交易日；開發機連續 3 個
  交易日沒補到，班次就變紅、GitHub 寄信。開發機要長時間關機時，把 repo 變數 `STALE_IGNORE` 設成 `00996A,00400A`
  （逗號分隔）。
- 開發機與 runner 同時 push 會撞：DB 是 binary，後 push 的那一邊會被拒。job 會先等每日班次結束再動手，
  被拒就重新同步、整個重做；runner 那一邊被拒則是那個班次失敗（後備班次會再跑）。
- 觸發後備班次：每日班次有來源沒抓到時，要靠當晚的後備班次再抓一次。GitHub 的 `schedule` 常常晚十幾個小時
  才產生事件（2026-12 的延遲中位數 15 小時），當晚等於沒有後備，所以由這個排程在 22:10 那一次補完之後送
  （`mode=backup`）。這一次有沒有補到資料、回補有沒有失敗都觸發；要不要重抓由工作流程的守衛決定（時段、
  交易日與寫入進度，見 `date-alignment.md`「CI 早退守衛與 `created_at` 的契約」）。觸發成功的 UTC 日期記在
  紀錄目錄的 `last-backup-dispatch.txt`；觸發失敗只記在紀錄檔、讓結束碼變 1（當晚不會自動再試，要補就手動
  再跑一次）。**開發機沒開的晚上就沒有後備**：GitHub 的 `schedule` 還留著，但照目前的延遲，多半落在可以起跑的
  時段之外。在模擬環境測這支腳本時加 `-NoDispatch`，或把 `gh` 換成假的：觸發的對象寫死是正式的 repo。
- 換一台電腦：在新電腦 clone repo、確認 `git push` 與 `gh` 能用，跑一次 `setup_local_megafunds_job.ps1`；
  舊電腦照「移除」做。兩台同時跑不會壞資料（後跑的那台會發現沒有要補的），但沒有必要，而且兩台會
  各觸發一次後備班次（「今天觸發過了」記在各自的紀錄目錄）。
- 改了 `local_megafunds_job.ps1` 本身時，合併後第一次排程跑的還是舊版：PowerShell 開跑時就把整支腳本讀完了，
  同步到 `origin/main` 是在裡面才做的（2026-12-16 在暫存的模擬環境實測）。第二次起才是新版；
  回補用的 python 腳本則是同步後當場生效。

### 兆豐的回補規則

頁面對歷史日期的行為（2026-12-17 在開發機實測 19 個適用日）：

- 有清單的適用日：標題是「YYYY/MM/DD 現金 申購買回清單公告」，前面是適用日；「日期＋每基數」是它的前一個開盤日。
  颱風與連假之後的第一份清單，基準日是休市前最後一個開盤日：07/13 那份是 07/09、09/29 那份是 09/24、
  10/27 那份是 10/22。
- 沒有清單的適用日（週末、補假、颱風當天、還沒發布的日子）：照樣回 200、基金也對，但標題沒有日期、股票表只有表頭。
  **空的頁面不等於前一天休市**：颱風前一天的持股，要到颱風之後第一個開盤日的清單才看得到。

`backfill_megafunds.py` 的規則：

1. 抓最新一份，看它標的基準日。抓不到，或不是「不晚於最近一個交易日的交易日」，就什麼都不寫。
2. 補 DB 裡 00996A 最後一個資料日期之後、到那一天為止的每個交易日（上限 40 個交易日）。最新那天用剛抓的。
   交易日以 `src/trading_calendar.py` 為準：日曆把有開盤的日子誤記成休市時，那一天不會列進來，事後也不會提醒（國泰也一樣）。
3. 更早的日子從它的下一個交易日找起；那個適用日沒有清單就再往後一個交易日，最多找到最新的基準日。看找到的第一份清單：
   - 基準日就是那一天：補。
   - 基準日還是前一個已經有持股的日子：那天沒有開盤（臨時休市、交易日曆還沒補）。**只有這種情況可以跳過**，後面的照補。
   - **其他情況一律停在那一天**（連不上、被擋、頁面改版、日期對不上、找不到清單），它和後面的日子都留到下一次，從那一天
     接著補。理由與國泰相同：先寫了後面的，那一天就再也不會補，停更檢查也不會響。
4. 有跳過或留到下一次的日子時結束碼是 1。同一天一直補不到，00996A 會停在前一天，落後 3 個交易日時每日班次變紅，
   原因看開發機的紀錄，要手動再跑一次看上表「手動補」。
5. 跳過的日子確定是臨時休市，就把它補進交易日曆，並重生日曆補好之前發布的日報，做法見 `date-alignment.md`
   「請求日期與報表日期都要落在交易日」。

## 中信：舊網域的頁面沒有資料

中信有兩個網域：`www.ctbcinvestments.com`（IIS 直出）與 `www.ctbcinvestments.com.tw`（前面掛 Incapsula）。
前端不論從哪個網域載入，都呼叫 `.com.tw` 的 API；所以從 `.com` 開頁面是跨網域請求，瀏覽器先送預檢（OPTIONS），
Incapsula 對預檢回 302，瀏覽器依規範擋下（console：`Redirect is not allowed for a preflight request`），
頁面永遠停在「資料讀取中...」、沒有「下載EXCEL」按鈕。scraper 原本開 `.com`，2026-11-04 ~ 11-26 每個班次都是
`Download button not found`；開發機一樣重現，與 runner 的 IP 無關。

- 2026-11-27 在 runner 上診斷（run `45921910996`，出口 Azure AS8075）：原 scraper 只把網域換成 `.com.tw`，
  00995A／00406A 各抓到 56／55 檔（資料日期 11-26）；同一次執行裡 `.com` 的頁面仍然沒有按鈕。
- 頁面自己用的 API 不需要瀏覽器，兩個網域從 runner 與開發機都通：先 `POST /API/home/AuthToken?token=www.ctbcinvestments.com`
  取 token，再 `POST /API/etf/ETFHoldingWeight?token=<token>`，body 為 `{token, FID, StartDate}`。
  `FID` 是 `E0036`（00995A）／`E0038`（00406A），可用 `ETFDetail`（body 帶 `CNO`，即持股頁網址裡的數字）查到；
  `StartDate` 必填（ISO 時間，不填會回 SQL 錯誤），`FundAssets[0].資料日期` 是持股日，
  股票在 `FundAssetsDetail` 裡 `Code == "STOCK"` 那一組。內容與下載的 Excel 逐筆相同（11-26 兩檔實測）。
  **回補歷史用這支 API**：scraper 的 Excel 路徑只拿得到最新一份。

## 寫新 scraper 的踩雷筆記

- 投信網站幾乎都是 Angular／AEM SPA，HTML 沒持股資料；要嘛找 XHR JSON API、要嘛找下載 xlsx。
- 摩根 PCF 沒帶 `Referer` 會被 Akamai 擋 403。
- 國泰把 API 全暴露在 `cwapi.cathaysite.com.tw/api/ETF/*`，可從 `main.<hash>.js` 中 grep `"api/ETF/`。
- 聯博（AllianceBernstein，`abfunds_scraper.py`）與安聯（Allianz，`allianz_scraper.py`）是不同公司，別搞混。
- ASP.NET WebForms 的 postback（兆豐）**只能回送頁面上實際存在的 hidden 欄位**。
  多送 `__EVENTTARGET`／`__EVENTARGUMENT`（該頁沒有這兩個）會讓請求被丟回首頁，
  拿到一個沒有持股表、卻是 HTTP 200 的頁面。切換基金後要驗證頁面標題的股票代號
  真的是目標 ETF，否則會把別檔的持股寫進這一檔。
- 手機版重複表格（永豐）：同一份持股會同時以桌機版一大表與手機版每檔一小表輸出，
  盲抓 `find_all('table')` 會重複計算。用「第一列前兩格是不是真表頭」來區分。
- 海外成分股（00988A）：來源代號是 Bloomberg「代號 市場」（`SNDK US`、`6981 JP`）。
  篩選持股列時不能用「4 位數字」當判準（會整批丟掉海外持股），也不能把市場後綴去掉
  （5 檔日／港股的數字部分就是真實台股代號）。用 `src/stock_markets.py` 的 `market_of()`。
- 列篩選的現況（2026-12-04）：15 支 scraper 裡有 12 支以 `market_of()` 判定代號欄。例外三家：
  野村與國泰的 API 回的是只含股票的清單，不篩代號（野村整份照收、國泰只跳過空代號）；富邦見本項最後。
  `market_of()` 收 4～6 碼數字加至多一個尾碼字母，所以非 4 位數的台股代號（`00631L`、`2881A`、`910322`）不會被丟掉；
  反過來，代號欄若出現契約月份（`202612`）這類純數字也會被當成股票。中信 Excel 的期貨、選擇權段
  接在股票段後面，這兩段在「股票代碼」那一欄目前是 `TX` 與 `C`，會被排除；版面變動時要回頭確認。
  台新的代號若帶 Bloomberg 的台灣後綴「 TT」會去掉，其他市場後綴照抄保留。
  富邦仍是「代號以數字開頭」的條件：不會丟掉非 4 位數的台股代號，但字母開頭的海外代號會被跳過，
  富邦若新增含海外持股的 ETF 要先改。
