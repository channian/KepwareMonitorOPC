# 資料字典（Schema `kepware_monitor`）

> 本文件的表與欄位說明，取自 `migrations/` 內的 Migration（0001～0003）在 PostgreSQL 16 實測套用後、資料庫內的 `COMMENT` 註解；
> 與資料庫內看到的（pgAdmin、DBeaver、`\d+`）一致。要修改說明，請改 Migration 的 `COMMENT ON`（新增一支 Migration，不改已套用的），再重新產生本文件。

共 **15** 張資料表、**152** 個欄位，全部有中文註解。時間欄位一律 `timestamptz`（帶時區），系統以台北時間（UTC+8）解讀與顯示；流水號一律 `GENERATED ALWAYS AS IDENTITY`。

## 總覽

| 區塊 | 資料表 | 用途 |
|---|---|---|
| 監控紀錄 | `monitor_history` | 設備讀值歷史 |
|  | `alert_log` | 派報紀錄兼寄信佇列 |
|  | `webhook_log` | Webhook 推播紀錄 |
| Kepware API Gateway 紀錄 | `kepware_events` | Kepware 事件紀錄 |
|  | `kepware_transactions` | Kepware 設定操作紀錄 |
| 專案備份 | `backup_schedule` | 排程備份設定 |
|  | `backup_request` | 手動備份請求 |
|  | `kepware_backups` | Kepware 專案備份紀錄 |
| 即時狀態 | `connection_status` | OPC UA 連線即時狀態 |
|  | `device_status` | 設備即時狀態 |
| 人員、權限與稽核 | `person` | 平台人員與權限 |
|  | `person_history` | 人員權限異動紀錄 |
|  | `audit_log` | 稽核紀錄 |
| 憑證到期監控 | `certificate_status` | 憑證到期監控 |
| 系統 | `schema_migrations` | Migration 版本紀錄 |

## 監控紀錄

_由背景服務寫入，網站唯讀查詢；超過保留天數每日清理_

### `monitor_history`

設備讀值歷史：每一輪監控、每個設備寫一筆（含讀值失敗）；超過保留天數由背景服務每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `timestamp` | timestamp with time zone | 是 | now() | 記錄時間（讀值當下，帶時區的時間點，顯示時轉為台北時間 UTC+8） |
| `server_name` | character varying(100) | 是 |  | Kepware Server 名稱：實際讀取此設備的連線名稱，對應設定檔 [OPC] Servers 的名稱 |
| `device_name` | character varying(200) | 是 |  | 設備名稱：監控點位清單（tags.csv）的 Name 欄 |
| `nodeid` | character varying(500) | 是 | ''::character varying | OPC UA NodeId：監控點位清單的 NodeId 欄，例如 ns=2;s=Channel1.Device1.Tag1；空字串表示無 |
| `value` | text |  |  | 讀到的數值（以文字儲存，因類型可能是數字、布林或字串）；讀值失敗為 NULL |
| `threshold` | text |  |  | 判斷當下使用的閾值（以文字儲存）；記錄類型（log）設備或未設定閾值為 NULL |
| `condition` | character varying(40) |  |  | 判斷條件：監控點位清單 Condition 欄的值，例如 greater（大於）、less（小於）、equal（等於）、not_equal（不等於）、unchanged（數值不變）、true、false；記錄類型設備可為空 |
| `counter` | integer | 是 | 0 | 累計異常次數：連續判定異常的輪數，恢復正常後歸零；達到點位清單 CountNeeded 才派報 |
| `is_alert` | boolean | 是 | false | 此筆是否判定為異常（TRUE 異常／FALSE 正常） |
| `alert_type` | character varying(40) | 是 | 'value'::character varying | 紀錄類型：value 一般數值判斷／read_error 讀值失敗（Tag 不存在或讀取失敗）／log 記錄類型設備（不判斷閾值）／診斷等級代碼（ok、host_down、opc_service_down、device_down、igs_service_down、value_abnormal） |
| `diagnostic` | text |  |  | 診斷訊息：異常時的診斷說明文字；沒有診斷時為 NULL |

**索引與限制**

- 索引 `idx_monitor_history_device`
- 索引 `idx_monitor_history_ts`

### `alert_log`

