# Stock Dog (股狗)

Repo：
- https://github.com/samwang1228/stock_rank_web.git

## 需求

- Python 3.11+（建議）

## 安裝與執行（建議用 venv）

```bash
git clone https://github.com/samwang1228/stock_rank_web.git
cd stock_rank_web

# 建立虛擬環境
python -m venv .venv

# 啟用虛擬環境（macOS/Linux）
source .venv/bin/activate

# Windows PowerShell
# .venv\Scripts\Activate.ps1

python -m pip install -r requirements.txt
python app.py
```

如果你已經有 conda 環境（例如本機的 `stock`）：

```bash
/Users/wangshaocheng/anaconda3/envs/stock/bin/python -m pip install -r requirements.txt
PORT=5001 /Users/wangshaocheng/anaconda3/envs/stock/bin/python app.py
```

## 功能說明：

- Web UI（Flask）：
1. 漲幅排行：提供不同天數台股漲幅排名股票
2. 成值排行：為方便計算本系統採用 `收盤價 x 成交量` 
3. 成交量變化排行排名
4. K 線：畫近 100 個交易日的個股 K 線，支援代號／中文名稱即時自動補全搜尋、技術指標切換（布林通道、MACD、KD、RSI）與法人買賣超副圖，並顯示風險指標、近10日法人買賣超、近10日融資／融券與券資比，以及近61天集保大戶持股變化
5. 接近 MA：列出目前股價接近不同天數均線的股票
6. 形態掃描：掃描創 30／60／90 日新高（或距 60 日高點 3% 內）、均線多頭排列、均線糾結突破、帶量長紅、向上跳空缺口與 20 日相對大盤強弱度（RS）
7. 當月營收排行: 可以根據YoY MoM進行排序顯示
7. 法人買超：提供不同天數台股上市／上櫃法人買超排名
8. 資券排行：提供上市個股近 1／3／7／14／30 日融資／融券增減排行、券資比與當日融資使用率排行
9. 大戶持股（集保股權分散）：提供 400 張／1000 張以上大戶持股比例與週變化排行（保留近 61 天，按導覽列「更新集保」每週累積）
10. 市值排名：提供台股市值排行
11. 策略：可以根據上述多項指標（含漲幅、成交值、量能提升、法人買超／連買、融資增減／券資比、集保大戶增加、市值與大盤狀態）做 AND 交集選股
12. 大盤：提供外資台指期淨空單口數、大盤融資變化、融資維持率、三大法人台股總買賣超
13. 產業(在大盤頁面)：依輪動熱度排序，分數以資料完整產業的7/30日相對動能、上漲參與度、今日成交值/前20日均值百分位加權40/35/25，並保留原始指標；成交熱度不代表資金淨流入
14. 全站排行表格皆支援點擊表頭即時排序（點一下由高到低、點兩下由低到高）
- CLI 腳本：簡單篩選（保留）

## 資料來源：
- TWSE（上市）：每日收盤行情(全部)、三大法人（T86）、融資融券彙總（MI_MARGN）
- TPEx（上櫃）：上櫃股票行情與三大法人
- TWSE OpenAPI：公司基本資料（用於取得已發行股數，計算市值快照）
- TDCC（臺灣集中保管結算所 Open Data）：每週集保戶股權分散表
- yfinance：上櫃股票會有資料缺失的情況此時用 yfinance 補足

## 使用方式

- 啟動後開啟任一頁面，再按導覽列的「更新DB」按鈕開始抓資料/補齊缺漏。
- 市值排名是「低頻更新」的獨立快照：需要另外按導覽列的「更新市值」按鈕。
- 集保大戶持股每週五盤後／週六由集保中心更新：請每週按一次導覽列的「更新集保」累積週資料（自動保留近 61 天）。

更新 DB 的同步規則：
- 週末/休市日（例如國定假日、勞動節）會自動跳過，不會寫入成交易日
- 若 DB 已經有某天行情資料，會直接跳過該日，不會再重打 request

如果 DB 已經壞掉（例如 K 線只剩幾天、或資料明顯缺漏），最簡單的方式是刪掉 DB 後重抓一次：

```bash
rm -f data/stock.db
```

然後重啟服務、再按一次「更新DB」。

## Web（Flask）

啟動：

```bash
python app.py
```

如果 5000 被占用：

```bash
# 查詢
sudo lsof -i -P -n | grep LISTEN
# 使用5001 port啟動
PORT=5001 python app.py
```

打開：
- http://127.0.0.1:5000/gainers
- http://127.0.0.1:5000/turnover
- http://127.0.0.1:5000/kline
- http://127.0.0.1:5000/near-ma
- http://127.0.0.1:5000/signals
- http://127.0.0.1:5000/revenue
- http://127.0.0.1:5000/inst
- http://127.0.0.1:5000/margin
- http://127.0.0.1:5000/tdcc
- http://127.0.0.1:5000/market-cap
- http://127.0.0.1:5000/strategy
- http://127.0.0.1:5000/market

## Screenshots
### 大盤數據
![大盤數據](img/TAIEX.png)
![產業數據](img/industry.png)
![產業個股](img/industry_stock_price.png)
### 漲幅排行

![近 N 交易日漲幅排行](img/Topk.png)

