-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本 ③ 員工資料表（草稿）
--
-- 為什麼需要這一步：
--   「人員與權限」頁要從員工資料表 base.kh_ad_employees 查姓名、Email、部門，並以它
--   為準檢查工號。這張表在部門的共用資料庫；本系統用專屬資料庫，而 PostgreSQL 的
--   一個連線只能查一個資料庫，不能直接跨資料庫查詢，所以要讓這張表「出現在」
--   KepwareMonitor 資料庫的 base Schema 裡。本系統對它只有唯讀（SELECT）。
--
-- 執行位置：連到 "KepwareMonitor" 資料庫。執行者：DBA（建立擴充需要超級使用者）。
-- 二擇一（由 DBA 決定）：
--   方案 A：外部資料表（postgres_fdw）——即時連到共用資料庫，不另存一份資料。
--           本檔下方已寫好，並已在 PostgreSQL 16 實測。
--   方案 B：DBA 自行在 base Schema 建立同名資料表並定期同步一份；
--           欄位需涵蓋設定檔 employees.columns 對應的欄位（工號、姓名、Email、部門、職稱、主管工號）。
--
-- 注意：密碼只放佔位字樣；尖括號 <...> 的內容都要由 DBA 填入。
-- ============================================================================


-- ----------------------------------------------------------------------------
-- 方案 A 前置（由「共用資料庫」的 DBA 先做，在共用資料庫執行；這裡只列出需要什麼）：
--   CREATE ROLE <唯讀帳號> LOGIN PASSWORD '<由DBA設定>';
--   GRANT CONNECT ON DATABASE <共用庫名稱> TO <唯讀帳號>;
--   GRANT USAGE  ON SCHEMA base            TO <唯讀帳號>;
--   GRANT SELECT ON base.kh_ad_employees   TO <唯讀帳號>;
-- 另外：共用庫必須「要求密碼驗證」（pg_hba.conf 不能是 trust），否則 postgres_fdw 會拒絕
-- 非超級使用者的連線（錯誤訊息：password is required）。
-- ----------------------------------------------------------------------------

CREATE EXTENSION IF NOT EXISTS postgres_fdw;

CREATE SCHEMA base;

CREATE SERVER dept_shared
    FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (host '<共用庫主機>', port '<共用庫埠號，通常 5432>', dbname '<共用庫名稱>');

-- 使用者對應（postgres_fdw 以「目前執行查詢的帳號」找對應，建在群組角色上不會生效）：
--   * kepware_monitor_svc：日後實際查詢員工資料表的帳號。
--   * 執行這支腳本的 DBA 帳號：IMPORT FOREIGN SCHEMA 是以 DBA 自己的身分連到共用庫讀取
--     欄位定義，所以 DBA 也需要一個對應；匯入完成後即可刪除（見下方）。
CREATE USER MAPPING FOR CURRENT_USER
    SERVER dept_shared
    OPTIONS (user '<唯讀帳號>', password '<由DBA設定>');

CREATE USER MAPPING FOR kepware_monitor_svc
    SERVER dept_shared
    OPTIONS (user '<唯讀帳號>', password '<由DBA設定>');

IMPORT FOREIGN SCHEMA base LIMIT TO (kh_ad_employees)
    FROM SERVER dept_shared INTO base;

-- 匯入完成，DBA 自己的對應不再需要（日後要重新匯入時再建立）
DROP USER MAPPING FOR CURRENT_USER SERVER dept_shared;

-- 只給讀取。服務帳號透過 kepware_monitor_rw 取得；本系統不寫入員工資料表
GRANT USAGE  ON SCHEMA base          TO kepware_monitor_rw;
GRANT SELECT ON base.kh_ad_employees TO kepware_monitor_rw;
