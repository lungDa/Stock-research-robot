# 股海燈塔（Stock Research Robot）

台股／美股研究助理。FastAPI 後端跑在 Render，GitHub Actions 負責排程續補與盤後掃描，兩者直接共用同一個 PostgreSQL；Streamlit 網站經由 Render API 讀寫。使用者透過 LINE 官方帳號查詢與收推播；擁有者另可用 LINE 下單卡片，由 GitHub Actions 上的執行器送到元大 SPARK。

## 系統架構

```mermaid
flowchart TB
    U(["使用者"]):::user

    subgraph Front["前端"]
        direction LR
        LINE["LINE 官方帳號"]
        WEB["Streamlit 網站"]
    end

    API["Render：FastAPI 後端<br/>Webhook、查詢、管理"]:::svc
    DB[("PostgreSQL<br/>共用 DATABASE_URL")]:::db

    subgraph GHA["GitHub Actions 排程"]
        direction LR
        SCAN["盤後掃描<br/>LINE 摘要"]
        FILL["資料續補<br/>財務、股利、MOPS 彙總"]
        TOP["排名推播<br/>Top 10、四模式"]
        LIVE["元大 SPARK<br/>行情、分鐘線、下單執行器"]
    end

    SRC[["外部資料來源<br/>MOPS、TWSE、TPEx、FinMind、SEC"]]:::ext

    U --> Front
    LINE -- Webhook --> API
    WEB -- API_BASE_URL --> API
    API <--> DB
    DB <--> GHA
    API -. 啟動下單執行器 .-> LIVE
    GHA --> SRC
    LIVE <--> YT[["元大證券 SPARK API"]]:::ext
    GHA -. 推播 .-> LINE

    classDef user fill:#fff4d6,stroke:#d9a400
    classDef svc fill:#e6f4ff,stroke:#1f78c8
    classDef db fill:#eafbea,stroke:#2e8b57
    classDef ext fill:#f3f0ff,stroke:#6a5acd
```

## LINE 回覆流程

LINE 平台只等 Webhook 2 秒。後端只把事件存進資料庫就回 200，指令與查詢移到背景處理後再回覆。冷啟動仍可能超過 2 秒；入庫失敗回 503，LINE Developers 有開 Webhook 重送時才會重送。

```mermaid
sequenceDiagram
    autonumber
    participant L as LINE 平台
    participant A as FastAPI
    participant D as PostgreSQL
    participant W as 背景回覆

    L->>A: Webhook 事件
    A->>A: 驗證簽名
    A->>D: 寫入 line:queue:事件ID（單一交易）
    A-->>L: 入庫成功後回 HTTP 200
    A->>W: 交給背景處理
    W->>D: 執行指令、讀寫資料
    W->>L: reply token 回覆
    W->>D: 刪除佇列（比對版本）
    Note over A,D: 重送的事件不重複執行<br/>重啟時與其後 60 秒補回覆，收件超過 50 秒就丟棄
```

Render 免費實例閒置 15 分鐘會休眠，GitHub 排程又常被延遲。目前只靠 GitHub 排程喚醒，沒有外部喚醒服務，所以休眠後的第一則訊息可能收不到回覆，稍後再傳一次即可。補強做法見 [LINE 回覆可用性](docs/LINE_AVAILABILITY.md)。

## LINE 常用指令

| 類別 | 指令 |
| --- | --- |
| 查詢 | `2330`、`財報 2330`、`重大訊息 2330`、`內部人 2330`、`存股選股`、`波段選股` |
| 追蹤 | `追蹤2330`、`取消追蹤2330`、`我的清單`、`我的分級`、`今日重點` |
| 通知 | `通知設定`、`通知開啟`、`通知關閉`、`排名通知開啟`、`排名通知關閉` |
| 狀態 | `資料狀態`：掃描更新時間與行情日；已綁定者另列出自己追蹤股票的日線、分鐘線缺口 |
| 下單（限擁有者） | `下單`、`查單`、`取消 編號`、`績效`、`交易狀態`、`停止下單`、`恢復下單`、`恢復買進` |

傳「功能選單」可看一般功能的按鈕。股價提醒可先儲存條件，但即時行情尚未接通，目前不會推播。下單類指令不在選單上，非擁有者傳送只會收到「目前沒有開放下單」。

## 排名推播