派報紀錄兼寄信佇列：每則要寄出的告警信、復歸信、日報先寫入一筆（pending），背景服務寄出後標示 sent；寄信失敗會依退避排程重試（attempt_count、next_attempt_at）並記錄原因，次數用盡仍失敗標示 failed；超過保留天數由背景服務每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `timestamp` | timestamp with time zone | 是 | now() | 派報時間：這則通知產生的時間（帶時區的時間點，顯示時轉為台北時間 UTC+8），不是寄出時間 |
| `server_name` | character varying(100) | 是 | ''::character varying | 相關的 Kepware Server 名稱；不屬於特定 Server 時為空字串 |
| `device_name` | character varying(200) | 是 | ''::character varying | 相關的設備名稱；連線告警與 Kepware 事件類告警沒有設備，為空字串 |
| `alert_type` | character varying(40) | 是 |  | 告警類型：value 設備數值異常／connection 連線異常／kepware_critical Kepware 關鍵事件即時告警／kepware_delete Kepware 刪除操作通知／kepware_daily_summary Kepware 事件日報／kepware_adaptive Warning 事件超過自適應閥值／kepware_channel Channel 事件累積過多／kepware_tag_error Channel.Device 連續讀取異常；設備告警另可為診斷等級代碼（host_down、opc_service_down 等）；復歸與否看 is_recovery |
| `alert_key` | character varying(200) | 是 | ''::character varying | 去重與冷卻用的鍵：同一類告警對同一對象在冷卻時間內不重複派報時，用來比對上一次的派報；例如 Channel 名稱或「Channel.Device」；沒有此需求的告警為空字串 |
| `diagnostic_level` | character varying(40) |  |  | 診斷等級代碼（ok、host_down、opc_service_down、device_down、igs_service_down、value_abnormal）；Kepware 類告警與 alert_type 相同 |
| `diagnostic_msg` | text |  |  | 診斷說明或事件摘要文字 |
| `recipients_to` | jsonb |  |  | 收件人 Email 清單（JSON 陣列）；沒有收件人為 NULL |
| `recipients_cc` | jsonb |  |  | 副本收件人 Email 清單（JSON 陣列）；沒有為 NULL |
| `subject` | text |  |  | 信件主旨 |
| `body_html` | text |  |  | 完整信件內容（HTML），供寄信失敗時原樣重寄；保留期間與本表其他欄位相同 |
| `is_recovery` | boolean | 是 | false | 是否為復歸通知（TRUE 復歸／FALSE 異常或一般通知） |
| `send_status` | character varying(20) | 是 | 'pending'::character varying | 寄送狀態：pending 待寄送或失敗後等待重試／sent 已寄出／failed 重試次數用盡仍失敗（已放棄，需人工處理） |
| `attempt_count` | integer | 是 | 0 | 已嘗試寄送的次數（含第一次）；尚未嘗試為 0 |
| `last_attempt_at` | timestamp with time zone |  |  | 最後一次嘗試寄送的時間（帶時區的時間點）；尚未嘗試為 NULL |
| `next_attempt_at` | timestamp with time zone |  |  | 下一次嘗試寄送的時間（帶時區的時間點）；已寄出或已放棄為 NULL |
| `error_msg` | text |  |  | 最後一次寄送失敗的原因（不含密碼）；寄送成功或尚未嘗試為 NULL |

**索引與限制**

- 限制 `ck_alert_log_send_status`：CHECK (((send_status)::text = ANY ((ARRAY['pending'::character varying, 'sent'::character varying, 'failed'::character varying])::text[])))
- 索引 `idx_alert_log_cooldown`
- 索引 `idx_alert_log_pending`
- 索引 `idx_alert_log_ts`

### `webhook_log`

