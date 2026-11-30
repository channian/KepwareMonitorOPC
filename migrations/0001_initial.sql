-- ============================================================================
-- Kepware 監控系統：初始資料庫結構（PostgreSQL）
--
-- 執行方式（二擇一，內容可重複執行，不會重複建立或報錯）：
--   1. 正式部署：由部署流程的 Migration 步驟執行（以 migrator 帳號連線，
--      建表前先 SET ROLE 成 owner 角色）。
--   2. 手動建立：以 migrator 帳號連線後，先執行
--        SET ROLE kepware_monitor_owner;
--      再執行本檔。表的擁有者必須是 owner 角色，否則服務帳號會遇到
--      permission denied。
--
-- 本檔不包含：CREATE ROLE / CREATE SCHEMA / GRANT（屬 DBA 作業，見
-- docs/db/01～03 與 04 的 DBA 腳本）。
--
-- 命名說明：
--   * Schema 為 kepware_monitor，所有物件都寫完整名稱（schema.table）。
--   * 表名不加系統前綴（Schema 已區隔）。
--   * 流水號一律 GENERATED ALWAYS AS IDENTITY，不使用 SERIAL。
--   * 時間欄位一律 timestamptz（帶時區的時間點），資料庫內不依賴伺服器時區；
--     顯示與排程時轉成台北時間（UTC+8）。Kepware API Gateway 回報的時間為 UTC。
-- ============================================================================


-- ----------------------------------------------------------------------------
-- 一、監控紀錄（由背景服務寫入，網站唯讀查詢）
-- ----------------------------------------------------------------------------

-- 1. 設備讀值歷史
CREATE TABLE IF NOT EXISTS kepware_monitor.monitor_history (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    server_name VARCHAR(100) NOT NULL,
    device_name VARCHAR(200) NOT NULL,
    nodeid      VARCHAR(500) NOT NULL DEFAULT '',
    value       TEXT,
    threshold   TEXT,
    condition   VARCHAR(40),
    counter     INTEGER      NOT NULL DEFAULT 0,
    is_alert    BOOLEAN      NOT NULL DEFAULT FALSE,
    alert_type  VARCHAR(40)  NOT NULL DEFAULT 'value',
    diagnostic  TEXT
);
CREATE INDEX IF NOT EXISTS idx_monitor_history_ts
    ON kepware_monitor.monitor_history (timestamp);
CREATE INDEX IF NOT EXISTS idx_monitor_history_device
    ON kepware_monitor.monitor_history (device_name, server_name, timestamp);

COMMENT ON TABLE  kepware_monitor.monitor_history             IS '設備讀值歷史：每一輪監控、每個設備寫一筆（含讀值失敗）；超過保留天數由背景服務每日清理';
COMMENT ON COLUMN kepware_monitor.monitor_history.id          IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.monitor_history.timestamp   IS '記錄時間（讀值當下，帶時區的時間點，顯示時轉為台北時間 UTC+8）';
COMMENT ON COLUMN kepware_monitor.monitor_history.server_name IS 'Kepware Server 名稱：實際讀取此設備的連線名稱，對應設定檔 [OPC] Servers 的名稱';
COMMENT ON COLUMN kepware_monitor.monitor_history.device_name IS '設備名稱：監控點位清單（tags.csv）的 Name 欄';
COMMENT ON COLUMN kepware_monitor.monitor_history.nodeid      IS 'OPC UA NodeId：監控點位清單的 NodeId 欄，例如 ns=2;s=Channel1.Device1.Tag1；空字串表示無';
COMMENT ON COLUMN kepware_monitor.monitor_history.value       IS '讀到的數值（以文字儲存，因類型可能是數字、布林或字串）；讀值失敗為 NULL';
COMMENT ON COLUMN kepware_monitor.monitor_history.threshold   IS '判斷當下使用的閾值（以文字儲存）；記錄類型（log）設備或未設定閾值為 NULL';
COMMENT ON COLUMN kepware_monitor.monitor_history.condition   IS '判斷條件：監控點位清單 Condition 欄的值，例如 greater（大於）、less（小於）、equal（等於）、not_equal（不等於）、unchanged（數值不變）、true、false；記錄類型設備可為空';
COMMENT ON COLUMN kepware_monitor.monitor_history.counter     IS '累計異常次數：連續判定異常的輪數，恢復正常後歸零；達到點位清單 CountNeeded 才派報';
COMMENT ON COLUMN kepware_monitor.monitor_history.is_alert    IS '此筆是否判定為異常（TRUE 異常／FALSE 正常）';
COMMENT ON COLUMN kepware_monitor.monitor_history.alert_type  IS '紀錄類型：value 一般數值判斷／read_error 讀值失敗（Tag 不存在或讀取失敗）／log 記錄類型設備（不判斷閾值）／診斷等級代碼（ok、host_down、opc_service_down、device_down、igs_service_down、value_abnormal）';
COMMENT ON COLUMN kepware_monitor.monitor_history.diagnostic  IS '診斷訊息：異常時的診斷說明文字；沒有診斷時為 NULL';