排名通知預定在交易日 11:30（前一交易日收盤）與 19:30（當日收盤）送出，內容是個人 Top 10 與四模式排行，兩者分開訂閱：Top 10 用 LINE 指令「排名通知開啟」，四模式在網站開啟。

- **提前計算**：`ranking-wake` 在時段前 12 分鐘啟動 `recommendations.yml`，先算好 Top 10，等到整點才送，再算並送四模式。沒送完會重試，同一則訊息沿用固定的重送鍵，降低重複發送。
- **補觸發**：同一支程式在交易日 13:50～14:30 補啟動分鐘行情、18:20～19:05 補啟動 Daily。分鐘行情自 13:45、Daily 自 18:00 起已有執行紀錄（取消的不算，分鐘行情另排除略過的），或 GitHub 查詢失敗而無法確認時，就不啟動；失敗的執行也算跑過，不會重跑。等待期間不碰資料庫，讓 Neon 可以休眠。
- **限制**：`ranking-wake` 本身仍要靠 GitHub 較早的排程叫醒，準點效果還在驗收中，不保證準時。

四模式只排個人追蹤的台股，權重為暫定值：綜合（基本面 50%／技術面 50%）、長期（85%／15%）、波段（40%／60%）、當沖（10%／90%）。當沖的技術分數來自元大 1 分 K，須與官方收盤價核對通過才列入。

所有排行僅供研究。文件中的當沖突破策略歷史回放，扣除手續費與稅後多為虧損，見 [Day Trader 整合與驗收](docs/DAY_TRADER_INTEGRATION.md)。

## LINE 下單（元大 SPARK）

程式預設只儲存條件、不送單。Render 的 `TRADE_LIVE_ORDERS` 與 GitHub 的 `YUANTA_SPARK_ALLOW_PROD_ORDERS` 都設為 `true`，且簽章金鑰、額度等設定齊全時，才會送出真實委託。

兩個開關管的事不同：`TRADE_LIVE_ORDERS` 只決定新卡片會不會存成正式委託，**關掉它不會停止既有委託續掛**。要停止後續買賣請傳「停止下單」。

1. 擁有者在 LINE 傳「下單」開啟卡片，填股票、股數、買價、賣價，輸入下單 PIN 確認。後端簽章後存入資料庫。
2. `trade-wake` 等到交易日 08:40 啟動 `spark-live`，由執行器登入元大。
3. 09:00～13:20 送出限價買單，沒買滿就每個交易日續掛，直到買滿或取消。買入價低於跌停也可以先下單：不在當日漲跌停內的日子不送單並用 LINE 通知，進入範圍才掛。買到的股數從下一個交易日起掛賣，同樣每日續掛到賣完或取消。
4. 13:40 起用元大回報對帳結算；14:15 仍對不上就凍結該筆並用 LINE 通知，不自行猜測。

| 保護 | 行為 |
| --- | --- |
| 買單額度 | 四個 `SPARK_MAX_*` 上限缺一或格式錯誤就不送新買單 |
| 賣單額度 | 預設以該筆買進後尚未賣出的股數為限；也可用 `SPARK_MAX_SELL_*` 另設，四個要一起設 |
| 進場風控 | 已實現損益從高點回落達 1 萬元，或連續 3 個虧損日，就擋下新買單，直到傳「恢復買進」。帳本異常、讀不到或先前交易日有未結算的委託也會擋，須先排除原因；已凍結的委託只計數，不會因此擋下其他買單。這項風控不擋賣單、撤單與對帳 |
| 避免重複買進 | 沒買滿的委託隔天續掛前，先核對元大持股明細裡那天買進的股數。比系統紀錄多就停止續掛並通知；讀不到或對不上就當天先不掛。賣單與撤單照常 |
| 總持倉上限 | 系統持有股票的成本，加上還可能成交的買單與這筆新買單，超過 100,000 元就先不掛新買單；賣出後有空間會自動再掛。不擋賣單與撤單。已停掉的舊單也計入，要由使用者在 LINE 傳「釋放 編號」並再次確認才釋放，系統不會依庫存自動釋放。這是投入成本上限，不保證虧損金額 |
| 停止下單 | 擋下之後的新買單與賣單，不擋撤單。已在元大的委託不會自動刪除，回覆會列出今天還可能成交的委託和各自的取消編號 |
| 取消 | 執行器在 09:00～13:25 前向元大撤單，且 `YUANTA_SPARK_ALLOW_PROD_ORDERS` 須為 `true`。收到取消指令不等於已撤單，以完成通知或元大 App 為準。沒送出、結果不明或中斷的撤單會再試（每次執行最多 3 次），被元大拒絕就不重試；下單程式沒在執行或已過 13:25 時，回覆會直接請你到 App 刪單 |
| 憑證到期 | `spark-live` 登入時記下憑證到期日，`ledger-check` 在剩 30、14、7、3、1 天與到期後用 LINE 提醒 |
| 帳本防竄改 | 每筆紀錄都有簽章，被改動或缺少就停止自動下單並通知；`ledger-check` 每天再驗一次 |