Webhook 推播紀錄：每次呼叫外部推播 API 一筆（異常與復歸都記）；超過保留天數由背景服務每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `timestamp` | timestamp with time zone | 是 | now() | 推播時間（帶時區的時間點，顯示時轉為台北時間 UTC+8） |
| `server_name` | character varying(100) | 是 | ''::character varying | 相關的 Kepware Server 名稱；沒有時為空字串 |
| `device_name` | character varying(200) | 是 | ''::character varying | 相關的設備名稱；連線層推播沒有設備，為空字串 |
| `url` | text |  |  | 呼叫的 Webhook 位址 |
| `request_body` | text |  |  | 送出的請求內容（JSON 文字）；注意：依目前設定的 BodyTemplate，內容可能包含推播 token，檢視或匯出時需留意 |
| `response_code` | integer |  |  | HTTP 回應碼；連線失敗或逾時沒有回應時為 NULL |
| `response_body` | text |  |  | 回應內容（文字）；沒有回應時為 NULL |
| `is_success` | boolean | 是 | false | 是否推播成功（TRUE 成功／FALSE 失敗） |
| `is_recovery` | boolean | 是 | false | 是否為復歸推播（TRUE 復歸／FALSE 異常） |

**索引與限制**

- 索引 `idx_webhook_log_ts`

## Kepware API Gateway 紀錄

_背景服務依各台 Kepware 的 API 輪詢寫入並去重_

### `kepware_events`

Kepware 事件紀錄：定期從各台 Kepware API Gateway 的事件 API 取得並去重寫入；超過保留天數由背景服務每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `timestamp` | timestamp with time zone | 是 |  | 事件發生時間：Kepware API Gateway 回報的時間（實測為 UTC），已換算成正確的時間點（帶時區），顯示時轉為台北時間 UTC+8 |
| `server_name` | character varying(100) | 是 |  | Kepware Server 名稱：事件來自哪一台，對應設定檔 [KepwareLog.<名稱>] 的名稱 |
| `event` | character varying(40) |  |  | 事件類型：Kepware 回報的事件等級，例如 Warning、Error；本系統只對 Warning、Error 判斷告警與日報彙整 |
| `source` | character varying(200) |  |  | 事件來源：Kepware 回報的 source（例如驅動或服務名稱） |
| `channel` | character varying(200) | 是 | ''::character varying | Channel 名稱：從事件訊息開頭解析；解析不到為空字串 |
| `device` | character varying(200) | 是 | ''::character varying | Device 名稱：從事件訊息開頭解析；解析不到為空字串 |
| `tag_address` | character varying(500) | 是 | ''::character varying | Tag address：從事件訊息中解析；沒有時為空字串 |
| `severity` | character varying(20) | 是 | 'Unclassified'::character varying | 嚴重等級（依設定檔的訊息關鍵字分類）：Critical 嚴重／Warning 警告／Advisory 建議／Unclassified 未分類 |
| `message` | text |  |  | 事件完整訊息（Kepware 原文） |
| `dedup_hash` | character varying(64) | 是 |  | 去重雜湊：由 server_name、事件時間、source、message 計算的 SHA-256 前 16 碼；與 server_name 組成唯一鍵，同一事件不會重複寫入 |
| `is_alert` | boolean | 是 | false | 是否觸發即時告警（TRUE 是／FALSE 否） |
| `alert_type` | character varying(40) |  |  | 觸發即時告警的原因：critical_event 嚴重等級事件／critical_keyword 命中關鍵字；未觸發為 NULL |
| `created_at` | timestamp with time zone | 是 | now() | 寫入資料庫的時間（帶時區） |

**索引與限制**

- 限制 `uq_kepware_events_dedup`：UNIQUE (server_name, dedup_hash)
- 索引 `idx_kepware_events_channel`
- 索引 `idx_kepware_events_server_ts`
- 索引 `idx_kepware_events_ts`

### `kepware_transactions`

Kepware 設定操作紀錄：定期從各台 Kepware API Gateway 的交易 API 取得並去重寫入（誰對 Kepware 做了什麼設定操作）；超過保留天數由背景服務每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `timestamp` | timestamp with time zone | 是 |  | 操作時間：Kepware API Gateway 回報的時間（實測為 UTC），已換算成正確的時間點（帶時區），顯示時轉為台北時間 UTC+8 |
| `server_name` | character varying(100) | 是 |  | Kepware Server 名稱：操作發生在哪一台 |
| `user_name` | character varying(200) | 是 | ''::character varying | 執行操作的 Kepware 使用者名稱（Kepware 回報的 user） |
| `action` | character varying(20) | 是 | ''::character varying | 操作方法（HTTP 方法）：GET、POST、PUT、DELETE 等；DELETE 視為需通知的刪除操作 |
| `endpoint` | text | 是 | ''::text | 被操作的 Kepware API 路徑 |
| `source_ip` | character varying(64) | 是 | ''::character varying | 操作來源 IP（Kepware 回報的 source） |
| `response` | integer |  |  | Kepware 回應的 HTTP 狀態碼，例如 200、404；沒有回報為 NULL |
| `is_alert` | boolean | 是 | false | 是否觸發通知（TRUE 是，目前只有 DELETE 操作會通知／FALSE 否） |
| `dedup_hash` | character varying(64) | 是 |  | 去重雜湊：由 server_name、操作時間、user_name、action、endpoint 計算的 SHA-256 前 16 碼；與 server_name 組成唯一鍵，同一筆操作不會重複寫入 |
| `created_at` | timestamp with time zone | 是 | now() | 寫入資料庫的時間（帶時區） |

