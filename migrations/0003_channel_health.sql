-- ============================================================================
-- Kepware 監控系統：Channel 健康頁（設備即時狀態多四個欄位）
--
-- 背景服務每輪把「這個點位最後讀到什麼」一併寫進 device_status，網站「Channel 健康」頁讀取；
-- 另外存放點位清單選填欄位 Group（強制指定分類）。可重複執行；不需要重新授權（資料表權限涵蓋新欄位）。
-- ============================================================================

ALTER TABLE kepware_monitor.device_status
    ADD COLUMN IF NOT EXISTS group_name   VARCHAR(20),
    ADD COLUMN IF NOT EXISTS last_value   TEXT,
    ADD COLUMN IF NOT EXISTS last_read_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_read_ok BOOLEAN;

COMMENT ON COLUMN kepware_monitor.device_status.group_name   IS '強制指定的分類：監控點位清單選填欄位 Group 的值（channel 設備通訊、tag 單點數據、system 系統指標）；空白表示依 NodeId 自動分類';
COMMENT ON COLUMN kepware_monitor.device_status.last_value   IS '最近一次讀到的值（以文字儲存）；讀值失敗或尚未讀過為 NULL';
COMMENT ON COLUMN kepware_monitor.device_status.last_read_at IS '最近一次讀值的時間（帶時區）；尚未讀過為 NULL（Channel 健康頁會顯示為無法判斷）';
COMMENT ON COLUMN kepware_monitor.device_status.last_read_ok IS '最近一次讀值是否成功（TRUE 讀到值／FALSE 讀不到，例如 Tag 不存在）；尚未讀過為 NULL';
