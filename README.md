# 股海燈塔（Stock Research Robot）

台股／美股研究助理：FastAPI 後端（Render）、Streamlit 網站、GitHub Actions 排程續補與盤後掃描、PostgreSQL 共用資料庫，以及 LINE 官方帳號查詢與推播。

## 文件索引

- LINE：[助理指令](docs/LINE_ASSISTANT_README.md)、[登入設定](docs/LINE_LOGIN_SETUP.md)、[回覆可用性與外部喚醒](docs/LINE_AVAILABILITY.md)、[價格提醒](docs/LINE_PRICE_ALERTS.md)
- 資料：[行情有效性與還原價格](docs/PRICE_INTEGRITY.md)、[混合行情來源](docs/HYBRID_MARKET_DATA.md)
- 排名與報表：[四模式排名](docs/FOUR_MODE_RANKING.md)、[雙報表格式](docs/DUAL_REPORT_FORMATS.md)
- Day Trader：[整合與驗收](docs/DAY_TRADER_INTEGRATION.md)
- 歷次版本說明（已封存，僅供追溯）：[docs/archive/releases](docs/archive/releases/)、[AI 代理管理各階段](docs/archive/agent-manager/)

## 必要設定

Render 與 GitHub Actions 必須指向同一個 PostgreSQL `DATABASE_URL`。

| 設定 | 放置位置 | 用途 |
| --- | --- | --- |
| `DATABASE_URL` | Render Environment + GitHub Secrets | 共用持久資料庫 |
| `FINMIND_TOKEN` | Render Environment + GitHub Secrets | 台股財報／股利與指定美股日線；GitHub Secret 不會自動傳入 Render |
| `SEC_USER_AGENT` | Render Environment + GitHub Secrets | 使用 SEC 美股財報時設定，須包含維護者 Email |
| `API_BASE_URL` | Streamlit Secrets | 指向既有 Render API，勿指向 localhost |
| `ADMIN_LINE_USER_IDS` | Render Environment，選用 | 允許查看系統狀態的 LINE userId，多人以逗號分隔；未設定時無人有管理權限 |
| 既有 LINE Login／Messaging 設定 | 沿用現有環境設定 | 保持原本登入、簽名驗證及通知功能 |

新增的官方年度 EPS／ROE 及原上市 EPS PDF 都不需要 FinMind token；FinMind 財報、股利及指定美股日線仍需對應來源設定。

## 資料來源的實際範圍

| 欄位 | 自動來源／限制 |
| --- | --- |
| 上市年度 EPS | MOPS 財務比較 E 點通第4季累計／全年來源；原 TWSE PDF 與 Q4 快照保留為補充 |
| 上櫃年度 EPS | 新增 MOPS 財務比較 E 點通全年歷史來源；只有來源實際涵蓋的年度才填入 |
| TTM EPS | 明確12個月報告值，或使用者核對獲利與同基準加權股數的計算；沒有可信資料仍留白 |
| 年度 ROE | 新增官方全年財務分析來源，另保留 FinMind 全年淨利／平均權益計算及依據 |
| TTM ROE | 四個連續單季合併總淨利／期初期末合併總權益平均；保留期間、原值與範圍，缺值不計算 |
| 台股近 365 天已發配息率 | 來源有完整發放日期、幣別與可用股價時重算；已知拆股／配股風險時保守留白 |
| 美股已發配息日期 | 目前專用發放日期來源仍只有 AAPL；其他美股明示尚未支援 |
| ETF 年度總費用率 | 尚未接入完整自動核對來源；不以管理費或 Yahoo 未核對欄位冒充 |
| 美股多年年度現金殖利率 | 仍可能缺逐年已發配息／年底價格，不以宣告股利替代 |

加入待補清單不保證來源一定涵蓋所有指標；資料集數不等於欄位完整度。「本批完成」只表示這一批處理已結束。

## 更新頻率與上限

- 網站背景批次：最多兩次外部來源請求；各資料步驟採軟預算；官方資料與年度財報步驟各最多12秒，PDF改為連線8秒／讀取12秒、串流經過30秒時停止，另計解析時間。第一次可能先完成目錄及公司識別快取，再由排程續補數值。
- 查詢下載共用每分鐘 2 批、每日 30 批；同標的 5 分鐘內不重複安排。
- 公開行情更新沿用每分鐘 2 次、每日 20 次限制；有舊資料時限額用完仍顯示舊資料與原因。
- 本系統年度／美股日線下載共用 FinMind 每日 100 次、SEC 每日 60 次；TWSE EPS PDF 每日 12 次、新增官方年度財務來源每日48次。這是本系統上限，不代表供應商帳號的實際可用額度。
- 獨立續補排程：台灣時間 06:11、12:11、18:11、23:11；財務背景續補每小時 :03／:33，股利續補 :15／:45。GitHub 高頻排程實際常被延遲或丟棄，每次觸發會在時間上限內多跑幾批以補償。
- 每次獨立續補另加入最多4次官方年度財務請求，並保留最多 2 個官方基本面端點、2 份 EPS PDF、8 次年度來源請求、2 檔指定美股日線及 1 份已支援配息頁；沒有待處理工作就略過。
- 查詢需求最多保留 100 檔、14 天；官方／年度來源快取與冷卻繼續限制重試頻率。
- 下載時間為軟預算；資料庫、連線及 PDF 解析可能延長實際時間。前景不等待基本面下載，頁面關閉或服務重啟後，由後續排程恢復續補。

## 驗證

每次推送與 PR 由 GitHub Actions **Tests** 工作流程執行完整 pytest。本地測試與模擬不代表正式網站、Render 或正式資料庫已更新；正式狀態請看 Actions 紀錄與管理者狀態頁。