「績效」只計入系統送出且已結算的委託，手續費與稅以標準費率估算，不含在元大 App 自行交易的部分。執行器主程式是 `app/trading/live_executor.py`；計算、回報比對、對帳與結算分別在 `live_calculations`、`live_matching`、`live_reconciliation`、`live_settlement`。

## 資料續補流程

```mermaid
flowchart LR
    subgraph Bulk["全市場彙總（一次一整年）"]
        B1["t163sb04 綜合損益表<br/>EPS、營收"]
        B2["t51sb02 財務分析<br/>ROE、年度綁定"]
        B3["t05st09sub 股利分派<br/>已決議現金股利"]
        B4["XBRL 年度壓縮檔<br/>自由現金流"]
        B5["交易所年底收盤價<br/>年度殖利率"]
    end

    subgraph Per["逐檔續補（有額度上限）"]
        P1["MOPSFIN 財務"]
        P2["FinMind 財報、股利"]
        P3["TWSE／TPEx EPS、配息"]
    end

    SNAP[("已驗證快照<br/>mops_bulk:snap:*")]
    DOC[("年度財務資料<br/>financial:official:&lt;代號&gt; 等")]
    COV["六因子覆蓋率診斷<br/>每日最多記一筆"]

    B1 & B2 & B3 & B4 & B5 --> SNAP
    SNAP -- "不覆蓋其他來源，持有 annual:worker 租約" --> DOC
    P1 & P2 & P3 --> DOC
    DOC --> COV
```

MOPS 彙總報表會補空欄、修訂或撤回自己寫過的值，不動其他來源的數值；正式寫入前須有 48 小時內驗證過的上市櫃普通股母體。版面不符、家數少於 200 或股利頁家數不到上次的 80% 就拒收，保留舊快照。逐檔續補由 `jobs/backfill_loop.py` 在單次觸發內重複跑有界批次，遇到忙碌、冷卻、額度用完或零進展就停。

## 排程（台北時間）

| 工作流程 | 時間 | 內容 |
| --- | --- | --- |
| LINE ranking wake-up | 週一至五 08:41～10:41 每小時；14:41、16:41、18:41 | 等到時段前啟動排名推播，並補觸發分鐘行情與 Daily；其他 main 排程跑完也會叫醒它 |
| Personal market top 10 | 週一至五 11:30、19:30 | 排名推播與每日追蹤報告（18:17 後）；12:07～23:37 每 30 分鐘補檢查；Daily、Replenish、兩個背景續補、Render 與 Streamlit 檢查的 main 排程跑完後也會觸發；已送出就略過 |
| Daily scan and digest | 週一至五 18:17 | 盤後掃描、續補步驟、LINE 每日摘要；18:20 有補觸發 |
| LINE order wake-up | 週一至五 08:05 備援 | 平時由下單卡片或前一次執行器啟動，等到 08:40 再開 `spark-live` |
| Yuanta SPARK live quotes | 由上一項或下單卡片啟動 | 盤中報價與下單執行器 |
| Yuanta SPARK intraday bars | 週一至五 13:50、14:20、15:20、17:20、18:50 | 當日 1 分 K，資料齊全就不登入；13:50 有補觸發，部分 main 排程跑完後也會檢查 |
| Live order ledger check | 每天 20:10 | 下單紀錄簽章檢查與風控狀態 |
| Material news and insider filings | 每小時 :07、:37 | 單次執行約 5 小時、每 15 分鐘查一次重大訊息與內部人申報，結束後自行接力 |
| Replenish data | 每天 06:11、12:11、18:11、23:11 | 獨立續補與清理過期資料 |
| MOPS all-market annual backfill | 每天 06:50、14:50、22:50 | 全市場彙總續補，每輪預設最多請求 16 份 |
| MOPS quarterly income summaries | 每天 07:20、21:20 | 最近 13 季損益彙總，供「財報」指令使用 |
| V2.6 財務背景續補 | 每小時 :03、:33 | 財務、現金股利、年度資料；迴圈預算 10 分鐘。若 24 小時內已驗證的全母體覆蓋率達 95%，台北 00:00～07:59 該次略過 |
| V2.6.4 已發股利續補 | 每小時 :15、:45 | 全市場已發股利；迴圈預算 7 分鐘。游標跨次延續，名單變動從下一檔接續 |
| Render 健康檢查 | 目標每 10 分鐘 | 只打 `/health`，遇到 429、502、503、504、逾時或連線錯誤，在 150 秒內重試 |
| Streamlit 檢查 | 每 4 小時 | 網站與後端可用性 |
| 防禦策略 | 歷史每 2 小時 :43；風險每小時 :25 | 風險檢查需開 `DEFENSIVE_RISK_ENABLED` |

