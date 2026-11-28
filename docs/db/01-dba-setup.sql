-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本（草稿）
--
-- 由 DBA（具建立角色與 Schema 權限者）在目標資料庫執行一次。
-- 執行順序：先跑本檔，再用 migrator 帳號跑 migrations/0001_initial.sql
--           （先 SET ROLE kepware_monitor_owner）。
--
-- 注意：
--   * 本檔是依 python-iis-deploy-standard 的角色模型整理的草稿。部門以
--     「IIS 部署助手」的 db-scripts 依 deployment.json 產生的腳本為準；
--     兩者不一致時以部署助手產生者為準，並請告知，以便修正本草稿。
--   * 密碼一律由 DBA 設定，這裡只放佔位字樣 <由DBA設定>，請勿把真實密碼寫回
--     這個檔案或提交到 Git。
--   * 本腳本不更動 PUBLIC 與其他系統的權限（部門共用資料庫的作法）。
--   * 若系統名稱改變，Schema 與角色前綴都要一併更換（全檔取代 kepware_monitor）。
-- ============================================================================


-- ----------------------------------------------------------------------------
-- 1. 角色（五個；報表帳號目前不需要）
-- ----------------------------------------------------------------------------

CREATE ROLE kepware_monitor_owner NOLOGIN;
COMMENT ON ROLE kepware_monitor_owner IS 'Kepware 監控系統（kepware_monitor）：擁有 Schema 與所有資料表，不可登入；只供 migrator 以 SET ROLE 切換使用';

CREATE ROLE kepware_monitor_rw NOLOGIN;
COMMENT ON ROLE kepware_monitor_rw IS 'Kepware 監控系統（kepware_monitor）：讀寫群組，不可登入；對本系統 Schema 的資料表有 SELECT／INSERT／UPDATE／DELETE，權限只授予此群組，服務帳號加入此群組';

CREATE ROLE kepware_monitor_ro NOLOGIN;
COMMENT ON ROLE kepware_monitor_ro IS 'Kepware 監控系統（kepware_monitor）：唯讀群組，不可登入；對本系統 Schema 的資料表只有 SELECT（目前沒有成員，預留給日後報表或稽核用途）';

CREATE ROLE kepware_monitor_migrator LOGIN NOINHERIT PASSWORD '<由DBA設定>';
COMMENT ON ROLE kepware_monitor_migrator IS 'Kepware 監控系統（kepware_monitor）：部署時執行 Migration 的登入帳號，可 SET ROLE 成 kepware_monitor_owner，不繼承其權限；只在部署與手動建表時使用，網站與服務不得使用';

CREATE ROLE kepware_monitor_svc LOGIN PASSWORD '<由DBA設定>';
COMMENT ON ROLE kepware_monitor_svc IS 'Kepware 監控系統（kepware_monitor）：網站與背景服務共用的連線帳號，屬於 kepware_monitor_rw；.env 的 DATABASE_URL 使用此帳號；不可建立或修改資料表';

GRANT kepware_monitor_owner TO kepware_monitor_migrator;   -- 允許 SET ROLE（migrator 為 NOINHERIT，不會自動取得 owner 權限）
GRANT kepware_monitor_rw    TO kepware_monitor_svc;


-- ----------------------------------------------------------------------------
-- 2. Schema 與預設權限
-- ----------------------------------------------------------------------------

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

-- 服務帳號預設用本系統 Schema（程式仍以 schema.table 完整名稱撰寫，不依賴此設定）
ALTER ROLE kepware_monitor_svc SET search_path = kepware_monitor;


-- ----------------------------------------------------------------------------
-- 3. 共用資料唯讀：員工資料表（人員與權限頁用來查姓名、Email、部門）
--    對應 deployment.json 的 database.sharedReads；只讀，不授予寫入。
-- ----------------------------------------------------------------------------

GRANT USAGE  ON SCHEMA base            TO kepware_monitor_rw;
GRANT SELECT ON base.kh_ad_employees   TO kepware_monitor_rw;


-- ----------------------------------------------------------------------------
-- 4. 建表之後再執行（稽核與異動紀錄的保險）
--    資料庫觸發器已拒絕 UPDATE／DELETE／TRUNCATE；這裡再撤銷權限，
--    讓錯誤在權限層就被擋下（雙重保護）。
--    migrations/0001_initial.sql 執行完成後才能執行本段。
-- ----------------------------------------------------------------------------

-- REVOKE UPDATE, DELETE, TRUNCATE ON kepware_monitor.audit_log      FROM kepware_monitor_rw;
-- REVOKE UPDATE, DELETE, TRUNCATE ON kepware_monitor.person_history FROM kepware_monitor_rw;
