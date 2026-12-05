-- ============================================================================
-- Kepware 監控系統：憑證到期監控（資料表）
--
-- 一列＝一個被監控的憑證對象。背景服務定期讀取各台 Kepware 的 OPC UA 伺服器憑證、
-- 每個 OPC UA Channel 連到的遠端伺服器憑證、HTTPS 憑證，寫進這張表；網站「憑證」頁讀取並顯示。
-- 協定讀不到的憑證（例如 Trusted Client）由管理員在網頁手動登錄（來源 manual）。
--
-- 這支只建立本系統 Schema 內的表（Schema 由 DBA 建立，見 docs/db/）。可重複執行。
-- ============================================================================

CREATE TABLE IF NOT EXISTS kepware_monitor.certificate_status (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    server_name     VARCHAR(100) NOT NULL,
    category        VARCHAR(20)  NOT NULL,
    target_name     VARCHAR(200) NOT NULL,
    endpoint        TEXT         NOT NULL DEFAULT '',
    source          VARCHAR(20)  NOT NULL DEFAULT 'config',
    subject         TEXT,
    not_before      TIMESTAMPTZ,
    not_after       TIMESTAMPTZ,
    fingerprint     VARCHAR(64),
    check_status    VARCHAR(20)  NOT NULL DEFAULT 'pending',
    error_msg       TEXT,
    note            TEXT         NOT NULL DEFAULT '',
    last_checked_at TIMESTAMPTZ,
    last_ok_at      TIMESTAMPTZ,
    updated_by      VARCHAR(64)  NOT NULL DEFAULT '',
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_certificate_status_target UNIQUE (server_name, category, target_name, endpoint),
    CONSTRAINT ck_certificate_status_category CHECK (category IN ('server', 'channel', 'https', 'manual')),
    CONSTRAINT ck_certificate_status_source CHECK (source IN ('config', 'discovered', 'manual')),
    CONSTRAINT ck_certificate_status_check CHECK (check_status IN ('pending', 'ok', 'unreachable', 'no_certificate', 'error'))
);

CREATE INDEX IF NOT EXISTS idx_certificate_status_not_after ON kepware_monitor.certificate_status (not_after);

COMMENT ON TABLE  kepware_monitor.certificate_status                 IS '憑證到期監控：每個被監控的憑證對象一列（Kepware 的 OPC UA 伺服器憑證、各 Channel 連到的遠端 OPC UA 伺服器憑證、HTTPS 憑證、手動登錄的憑證）；背景服務定期更新，網站「憑證」頁顯示';
COMMENT ON COLUMN kepware_monitor.certificate_status.id              IS '流水號（主鍵）';
COMMENT ON COLUMN kepware_monitor.certificate_status.server_name     IS 'Kepware Server 名稱（對應設定檔 [OPC] Servers 的名稱）';
COMMENT ON COLUMN kepware_monitor.certificate_status.category        IS '憑證類別：server＝Kepware 本身的 OPC UA 伺服器憑證；channel＝Channel 連到的遠端 OPC UA 伺服器憑證；https＝HTTPS 憑證（Config API、API Gateway…）；manual＝手動登錄（例如 Trusted Client）';
COMMENT ON COLUMN kepware_monitor.certificate_status.target_name     IS '顯示名稱：Channel.Device 名稱、服務名稱，或手動登錄時填的名稱';
COMMENT ON COLUMN kepware_monitor.certificate_status.endpoint        IS '檢查的位址，例如 opc.tcp://主機:4840 或 https://主機:57412；手動登錄的可為空';
COMMENT ON COLUMN kepware_monitor.certificate_status.source          IS '這一列怎麼來的：config＝設定檔；discovered＝由 Config API 自動列舉；manual＝管理員在網頁手動登錄';
COMMENT ON COLUMN kepware_monitor.certificate_status.subject         IS '憑證主體（Subject）';
COMMENT ON COLUMN kepware_monitor.certificate_status.not_before      IS '憑證生效時間（帶時區）';
COMMENT ON COLUMN kepware_monitor.certificate_status.not_after       IS '憑證到期時間（帶時區）；讀不到憑證時為空';
COMMENT ON COLUMN kepware_monitor.certificate_status.fingerprint     IS '憑證指紋（SHA-256，十六進位）；憑證換新後會改變，用來讓到期提醒重新計算';
COMMENT ON COLUMN kepware_monitor.certificate_status.check_status    IS '最近一次檢查結果：pending＝尚未檢查；ok＝讀到憑證；unreachable＝連不上；no_certificate＝連得上但沒有憑證；error＝其他錯誤；手動登錄的永遠是 ok';
COMMENT ON COLUMN kepware_monitor.certificate_status.error_msg       IS '檢查失敗的原因（不含帳號密碼）';
COMMENT ON COLUMN kepware_monitor.certificate_status.note            IS '備註（手動登錄時說明這張憑證是哪個系統的）';
COMMENT ON COLUMN kepware_monitor.certificate_status.last_checked_at IS '最近一次檢查時間（帶時區）';
COMMENT ON COLUMN kepware_monitor.certificate_status.last_ok_at      IS '最近一次成功讀到憑證的時間（帶時區）';
COMMENT ON COLUMN kepware_monitor.certificate_status.updated_by      IS '最後修改者的工號；背景服務寫入時為空，手動登錄時為管理員工號';
COMMENT ON COLUMN kepware_monitor.certificate_status.updated_at      IS '最後更新時間（帶時區）';