**索引與限制**

- 限制 `uq_kepware_transactions_dedup`：UNIQUE (server_name, dedup_hash)
- 索引 `idx_kepware_transactions_server_ts`
- 索引 `idx_kepware_transactions_ts`

## 專案備份

_手動備份走「請求表」交接；排程與結果各有一張表_

### `backup_schedule`

排程備份設定：全系統只有一列（id 固定為 1），套用到所有啟用的 Kepware Server；由網站「專案備份」頁修改，背景服務每輪讀取

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | smallint | 是 | 1 | 固定為 1（只允許一列） |
| `day_of_week` | smallint | 是 | 6 | 每週執行的星期：0 週一、1 週二、2 週三、3 週四、4 週五、5 週六、6 週日（預設 6） |
| `time_of_day` | time without time zone | 是 | '02:00:00'::time without time zone | 當天開始執行的時間（台北時間，時:分；預設 02:00）；到達此時間後的第一輪監控才會觸發 |
| `updated_by` | character varying(64) | 是 | ''::character varying | 最後修改者的工號；初始資料為空字串 |
| `updated_at` | timestamp with time zone | 是 | now() | 最後修改時間（帶時區） |

**索引與限制**

- 限制 `ck_backup_schedule_dow`：CHECK (((day_of_week >= 0) AND (day_of_week <= 6)))
- 限制 `ck_backup_schedule_single`：CHECK ((id = 1))

### `backup_request`

手動備份請求：網站收到使用者按下「手動備份」後新增一筆（pending），背景服務領取並執行，執行結果回寫；網站與背景服務之間以此表交接，網站不直接呼叫 Kepware

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `server_name` | character varying(100) | 是 |  | 要備份的 Kepware Server 名稱，對應設定檔 [KepwareLog.<名稱>] 的名稱 |
| `requested_by` | character varying(64) | 是 |  | 提出請求者的工號（登入帳號，採用員工資料表的寫法） |
| `requested_at` | timestamp with time zone | 是 | now() | 請求時間（帶時區） |
| `status` | character varying(20) | 是 | 'pending'::character varying | 處理狀態：pending 等待背景服務領取／running 執行中／success 成功／failed 失敗 |
| `started_at` | timestamp with time zone |  |  | 背景服務開始執行的時間；尚未領取為 NULL |
| `finished_at` | timestamp with time zone |  |  | 執行結束時間（成功或失敗）；尚未結束為 NULL |
| `error_msg` | text |  |  | 失敗原因；成功或尚未結束為 NULL |

**索引與限制**

- 限制 `ck_backup_request_status`：CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'running'::character varying, 'success'::character varying, 'failed'::character varying])::text[])))
- 索引 `idx_backup_request_open`

### `kepware_backups`

Kepware 專案備份紀錄：每次備份（排程或手動）的結果一筆；備份檔由 Kepware 端自行產生，本表只記錄結果，不存檔案；超過保留天數由背景服務每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `timestamp` | timestamp with time zone | 是 | now() | 備份執行時間（帶時區的時間點，顯示時轉為台北時間 UTC+8） |
| `server_name` | character varying(100) | 是 |  | 被備份的 Kepware Server 名稱 |
| `status` | character varying(20) | 是 |  | 備份結果：success 成功／failed 失敗 |
| `file_name` | text |  |  | 備份檔名稱或 API Gateway 回傳的訊息（檔案由 Kepware 自動命名並存在 Kepware 主機）；失敗為 NULL |
| `file_size` | bigint |  |  | 備份檔大小（byte）；目前 API Gateway 未提供，程式未寫入，恆為 NULL |
| `duration_ms` | integer |  |  | 備份耗時（毫秒） |
| `error_msg` | text |  |  | 失敗原因；成功為 NULL |
| `trigger_by` | character varying(20) | 是 | 'schedule'::character varying | 觸發方式：schedule 排程自動／manual 使用者手動 |
| `request_id` | bigint |  |  | 手動備份對應的請求（backup_request.id），可追出是誰提出；排程備份為 NULL |

