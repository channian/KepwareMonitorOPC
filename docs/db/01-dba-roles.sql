-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本 ① 角色（草稿）
--
-- 本系統使用部門共用資料庫 "CIM"，**不建立資料庫**，也不更動 PUBLIC 與其他系統的權限。
-- 角色屬於整個資料庫叢集（不屬於某個資料庫），所以這支腳本連到哪個資料庫都可以；
-- 為了與後面的腳本一致，建議連到 "CIM" 執行。
-- 執行者：DBA（需要建立角色的權限）。
-- 執行順序：01 → 02 → 03 → （Migration）→ 04。完整說明見手冊「03 維運手冊」第 4 節。
--
-- 注意：
--   * 草稿：部門「IIS 部署助手」的 db-scripts 依 deployment.json 產生的腳本才是
--     正式版本；兩者不一致時以部署助手產生者為準，並請告知以便修正本草稿。
--   * 密碼只放佔位字樣 <由DBA設定>，請勿把真實密碼寫回這個檔案或提交到 Git。
--   * 資料庫名稱 CIM 是大寫；在 SQL 裡要寫成 "CIM"（加雙引號）才會對到大寫名稱。
--     連線字串與 psql 的 -d 參數是 libpq 的參數，不是 SQL，大小寫要與資料庫實際名稱一致，
--     但不用加引號。若實際的資料庫名稱是小寫 cim，請把腳本內的 "CIM" 改成 cim。
--   * 若系統名稱改變，Schema 與角色名稱要一起更換。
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
-- 2. 連線權限
--    共用資料庫通常已對 PUBLIC 開放連線；這裡明確授予本系統兩個登入帳號，
--    即使日後 DBA 收緊 PUBLIC 也不受影響。不使用 REVOKE，不影響其他系統。
-- ----------------------------------------------------------------------------

GRANT CONNECT ON DATABASE "CIM" TO kepware_monitor_migrator, kepware_monitor_svc;
