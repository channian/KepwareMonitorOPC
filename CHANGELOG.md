# 變更紀錄

格式：每個版本一節，新的在上面。版本號與 `deployment.json` 的 `version` 一致。

## 1.0.0（開發中，尚未發佈）

改造成符合部門部署標準（Windows Server＋IIS＋WinSW＋AD／SSO＋PostgreSQL）的第一個版本。

### 新增
- **憑證到期監控**：定期讀取 Kepware 的 OPC UA 伺服器憑證、每個 OPC UA Channel 連到的遠端伺服器憑證、HTTPS 憑證，以及管理員手動登錄的憑證（例如 Trusted Client），在到期前（預設 30、14、7 天）寄通知，已過期每天寄；網頁新增「憑證到期」頁（顏色分級、篩選、手動登錄／上傳憑證檔），Dashboard 有摘要橫幅。可用 Kepware Configuration API（唯讀帳號）自動列出所有 OPC UA Channel；`python cert_watch.py` 可只檢查、不寫資料庫。新增資料表 `certificate_status`（Migration `0002`）。
- `app_config.py`：集中管理環境變數與檔案路徑（`APP_CONFIG_FILE`、`APP_LOG_DIR`、`APP_DATA_DIR`、`MONITOR_SETTINGS_FILE`、`MONITOR_TAGS_FILE` 等）；沒設定時維持原本的開發機位置。
- `.env.example`、`deployment.json`。
- PostgreSQL（部門共用資料庫 `CIM` 內的 Schema `kepware_monitor`）的建置檔案：`migrations/0001_initial.sql` 與 `docs/db/` 的 DBA 腳本、資料字典。
- 使用者手冊與維運手冊（`docs/manual/`）。

### 新增
- **三項閾值告警**（原本設定檔有、程式沒實作）：自適應 Warning 閾值（`kepware_adaptive`）、Channel 異常累積（`kepware_channel`）、Tag 連續讀取失敗（`kepware_tag_error`）；各有獨立主旨，冷卻沿用 `[Monitor] alertResendInterval` 並以派報紀錄為準。

### 新增
- **Kepware Runtime 心跳**：點位清單新增類型 `heartbeat`，讀 Kepware 的 `_System._DateTime`，讀不到、品質不良、時間沒有前進（或與監控主機相差超過 `Threshold` 秒）連續達 `CountNeeded` 輪就寄「[心跳異常]」，恢復寄「[心跳復歸]」（告警類型 `heartbeat`）。抓的是「OPC UA 還連得上、但 Runtime 停止更新」的情況。讀值改為一併保留每個點位的品質（同一個 OPC UA Read 請求，連線流程不變）。

### 新增
- **「Channel 健康」頁**（`/channel-health`，所有已開通的使用者可看）：Server → Channel → Device 的樹，看每台 Kepware 的 OPC 通訊是否正常。正常／異常只看 OPC 通訊；點位依 NodeId 自動分成通訊、單點數據、系統指標三類（點位清單新增選填欄位 `Group` 可強制指定）；狀態依點位清單自己的 Condition／Threshold／CountNeeded；設備的 `_Error` 與 `_SecondsInError` 任一個異常即異常，不一致時另標「指標不一致」；Server 連不上或背景服務資料過期時標為「無法判斷」；通訊可用率（24 小時、7 天，沒有讀值紀錄的時段不列入）與趨勢小圖。判定邏輯在 `channel_health.py`，有完整單元測試。
- Migration `0003_channel_health.sql`：`device_status` 新增 `group_name`、`last_value`、`last_read_at`、`last_read_ok` 四個欄位（只加欄位、不需 DBA 重新授權）；背景服務每輪寫入最後讀值。資料字典已更新。
- **`probe_nodes.py`**：唯讀的 OPC UA 節點探測工具，**單一檔案即可使用**（只需要 Python 3.11 以上與 `asyncua`；`--url` 直接指定位址、`--user` 帳號搭配環境變數 `OPC_PASSWORD` 或執行時詢問，不需要專案其他檔案與 `settings.ini`），連到每台 Server 讀指定節點（預設為標準的服務狀態與 Server 診斷節點：`CurrentTime`、`StartTime`、`State`、各種 Session 計數、逐條 Session 清單），顯示伺服器實際回報的名稱、型別、值與「可否監控」判定；`--browse` 列出 `ServerDiagnosticsSummary` 底下的節點；`--sessions` 列出目前每一條 Session（名稱、應用程式、最近聯絡時間、Read 請求數）；`--session-check` 另開測試連線驗證 Session 數是否 +1 再回到原值；逐條 Session 清單讀不到時會讀診斷開關 `EnabledFlag` 並給判讀線索。已在現場 Kepware 實測：Session 計數可用、逐條清單不可用（手冊 6.10）。用來在把系統層級節點加進監控前，確認 Kepware 真的有給值。

