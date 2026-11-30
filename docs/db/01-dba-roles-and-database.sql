-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本 ① 角色與專屬資料庫（草稿）
--
-- 執行位置：連到「postgres」維護用資料庫（不是 KepwareMonitor 裡面）。
-- 執行者：DBA（需要建立角色與資料庫的權限）。
-- 執行順序：01 → 02 → 03 → （Migration）→ 04。完整說明見手冊「03 維運手冊」第 4 節。
--
-- 注意：
--   * 草稿：部門「IIS 部署助手」的 db-scripts 依 deployment.json 產生的腳本才是
--     正式版本；兩者不一致時以部署助手產生者為準，並請告知以便修正本草稿。
--   * 密碼只放佔位字樣 <由DBA設定>，請勿把真實密碼寫回這個檔案或提交到 Git。
--   * 資料庫名稱 KepwareMonitor 含大寫，在 SQL 裡必須加雙引號 "KepwareMonitor"
--     （否則會被當成全小寫）。連線字串與 psql 的 -d 參數是 libpq 的參數，不是 SQL，
--     大小寫要與建立時一致，但不用加引號。
--   * 若系統名稱改變，Schema、角色與資料庫名稱要一起更換。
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
-- 2. 專屬資料庫
--    注意：CREATE DATABASE 不能與其他語句放在同一個交易裡。pgAdmin 的 Query Tool
--    預設可直接執行；若用腳本工具，請關閉「整個檔案包成一個交易」的設定。
--    資料庫必須是 UTF8（手冊、註解與資料都有中文）。若出現「encoding 與 locale 不相容」
--    的錯誤，請 DBA 依伺服器環境加上 LC_COLLATE／LC_CTYPE（需為可搭配 UTF8 的值）。
-- ----------------------------------------------------------------------------

CREATE DATABASE "KepwareMonitor" ENCODING 'UTF8' TEMPLATE template0;
COMMENT ON DATABASE "KepwareMonitor" IS 'Kepware 監控系統（kepware_monitor）專屬資料庫：設備讀值、Kepware 事件與操作紀錄、專案備份、即時狀態、人員權限與稽核';

-- 專屬資料庫：不開放給 PUBLIC，只有本系統的帳號能連線
REVOKE ALL ON DATABASE "KepwareMonitor" FROM PUBLIC;
GRANT CONNECT ON DATABASE "KepwareMonitor" TO kepware_monitor_migrator, kepware_monitor_svc;
