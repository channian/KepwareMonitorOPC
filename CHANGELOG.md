# 變更紀錄

格式：每個版本一節，新的在上面。版本號與 `deployment.json` 的 `version` 一致。

## 1.0.0（開發中，尚未發佈）

改造成符合部門部署標準（Windows Server＋IIS＋WinSW＋AD／SSO＋PostgreSQL）的第一個版本。

### 新增
- `app_config.py`：集中管理環境變數與檔案路徑（`APP_CONFIG_FILE`、`APP_LOG_DIR`、`APP_DATA_DIR`、`MONITOR_SETTINGS_FILE`、`MONITOR_TAGS_FILE` 等）；沒設定時維持原本的開發機位置。
- `.env.example`、`deployment.json`。
- PostgreSQL（部門共用資料庫 `CIM` 內的 Schema `kepware_monitor`）的建置檔案：`migrations/0001_initial.sql` 與 `docs/db/` 的 DBA 腳本、資料字典。
- 使用者手冊與維運手冊（`docs/manual/`）。

### 修正
- 推播 token 不再寫入資料庫、log 與測試推播畫面（一律遮蔽）。
- 設備識別鍵加入 Server，兩台 Kepware 的同名同 NodeId 設備不再互相覆蓋。

### 規劃中（尚未完成，完成後移到上面）
- 資料庫改用 PostgreSQL；寄信失敗重試並記錄。
- 事件時間依 UTC 處理。
- 補實作三項告警功能（自適應 Warning 閾值、Channel 異常累積、Tag 連續讀取失敗）。
- 網站與背景服務拆分、子路徑、`/health`、`/version`、`/api/heartbeat`。
- AD 帳密登入、Windows SSO、開通名單與人員頁。