### 成值排行
![成值排行](img/turnover.png)

### 成交量變化
![成交量變化](img/vol-up.png)

### 接近 MA

![今日收盤價接近 MA](img/closeMA.png)

### 技術形態與強弱掃描

![技術形態與強弱掃描](img/scan.png)

### 營收變化排行
![營收](img/revenue.png)

### 更新 DB（進度/Log）

![更新 DB 狀態頁](img/db.png)

### K 線

![K 線（含均線與成交量）](img/image.png)

### 法人買超（上市）

![上市法人買超排行](img/Three_Major.png)

### 融資／融券與融資使用率排行（上市）

![融資／融券增減與融資使用率排行](img/Margin_financing.png)

### 市值排名（上市）

![市值](/img/market-cap.png)

### 策略（AND 交集）

![策略](/img/strategy.png)

資料會存到 `data/stock.db`（SQLite）。啟動後請按導覽列的「更新DB」按鈕，才會進行：
- 自動偵測從今天往回補齊缺漏（抓取間有延遲避免被封）
- 自動刪掉舊資料（保留最近 101 個交易日，支援顯示近 100 根 K 棒與 90 日新高掃描）

大盤頁（`/market`）會保存獨立的大盤歷史資料，不會跟個股同步流程一起刪除舊資料。
- 按「更新大盤資料」時會補齊最近 60 個交易日的加權指數與成交量，並檢查最近 14 個交易日的融資、三大法人等資料；週末與無資料日期會自動略過。表格展開後才透過分頁 API 載入完整歷史，每頁 20 筆。
- 目前大盤頁會使用 TWSE 五分鐘指數資料重建加權指數 OHLC，並使用 TWSE 融資逐檔餘額與同日收盤價計算：融資維持率 = 融資股票市值 / 融資餘額。TWSE 的融資金額欄位單位是「仟元」，頁面換算顯示為億元。
- 三大法人買賣超改採 Yahoo 股市「集中市場三大法人買賣金額」資料，Yahoo 內部欄位為百萬元，頁面顯示為億元；不再把 T86 股數誤當成金額。外資台指期淨空單使用 TAIFEX「臺股期貨」外資未平倉空方口數減多方口數。原 VIXTWN 卡片改為顯示 00631L 與 0050 的融資、融券當日餘額變化，單位為交易單位/張。

市值排名（/market-cap）使用獨立資料表（快照），不會跟著每天同步自動更新：
- 請按導覽列「更新市值」建立/刷新快照
- 市值計算方式：已發行股數 × 最新交易日收盤價（以 DB 最新交易日為準）

策略頁（/strategy）支援多條件做 AND 交集：
- 漲幅：N 天漲幅 Top K
- 成交值：T 天成交值 Top K
- 量能提升：V 天量能提升 Top K
- 法人買超：M 天買超 Top K 或連續買超 C 天（外資 / 投信 / 自營商 / 外資+投信）
- 融資／融券（上市）：近 N 日融資減少（籌碼沉澱）或增加、以及券資比 >= X%
- 集保大戶持股（週資料）：400 張或 1000 張以上大戶近 W 週持股比例增加 >= X%
- 市值：市值 Top L
- 大盤狀態：多頭 / 混合 / 弱勢（需搭配至少一個個股條件）

任一欄位留空代表不採用該條件；若你選了市值條件但尚未建立市值快照，頁面會提示先按「更新市值」。

小提醒：不要同時跑兩個不同 port 的 Flask（例如 5000/5001），不然你可能會看到不同版本的頁面結果。

### 1) 接近 20MA / 60MA

```bash
python stock_screener.py near-ma --date 2026-04-23 --threshold-pct 1.0 --top 50
```

### 2) 近 N 交易日漲幅排行

```bash
python stock_screener.py gainers --date 2026-04-23 --lookback-days 5 --top 50
```

## 快取

Web 同步流程預設採用**記憶體快取（不落盤 `.cache/`）**，抓完資料直接寫入 SQLite，以減少不必要的磁碟寫入。若開發除錯需要保留原始 JSON／HTML 磁碟快取，可設定環境變數 `STOCK_USE_DISK_CACHE=1`。

## 憑證問題（若你用系統 python3）

如果你用 `python3` 遇到 `CERTIFICATE_VERIFY_FAILED`，最簡單的解法是改用 conda 環境的 Python。
在你了解風險的前提下，也可以暫時關閉驗證：

```bash
STOCK_SCREENER_INSECURE=1 python3 stock_screener.py near-ma --date 2026-04-23
```

## 可選環境變數

- `PORT`：Flask 監聽 port（預設 5000）
- `STOCK_DB_PATH`：SQLite 路徑（預設 `data/stock.db`）
- `STOCK_USE_DISK_CACHE=1`：啟用 `.cache/` 原始回應磁碟快取（預設關閉，改用記憶體快取）
- `STOCK_CACHE_DIR`：磁碟快取資料夾（預設 `.cache/`，僅在啟用磁碟快取時寫入）
- `STOCK_FETCH_DELAY`：每日補資料時每個交易日寫入後的延遲秒數（預設 1.2，另含隨機 jitter）
- `STOCK_SCREENER_INSECURE=1`：在你了解風險前提下，暫時關閉 HTTPS 憑證驗證
