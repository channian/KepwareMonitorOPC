"""背景服務（kepware-monitor-worker）：OPC 讀值、Kepware 事件與操作輪詢、排程與手動備份、
寄信佇列重試、每日清理。網站是獨立程序（web.api:app），兩者只透過資料庫交接。

啟動：python kepware_monitor.py
"""
import asyncio
import configparser
import logging
import sys

import app_config
import app_logging
from monitor_manager import MonitorManager


# =========================
# 設定檔讀取（不在匯入時執行：匯入這個模組不會讀檔、不會寫 log，部署助手的載入檢查才不會因缺設定檔失敗）
# =========================
def load_config():
    """讀 settings.ini；找不到就直接結束並說明原因（設定錯誤重試也修不好，交給服務管理員處理）。"""
    path = app_config.settings_file()
    config = configparser.ConfigParser()
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            config.read_file(f)
    except FileNotFoundError:
        # 給部署的人看得懂的訊息；路徑可由 .env 的 MONITOR_SETTINGS_FILE 指定
        raise SystemExit(f"找不到設定檔 {path}，請確認 .env 的 MONITOR_SETTINGS_FILE")
    return config


def setup_logging(config):
    """設定 log，回傳 log 資料夾。"""
    log_path = str(app_config.log_dir(config))
    app_logging.setup_logging("kepware_device_monitor.log", log_path,
                              debug=config.getboolean("Log", "Debug", fallback=True))
    return log_path


# =========================
# 主程式
# =========================
async def main(config, log_path):
    logging.info(f"Kepware 監控背景服務啟動中...（版本 {app_config.APP_VERSION}）")

    # 清理舊 log
    app_logging.clean_old_logs(log_path, days=7)

    manager = None
    fatal_error = False

    try:
        logging.info("初始化 MonitorManager...")
        manager = MonitorManager(config)
        logging.info("MonitorManager 初始化完成")

        # 啟動監控（網站是獨立程序，不在這裡啟動）
        await manager.start()

    except KeyboardInterrupt:
        # 使用者主動停止，屬正常結束（exit 0），WinSW 不應重啟
        logging.info("收到中斷信號，正在停止...")
    except Exception as e:
        # 非預期的致命例外：記錄後標記，待 finally 清理完成再以非零 exit code 結束，
        # 讓 WinSW 的 restart 策略能接手重啟，而不是被當成「正常停止」靜默死亡
        logging.exception(f"發生嚴重錯誤: {e}")
        fatal_error = True
    finally:
        # 斷開所有 OPC 連線
        if manager and manager.connections:
            for name, conn in manager.connections.items():
                try:
                    await conn.disconnect()
                    logging.info(f"[{name}] 已斷開連接")
                except Exception:
                    pass
        logging.info("監控背景服務已停止")

    # 清理已完成，若是致命例外導致結束，以非零 exit code 退出交由 WinSW 重啟。
    # KeyboardInterrupt 不會設 fatal_error，維持正常退出（exit 0）。
    if fatal_error:
        logging.error("因致命例外結束，以 exit code 1 退出（交由 WinSW 重啟服務）")
        sys.exit(1)


def run():
    """服務進入點：讀設定、設定 log、執行主迴圈。"""
    config = load_config()
    log_path = setup_logging(config)
    try:
        asyncio.run(main(config, log_path))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
