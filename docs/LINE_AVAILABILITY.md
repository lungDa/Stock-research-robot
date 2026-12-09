# LINE 回覆可用性（維持免費方案）

## 2026-12 實測與改善重點

- **GitHub 排程不足以保持喚醒**：2026-12-02～12-08 這支每 10 分鐘的健康檢查實際只觸發 16 次（應有約 1,008 次），Render 一天冷啟動 3～5 次。GitHub 官方說明高負載時排程會延遲或被丟棄。
- **LINE 只等 2 秒**：LINE 平台在 2 秒內沒收到 HTTP 回應就記為 `request_timeout`；reply token 約 1 分鐘內有效。舊版要等指令、回覆、寫入都完成才回應，暖機時實測 0.9～1.9 秒。
- **現在的做法**：Webhook 驗簽後只把事件寫入資料庫（`line:queue:<webhookEventId>`）就回 200，接著在背景執行指令並回覆；同一事件重送不會重複執行追蹤或通知變更。服務重啟時會補回覆仍在 50 秒內的事件，超過就丟棄並清除訊息內容。不做持續輪詢，閒置時不會讓資料庫一直醒著。

## 外部喚醒（建議，需使用者自行建立免費帳號）

GitHub 排程無法保證頻率，建議另用 [cron-job.org](https://cron-job.org/)（免費）定時請求 `/health`：

1. 註冊並登入 cron-job.org，按 **Create cronjob**。
2. URL 填 `https://stock-research-robot.onrender.com/health`（若服務網址不同，以 Render 頁面顯示為準）。
3. 排程選自訂：每 10 分鐘；**時區選 Asia/Taipei，時段只勾 07～23 時**。
4. 通知可設定「連續失敗才通知」，避免單次冷啟動誤報。
5. 不需要任何 Token 或密碼；這個網址只回傳存活狀態，不讀資料庫、不發 LINE。

**為什麼只在 07:00～24:00**：Render 免費方案每個 workspace 每月共用 750 小時，這個 workspace 目前有 3 個免費服務。這個服務全天不睡約用 744 小時，會吃光其他服務的額度；只在 07～24 時保持喚醒約 527 小時，留約 220 小時給其他服務。深夜服務休眠時，第一則訊息仍可能因約 1 分鐘的喚醒而沒有回覆，稍後再傳一次即可；若開啟 LINE 的 Webhook 重送，重送事件會由本機制補回覆且不重複執行。

GitHub 的健康檢查排程保留不動：Top 10 推播把它的完成事件當作備援觸發之一（`recommendations.yml` 只接受上游 `schedule` 事件）。


## 後端健康檢查

`.github/workflows/render-health.yml` 獨立檢查 Render，每小時的第 7、17、27、37、47、57 分排程一次，目標間隔 10 分鐘。
這是 GitHub Actions 的盡力排程，可能延遲、漏跑或因長期無活動而停用，不保證全天可用。
合併至 `main` 後排程才會啟用；修改工作流程或檢查腳本時，也會先在 PR 及合併後各驗證一次。

- 僅使用 Python 標準函式庫，單次請求 `/health`；保留 65 秒 socket timeout，允許免費實例喚醒。
- 驗證 HTTP 200 且 JSON 的 `status` 為 `ok`；喚醒 HTML、錯誤狀態、內容過大或逾時均視為失敗，不用假成功掩蓋問題。
- 記錄回應秒數；不呼叫財報下載、行情查詢、資料庫 readiness 或 LINE 發訊端點。
- 既有每四小時的 Streamlit 網頁檢查保留原排程，兩項工作互不等待，也不每十分鐘啟動瀏覽器。
- 不建立付費服務、不更改 Render 方案、不使用 LINE Token。後端存活不代表 Webhook 設定或 LINE 回覆已驗證。

`RENDER_HEALTH_URL` 是選用的 GitHub repository variable；未設定時沿用既有預設 `https://stock-research-robot.onrender.com/health`。
若更換服務，可在 Settings → Secrets and variables → Actions → Variables 修改此變數；只接受 HTTPS 的 `*.onrender.com/health`，不含查詢字串或帳密。

## 驗證及故障追查

1. 在 Actions 開啟 **Check Render backend every 10 minutes (best effort)**，查看最近實際執行時間與回應秒數；必要時用 Run workflow 手動檢查。
2. 到 LINE 官方帳號傳送「功能選單」。只有實際收到回覆才能驗證完整通路。
3. 若健康檢查成功仍無回覆，查看 LINE Developers Webhook 錯誤統計與 Render Logs 中的 `LINE delivery stage=... category=...`。核對 Webhook URL、啟用狀態與授權；勿將 Token 貼到日誌或對話。
4. `/ready` 可供手動確認資料庫；不要用高頻資料查詢替代單純後端檢查。Webhook 只等事件寫入資料庫就回應；Render Logs 搜尋 `LINE delivery stage=queue` 可看到逾期（expired）或重試用盡（retries_exhausted）的背景回覆。

## 免費額度與限制

Render 免費實例閒置 15 分鐘會休眠；此排程降低閒置機率，無法消除重啟、部署、排程延遲或月額度用完造成的中斷。
Render 每個 workspace 的免費服務共用每月 750 instance hours；持續運行一個服務每月約 720–744 小時，多個服務會共用額度。此變更不升級方案，但會增加實例運行時間，仍須查看既有帳戶額度。

官方說明：

- [Render 免費服務限制](https://render.com/docs/free)
- [GitHub 排程延遲與停用條件](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## Top 10 推播排查（Phase 19）

在 GitHub Actions 的排名步驟或 Render 排程工作紀錄搜尋
`"event": "ranking_delivery_attempt"`。用台北日期、`evening`
時段及 `send` 模式篩選；`source` 區分 GitHub 和 HTTP 排程。
`closed`、`outside_send_window`、`no_subscribers`、`already_sent`
不是 LINE 發送失敗。若只有四模式排名獲受理，Top 10 不會被計成
成功：請查看 `top10_messages_accepted` 與 `four_rank_messages_accepted`。

失敗時，`reason` 區分目標日行情缺漏、工作鎖、LINE 配額不足、
配額查詢失敗、LINE 推播請求失敗、outbox 逾期及未分類例外。
LINE API 受理不代表手機收到或已讀；一次失敗也可能發生在部分
訊息已受理後。紀錄不包含收件人、訊息內容、憑證及原始錯誤本文。
若完全沒有這筆紀錄，先確認排程有啟動及是否被維護保護擋下。

## 配額回應無法核對時不推播（Phase 20）

依 [LINE 官方配額規格](https://developers.line.biz/en/reference/messaging-api/nojs/#get-quota)，
`limited` 才會提供目標上限。程式只在上限與使用量都有效時
計算剩餘量；缺少使用量不再當成已用 0 則。上限已用完時會保留
原本的配額防護，不改排程、收件人、重送或現有保留量。

`type=none` 表示沒有設定本月目標上限，不代表零額度，也不保證
免費或不限成本。這種情況仍不自動推播，並記為
`line_quota_no_target_limit`。回傳格式無效或缺憑證會各自記為
`line_quota_invalid_response` 或 `line_quota_token_missing`。先確認
帳號方案和發送預算，再決定是否調整推播規則。

## 區分 LINE 請求拒絕與送出結果未確認（Phase 21）

Top 10 的失敗紀錄可區分 LINE 拒絕憑證、一般請求拒絕、429
（可能是速率或配額）、未確認的 409、LINE 伺服器錯誤及網路未確認。
不以 429 推斷是哪一種上限，也不把逾時或 5xx 當成一定沒送達。
日誌不含原始回應、訊息內容或重送識別碼。

沿用原本的 outbox、不變訊息和 LINE retry key，不新增或加快
重試。重試收到 409 且附已受理識別碼時，只代表 LINE 先前已受理，
不是已讀或手機送達。參考 [LINE 官方重試指南](https://developers.line.biz/en/docs/messaging-api/retrying-api-request/)。

## 四模式建置失敗不攔截 Top 10（Phase 22）

若四模式報告在讀取／產生排名內容時失敗，不會建立該報告的
outbox；已啟用的 Top 10 照舊走自己的資料、配額與發送檢查。
這次執行以 `four_build_failed` 記錄數量，GitHub 工作仍會標成
未完全成功。下一次按原排程重試時，已受理的 Top 10 不會再次
發送。LINE 配額不足、實際推播失敗及 outbox 失敗仍維持原有
處理，不會因這項隔離而被忽略。

## 排名工作跨過發送時段時停送（Phase 23）

早、晚排名沿用原發送時段；同日補發仍以台北當天午夜為止。
工作若排隊或算到超過時段，建立發送佇列及每一則 LINE 請求
之前都會重新檢查時間，並記錄 `send_window_expired`。
已受理的訊息會保留紀錄，還沒開始的訊息不會跨日補送。此檢查
無法撤回時段結束前已送出的 HTTP 請求，也不改追蹤清單推播。

## HTTP 排程保留最近一次排名診斷（Phase 24）

早、晚排名的既有排程紀錄（`jobs:scheduled_report:<台北日期>:<時段>`）
會保存 `ranking_diagnostic`。可依 `outcome`、`reason`、Top 10
與四模式受理數量區分已受理、部分失敗、超時未啟動、配額不足，
或 LINE 請求未確認。排程起步受阻、尚未進入排名程式時，會留下
`scheduler_preflight_failed`，而不是假裝發送成功。

排名的紀錄只保留狀態、原因和計數，不保存報告本文、收件人、
憑證或供應商原始回應。同日同時段仍以最近一次排程為準，
不是永久歷史。GitHub 備援仍用原本的結構化日誌；追蹤清單和
預備工作不受影響，未新增公開查詢入口。

## 用既有授權查詢排程結果（Phase 25）

管理端可以呼叫 `GET /internal/scheduled-reports/evening/status?day=YYYY-MM-DD`，
附專用的唯讀 Bearer 授權（見 Phase 28）。也支援 `morning`，日期省略時使用
查詢當下的台北日期。這個入口只讀該時段的排程狀態和首次受理紀錄，不執行
工作、不取 LINE 內容、不寫入資料庫，也不透過快取提供結果。

`not_recorded` 只代表沒有該時段的 HTTP 紀錄，不代表沒送；
GitHub 備援可能已處理，需對照該次 GitHub 日誌。找到的紀錄
僅回傳已知狀態、安全計數、原因代碼及可解析的時間。既有資料
若缺少診斷欄位，查詢不會推測結果或回傳舊報告本文。

## 後續補發不蓋過首次受理紀錄（Phase 26）

查詢除了最近一次 HTTP 排程狀態之外，有證據時還會回傳
`first_top10_acceptance`：該日、該時段首次記錄到 Top 10
訊息獲 LINE API 受理的時間，以及該次受理則數。後續重試
即使「已處理」或失敗，也不會覆蓋它。受理不等於送達、已讀，
也不表示整份報告已送完。若執行在寫入前中斷，也可能沒有紀錄。首次受理紀錄由
既有清理工作保留 30 天，不回填舊資料。

## GitHub 與 HTTP 共用首次受理紀錄（Phase 27）

同一台北日期和時段，GitHub Actions 與 HTTP 排程共用一筆首次
寫入的正向證據；`first_top10_acceptance.source` 顯示 `github`
或 `http_scheduler`。只記錄實際發送模式中回報的 Top 10 受理，
不將預覽、只受理四模式或 `already_sent` 補成成功。有部分受理
且工作有回報計數時，記錄該次實際受理則數，不加總後續重跑。

最外層的 `state` 仍只描述最近一次 HTTP 排程，所以可能同時看到
`not_recorded` 和來源為 GitHub 的首次受理。紀錄寫入失敗時只寫
分類警告，不觸發補送、不改發送窗口，也不調整排程驗證設定。
此時間是紀錄寫入時點，不是 LINE 手機到達時間。


## 只啟用查詢，不啟用發送觸發（Phase 28）

`GET /internal/scheduled-reports/{slot}/status` 改用獨立的
`REPORT_STATUS_TOKEN`。這是 Render 後端的機密環境變數，
請設定至少 32 字元的獨立隨機值，勿放進程式、網址或日誌。
配置後，授權查詢端以 `Authorization: Bearer …` 傳送此值。
若已有舊的查詢程式，安裝這版後必須改用新憑證；不再接受發送憑證。

原有 `POST /internal/scheduled-reports/{slot}` 仍只接受
`REPORT_SCHEDULER_TOKEN`。只需查詢的環境可以讓發送憑證保持未設定；
這不影響既有 GitHub Actions 排程。查詢憑證未設定、太短或誤用
同一組發送憑證時，查詢不啟用（HTTP 503）。憑證不符回 HTTP 401。
未開啟查詢不代表未發送，也不需要為了驗證而真的觸發 LINE。


## 在 Windows 終端機查詢早報、晚報（Phase 29）

在 Render 啟用的 `REPORT_STATUS_TOKEN` 可直接用於查詢。
在專案資料夾開啟 PowerShell，用 Python 3.11 以上執行；不用安裝套件：

```powershell
py -3 .\scripts\check_ranking_status.py
py -3 .\scripts\check_ranking_status.py --day 2026-12-04 --slot morning
```

預設查台北當日的早報和晚報；也可選 `--slot evening`。程式會
用不顯示輸入內容的提示讀取唯讀憑證；自動化工具可從安全的執行環境
提供 `REPORT_STATUS_TOKEN`。不要把憑證寫進命令列、聊天或檔案。
指令只向既定的正式站發送 GET，不跟隨轉址、不觸發發送。
首次受理時間換算為台北時間；沒有紀錄不代表未發送。
若任何指定時段查詢失敗，指令回傳非零結束碼，並保留查詢成功的時段。


## 比對首次受理紀錄與預定時間（Phase 30）

查詢指令會把同一台北日期的首次受理紀錄與預定時間比較：早報
11:30、晚報 19:30。例如 12:46:35 記錄到早報受理，會顯示
「相對預定 11:30（台北）：晚 76 分 35 秒」。這是**紀錄時間差**，
含排程等待與執行時間，不是 LINE 或手機單獨的延遲，也不改發送
時段。沒有首次受理紀錄，不計算；紀錄時間落在不同台北日期時，
只顯示原紀錄時間，不把跨日當成精確延遲。


## 部分 Top 10 訊息已受理，但後續失敗（Phase 31）

如果 LINE 已明確受理部分 Top 10 訊息，後續因逾時、配額或其他
錯誤中止，該次排程仍會標為失敗並保留原因；首次受理紀錄則可同時
顯示已確認的則數。只計入本次工作取得的 Top 10 受理證據，不把
之前已完成的訊息、四模式訊息或結果不明的請求計入。後續成功重跑
不覆蓋首次證據；未完成訊息仍遵循原有重試鍵與發送時段。

若程序被強制終止而無法執行錯誤處理，或資料庫無法寫入，仍可能
沒有紀錄；這不等於 LINE 沒有受理或手機已收到。


## 查詢 GitHub 最近一次排名結果（Phase 32）

狀態查詢若有該台北日期及時段的 GitHub 發送模式紀錄，就額外回傳
`github_latest`；唯讀指令也會分開列出 GitHub 結果。原本最外層的
`state` 仍只描述 API 排程，`first_top10_acceptance` 仍可能來自
任何一條路徑。最近一次重跑顯示「先前已處理」或「失敗」，不會
覆蓋首次受理，也不證明手機是否收到。

只保存最近一次有結果的排名執行，含分類、起迄時間與安全計數，
不包含收件人、本文或憑證。預覽不寫入，不回填既有歷史；最近結果
保留 30 天。尚未執行到排名步驟、程序被中斷或儲存失敗，都可能
留下較舊的結果、或沒有欄位；不據此推論漏發。不改發送時段或重送。
