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
-- 程式預計讀取的欄位（程式尚未實作）：
--   工號 empno、姓名 empname（使用者已確認）；
--   Email email、部門 department_name、職稱 title、主管工號 manager_empno
--   （以上四個沿用部門標準的預設名稱，尚未向 DBA 確認；若與實際不同請告知）