**索引與限制**

- 限制 `ck_kepware_backups_status`：CHECK (((status)::text = ANY ((ARRAY['success'::character varying, 'failed'::character varying])::text[])))
- 限制 `ck_kepware_backups_trigger`：CHECK (((trigger_by)::text = ANY ((ARRAY['schedule'::character varying, 'manual'::character varying])::text[])))
- 限制 `kepware_backups_request_id_fkey`：FOREIGN KEY (request_id) REFERENCES kepware_monitor.backup_request(id)
- 索引 `idx_kepware_backups_server_ts`

## 即時狀態

_背景服務每輪覆寫，網站 Dashboard 與 Channel 健康頁只讀取_

### `connection_status`

OPC UA 連線即時狀態：每台 Kepware Server 一列，背景服務每輪覆寫；網站 Dashboard 只讀取此表，不直接連 OPC

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `server_name` | character varying(100) | 是 |  | Kepware Server 名稱（主鍵），對應設定檔 [OPC] Servers 的名稱 |
| `is_connected` | boolean | 是 | false | 目前是否連線正常（TRUE 連線中／FALSE 斷線） |
| `consecutive_failures` | integer | 是 | 0 | 連續重連失敗的輪數；連線恢復後歸零（用於決定是否升級告警） |
| `last_connected_at` | timestamp with time zone |  |  | 最後一次確認連線正常的時間（帶時區）；從未連上為 NULL |
| `updated_at` | timestamp with time zone | 是 | now() | 背景服務最後更新此列的時間（帶時區） |

### `device_status`

設備即時狀態：每個監控設備一列，背景服務每輪覆寫（監控點位清單移除的設備會一併刪除）；網站 Dashboard 只讀取此表

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `server_name` | character varying(100) | 是 |  | Kepware Server 名稱：實際讀取此設備的連線名稱（主鍵之一） |
| `device_name` | character varying(200) | 是 |  | 設備名稱：監控點位清單的 Name 欄（主鍵之一） |
| `nodeid` | character varying(500) | 是 | ''::character varying | OPC UA NodeId：監控點位清單的 NodeId 欄（主鍵之一；同名設備以 NodeId 區分） |
| `device_type` | character varying(20) | 是 | 'number'::character varying | 設備類型：number 數值／bool 布林／log 僅記錄 |
| `condition` | character varying(40) |  |  | 判斷條件：監控點位清單 Condition 欄的值（greater、less、equal、not_equal、unchanged、true、false 等） |
| `threshold` | text |  |  | 目前設定的閾值（以文字儲存）；未設定為 NULL |
| `counter` | integer | 是 | 0 | 目前累計異常次數（連續判定異常的輪數） |
| `accumulate` | integer | 是 | 1 | 累計達幾次才派報：監控點位清單 CountNeeded 欄，最小為 1 |
| `is_enabled` | boolean | 是 | true | 此設備是否啟用監控：監控點位清單 Enable 欄（TRUE 啟用／FALSE 停用） |
| `is_alert` | boolean | 是 | false | 目前是否處於異常狀態（啟用且累計次數已達 accumulate） |
| `last_alert_at` | timestamp with time zone |  |  | 最後一次派報時間（帶時區）；從未派報為 NULL |
| `diagnostic` | text |  |  | 最近一次診斷訊息；沒有診斷為 NULL |
| `updated_at` | timestamp with time zone | 是 | now() | 背景服務最後更新此列的時間（帶時區） |
| `group_name` | character varying(20) |  |  | 強制指定的分類：監控點位清單選填欄位 Group 的值（channel 設備通訊、tag 單點數據、system 系統指標）；空白表示依 NodeId 自動分類 |
| `last_value` | text |  |  | 最近一次讀到的值（以文字儲存）；讀值失敗或尚未讀過為 NULL |
| `last_read_at` | timestamp with time zone |  |  | 最近一次讀值的時間（帶時區）；尚未讀過為 NULL（Channel 健康頁會顯示為無法判斷） |
| `last_read_ok` | boolean |  |  | 最近一次讀值是否成功（TRUE 讀到值／FALSE 讀不到，例如 Tag 不存在）；尚未讀過為 NULL |

