# 股海燈塔（Stock Research Robot）

台股／美股研究助理。FastAPI 後端跑在 Render，Streamlit 網站給人看，GitHub Actions 負責排程續補與盤後掃描，三者共用同一個 PostgreSQL；使用者透過 LINE 官方帳號查詢與收推播。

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

LINE 平台只等 Webhook 2 秒。後端先把事件存進資料庫就回 200，再在背景處理指令並回覆，避免暖機或慢查詢造成 `request_timeout`。

```mermaid
sequenceDiagram
    autonumber
    participant L as LINE 平台
    participant A as FastAPI
    participant D as PostgreSQL
    participant W as 背景回覆

    L->>A: Webhook 事件
    A->>A: 驗證簽名
    A->>D: 寫入 line:queue:<事件 ID>（單一交易）
    A-->>L: HTTP 200（2 秒內）
    A->>W: 交給背景處理
    W->>D: 執行指令、讀寫資料
    W->>L: reply token 回覆
    W->>D: 刪除佇列（比對版本）
    Note over A,D: 重送的事件不重複執行<br/>重啟後補回覆 50 秒內的事件，逾時就丟棄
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
    COV["六因子覆蓋率診斷<br/>每日歷史紀錄"]

    B1 & B2 & B3 --> SNAP
    SNAP -- "只補空欄，持有 annual:worker 租約" --> DOC
    P1 & P2 & P3 --> DOC
    DOC --> COV
```

MOPS 彙總報表只填空欄，不覆蓋其他來源；版面不符、家數過少或股利頁比上次縮水 20% 以上就拒收並保留舊快照。逐檔續補由 `jobs/backfill_loop.py` 在單次觸發內重複跑有界批次，遇到忙碌、冷卻、額度用完或零進展就停。

## 排程（台北時間）

| 工作流程 | 時間 | 內容 |
| --- | --- | --- |
| Daily scan and digest | 週一至五 18:17 | 盤後掃描、續補步驟、LINE 每日摘要 |
| Replenish data | 每天 06:11、12:11、18:11、23:11 | 獨立續補與清理過期資料 |
| MOPS all-market annual backfill | 每天 06:50、14:50、22:50 | 彙總報表續補，每輪最多 16 份 |
| V2.6 財務背景續補 | 每小時 :03、:33 | 財務、現金股利、年度資料，每次最多 10 分鐘 |
| V2.6.4 已發股利續補 | 每小時 :15、:45 | 全市場已發股利，每次最多 7 分鐘；游標跨次延續 |
| Personal market top 10 | 週一至五 11:30、19:30 | Top 10 推播；12:07～23:37 每 30 分鐘補跑，已送出就略過 |
| Render 健康檢查 | 目標每 10 分鐘 | 只打 `/health`，盡力而為 |
| Streamlit 檢查 | 每 4 小時 | 網站與後端可用性 |

GitHub 高頻排程實際觸發率很低（2026-12-02～12-08 健康檢查只跑 16/1,008 次），所以每次觸發都盡量多跑幾批補償。Daily、Replenish 與兩個背景續補共用 `lighthouse-scan` 群組並設 `queue: max`，續補不會擠掉等待中的每日掃描；MOPS 彙總用獨立群組。

## 續補健康燈號

`jobs/refresh_data.py` 把每一步分成三種狀態，只有程式或格式出問題才讓工作流程變紅。

| 狀態 | 判定 | 結果 |
| --- | --- | --- |
| ok | 成功，或所有任務都在冷卻中 | 綠燈 |
| degraded | 每個失敗都有暫時性原因：逾時、連線、403／429／5xx、冷卻、額度上限；單一步驟逾時一次 | 黃燈警告，不中斷 |
| broken | 程式崩潰、格式（contract／json）失敗、無原因的失敗、同一步連續兩次逾時 | 紅燈，exit 1 |

Daily 的續補步驟設 `continue-on-error`，續補失敗不會擋住掃描與 LINE 摘要；掃描本身失敗才不發摘要。

## 必要設定

Render 與 GitHub Actions 必須指向同一個 PostgreSQL `DATABASE_URL`。

