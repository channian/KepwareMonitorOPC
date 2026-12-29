-- ============================================================================
-- 查詢用（唯讀）：列出員工資料表 base.kh_ad_employees 的欄位名稱與型別
--
-- 用途：確認「人員與權限」要用的欄位名稱。把結果的「欄位名稱」貼給開發者即可，
--       不需要貼任何員工的個人資料。
-- 執行位置：連到共用資料庫 "CIM"；任何能讀這張表的帳號都可以。
-- ============================================================================

SELECT ordinal_position AS 順序, column_name AS 欄位名稱, data_type AS 型別
FROM information_schema.columns
WHERE table_schema = 'base' AND table_name = 'kh_ad_employees'
ORDER BY ordinal_position;

-- 若有「在職／離職」的狀態欄位，再查它有哪些值（把 status 換成實際的欄位名稱）：
-- SELECT status, count(*) FROM base.kh_ad_employees GROUP BY status ORDER BY 2 DESC;