## 人員、權限與稽核

_AD 登入成功不等於開通；有名單才能使用；異動與稽核不可改、不可刪_

### `person`

平台人員與權限：以工號為主鍵，記錄誰已開通本系統與其角色；角色由系統管理員指派，不取自 AD 群組；員工身分以唯讀的員工資料表 base.kh_ad_employees 為準

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `account` | character varying(64) | 是 |  | 工號（主鍵）：採用員工資料表的寫法，比對時不分大小寫；登入帳號去掉網域後即為此值 |
| `display_name` | character varying(120) | 是 | ''::character varying | 顯示姓名：儲存時從員工資料表帶入的快照（員工離職後仍看得出是誰） |
| `email` | character varying(200) | 是 | ''::character varying | Email：儲存時從員工資料表帶入的快照 |
| `active` | boolean | 是 | true | 是否啟用（TRUE 可使用／FALSE 停用：保留紀錄但不能使用本系統）；員工離職不會自動停用，由管理員決定 |
| `roles` | jsonb | 是 | '[]'::jsonb | 角色清單（JSON 陣列）：viewer 檢視者（看 Dashboard、歷史、告警）／admin 系統管理員（另可改設定、點位、人員、備份） |
| `version` | integer | 是 | 1 | 版本號：每次修改加 1，對應 person_history 的版本 |
| `updated_by` | character varying(64) | 是 | ''::character varying | 最後修改者的工號；系統初始化為空字串 |
| `updated_at` | timestamp with time zone | 是 | now() | 最後修改時間（帶時區） |

**索引與限制**

- 限制 `ck_person_roles_array`：CHECK ((jsonb_typeof(roles) = 'array'::text))

### `person_history`

人員權限異動紀錄：每次修改 person 就新增一筆完整快照與理由；只新增、不可修改、不可刪除（資料庫觸發器強制）

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `account` | character varying(64) | 是 |  | 被修改人員的工號（對應 person.account）；不設外鍵，人員資料異動不影響歷史 |
| `version` | integer | 是 |  | 此快照的版本號，與 account 組成唯一鍵 |
| `snapshot` | jsonb | 是 |  | 修改後 person 整列的完整快照（JSON） |
| `reason` | text | 是 |  | 修改理由（必填） |
| `changed_by` | character varying(64) | 是 |  | 操作者的工號 |
| `view_as` | character varying(32) | 是 | ''::character varying | 管理員以「角色檢視模式」操作時，記錄所檢視的角色；一般操作為空字串 |
| `changed_at` | timestamp with time zone | 是 | now() | 異動時間（帶時區） |

**索引與限制**

- 限制 `uq_person_history_version`：UNIQUE (account, version)

### `audit_log`

稽核紀錄：登入與權限相關操作（登入成功／失敗、被拒絕、人員權限異動）；只新增、不可修改、不可刪除（資料庫觸發器強制），不納入每日清理

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `occurred_at` | timestamp with time zone | 是 | now() | 發生時間（帶時區） |
| `account` | character varying(64) | 是 | ''::character varying | 操作者工號；登入失敗時為嘗試登入的帳號，無法判斷時為空字串（不記錄密碼） |
| `action` | character varying(40) | 是 |  | 動作代碼：login_success 登入成功／login_failed 登入失敗／logout 登出／forbidden 被拒絕（403）／person_save 修改人員權限 |
| `result` | character varying(20) | 是 | 'success'::character varying | 結果：success 成功／denied 被拒絕／failed 失敗 |
| `source_ip` | character varying(64) | 是 | ''::character varying | 來源 IP；取不到為空字串 |
| `detail` | jsonb |  |  | 補充資訊（JSON）：登入方式（sso／password）、被拒絕的路徑與所需角色、異動摘要等；不放密碼與 token |

**索引與限制**

- 索引 `idx_audit_log_account`
- 索引 `idx_audit_log_ts`

