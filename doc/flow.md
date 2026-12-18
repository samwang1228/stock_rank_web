# Stock Dog (股狗) 系統架構與資料流程

本文件說明重構後的模組分層、外部資料同步機制，以及核心頁面的執行流程。

---

## 1. 系統整體架構

```mermaid
flowchart TD
    Browser["瀏覽器 (Jinja2 + Plotly.js + 表格點擊排序)"]

    subgraph Entry["應用程式入口"]
        App["app.py (create_app Factory)"]
    end

    subgraph Routes["routes/ (Flask Blueprints)"]
        RMarket["market.py (/, /market)"]
        RStocks["stocks.py (/kline, /watchlist, /api/stocks/search)"]
        RRank["rankings.py (/gainers, /turnover, /vol-up, /inst, /margin, /tdcc, /revenue, /market-cap)"]
        RStrat["strategy.py (/strategy + 9 組 Presets)"]
        RSync["sync.py (/sync, /sync/status, /sync/state)"]
    end

    subgraph Services["services/ 與純計算模組"]
        SChart["chart_service.py (共用 Plotly K 線／副圖)"]
        SMarket["market_service.py (盤勢、廣度、產業輪動、排行)"]
        SSync["sync_service.py (SyncManager 背景執行緒)"]
        Ind["indicators.py (BB / MACD / KD / RSI)"]
        Risk["risk_analysis.py (波動度 / ATR / 最大回撤)"]
    end

    subgraph Data["資料存取與抓取"]
        DB["stock_db.py (SQLite: data/stock.db)"]
        TW["tw_market_data.py (TWSE / TPEx / TDCC + 記憶體快取)"]
        MD["market_data.py (大盤指數 / 融資 / 期貨 / 法人金額)"]
        SD["sync_data.py (近 61 交易日增量同步與 Prune)"]
        OTC["otc_backfill.py (yfinance 上櫃缺漏回補)"]
        Rev["monthly_revenue_exporter.py (月營收 CSV)"]
    end

    Browser --> App
    App --> RMarket & RStocks & RRank & RStrat & RSync

    RMarket --> SMarket & SChart & SSync & DB
    RStocks --> SChart & SMarket & Risk & DB & OTC
    RRank --> SMarket & SChart & DB & TW & Rev
    RStrat --> SMarket & Risk & DB
    RSync --> SSync

    SChart --> Ind
    SSync --> SD & MD
    SD --> TW & OTC & DB
    MD --> TW & DB
```

---

## 2. 資料同步與快取流程

系統共有四個獨立的手動更新入口，皆透過 `tw_market_data.py` 與 `market_data.py` 抓取官方公開資料：

```mermaid
flowchart LR
    subgraph Triggers["更新按鈕（導覽列／大盤頁）"]
        BtnDB["POST /sync (更新DB)"]
        BtnMkt["POST /market/update (更新大盤資料)"]
        BtnTdcc["POST /tdcc/update (更新集保)"]
        BtnCap["POST /market-cap/update (更新市值)"]
    end

    subgraph Cache["快取策略"]
        Mem["記憶體 LRU 快取 (預設, 上限 256 筆)"]
        Disk[".cache/ 磁碟快取 (僅 STOCK_USE_DISK_CACHE=1 啟用)"]
        Guard["非 OK 回應 (stat != OK) 一律不快取"]
    end

    subgraph Sources["外部資料源"]
        TWSE["TWSE (MI_INDEX / T86 / MI_MARGN / OpenAPI)"]
        TPEX["TPEx (上櫃行情 / 三大法人)"]
        TAIFEX["TAIFEX (外資台指期) + Yahoo 股市"]
        TDCC["TDCC Open Data (每週股權分散 CSV)"]
    end

    subgraph SQLite["data/stock.db"]
        TStock["bars / inst_trades / stock_margin (留近 61 交易日)"]
        TMkt["market_overview (永久保留, COALESCE 防覆蓋)"]
        TTdcc["tdcc_holders (留近 61 日曆天)"]
        TCap["market_caps (獨立快照)"]
    end

    BtnDB -->|"背景執行緒"| Cache
    BtnMkt -->|"背景執行緒"| Cache
    Cache --> Guard --> Sources
    BtnTdcc --> TDCC
    BtnCap --> TWSE

    TWSE & TPEX --> TStock
    TWSE & TAIFEX --> TMkt
    TWSE --> TCap
    TDCC --> TTdcc
```