### 修正
- **`tags.csv` 不再限定 UTF-8**：UTF-8（有沒有 BOM 都可以）與 Excel 直接存的 Big5 都能讀，背景服務、網頁讀取與網頁匯入同一套規則（`tags_csv.py`）。以前含 BOM 的檔案（包含網頁自己匯出的）會讓 `Name` 變成空白，Big5 則整份載入失敗。從網頁儲存改為 UTF-8 含 BOM，用 Excel 打開不會亂碼；欄位不足的資料列也不再讓整份清單失敗。
- 改了點位清單後，`Server` 名稱對不上也會在 log 警告（以前只在啟動時檢查）；資料表比程式舊時，log 會直接說要執行 `python db_migrate.py`。
- **網站網址的大小寫**：IIS 比對應用程式路徑不分大小寫，但我們的前綴比對區分大小寫，使用者打 `/Kepware-Monitor/` 會被我們自己回 404。現在大小寫不同時回 308 導向標準寫法（保留路徑與查詢字串；Cookie 的 Path 與頁面連結區分大小寫，所以不在錯誤的大小寫下直接提供頁面）。新增 `tests/test_url_prefix_case.py`。
- **背景服務的啟動檔 `kepware_monitor.py` 改為匯入時不做任何事**（原本匯入就讀設定檔、缺檔就 `SystemExit`、並設定 log）：讀設定與設定 log 移到 `run()`。`deployment.json` 對背景服務宣告 `"selfTest": "load"`（部署助手 `SVC-02` 在乾淨的檢查環境啟動它會因缺資料庫與設備而結束，標準對這類服務的建議做法）。行為不變：設定錯誤立即結束並說明，資料庫或 Kepware 連不上則繼續常駐重試；新增 `tests/test_worker_startup.py`。
- **`db_migrate.py`：用不繼承權限的 migrator 帳號部署時不再 `permission denied for schema kepware_monitor`。** 原本在切成 owner 之前就查版本紀錄表，而部署標準的 migrator 是 `NOINHERIT`、對 Schema 沒有權限。現在連上就先切成 owner（`--dry-run` 也是）。已用部門角色模型（DBA 腳本 01～04）在本機以 migrator 帳號實測：3 支 Migration 全部套用、表歸 owner、服務帳號可讀寫、收緊權限後 `UPDATE`／`DELETE` 被擋；新增回歸測試。
- 新增測試：`requirements.lock` 提交後，標頭的 Python 版本必須等於 `deployment.json`。實測用 3.12 產的 lock 少了 `wait-for2`（`asyncua` 在 3.11 才需要），部署到 3.11 後 OPC UA 連線會 `ModuleNotFoundError`。
- **網站缺 `settings.ini` 或 `DATABASE_URL` 時不再啟動就結束**（降級模式）：部署助手的檢查環境沒有這兩者，原本網站結束碼 3、`/health` 無法回應（HLTH-01）。現在 `/health`、`/version` 正常，`/api/heartbeat` 回報 `error`，登入與資料庫功能回 503，缺什麼寫進 log；登入相關設定有誤仍直接拒絕啟動；沒有設定檔時設定頁不能存檔（409），不會憑空建出一份不完整的設定檔。
- `requirements.txt` 的註解改為純英文：Windows 的 pip 以系統編碼讀檔，中文註解在繁中 Windows（cp950）會 `UnicodeDecodeError`，部署助手或 `pip-compile` 就產不出 `requirements.lock`。套件行完全沒變；新增測試防止再出現非 ASCII 字元。
- `requirements-dev.txt` 補上 `httpx2`：網站測試用的 `TestClient` 需要它，先前沒列，全新建立開發環境時 4 個網站測試檔會在收集階段失敗（與 Python 版本無關）。

### 變更（介面）
- **Dashboard 的狀態改由後端判定**（與 Channel 健康頁同一套）；修正單台 Kepware 時，點位清單的 `Server` 欄與連線名稱不同會被誤判為「無法判斷」的問題。
- 加上網站圖示（內嵌 SVG），瀏覽器不再因找不到 `favicon.ico` 在 Console 出現 404。
- **網站介面依「網頁設計規範」調整**：字型改為隨程式提供的本機檔（`web/static/fonts/`，Inter、JetBrains Mono，授權檔同資料夾），內網不需連外；`style.css` 的設計變數與規範一致，尺寸與顏色改用變數；介面不再用符號當圖示（改 Lucide 線框圖示）；空狀態統一；表格斑馬紋與鍵盤焦點外框；視窗可用 Esc 關閉、焦點留在視窗內並有 `role="dialog"`；Kepware 事件的頁籤改為真正的按鈕；導覽列在 ≤1024px 縮成圖示列、≤640px 變成可開關的抽屜，手機寬度不再橫向溢出。
- **Dashboard 新增灰色「無法判斷」狀態**：設備所屬 Server 連不上、或背景服務資料已過期時，不再把舊結果顯示成正常或異常；數字卡片「SERVERS」更名為「DEVICES」（它數的是設備）。
- 文件用語統一為「派報紀錄」（原手冊寫「告警紀錄」）；`README.md` 移除不存在的「深/淺色模式切換」說明（網站為深色主題）。
- 員工資料表欄位已與實際欄位清單核對，預設對應不變；表內沒有在職／離職欄位，見手冊【待確認 #25】。
- 新增 `tests/test_design_rules.py`：設計變數與規範一致、無外部網址與符號圖示、視窗無障礙屬性、字型檔齊全。
- 靜態檔版本參數：`style.css?v=14`、`app.js?v=7`；更新後請使用者按 Ctrl+Shift+R 強制重新整理。