GitHub 高頻排程常被延遲或丟棄，所以每次觸發都盡量多跑幾批補償。Daily、Replenish、兩個背景續補與手動的年度、股利工作共用 `lighthouse-scan` 群組並設 `queue: max`，依序執行不互相擠掉；MOPS 彙總用獨立群組。

### 分支與正式密鑰

正式資料庫 `DATABASE_URL` 與 LINE 推播權杖只在 `main` 提供，分支上手動執行一律拿不到（分支 run 會直接停止，不會退回 SQLite）。資料類修正要合併後在 `main` 上確認。`FINMIND_TOKEN`、`SEC_USER_AGENT`、`USER_TOKENS_JSON` 沒有這層限制，用到它們的工作在分支上執行也拿得到。下單與元大相關工作只能在 `main` 執行。拿密鑰的 job 第一步會精確比對分支名稱，擋下 `Main` 這類大小寫變體。

## 續補健康燈號

`jobs/refresh_data.py` 把每一步分成三種狀態，來源暫時不可用只發警告。

| 狀態 | 判定 | 結果 |
| --- | --- | --- |
| ok | 成功，或全部任務都因 `feed_cooldown` 略過且沒有失敗 | 綠燈 |
| degraded | 每個失敗都有暫時性原因：逾時、連線、忙碌、403／408／429／5xx、冷卻、額度上限、FinMind 402 或合法空資料；單一步驟逾時一次 | Actions 警告，流程成功 |
| broken | 程式崩潰、格式（contract／json）失敗、未知或缺少錯誤原因、同一步跨兩輪連續逾時 | 紅燈，exit 1 |

Daily 的 13 個續補步驟允許失敗；摘要 job 只依賴掃描 job 成功。

## 必要設定

Render 與 GitHub Actions 必須指向同一個 PostgreSQL `DATABASE_URL`。

| 設定 | 放在哪裡 | 用途 |
| --- | --- | --- |
| `DATABASE_URL` | Render + GitHub Secrets | 共用資料庫 |
| `FINMIND_TOKEN` | Render + GitHub Secrets | 台股財報／股利、指定美股日線；GitHub Secret 不會自動帶到 Render |
| `SEC_USER_AGENT` | Render + GitHub Secrets | SEC 美股財報，須含維護者 Email |
| `LINE_CHANNEL_SECRET` | Render | Webhook 驗簽 |
| `LINE_CHANNEL_ACCESS_TOKEN` | Render + GitHub Secrets | LINE 回覆與推播 |
| `USER_TOKENS_JSON` | Render + GitHub Secrets | 舊版身分對照 `{至少 24 字元隨機金鑰: LINE userId}`，推播對象之一 |
| LINE Login 設定 | Render | 見 [登入設定](docs/LINE_LOGIN_SETUP.md) |
| `API_BASE_URL` | Streamlit Secrets | 指向 Render API，勿用 localhost |
| `ADMIN_LINE_USER_IDS` | Render，選用 | 可看系統狀態的 LINE userId，逗號分隔；未設定則無人有管理權限 |
| `PUBLIC_APP_URL` | Render + GitHub Variables | Streamlit 首頁網址：LINE Login 返回網址、網站檢查、推播連結 |
| `RENDER_HEALTH_URL` | GitHub Variables，選用 | 健康檢查網址，預設 `https://stock-research-robot.onrender.com/health` |

MOPS、TWSE、TPEx 官方來源不需要 token。

### 下單與元大設定