-- 2. 派報紀錄兼寄信佇列
--    每則要寄出的信（告警、復歸、日報）先寫入一筆 pending，背景服務寄出後標 sent；
--    寄信失敗會依退避排程重試並記錄原因，次數用盡才標 failed。
CREATE TABLE IF NOT EXISTS kepware_monitor.alert_log (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    server_name      VARCHAR(100) NOT NULL DEFAULT '',
    device_name      VARCHAR(200) NOT NULL DEFAULT '',
    alert_type       VARCHAR(40)  NOT NULL,
    alert_key        VARCHAR(200) NOT NULL DEFAULT '',
    diagnostic_level VARCHAR(40),
    diagnostic_msg   TEXT,
    recipients_to    JSONB,
    recipients_cc    JSONB,
    subject          TEXT,
    body_html        TEXT,
    is_recovery      BOOLEAN      NOT NULL DEFAULT FALSE,
    send_status      VARCHAR(20)  NOT NULL DEFAULT 'pending',
    attempt_count    INTEGER      NOT NULL DEFAULT 0,
    last_attempt_at  TIMESTAMPTZ,
    next_attempt_at  TIMESTAMPTZ,
    error_msg        TEXT,
    CONSTRAINT ck_alert_log_send_status
        CHECK (send_status IN ('pending', 'sent', 'failed'))
);
CREATE INDEX IF NOT EXISTS idx_alert_log_ts
    ON kepware_monitor.alert_log (timestamp);
CREATE INDEX IF NOT EXISTS idx_alert_log_pending
    ON kepware_monitor.alert_log (next_attempt_at)
    WHERE send_status = 'pending';
CREATE INDEX IF NOT EXISTS idx_alert_log_cooldown
    ON kepware_monitor.alert_log (server_name, alert_type, alert_key, timestamp);

COMMENT ON TABLE  kepware_monitor.alert_log                    IS '派報紀錄兼寄信佇列：每則要寄出的告警信、復歸信、日報先寫入一筆（pending），背景服務寄出後標示 sent；寄信失敗會依退避排程重試（attempt_count、next_attempt_at）並記錄原因，次數用盡仍失敗標示 failed；超過保留天數由背景服務每日清理';
COMMENT ON COLUMN kepware_monitor.alert_log.id                 IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.alert_log.timestamp          IS '派報時間：這則通知產生的時間（帶時區的時間點，顯示時轉為台北時間 UTC+8），不是寄出時間';
COMMENT ON COLUMN kepware_monitor.alert_log.server_name        IS '相關的 Kepware Server 名稱；不屬於特定 Server 時為空字串';
COMMENT ON COLUMN kepware_monitor.alert_log.device_name        IS '相關的設備名稱；連線告警與 Kepware 事件類告警沒有設備，為空字串';
COMMENT ON COLUMN kepware_monitor.alert_log.alert_type         IS '告警類型：value 設備數值異常／connection 連線異常／kepware_critical Kepware 關鍵事件即時告警／kepware_delete Kepware 刪除操作通知／kepware_daily_summary Kepware 事件日報／kepware_adaptive Warning 事件超過自適應閥值／kepware_channel Channel 事件累積過多／kepware_tag_error Channel.Device 連續讀取異常；設備告警另可為診斷等級代碼（host_down、opc_service_down 等）；復歸與否看 is_recovery';
COMMENT ON COLUMN kepware_monitor.alert_log.alert_key          IS '去重與冷卻用的鍵：同一類告警對同一對象在冷卻時間內不重複派報時，用來比對上一次的派報；例如 Channel 名稱或「Channel.Device」；沒有此需求的告警為空字串';
COMMENT ON COLUMN kepware_monitor.alert_log.diagnostic_level   IS '診斷等級代碼（ok、host_down、opc_service_down、device_down、igs_service_down、value_abnormal）；Kepware 類告警與 alert_type 相同';
COMMENT ON COLUMN kepware_monitor.alert_log.diagnostic_msg     IS '診斷說明或事件摘要文字';
COMMENT ON COLUMN kepware_monitor.alert_log.recipients_to      IS '收件人 Email 清單（JSON 陣列）；沒有收件人為 NULL';
COMMENT ON COLUMN kepware_monitor.alert_log.recipients_cc      IS '副本收件人 Email 清單（JSON 陣列）；沒有為 NULL';
COMMENT ON COLUMN kepware_monitor.alert_log.subject            IS '信件主旨';
COMMENT ON COLUMN kepware_monitor.alert_log.body_html          IS '完整信件內容（HTML），供寄信失敗時原樣重寄；保留期間與本表其他欄位相同';
COMMENT ON COLUMN kepware_monitor.alert_log.is_recovery        IS '是否為復歸通知（TRUE 復歸／FALSE 異常或一般通知）';
COMMENT ON COLUMN kepware_monitor.alert_log.send_status        IS '寄送狀態：pending 待寄送或失敗後等待重試／sent 已寄出／failed 重試次數用盡仍失敗（已放棄，需人工處理）';
COMMENT ON COLUMN kepware_monitor.alert_log.attempt_count      IS '已嘗試寄送的次數（含第一次）；尚未嘗試為 0';
COMMENT ON COLUMN kepware_monitor.alert_log.last_attempt_at    IS '最後一次嘗試寄送的時間（帶時區的時間點）；尚未嘗試為 NULL';
COMMENT ON COLUMN kepware_monitor.alert_log.next_attempt_at    IS '下一次嘗試寄送的時間（帶時區的時間點）；已寄出或已放棄為 NULL';
COMMENT ON COLUMN kepware_monitor.alert_log.error_msg          IS '最後一次寄送失敗的原因（不含密碼）；寄送成功或尚未嘗試為 NULL';


