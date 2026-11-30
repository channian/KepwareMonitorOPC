-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本 ④ 建表之後（草稿）
--
-- 執行位置：連到 "KepwareMonitor" 資料庫。執行者：DBA。
-- 前置：migrations/0001_initial.sql 已執行（表要先存在才能撤銷權限）。
--
-- 異動紀錄與稽核紀錄已有資料庫觸發器拒絕 UPDATE／DELETE／TRUNCATE；這裡再撤銷權限，
-- 讓錯誤在權限層就被擋下（雙重保護）。
-- ============================================================================

REVOKE UPDATE, DELETE, TRUNCATE ON kepware_monitor.audit_log      FROM kepware_monitor_rw;
REVOKE UPDATE, DELETE, TRUNCATE ON kepware_monitor.person_history FROM kepware_monitor_rw;