元大帳密與憑證是分鐘行情（當沖排行）和下單都要用的；只用行情時，不需要設定表中的下單開關、PIN、簽章金鑰與額度。帳密與憑證只放 GitHub Environment `YUANTA_SPARK`，步驟見 [元大 SPARK](docs/YUANTA_SPARK_ONBOARDING.md)。

| 設定 | 放在哪裡 | 用途 |
| --- | --- | --- |
| `YUANTA_SPARK_ACCOUNT`、`YUANTA_SPARK_PASSWORD`、`YUANTA_SPARK_PFX_B64`、`YUANTA_SPARK_PFX_PASSWORD` | GitHub Environment Secrets | 元大登入與憑證 |
| `YUANTA_SPARK_ENV` | GitHub Variables，選用 | `PROD`（預設）或 `UAT`；`UAT` 只看行情，不執行下單 |
| `TRADE_OWNER_LINE_ID` | Render + GitHub Repository Secrets | 唯一可下單的 LINE userId；`trade-wake` 不使用 Environment，所以要放 Repository 層級 |
| `TRADE_SIGNING_KEY` | Render + GitHub Environment Secrets | 委託與帳本簽章，至少 32 字元，兩邊必須相同 |
| `LIFF_ID`、`TRADE_PIN_HASH` | Render | 下單卡片與下單 PIN 的雜湊值 |
| `GITHUB_DISPATCH_TOKEN` | Render | 啟動 `spark-live` 與 `trade-wake` |
| `TRADE_LIVE_ORDERS` | Render | `true` 才把新卡片存成待送的真實委託；不影響既有委託 |
| `YUANTA_SPARK_ALLOW_PROD_ORDERS` | GitHub Variables | `true` 才允許執行器送單與撤單 |
| `SPARK_MAX_SHARES_PER_ORDER`、`SPARK_MAX_NOTIONAL_PER_ORDER` | Render + GitHub Variables | 每筆委託的股數、金額上限，買單必填 |
| `SPARK_MAX_ORDERS_PER_DAY`、`SPARK_MAX_NOTIONAL_PER_DAY` | GitHub Variables | 每日買單筆數、金額上限，買單必填 |
| `SPARK_MAX_SELL_SHARES_PER_ORDER`、`SPARK_MAX_SELL_NOTIONAL_PER_ORDER`、`SPARK_MAX_SELL_ORDERS_PER_DAY`、`SPARK_MAX_SELL_NOTIONAL_PER_DAY` | GitHub Variables，選用 | 賣單額度，四個全設或全不設 |
| `TRADE_ENTRY_RISK_ENFORCE` | GitHub Variables，選用 | 未設定即啟用進場風控；只有 `false` 會關閉 |

### 進階選用設定

以下設定都有內建預設值，一般部署不需要設定。

| 設定 | 放在哪裡 | 用途 |
| --- | --- | --- |
| `BACKGROUND_SOURCE_CAPS` | GitHub Actions workflow 的 `env:`，選用 | 背景續補（`jobs.backfill_loop`）的每日來源額度，未設定時自動用 `mopsfin=36,finmind=70`。設定後整串取代預設值，沒列到的來源回到一般上限，想保留其他來源的背景額度就要一併列出；只能調低、不能調高來源上限，格式錯誤的項目會被忽略。目前 workflow 未帶入 repository variable，要用須自行在 workflow 加 `env:` |
| `LINE_QUEUE_STARTUP_WATCH` | Render，選用 | 預設 `1`：啟動後最多輪詢六輪（每輪先等 10 秒），嘗試接手部署切換時舊實例未完成的 LINE 回覆；設 `0` 只停用這段輪詢，啟動當下仍會讀取一批（最多 50 筆）待處理事件並嘗試處理 |
| `ALLOW_LEGACY_TOKEN_LOGIN` | 本機測試，選用 | 設 `1` 且未設定 `LINE_LOGIN_CHANNEL_ID` 時，才允許用 `USER_TOKENS_JSON` 的舊金鑰呼叫 API；正式環境不要設定 |
| `AGENT_MANAGER_ENABLED` | Render，選用 | 設 `1` 才開放管理者用的 `/admin/agents`（影子模式，不執行實際動作）；未設定時回 404 |
| `AGENT_MANAGER_<名稱>` | Render，選用 | 搭配上一項，設 `1` 個別啟用 `SYSTEM_MONITOR`、`DATA_AUDITOR`、`NOTIFICATION`、`RECOVERY`、`RESEARCH`、`RISK` |
| `AGENT_MANAGER_UI_ENABLED` | Streamlit，選用 | 設 `1` 才在網站對管理者顯示 Agent 管理頁 |
| `AGENT_NOTIFICATION_DB_READ` | 通知稽核程式，選用 | 預設停用；設 `1` 允許 `Supervisor` 的通知稽核唯讀查詢資料庫證據。目前沒有正式入口呼叫這條路徑，`/admin/agents` 管理頁的子程序也不會帶入此旗標 |
| `AGENT_NOTIFICATION_GITHUB_READ` | 通知稽核程式，選用 | 預設停用；設 `1` 允許通知稽核唯讀查詢 GitHub 執行紀錄，需同時設 `AGENT_NOTIFICATION_DB_READ=1` 才會生效 |


