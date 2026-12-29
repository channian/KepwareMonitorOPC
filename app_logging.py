"""檔案 log 設定（網站與背景服務各用自己的檔名，寫到 APP_LOG_DIR）。"""
import logging
import os
import time
from logging.handlers import TimedRotatingFileHandler

_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"


def setup_logging(file_name, log_path, debug=False, console=True, keep_days=7):
    """設定 root logger：每天午夜滾動的檔案（保留 keep_days 份）加主控台；重複呼叫不會重複加 handler。

    回傳 log 檔的完整路徑。
    """
    os.makedirs(log_path, exist_ok=True)
    full_path = os.path.join(log_path, file_name)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    formatter = logging.Formatter(_FORMAT)

    already = any(isinstance(h, TimedRotatingFileHandler)
                  and os.path.abspath(h.baseFilename) == os.path.abspath(full_path) for h in root.handlers)
    if not already:
        handler = TimedRotatingFileHandler(full_path, when="midnight", interval=1,
                                           backupCount=keep_days, encoding="utf-8")
        handler.setFormatter(formatter)
        root.addHandler(handler)
        if console and not any(type(h) is logging.StreamHandler for h in root.handlers):
            stream = logging.StreamHandler()
            stream.setFormatter(formatter)
            root.addHandler(stream)
    return full_path


def clean_old_logs(log_path, days=7):
    """刪除超過天數的舊 log 檔。"""
    cutoff = time.time() - days * 86400
    for filename in os.listdir(log_path):
        path = os.path.join(log_path, filename)
        if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
            try:
                os.remove(path)
                logging.info(f"刪除舊 log: {filename}")
            except Exception as e:
                logging.warning(f"刪除失敗 {filename}: {e}")