-- 3. Webhook 推播紀錄
CREATE TABLE IF NOT EXISTS kepware_monitor.webhook_log (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    server_name   VARCHAR(100) NOT NULL DEFAULT '',
    device_name   VARCHAR(200) NOT NULL DEFAULT '',
    url           TEXT,
    request_body  TEXT,
    response_code INTEGER,
    response_body TEXT,
    is_success    BOOLEAN      NOT NULL DEFAULT FALSE,
    is_recovery   BOOLEAN      NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_webhook_log_ts
    ON kepware_monitor.webhook_log (timestamp);

COMMENT ON TABLE  kepware_monitor.webhook_log               IS 'Webhook 推播紀錄：每次呼叫外部推播 API 一筆（異常與復歸都記）；超過保留天數由背景服務每日清理';
COMMENT ON COLUMN kepware_monitor.webhook_log.id            IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.webhook_log.timestamp     IS '推播時間（帶時區的時間點，顯示時轉為台北時間 UTC+8）';
COMMENT ON COLUMN kepware_monitor.webhook_log.server_name   IS '相關的 Kepware Server 名稱；沒有時為空字串';
COMMENT ON COLUMN kepware_monitor.webhook_log.device_name   IS '相關的設備名稱；連線層推播沒有設備，為空字串';
COMMENT ON COLUMN kepware_monitor.webhook_log.url           IS '呼叫的 Webhook 位址';
COMMENT ON COLUMN kepware_monitor.webhook_log.request_body  IS '送出的請求內容（JSON 文字）；注意：依目前設定的 BodyTemplate，內容可能包含推播 token，檢視或匯出時需留意';
COMMENT ON COLUMN kepware_monitor.webhook_log.response_code IS 'HTTP 回應碼；連線失敗或逾時沒有回應時為 NULL';
COMMENT ON COLUMN kepware_monitor.webhook_log.response_body IS '回應內容（文字）；沒有回應時為 NULL';
COMMENT ON COLUMN kepware_monitor.webhook_log.is_success    IS '是否推播成功（TRUE 成功／FALSE 失敗）';
COMMENT ON COLUMN kepware_monitor.webhook_log.is_recovery   IS '是否為復歸推播（TRUE 復歸／FALSE 異常）';


-- ----------------------------------------------------------------------------
-- 二、Kepware API Gateway 紀錄（由背景服務輪詢寫入）
-- ----------------------------------------------------------------------------

-- 4. Kepware 事件
CREATE TABLE IF NOT EXISTS kepware_monitor.kepware_events (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMPTZ  NOT NULL,
    server_name VARCHAR(100) NOT NULL,
    event       VARCHAR(40),
    source      VARCHAR(200),
    channel     VARCHAR(200) NOT NULL DEFAULT '',
    device      VARCHAR(200) NOT NULL DEFAULT '',
    tag_address VARCHAR(500) NOT NULL DEFAULT '',
    severity    VARCHAR(20)  NOT NULL DEFAULT 'Unclassified',
    message     TEXT,
    dedup_hash  VARCHAR(64)  NOT NULL,
    is_alert    BOOLEAN      NOT NULL DEFAULT FALSE,
    alert_type  VARCHAR(40),
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_kepware_events_dedup UNIQUE (server_name, dedup_hash)
);
CREATE INDEX IF NOT EXISTS idx_kepware_events_server_ts
    ON kepware_monitor.kepware_events (server_name, timestamp);
CREATE INDEX IF NOT EXISTS idx_kepware_events_ts
    ON kepware_monitor.kepware_events (timestamp);
CREATE INDEX IF NOT EXISTS idx_kepware_events_channel
    ON kepware_monitor.kepware_events (channel);

COMMENT ON TABLE  kepware_monitor.kepware_events             IS 'Kepware 事件紀錄：定期從各台 Kepware API Gateway 的事件 API 取得並去重寫入；超過保留天數由背景服務每日清理';
COMMENT ON COLUMN kepware_monitor.kepware_events.id          IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.kepware_events.timestamp   IS '事件發生時間：Kepware API Gateway 回報的時間（實測為 UTC），已換算成正確的時間點（帶時區），顯示時轉為台北時間 UTC+8';
COMMENT ON COLUMN kepware_monitor.kepware_events.server_name IS 'Kepware Server 名稱：事件來自哪一台，對應設定檔 [KepwareLog.<名稱>] 的名稱';
COMMENT ON COLUMN kepware_monitor.kepware_events.event       IS '事件類型：Kepware 回報的事件等級，例如 Warning、Error；本系統只對 Warning、Error 判斷告警與日報彙整';
COMMENT ON COLUMN kepware_monitor.kepware_events.source      IS '事件來源：Kepware 回報的 source（例如驅動或服務名稱）';
COMMENT ON COLUMN kepware_monitor.kepware_events.channel     IS 'Channel 名稱：從事件訊息開頭解析；解析不到為空字串';
COMMENT ON COLUMN kepware_monitor.kepware_events.device      IS 'Device 名稱：從事件訊息開頭解析；解析不到為空字串';
COMMENT ON COLUMN kepware_monitor.kepware_events.tag_address IS 'Tag address：從事件訊息中解析；沒有時為空字串';
COMMENT ON COLUMN kepware_monitor.kepware_events.severity    IS '嚴重等級（依設定檔的訊息關鍵字分類）：Critical 嚴重／Warning 警告／Advisory 建議／Unclassified 未分類';
COMMENT ON COLUMN kepware_monitor.kepware_events.message     IS '事件完整訊息（Kepware 原文）';
COMMENT ON COLUMN kepware_monitor.kepware_events.dedup_hash  IS '去重雜湊：由 server_name、事件時間、source、message 計算的 SHA-256 前 16 碼；與 server_name 組成唯一鍵，同一事件不會重複寫入';
COMMENT ON COLUMN kepware_monitor.kepware_events.is_alert    IS '是否觸發即時告警（TRUE 是／FALSE 否）';
COMMENT ON COLUMN kepware_monitor.kepware_events.alert_type  IS '觸發即時告警的原因：critical_event 嚴重等級事件／critical_keyword 命中關鍵字；未觸發為 NULL';
COMMENT ON COLUMN kepware_monitor.kepware_events.created_at  IS '寫入資料庫的時間（帶時區）';


-- 5. Kepware 設定操作紀錄
CREATE TABLE IF NOT EXISTS kepware_monitor.kepware_transactions (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMPTZ  NOT NULL,
    server_name VARCHAR(100) NOT NULL,
    user_name   VARCHAR(200) NOT NULL DEFAULT '',
    action      VARCHAR(20)  NOT NULL DEFAULT '',
    endpoint    TEXT         NOT NULL DEFAULT '',
    source_ip   VARCHAR(64)  NOT NULL DEFAULT '',
    response    INTEGER,
    is_alert    BOOLEAN      NOT NULL DEFAULT FALSE,
    dedup_hash  VARCHAR(64)  NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_kepware_transactions_dedup UNIQUE (server_name, dedup_hash)
);
CREATE INDEX IF NOT EXISTS idx_kepware_transactions_server_ts
    ON kepware_monitor.kepware_transactions (server_name, timestamp);
CREATE INDEX IF NOT EXISTS idx_kepware_transactions_ts
    ON kepware_monitor.kepware_transactions (timestamp);

COMMENT ON TABLE  kepware_monitor.kepware_transactions             IS 'Kepware 設定操作紀錄：定期從各台 Kepware API Gateway 的交易 API 取得並去重寫入（誰對 Kepware 做了什麼設定操作）；超過保留天數由背景服務每日清理';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.id          IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.timestamp   IS '操作時間：Kepware API Gateway 回報的時間（實測為 UTC），已換算成正確的時間點（帶時區），顯示時轉為台北時間 UTC+8';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.server_name IS 'Kepware Server 名稱：操作發生在哪一台';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.user_name   IS '執行操作的 Kepware 使用者名稱（Kepware 回報的 user）';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.action      IS '操作方法（HTTP 方法）：GET、POST、PUT、DELETE 等；DELETE 視為需通知的刪除操作';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.endpoint    IS '被操作的 Kepware API 路徑';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.source_ip   IS '操作來源 IP（Kepware 回報的 source）';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.response    IS 'Kepware 回應的 HTTP 狀態碼，例如 200、404；沒有回報為 NULL';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.is_alert    IS '是否觸發通知（TRUE 是，目前只有 DELETE 操作會通知／FALSE 否）';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.dedup_hash  IS '去重雜湊：由 server_name、操作時間、user_name、action、endpoint 計算的 SHA-256 前 16 碼；與 server_name 組成唯一鍵，同一筆操作不會重複寫入';
COMMENT ON COLUMN kepware_monitor.kepware_transactions.created_at  IS '寫入資料庫的時間（帶時區）';


-- 6. Kepware 專案備份紀錄
CREATE TABLE IF NOT EXISTS kepware_monitor.backup_request (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    server_name  VARCHAR(100) NOT NULL,
    requested_by VARCHAR(64)  NOT NULL,
    requested_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    status       VARCHAR(20)  NOT NULL DEFAULT 'pending',
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    error_msg    TEXT,
    CONSTRAINT ck_backup_request_status
        CHECK (status IN ('pending', 'running', 'success', 'failed'))
);
CREATE INDEX IF NOT EXISTS idx_backup_request_open
    ON kepware_monitor.backup_request (requested_at)
    WHERE status IN ('pending', 'running');

COMMENT ON TABLE  kepware_monitor.backup_request              IS '手動備份請求：網站收到使用者按下「手動備份」後新增一筆（pending），背景服務領取並執行，執行結果回寫；網站與背景服務之間以此表交接，網站不直接呼叫 Kepware';
COMMENT ON COLUMN kepware_monitor.backup_request.id           IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.backup_request.server_name  IS '要備份的 Kepware Server 名稱，對應設定檔 [KepwareLog.<名稱>] 的名稱';
COMMENT ON COLUMN kepware_monitor.backup_request.requested_by IS '提出請求者的工號（登入帳號，採用員工資料表的寫法）';
COMMENT ON COLUMN kepware_monitor.backup_request.requested_at IS '請求時間（帶時區）';
COMMENT ON COLUMN kepware_monitor.backup_request.status       IS '處理狀態：pending 等待背景服務領取／running 執行中／success 成功／failed 失敗';
COMMENT ON COLUMN kepware_monitor.backup_request.started_at   IS '背景服務開始執行的時間；尚未領取為 NULL';
COMMENT ON COLUMN kepware_monitor.backup_request.finished_at  IS '執行結束時間（成功或失敗）；尚未結束為 NULL';
COMMENT ON COLUMN kepware_monitor.backup_request.error_msg    IS '失敗原因；成功或尚未結束為 NULL';

CREATE TABLE IF NOT EXISTS kepware_monitor.kepware_backups (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    server_name VARCHAR(100) NOT NULL,
    status      VARCHAR(20)  NOT NULL,
    file_name   TEXT,
    file_size   BIGINT,
    duration_ms INTEGER,
    error_msg   TEXT,
    trigger_by  VARCHAR(20)  NOT NULL DEFAULT 'schedule',
    request_id  BIGINT REFERENCES kepware_monitor.backup_request (id),
    CONSTRAINT ck_kepware_backups_status
        CHECK (status IN ('success', 'failed')),
    CONSTRAINT ck_kepware_backups_trigger
        CHECK (trigger_by IN ('schedule', 'manual'))
);
CREATE INDEX IF NOT EXISTS idx_kepware_backups_server_ts
    ON kepware_monitor.kepware_backups (server_name, timestamp);

COMMENT ON TABLE  kepware_monitor.kepware_backups             IS 'Kepware 專案備份紀錄：每次備份（排程或手動）的結果一筆；備份檔由 Kepware 端自行產生，本表只記錄結果，不存檔案；超過保留天數由背景服務每日清理';
COMMENT ON COLUMN kepware_monitor.kepware_backups.id          IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.kepware_backups.timestamp   IS '備份執行時間（帶時區的時間點，顯示時轉為台北時間 UTC+8）';
COMMENT ON COLUMN kepware_monitor.kepware_backups.server_name IS '被備份的 Kepware Server 名稱';
COMMENT ON COLUMN kepware_monitor.kepware_backups.status      IS '備份結果：success 成功／failed 失敗';
COMMENT ON COLUMN kepware_monitor.kepware_backups.file_name   IS '備份檔名稱或 API Gateway 回傳的訊息（檔案由 Kepware 自動命名並存在 Kepware 主機）；失敗為 NULL';
COMMENT ON COLUMN kepware_monitor.kepware_backups.file_size   IS '備份檔大小（byte）；目前 API Gateway 未提供，程式未寫入，恆為 NULL';
COMMENT ON COLUMN kepware_monitor.kepware_backups.duration_ms IS '備份耗時（毫秒）';
COMMENT ON COLUMN kepware_monitor.kepware_backups.error_msg   IS '失敗原因；成功為 NULL';
COMMENT ON COLUMN kepware_monitor.kepware_backups.trigger_by  IS '觸發方式：schedule 排程自動／manual 使用者手動';
COMMENT ON COLUMN kepware_monitor.kepware_backups.request_id  IS '手動備份對應的請求（backup_request.id），可追出是誰提出；排程備份為 NULL';

CREATE TABLE IF NOT EXISTS kepware_monitor.backup_schedule (
    id          SMALLINT    PRIMARY KEY DEFAULT 1,
    day_of_week SMALLINT    NOT NULL DEFAULT 6,
    time_of_day TIME        NOT NULL DEFAULT '02:00',
    updated_by  VARCHAR(64) NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_backup_schedule_single CHECK (id = 1),
    CONSTRAINT ck_backup_schedule_dow    CHECK (day_of_week BETWEEN 0 AND 6)
);
INSERT INTO kepware_monitor.backup_schedule (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

COMMENT ON TABLE  kepware_monitor.backup_schedule             IS '排程備份設定：全系統只有一列（id 固定為 1），套用到所有啟用的 Kepware Server；由網站「專案備份」頁修改，背景服務每輪讀取';
COMMENT ON COLUMN kepware_monitor.backup_schedule.id          IS '固定為 1（只允許一列）';
COMMENT ON COLUMN kepware_monitor.backup_schedule.day_of_week IS '每週執行的星期：0 週一、1 週二、2 週三、3 週四、4 週五、5 週六、6 週日（預設 6）';
COMMENT ON COLUMN kepware_monitor.backup_schedule.time_of_day IS '當天開始執行的時間（台北時間，時:分；預設 02:00）；到達此時間後的第一輪監控才會觸發';
COMMENT ON COLUMN kepware_monitor.backup_schedule.updated_by  IS '最後修改者的工號；初始資料為空字串';
COMMENT ON COLUMN kepware_monitor.backup_schedule.updated_at  IS '最後修改時間（帶時區）';


-- ----------------------------------------------------------------------------
-- 三、即時狀態（背景服務每輪更新，網站 Dashboard 讀取）
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS kepware_monitor.connection_status (
    server_name          VARCHAR(100) PRIMARY KEY,
    is_connected         BOOLEAN      NOT NULL DEFAULT FALSE,
    consecutive_failures INTEGER      NOT NULL DEFAULT 0,
    last_connected_at    TIMESTAMPTZ,
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE  kepware_monitor.connection_status                      IS 'OPC UA 連線即時狀態：每台 Kepware Server 一列，背景服務每輪覆寫；網站 Dashboard 只讀取此表，不直接連 OPC';
COMMENT ON COLUMN kepware_monitor.connection_status.server_name          IS 'Kepware Server 名稱（主鍵），對應設定檔 [OPC] Servers 的名稱';
COMMENT ON COLUMN kepware_monitor.connection_status.is_connected         IS '目前是否連線正常（TRUE 連線中／FALSE 斷線）';
COMMENT ON COLUMN kepware_monitor.connection_status.consecutive_failures IS '連續重連失敗的輪數；連線恢復後歸零（用於決定是否升級告警）';
COMMENT ON COLUMN kepware_monitor.connection_status.last_connected_at    IS '最後一次確認連線正常的時間（帶時區）；從未連上為 NULL';
COMMENT ON COLUMN kepware_monitor.connection_status.updated_at           IS '背景服務最後更新此列的時間（帶時區）';

CREATE TABLE IF NOT EXISTS kepware_monitor.device_status (
    server_name   VARCHAR(100) NOT NULL,
    device_name   VARCHAR(200) NOT NULL,
    nodeid        VARCHAR(500) NOT NULL DEFAULT '',
    device_type   VARCHAR(20)  NOT NULL DEFAULT 'number',
    condition     VARCHAR(40),
    threshold     TEXT,
    counter       INTEGER      NOT NULL DEFAULT 0,
    accumulate    INTEGER      NOT NULL DEFAULT 1,
    is_enabled    BOOLEAN      NOT NULL DEFAULT TRUE,
    is_alert      BOOLEAN      NOT NULL DEFAULT FALSE,
    last_alert_at TIMESTAMPTZ,
    diagnostic    TEXT,
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (server_name, device_name, nodeid)
);

COMMENT ON TABLE  kepware_monitor.device_status               IS '設備即時狀態：每個監控設備一列，背景服務每輪覆寫（監控點位清單移除的設備會一併刪除）；網站 Dashboard 只讀取此表';
COMMENT ON COLUMN kepware_monitor.device_status.server_name   IS 'Kepware Server 名稱：實際讀取此設備的連線名稱（主鍵之一）';
COMMENT ON COLUMN kepware_monitor.device_status.device_name   IS '設備名稱：監控點位清單的 Name 欄（主鍵之一）';
COMMENT ON COLUMN kepware_monitor.device_status.nodeid        IS 'OPC UA NodeId：監控點位清單的 NodeId 欄（主鍵之一；同名設備以 NodeId 區分）';
COMMENT ON COLUMN kepware_monitor.device_status.device_type   IS '設備類型：number 數值／bool 布林／log 僅記錄';
COMMENT ON COLUMN kepware_monitor.device_status.condition     IS '判斷條件：監控點位清單 Condition 欄的值（greater、less、equal、not_equal、unchanged、true、false 等）';
COMMENT ON COLUMN kepware_monitor.device_status.threshold     IS '目前設定的閾值（以文字儲存）；未設定為 NULL';
COMMENT ON COLUMN kepware_monitor.device_status.counter       IS '目前累計異常次數（連續判定異常的輪數）';
COMMENT ON COLUMN kepware_monitor.device_status.accumulate    IS '累計達幾次才派報：監控點位清單 CountNeeded 欄，最小為 1';
COMMENT ON COLUMN kepware_monitor.device_status.is_enabled    IS '此設備是否啟用監控：監控點位清單 Enable 欄（TRUE 啟用／FALSE 停用）';
COMMENT ON COLUMN kepware_monitor.device_status.is_alert      IS '目前是否處於異常狀態（啟用且累計次數已達 accumulate）';
COMMENT ON COLUMN kepware_monitor.device_status.last_alert_at IS '最後一次派報時間（帶時區）；從未派報為 NULL';
COMMENT ON COLUMN kepware_monitor.device_status.diagnostic    IS '最近一次診斷訊息；沒有診斷為 NULL';
COMMENT ON COLUMN kepware_monitor.device_status.updated_at    IS '背景服務最後更新此列的時間（帶時區）';


-- ----------------------------------------------------------------------------
-- 四、人員與權限（AD 登入成功不等於開通；有名單才能使用）
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS kepware_monitor.person (
    account      VARCHAR(64)  PRIMARY KEY,
    display_name VARCHAR(120) NOT NULL DEFAULT '',
    email        VARCHAR(200) NOT NULL DEFAULT '',
    active       BOOLEAN      NOT NULL DEFAULT TRUE,
    roles        JSONB        NOT NULL DEFAULT '[]',
    version      INTEGER      NOT NULL DEFAULT 1,
    updated_by   VARCHAR(64)  NOT NULL DEFAULT '',
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ck_person_roles_array CHECK (jsonb_typeof(roles) = 'array')
);

COMMENT ON TABLE  kepware_monitor.person              IS '平台人員與權限：以工號為主鍵，記錄誰已開通本系統與其角色；角色由系統管理員指派，不取自 AD 群組；員工身分以唯讀的員工資料表 base.kh_ad_employees 為準';
COMMENT ON COLUMN kepware_monitor.person.account      IS '工號（主鍵）：採用員工資料表的寫法，比對時不分大小寫；登入帳號去掉網域後即為此值';
COMMENT ON COLUMN kepware_monitor.person.display_name IS '顯示姓名：儲存時從員工資料表帶入的快照（員工離職後仍看得出是誰）';
COMMENT ON COLUMN kepware_monitor.person.email        IS 'Email：儲存時從員工資料表帶入的快照';
COMMENT ON COLUMN kepware_monitor.person.active       IS '是否啟用（TRUE 可使用／FALSE 停用：保留紀錄但不能使用本系統）；員工離職不會自動停用，由管理員決定';
COMMENT ON COLUMN kepware_monitor.person.roles        IS '角色清單（JSON 陣列）：viewer 檢視者（看 Dashboard、歷史、告警）／admin 系統管理員（另可改設定、點位、人員、備份）';
COMMENT ON COLUMN kepware_monitor.person.version      IS '版本號：每次修改加 1，對應 person_history 的版本';
COMMENT ON COLUMN kepware_monitor.person.updated_by   IS '最後修改者的工號；系統初始化為空字串';
COMMENT ON COLUMN kepware_monitor.person.updated_at   IS '最後修改時間（帶時區）';

CREATE TABLE IF NOT EXISTS kepware_monitor.person_history (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account    VARCHAR(64) NOT NULL,
    version    INTEGER     NOT NULL,
    snapshot   JSONB       NOT NULL,
    reason     TEXT        NOT NULL,
    changed_by VARCHAR(64) NOT NULL,
    view_as    VARCHAR(32) NOT NULL DEFAULT '',
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_person_history_version UNIQUE (account, version)
);

COMMENT ON TABLE  kepware_monitor.person_history            IS '人員權限異動紀錄：每次修改 person 就新增一筆完整快照與理由；只新增、不可修改、不可刪除（資料庫觸發器強制）';
COMMENT ON COLUMN kepware_monitor.person_history.id         IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.person_history.account    IS '被修改人員的工號（對應 person.account）；不設外鍵，人員資料異動不影響歷史';
COMMENT ON COLUMN kepware_monitor.person_history.version    IS '此快照的版本號，與 account 組成唯一鍵';
COMMENT ON COLUMN kepware_monitor.person_history.snapshot   IS '修改後 person 整列的完整快照（JSON）';
COMMENT ON COLUMN kepware_monitor.person_history.reason     IS '修改理由（必填）';
COMMENT ON COLUMN kepware_monitor.person_history.changed_by IS '操作者的工號';
COMMENT ON COLUMN kepware_monitor.person_history.view_as    IS '管理員以「角色檢視模式」操作時，記錄所檢視的角色；一般操作為空字串';
COMMENT ON COLUMN kepware_monitor.person_history.changed_at IS '異動時間（帶時區）';

CREATE TABLE IF NOT EXISTS kepware_monitor.audit_log (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    account     VARCHAR(64) NOT NULL DEFAULT '',
    action      VARCHAR(40) NOT NULL,
    result      VARCHAR(20) NOT NULL DEFAULT 'success',
    source_ip   VARCHAR(64) NOT NULL DEFAULT '',
    detail      JSONB
);
CREATE INDEX IF NOT EXISTS idx_audit_log_ts
    ON kepware_monitor.audit_log (occurred_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_account
    ON kepware_monitor.audit_log (account, occurred_at);

COMMENT ON TABLE  kepware_monitor.audit_log             IS '稽核紀錄：登入與權限相關操作（登入成功／失敗、被拒絕、人員權限異動）；只新增、不可修改、不可刪除（資料庫觸發器強制），不納入每日清理';
COMMENT ON COLUMN kepware_monitor.audit_log.id          IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.audit_log.occurred_at IS '發生時間（帶時區）';
COMMENT ON COLUMN kepware_monitor.audit_log.account     IS '操作者工號；登入失敗時為嘗試登入的帳號，無法判斷時為空字串（不記錄密碼）';
COMMENT ON COLUMN kepware_monitor.audit_log.action      IS '動作代碼：login_success 登入成功／login_failed 登入失敗／logout 登出／forbidden 被拒絕（403）／person_save 修改人員權限';
COMMENT ON COLUMN kepware_monitor.audit_log.result      IS '結果：success 成功／denied 被拒絕／failed 失敗';
COMMENT ON COLUMN kepware_monitor.audit_log.source_ip   IS '來源 IP；取不到為空字串';
COMMENT ON COLUMN kepware_monitor.audit_log.detail      IS '補充資訊（JSON）：登入方式（sso／password）、被拒絕的路徑與所需角色、異動摘要等；不放密碼與 token';

-- 異動紀錄與稽核紀錄不可改、不可刪（資料庫層擋，不只靠程式與權限）
CREATE OR REPLACE FUNCTION kepware_monitor.reject_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% 為不可變紀錄，不可修改或刪除', TG_TABLE_NAME;
END;
$$;
COMMENT ON FUNCTION kepware_monitor.reject_change() IS '不可變紀錄的保護觸發函式：任何 UPDATE、DELETE、TRUNCATE 都會被拒絕（用於 person_history、audit_log）';

DROP TRIGGER IF EXISTS person_history_immutable ON kepware_monitor.person_history;
CREATE TRIGGER person_history_immutable BEFORE UPDATE OR DELETE ON kepware_monitor.person_history
    FOR EACH ROW EXECUTE FUNCTION kepware_monitor.reject_change();
DROP TRIGGER IF EXISTS person_history_no_truncate ON kepware_monitor.person_history;
CREATE TRIGGER person_history_no_truncate BEFORE TRUNCATE ON kepware_monitor.person_history
    FOR EACH STATEMENT EXECUTE FUNCTION kepware_monitor.reject_change();

DROP TRIGGER IF EXISTS audit_log_immutable ON kepware_monitor.audit_log;
CREATE TRIGGER audit_log_immutable BEFORE UPDATE OR DELETE ON kepware_monitor.audit_log
    FOR EACH ROW EXECUTE FUNCTION kepware_monitor.reject_change();
DROP TRIGGER IF EXISTS audit_log_no_truncate ON kepware_monitor.audit_log;
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON kepware_monitor.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION kepware_monitor.reject_change();


-- ----------------------------------------------------------------------------
-- 五、Migration 版本紀錄（由 Migration 執行程式維護）
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS kepware_monitor.schema_migrations (
    version    VARCHAR(100) PRIMARY KEY,
    applied_at TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE  kepware_monitor.schema_migrations            IS 'Migration 版本紀錄：每套用一支 Migration 檔寫一筆，用來避免重複套用；由 Migration 執行程式維護，請勿手動修改';
COMMENT ON COLUMN kepware_monitor.schema_migrations.version    IS 'Migration 檔名（不含副檔名），例如 0001_initial（主鍵）';
COMMENT ON COLUMN kepware_monitor.schema_migrations.applied_at IS '套用時間（帶時區）';