## 憑證到期監控

_背景服務定期檢查寫入；手動登錄的由網站管理員維護；網站「憑證」頁讀取_

### `certificate_status`

憑證到期監控：每個被監控的憑證對象一列（Kepware 的 OPC UA 伺服器憑證、各 Channel 連到的遠端 OPC UA 伺服器憑證、HTTPS 憑證、手動登錄的憑證）；背景服務定期更新，網站「憑證」頁顯示

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `id` | bigint | 是 | 自動產生 | 流水號（主鍵） |
| `server_name` | character varying(100) | 是 |  | Kepware Server 名稱（對應設定檔 [OPC] Servers 的名稱） |
| `category` | character varying(20) | 是 |  | 憑證類別：server＝Kepware 本身的 OPC UA 伺服器憑證；channel＝Channel 連到的遠端 OPC UA 伺服器憑證；https＝HTTPS 憑證（Config API、API Gateway…）；manual＝手動登錄（例如 Trusted Client） |
| `target_name` | character varying(200) | 是 |  | 顯示名稱：Channel.Device 名稱、服務名稱，或手動登錄時填的名稱 |
| `endpoint` | text | 是 | ''::text | 檢查的位址，例如 opc.tcp://主機:4840 或 https://主機:57412；手動登錄的可為空 |
| `source` | character varying(20) | 是 | 'config'::character varying | 這一列怎麼來的：config＝設定檔；discovered＝由 Config API 自動列舉；manual＝管理員在網頁手動登錄 |
| `subject` | text |  |  | 憑證主體（Subject） |
| `not_before` | timestamp with time zone |  |  | 憑證生效時間（帶時區） |
| `not_after` | timestamp with time zone |  |  | 憑證到期時間（帶時區）；讀不到憑證時為空 |
| `fingerprint` | character varying(64) |  |  | 憑證指紋（SHA-256，十六進位）；憑證換新後會改變，用來讓到期提醒重新計算 |
| `check_status` | character varying(20) | 是 | 'pending'::character varying | 最近一次檢查結果：pending＝尚未檢查；ok＝讀到憑證；unreachable＝連不上；no_certificate＝連得上但沒有憑證；error＝其他錯誤；手動登錄的永遠是 ok |
| `error_msg` | text |  |  | 檢查失敗的原因（不含帳號密碼） |
| `note` | text | 是 | ''::text | 備註（手動登錄時說明這張憑證是哪個系統的） |
| `last_checked_at` | timestamp with time zone |  |  | 最近一次檢查時間（帶時區） |
| `last_ok_at` | timestamp with time zone |  |  | 最近一次成功讀到憑證的時間（帶時區） |
| `updated_by` | character varying(64) | 是 | ''::character varying | 最後修改者的工號；背景服務寫入時為空，手動登錄時為管理員工號 |
| `updated_at` | timestamp with time zone | 是 | now() | 最後更新時間（帶時區） |

**索引與限制**

- 限制 `ck_certificate_status_category`：CHECK (((category)::text = ANY ((ARRAY['server'::character varying, 'channel'::character varying, 'https'::character varying, 'manual'::character varying])::text[])))
- 限制 `ck_certificate_status_check`：CHECK (((check_status)::text = ANY ((ARRAY['pending'::character varying, 'ok'::character varying, 'unreachable'::character varying, 'no_certificate'::character varying, 'error'::character varying])::text[])))
- 限制 `ck_certificate_status_source`：CHECK (((source)::text = ANY ((ARRAY['config'::character varying, 'discovered'::character varying, 'manual'::character varying])::text[])))
- 限制 `uq_certificate_status_target`：UNIQUE (server_name, category, target_name, endpoint)
- 索引 `idx_certificate_status_not_after`

## 系統

_Migration 執行程式維護_

### `schema_migrations`

Migration 版本紀錄：每套用一支 Migration 檔寫一筆，用來避免重複套用；由 Migration 執行程式維護，請勿手動修改

| 欄位 | 型別 | 必填 | 預設 | 說明 |
|---|---|---|---|---|
| `version` | character varying(100) | 是 |  | Migration 檔名（不含副檔名），例如 0001_initial（主鍵） |
| `applied_at` | timestamp with time zone | 是 | now() | 套用時間（帶時區） |
