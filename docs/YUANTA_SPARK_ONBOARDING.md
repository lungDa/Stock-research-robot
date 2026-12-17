# 元大 SPARK API：開通與連線檢查

## 目前狀態（2026-12-12）
- API 權限已核准。官方 SDK 為 .NET 8 元件（`YuantaSparkAPI.dll`），以 pythonnet 從 Python 呼叫。
- 執行位置：GitHub Actions（Ubuntu）批次執行。不在 Render 上跑。
- 已完成：只讀查詢轉接層 `app/providers/yuanta_spark.py`、手動連線檢查 `jobs/spark_probe.py` 與 workflow `Yuanta SPARK probe`。
- 尚未完成：把查詢結果寫入資料庫、盤中訂閱、交易功能。交易功能另案設計，預設關閉。

## 已實測
- 雲端 Ubuntu 24.04 安裝 `aspnetcore-runtime-8.0` 與 pythonnet 3.2.1 後，SDK 可以載入並建立連線物件。pythonnet 的 runtime config 必須同時列出 `Microsoft.NETCore.App` 與 `Microsoft.AspNetCore.App`。
- 用 SDK 的真實 .NET 物件驗證過 K 線、報價表解析與通用轉換。
- Windows 版套件缺少 Linux 原生 gRPC 函式庫（實測載入失敗）；官方 **linux-x64** 版含 `libgrpc_csharp_ext.x64.so`，實測可載入。Actions 使用 linux-x64 版。

## 支援的查詢（`QUERIES`）
| 類別 | 功能 |
|---|---|
| 行情 | K 線（1/5/15/30/60 分、日、週、月）、報價表、標的資訊、當日分時明細、分價量表、已訂閱商品清單 |
| 證券帳務 | 使用者權限、委託成交綜合回報、即時回報、庫存綜合總表、未實現損益明細、已實現損益、交割款、銀行餘額、預繳款項查詢、圈存查詢、條件單查詢 |
| 期貨帳務 | 期貨／國際期貨庫存、權益數、保證金最佳化、複式單庫存（需期貨帳號） |

沒有登錄在 `QUERIES` 的 SDK 方法都會被拒絕，包含下單、改單、刪單、預繳、圈存申請、條件單新增刪除。

## 元大限制（轉接層已遵守）
- GetKLine 每秒 1 次；其他查詢同功能每秒 3 次；預繳查詢 10 秒 1 次；圈存查詢 4 秒 1 次。
- 報價表單次最多 600 檔，標的資訊單次 200 檔。
- K 線：1 分 K 單次 1 天、回溯 20 天；5～60 分 K 單次 5 天、回溯 100 天；日 K 單次 1 年、回溯 10 年；週 K 5 年；月 K 10 年。
- 已登入不可重複登入，登入失敗 4 秒才能再試，每帳號每日登入次數有上限。轉接層一次連線只登入一次，失敗不自動重試；workflow 拒絕「Re-run」。

## 設定步驟（需要帳號持有人操作）
SDK 由 workflow 直接從元大官方網址下載 `YuantaSparkAPI_linux-x64_Python.zip`，並比對 workflow 內固定的 SHA-256（2026-12-16 版本：`55dcf83c…6da73`；只有 macOS 用的 dylib 與 2026-12-12 版不同）。元大更新 SDK 時網址不變、SHA-256 會變，workflow 會停下來，確認新版後再更新 SHA-256。不需要本機電腦。

1. GitHub repo → Settings → Environments 建立 `YUANTA_SPARK`，限定 `main` 分支，建議開啟 Required reviewers。
2. 在該 Environment 新增 secrets：
   - `YUANTA_SPARK_ACCOUNT`：證券帳號（S + 分公司代號 4 碼，可含英文字母如 981R + 帳號 7 碼）
   - `YUANTA_SPARK_PASSWORD`：登入密碼
   - `YUANTA_SPARK_PFX_B64`：憑證 .pfx 檔的 base64 內容
   - `YUANTA_SPARK_PFX_PASSWORD`：憑證密碼
3. 可選 variable `YUANTA_SPARK_ENV`：`PROD`（預設）或 `UAT`。
4. Actions → Yuanta SPARK probe → Run workflow。輸出只有狀態碼與筆數。

## 安全要求
- repo 與 Actions log 是公開的。程式不輸出帳號、姓名、身分證字號、餘額或持股；SDK 的主控台輸出被丟棄，log 資料夾用完即刪。
- 帳號、密碼、憑證只放 GitHub Environment secrets，不提交到 repo（`.gitignore` 已排除 `*.pfx`、SDK 目錄與 SDK log）。
- SDK 解壓前驗證 SHA-256、拒絕路徑穿越與 symlink，解壓後設為唯讀。SDK 要求更新版本時直接中止，由人工下載新版並更新 SHA-256。
- 測試環境需先向營業員申請固定 IP 防火牆；GitHub runner 沒有固定 IP。正式環境 IP 規則待確認。
- K 線成交量單位（股或張）與是否還原除權息尚未和交易所資料比對，所以欄位名稱是 `volume_raw`，比對前不混入現有日線資料。

## 下一步
1. 連線檢查通過後，影子比對 SPARK 日 K 與現有交易所日線（收盤價、成交量單位、日期）。
2. 比對一致後，新增獨立的 `sparkdaily:*` 資料來源補追蹤清單與缺口股票，不覆蓋 FinMind／交易所資料。
3. 交易功能另開 PR：預設關閉、明確開關、先在 UAT 驗證、單筆與每日上限、完整交易紀錄、不由排程自動下單。

## Linux 套件的憑證函式庫檔名

SDK（DLL v2.2026.1203.0）用 `[DllImport("YuantaCGCrypt")]` 載入憑證函式庫，.NET 在 Linux 上會找 `libYuantaCGCrypt.so`。官方 linux-x64 套件只附 `libCGCGCrypt.so`，載入失敗時 Login 讀不到 pfx，直接回 False。`scripts/spark_unpack.py` 解壓後會複製一份 `libYuantaCGCrypt.so`，`load_sdk` 在 Linux 上缺這個檔會回 `sdk_crypto_missing`。元大更新套件時要確認這個問題是否已修正。
