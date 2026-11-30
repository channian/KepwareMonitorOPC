-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本 ② Schema 與預設權限（草稿）
--
-- 執行位置：連到共用資料庫 "CIM"。
-- 執行者：DBA。
-- 前置：01-dba-roles.sql 已執行。只建立本系統的 Schema，不碰其他系統的物件。
-- ============================================================================

CREATE SCHEMA kepware_monitor AUTHORIZATION kepware_monitor_owner;
COMMENT ON SCHEMA kepware_monitor IS 'Kepware 監控系統：設備讀值歷史、Kepware 事件與操作紀錄、專案備份、即時狀態、人員權限與稽核';

GRANT USAGE ON SCHEMA kepware_monitor TO kepware_monitor_rw, kepware_monitor_ro;

-- owner 之後建立的表，自動授權給群組（Migration 內不需要寫 GRANT）
ALTER DEFAULT PRIVILEGES FOR ROLE kepware_monitor_owner IN SCHEMA kepware_monitor
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO kepware_monitor_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE kepware_monitor_owner IN SCHEMA kepware_monitor
    GRANT SELECT ON TABLES TO kepware_monitor_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE kepware_monitor_owner IN SCHEMA kepware_monitor
    GRANT USAGE, SELECT ON SEQUENCES TO kepware_monitor_rw;

-- 服務帳號在 CIM 預設使用本系統 Schema（程式仍以 schema.table 完整名稱撰寫，不依賴此設定）
ALTER ROLE kepware_monitor_svc IN DATABASE "CIM" SET search_path = kepware_monitor;
