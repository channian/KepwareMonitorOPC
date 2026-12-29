-- ============================================================================
-- Kepware 監控系統：DBA 建置腳本 ③ 員工資料表的讀取授權（草稿）
--
-- 「人員與權限」頁要從員工資料表 base.kh_ad_employees 查姓名、Email、部門，並以它為準
-- 檢查工號。這張表由同事維護、定期從公司主檔更新，就在共用資料庫 "CIM" 的 base Schema，
-- 與本系統同一個資料庫，所以不需要外部資料表或複製資料，只要授予讀取權。
-- 本系統對它**只有唯讀**（SELECT），不修改、不建立、不刪除。
--
-- 執行位置：連到共用資料庫 "CIM"。執行者：DBA。
-- 前置：01 已執行（角色存在）；base.kh_ad_employees 已存在。
-- ============================================================================

GRANT USAGE  ON SCHEMA base          TO kepware_monitor_rw;
GRANT SELECT ON base.kh_ad_employees TO kepware_monitor_rw;

-- 驗證（選用）：以服務帳號身分應該查得到，且寫入會被拒絕
--   SELECT count(*) FROM base.kh_ad_employees;
--
-- 程式讀取的欄位（已由使用者提供實際欄位清單確認）：
--   工號 empno、姓名 empname、Email email、部門 department_name、職稱 title
--   表內另有 manager_empno、updated_at、department_code，本系統不讀取；
--   GRANT 是整張表的 SELECT，服務帳號仍然不能寫入。