### 變更
- **排程備份失敗當天可重試**：成功才記為當天已完成；失敗時每個監控週期重試，每天最多 3 次（`[KepwareLog.<名稱>] BackupMaxAttempts`），用完寫 ERROR log。
- **登入改為 AD 帳密與 Windows SSO**（`POST /api/auth/login`、`GET /auth/sso`、`GET /api/auth/me`、`POST /api/auth/logout`）；舊的自建帳號密碼與「修改密碼」已移除。登入成功不等於開通：名單（`person` 表）沒有或已停用的人一律 403。Session 改為簽章 Cookie（只存工號），權限每個請求重算；所有會修改資料的請求要 CSRF 權杖；拒絕一律回 403。開發用 `AUTH_MODE=mock`／`off`；`APP_ENV=production` 只接受 `ad`，且必須設定 `SECRET_KEY`。
- **新增「人員與權限」頁**（取代「帳號管理」）：從員工資料表（`EMPLOYEE_TABLE`，唯讀）選人開通，角色 `viewer`／`admin`，異動必填理由並留不可變的版本紀錄與稽核；新工號須在員工資料表裡；自我保護（不能停用自己、不能移除最後一位管理員）。`AUTH_ADMIN_ACCOUNTS` 是第一位管理員與緊急入口。
- 稽核：登入成功、失敗、未開通、登出與人員異動寫入 `audit_log`。
- **子路徑**：整個網站（頁面連結、靜態檔、API、導向、Cookie 路徑）支援 `URL_PREFIX`（例如 `/kepware-monitor`）；不在前綴下的路徑回 404。登入 Cookie 加上 `SameSite=Lax`，並可用 `SESSION_COOKIE_SECURE=true` 開啟 Secure 旗標。
- **端點**：新增 `/health`、`/version`、`/api/heartbeat`（免登入、只讀）；**移除**舊的公開 `/api/health`。背景服務每輪寫入狀態檔 `worker-status.json`，心跳讀它。
- 看板的即時更新在 SSE 收不到資料時自動改為輪詢。
- **網站與背景服務拆成兩個獨立程序**：背景服務 `kepware_monitor.py`、網站 `web.api:app`，只透過資料庫交接。看板讀背景服務寫進資料庫的即時狀態（背景服務沒在執行時顯示「資料已過期」）；手動備份改為送出請求、由背景服務執行（頁面顯示等待與結果）；排程備份設定改存資料庫（不再用 `backup_schedule.json`）。設定檔不再有 `[WebUI]`。
- **資料庫改用 PostgreSQL**（部門共用庫 `CIM` 的 Schema `kepware_monitor`），舊的 SQLite 與 `[Database]` 設定不再使用，舊資料不搬。`DATABASE_URL` 必填。
- `python db_migrate.py`：套用 `migrations/*.sql`，可重複執行，支援 `MIGRATION_DATABASE_URL`、`DATABASE_OWNER_ROLE`。
- **寄信失敗會重試並記錄**：派報紀錄 `alert_log` 兼作寄信佇列（待寄／已寄出／失敗），重試間隔 `[Mail] RetryIntervalsMinutes`（預設 1,5,15,30,60 分鐘）；告警紀錄頁新增「寄送」欄；日報成功進入佇列才標記已處理。
- **事件時間依 UTC 處理**：有時區標示的依標示，沒有的依 `[KepwareLog.<名稱>] EventTimeZone`（預設 UTC）；資料庫存帶時區的時間點，畫面、日報、排程備份一律用台北時間。
- Kepware 操作紀錄的去重改為含來源 IP；事件與操作紀錄的去重依 Server 區分。

### 修正
- **資料庫連不上時，設備數值與心跳告警照常寄出**：原本先寫歷史、寫入失敗就中斷，告警寄不出去。現在寫入失敗只記 log；連不上時歷史暫停寫入 60 秒再試（這段時間的歷史會缺），避免每個點位都等連線逾時而拖住整輪監控。
- **連線復歸改為真的讀到值才寄**：原本重連成功就先寄復歸，接著的讀值仍可能失敗；而且「連得上但一直讀不到值」從來不會通知，現在會算入連續失敗並寄連線異常。
- `TemplateResponse` 改用新寫法（Starlette 1.x 已移除舊寫法，全新安裝套件時網頁會打不開）；`fastapi` 最低版本提高到 0.108。
- 推播 token 不再寫入資料庫、log 與測試推播畫面（一律遮蔽）。
- 設備識別鍵加入 Server，兩台 Kepware 的同名同 NodeId 設備不再互相覆蓋。
