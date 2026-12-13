# 股海燈塔（Stock Research Robot）

台股／美股研究助理。FastAPI 後端跑在 Render，GitHub Actions 負責排程續補與盤後掃描，兩者直接共用同一個 PostgreSQL；Streamlit 網站經由 Render API 讀寫。使用者透過 LINE 官方帳號查詢與收推播。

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
        TOP["Top 10 推播"]
    end

    SRC[["外部資料來源<br/>MOPS、TWSE、TPEx、FinMind、SEC"]]:::ext

    U --> Front
    LINE -- Webhook --> API
    WEB -- API_BASE_URL --> API
    API <--> DB
    DB <--> GHA
    GHA --> SRC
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

Render 免費實例閒置 15 分鐘會休眠，GitHub 排程又常被延遲。建議另用 cron-job.org 在台北 07～24 時每 10 分鐘喚醒一次，做法見 [LINE 回覆可用性](docs/LINE_AVAILABILITY.md)。這一步需要你自己建立帳號，目前尚未設定。

## 資料續補流程

```mermaid
flowchart LR
    subgraph Bulk["MOPS 全市場彙總報表（一次一整年、一個市場）"]
        B1["t163sb04 綜合損益表<br/>EPS、營收"]
        B2["t51sb02 財務分析<br/>ROE、年度綁定"]
        B3["t05st09sub 股利分派<br/>已決議現金股利"]
    end

    subgraph Per["逐檔續補（有額度上限）"]
        P1["MOPSFIN 財務"]
        P2["FinMind 財報、股利"]
        P3["TWSE／TPEx EPS、配息"]
    end

    SNAP[("已驗證快照<br/>mops_bulk:snap:*")]
    DOC[("年度財務資料<br/>financial:official:&lt;代號&gt; 等")]
    COV["六因子覆蓋率診斷<br/>每日最多記一筆"]

    B1 & B2 & B3 --> SNAP
    SNAP -- "不覆蓋其他來源，持有 annual:worker 租約" --> DOC
    P1 & P2 & P3 --> DOC
    DOC --> COV
```

MOPS 彙總報表會補空欄、修訂或撤回自己寫過的值，不動其他來源的數值；正式寫入前須有 48 小時內驗證過的上市櫃普通股母體。版面不符、家數少於 200 或股利頁家數不到上次的 80% 就拒收，保留舊快照。逐檔續補由 `jobs/backfill_loop.py` 在單次觸發內重複跑有界批次，遇到忙碌、冷卻、額度用完或零進展就停。

## 排程（台北時間）

| 工作流程 | 時間 | 內容 |
| --- | --- | --- |
| Daily scan and digest | 週一至五 18:17 | 盤後掃描、續補步驟、LINE 每日摘要 |
| Replenish data | 每天 06:11、12:11、18:11、23:11 | 獨立續補與清理過期資料 |
| MOPS all-market annual backfill | 每天 06:50、14:50、22:50 | 彙總報表續補，每輪預設最多請求 16 份 |
| V2.6 財務背景續補 | 每小時 :03、:33 | 財務、現金股利、年度資料；迴圈預算 10 分鐘。若 24 小時內已驗證的全母體覆蓋率達 95%，台北 00:00～07:59 該次略過 |
| V2.6.4 已發股利續補 | 每小時 :15、:45 | 全市場已發股利；迴圈預算 7 分鐘。游標跨次延續，名單變動從下一檔接續 |
| Personal market top 10 | 週一至五 11:30、19:30 | Top 10 推播；12:07～23:37 每 30 分鐘補檢查；Daily、Replenish、兩個背景續補、Render 與 Streamlit 檢查在 main 排程跑完後也會觸發；已送出就略過 |
| Render 健康檢查 | 目標每 10 分鐘 | 只打 `/health`，盡力而為 |
| Streamlit 檢查 | 每 4 小時 | 網站與後端可用性 |
| 防禦策略 | 歷史每 2 小時 :43；風險每小時 :25 | 風險檢查需開 `DEFENSIVE_RISK_ENABLED` |

GitHub 高頻排程常被延遲或丟棄，所以每次觸發都盡量多跑幾批補償。Daily、Replenish、兩個背景續補與手動的年度、股利工作共用 `lighthouse-scan` 群組並設 `queue: max`，依序執行不互相擠掉；MOPS 彙總用獨立群組。

## 續補健康燈號

`jobs/refresh_data.py` 把每一步分成三種狀態，來源暫時不可用只發警告。

| 狀態 | 判定 | 結果 |
| --- | --- | --- |
| ok | 成功，或全部任務都因 `feed_cooldown` 略過且沒有失敗 | 綠燈 |
| degraded | 每個失敗都有暫時性原因：逾時、連線、忙碌、403／408／429／5xx、冷卻、額度上限、FinMind 402 或合法空資料；單一步驟逾時一次 | Actions 警告，流程成功 |
| broken | 程式崩潰、格式（contract／json）失敗、未知或缺少錯誤原因、同一步跨兩輪連續逾時 | 紅燈，exit 1 |

Daily 的 11 個續補步驟允許失敗；摘要 job 只依賴掃描 job 成功。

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
| FCF、年度殖利率 | MOPS 彙總續補未提供（缺資本支出、年底股價），仍靠逐檔來源 |
| 美股已發配息日期 | 目前只有 AAPL |
| ETF 總費用率 | 投信投顧公會「各項費用比率」最近完整年度合計（含交易直接成本），以基金統編對應上市 ETF；年度開始後才成立、期貨信託與上櫃 ETF 留白，不以管理費代替 |

[PR #75](https://github.com/lungDa/Stock-research-robot/pull/75) 的 GitHub Actions 實網 dry run 共涵蓋 1,992 檔；其中 2024 年 EPS 1,986 檔、ROE 1,970、營收 1,947、已決議股利 1,951。依覆蓋率診斷的分母推算，只補這四項時六因子覆蓋率上限約 67.7%（FCF 與殖利率仍缺）；實際提升以合併後的診斷為準。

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