## 資料涵蓋範圍

| 欄位 | 來源與限制 |
| --- | --- |
| 年度 EPS（上市、上櫃） | MOPS 財務比較 E 點通、TWSE PDF、TPEx 開放資料；MOPS 彙總損益表 Q4 全年累計補缺。TPEx 已能辨識空產業的佔位列 |
| 年度 ROE | 官方全年財務分析、MOPS 彙總財務分析、FinMind 全年淨利／平均權益 |
| 年度營收 | MOPS 彙總損益表 Q4 全年累計 |
| 已決議現金股利 | MOPS 股利分派，只收最終決議（股東會，或符合條件的董事會），期間須覆蓋完整會計年度；配息連續性計算時，同年有實付總額以實付為準 |
| TTM EPS | 明確 12 個月報告值，或以同基準加權股數核算；沒有可信資料留白 |
| TTM ROE | 台股：四個連續單季合併淨利／期初期末權益平均；美股：SEC 年度或年初至今重建；缺值不算 |
| 台股近 365 天已發殖利率 | 有完整發放日、幣別與股價時才算；有拆股／配股風險時留白 |
| FCF、年度殖利率 | FCF 由 MOPS XBRL 年度壓縮檔的營業現金流與資本支出補缺；殖利率用已決議年度股利除以交易所年底未還原收盤價 |
| 分鐘行情 | 元大 SPARK 1 分 K，只抓有開四模式推播者的追蹤股票與當日有委託的股票；成交分鐘太少的另存標明，不列入當沖 |
| 美股已發配息日期 | 目前只有 AAPL |
| ETF 總費用率 | 投信投顧公會「各項費用比率」最近完整年度合計（含交易直接成本），以基金統編對應上市 ETF；年度開始後才成立、期貨信託與上櫃 ETF 留白，不以管理費代替 |

六因子覆蓋率的 95% 目標只計上市後年度（`coverage_ratio_listed_years`）：目前交易所上市年度以前的項目，以及還沒有上市年度資料的觀測，都不列入。全部年度的比例另外保留供對照。這個數字用來觀察進度；夜間略過續補看的是另一份全母體驗證快照。

## 文件

- LINE：[助理指令](docs/LINE_ASSISTANT_README.md)、[登入設定](docs/LINE_LOGIN_SETUP.md)、[回覆可用性與外部喚醒](docs/LINE_AVAILABILITY.md)、[價格提醒](docs/LINE_PRICE_ALERTS.md)
- 資料：[行情有效性與還原價格](docs/PRICE_INTEGRITY.md)、[混合行情來源](docs/HYBRID_MARKET_DATA.md)
- 排名與報表：[四模式排名](docs/FOUR_MODE_RANKING.md)、[雙報表格式](docs/DUAL_REPORT_FORMATS.md)
- Day Trader：[整合與驗收](docs/DAY_TRADER_INTEGRATION.md)、[元大 SPARK](docs/YUANTA_SPARK_ONBOARDING.md)、[交易安全基準](docs/TRADING_SECURITY_BASELINE.md)
- AI：[雙 AI 設定](docs/DUAL_AI_SETUP.md)、[每日額度](docs/AI_DAILY_QUOTA.md)
- 封存（只供追溯）：[版本說明](docs/archive/releases/)、[AI 代理管理各階段](docs/archive/agent-manager/)、[未接入的 AI 規劃](docs/archive/ai-plans/)

## 測試

每次推送與 PR 由 GitHub Actions **Tests** 執行完整 `pytest`。本機：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

本機測試通過不代表 Render 或正式資料庫已更新；正式狀態看 Actions 紀錄與管理者狀態頁。