| 設定 | 放在哪裡 | 用途 |
| --- | --- | --- |
| `DATABASE_URL` | Render + GitHub Secrets | 共用資料庫 |
| `FINMIND_TOKEN` | Render + GitHub Secrets | 台股財報／股利、指定美股日線；GitHub Secret 不會自動帶到 Render |
| `SEC_USER_AGENT` | Render + GitHub Secrets | SEC 美股財報，須含維護者 Email |
| `LINE_CHANNEL_SECRET` | Render | Webhook 驗簽 |
| `LINE_CHANNEL_ACCESS_TOKEN` | Render + GitHub Secrets | LINE 回覆與推播 |
| `USER_TOKENS_JSON` | Render + GitHub Secrets | `{至少 24 字元的隨機金鑰: LINE userId}`，對應使用者與推播對象 |
| `API_BASE_URL` | Streamlit Secrets | 指向 Render API，勿用 localhost |
| `ADMIN_LINE_USER_IDS` | Render，選用 | 可看系統狀態的 LINE userId，逗號分隔；未設定則無人有管理權限 |
| `RENDER_HEALTH_URL` | GitHub Variables，選用 | 健康檢查網址，預設 `https://stock-research-robot.onrender.com/health` |

MOPS、TWSE、TPEx 官方來源不需要 token。

## 資料涵蓋範圍

| 欄位 | 來源與限制 |
| --- | --- |
| 年度 EPS（上市、上櫃） | MOPS 彙總損益表為主；MOPS 財務比較 E 點通、TWSE PDF、TPEx 開放資料補充 |
| 年度 ROE | MOPS 彙總財務分析；FinMind 全年淨利／平均權益為補充 |
| 年度營收 | MOPS 彙總損益表 Q4 全年累計 |
| 已決議現金股利 | MOPS 股利分派，只收股東會確認或決議的全年資料；同年有實付總額時以實付為準 |
| TTM EPS／ROE | 明確 12 個月報告值，或四個連續單季計算；缺值不算 |
| 台股近 365 天已發殖利率 | 有完整發放日、幣別與股價時才算；有拆股／配股風險時留白 |
| FCF、年底殖利率 | 彙總報表沒有資本支出與年底價，尚未支援 |
| 美股已發配息日期 | 目前只有 AAPL |
| ETF 總費用率 | 尚未接入可核對來源，不以管理費代替 |

2026-12 GitHub Actions 實網 dry run（2024 年，1,992 檔）：EPS 1,986、ROE 1,970、營收 1,947、已決議股利 1,951。補齊 EPS、ROE、營收、股利後，六因子覆蓋率理論上限約 67.7%；實際提升以合併後的覆蓋率診斷為準。

## 文件

- LINE：[助理指令](docs/LINE_ASSISTANT_README.md)、[登入設定](docs/LINE_LOGIN_SETUP.md)、[回覆可用性與外部喚醒](docs/LINE_AVAILABILITY.md)、[價格提醒](docs/LINE_PRICE_ALERTS.md)
- 資料：[行情有效性與還原價格](docs/PRICE_INTEGRITY.md)、[混合行情來源](docs/HYBRID_MARKET_DATA.md)
- 排名與報表：[四模式排名](docs/FOUR_MODE_RANKING.md)、[雙報表格式](docs/DUAL_REPORT_FORMATS.md)
- Day Trader：[整合與驗收](docs/DAY_TRADER_INTEGRATION.md)、[元大 SPARK](docs/YUANTA_SPARK_ONBOARDING.md)、[交易安全基準](docs/TRADING_SECURITY_BASELINE.md)
- AI：[雙 AI 設定](docs/DUAL_AI_SETUP.md)、[每日額度](docs/AI_DAILY_QUOTA.md)、[快取](docs/SMART_AI_CACHE.md)
- 封存（只供追溯）：[版本說明](docs/archive/releases/)、[AI 代理管理各階段](docs/archive/agent-manager/)

## 測試

每次推送與 PR 由 GitHub Actions **Tests** 執行完整 `pytest`。本機：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

本機測試通過不代表 Render 或正式資料庫已更新；正式狀態看 Actions 紀錄與管理者狀態頁。