### 同步保護規則
* **不傷 SSD（預設不寫 `.cache/`）**：資料抓回後直接寫入 SQLite，僅在行程內使用記憶體快取（預設不落盤）。
* **當日不鎖死為休市日**：盤中按「更新DB」若當日（`>= today`）尚無資料，僅略過不寫入 `non_trading_days`；過午夜（`d < today`）若仍無資料才標記為已知休市日。
* **資券空回應自動重試**：`stock_margin` 若於已確認交易日抓到 0 筆，維持 `margin_fetch_meta.status = 'pending'`，下次更新自動重試。
* **大盤歷史不覆蓋**：`upsert_market_overview()` 使用 `COALESCE(excluded.col, market_overview.col)`，更新近 60 天指數時不會把舊日的融資、法人或期貨欄位蓋成 `NULL`。

---

## 3. 個股搜尋與 K 線圖繪製流程

```mermaid
sequenceDiagram
    actor User as 使用者
    participant UI as templates/kline.html
    participant API as routes/stocks.py
    participant DB as stock_db.py
    participant Chart as services/chart_service.py

    User->>UI: 輸入代號或中文名稱 (如 "台")
    Note over UI: 150ms Debounce 防抖
    UI->>API: GET /api/stocks/search?q=台
    API->>DB: search_stocks() (精確 > 前綴 > 包含)
    DB-->>API: 最多 15 筆 (code, name)
    API-->>UI: JSON 回傳並更新 datalist

    User->>UI: 送出查詢 / 勾選指標 (bb, inst, macd, kd, rsi)
    UI->>API: GET /kline?code=2330&ind=bb&ind=inst
    API->>DB: resolve_watchlist_code()
    alt 命中多檔
        API-->>UI: 顯示候選名單連結 (保留已選 ind)
    else 命中單一股票
        API->>DB: 讀近 61 筆 bars / inst_trades / 10 筆資券 / 集保
        API->>Chart: build_kline_plot_json()
        Note over Chart: 共用 X 軸、動態計算子圖高度與比例
        Chart-->>API: Plotly JSON
        API-->>UI: 渲染 K 線 + 副圖 + 風險 / 法人 / 資券 / 集保表
    end
```

---

## 4. 策略選股（AND 交集）流程

```mermaid
flowchart TD
    Start["GET /strategy (手動表單或點選 9 組快速查詢卡片)"]
    Parse["解析參數與 market_context (大盤多頭 / 混合 / 弱勢)"]
    Check{"有至少一個個股條件?"}
    Empty["回傳空結果與提示訊息"]

    Intersect["依序套用條件做 code_set AND 交集"]
    C1["1. 漲幅 Top K (bars)"]
    C2["2. 量能提升 Top K / 成交值 Top K (market_service)"]
    C3["3. 法人買超 Top K / 連續買超 C 天 (inst_trades)"]
    C4["4. 融資增減方向 / 券資比 >= X% (stock_margin)"]
    C5["5. 集保 400/1000 張大戶週增 >= X% (tdcc_holders)"]
    C6["6. 市值 Top L (market_caps)"]
    C7["7. 波動／風險條件 (僅對交集後的候選股算 risk_analysis)"]
    C8["8. 大盤狀態濾網 (若不符則清空結果並提示)"]

    Render["回傳排序結果至 strategy.html (支援表頭點擊排序)"]

    Start --> Parse --> Check
    Check -- 否 --> Empty
    Check -- 是 --> Intersect
    Intersect --> C1 --> C2 --> C3 --> C4 --> C5 --> C6 --> C7 --> C8 --> Render
```

---

## 5. SQLite 資料表與保留策略

| 資料表 | 內容說明 | 更新方式 | 保留策略 |
| :--- | :--- | :--- | :--- |
| `bars` | 上市／上櫃每日 OHLCV 行情 | 更新DB | 近 61 個交易日 |
| `inst_trades` | 上市／上櫃每日三大法人買賣超（股） | 更新DB | 近 61 個交易日 |
| `stock_margin` | 上市每日個股融資／融券餘額與限額（張） | 更新DB／更新大盤 | 近 61 個交易日 |
| `tdcc_holders` | 每週集保 400／1000 張以上大戶持股彙總 | 更新集保 | 近 61 日曆天（約 8～9 週） |
| `market_overview` | 大盤指數 OHLCV、融資維持率、法人金額、外資期貨淨空單 | 更新大盤資料 | **永久保留**（不 prune） |
| `market_caps` | 上市個股市值快照 | 更新市值 | 保留歷史快照（不 prune） |
| `watchlist` | 使用者自選股清單 | 自選股頁手動增刪 | 永久保留 |
| `day_meta` / `non_trading_days` / `*_fetch_meta` | 交易日數、休市日與抓取狀態紀錄 | 自動維護 | `day_meta` 隨 61 交易日 prune |
