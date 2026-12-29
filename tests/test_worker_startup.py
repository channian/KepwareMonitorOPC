"""背景服務（kepware_monitor.py）的啟動行為：匯入不做事、設定錯誤立即結束並說明、連不上資料庫仍常駐。

部署助手的 SVC-02 在乾淨的檢查環境啟動服務；`selfTest: "load"` 只檢查「載入得了」，
所以匯入這個模組不能讀設定檔、不能寫 log，也不能因為缺設定而結束。
"""
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SETTINGS = """[OPC]
Servers = kepware_a|opc.tcp://127.0.0.1:1
[Mail]
SmtpServer = 127.0.0.1
Port = 1
From = a@b.c
To = it@example.com
[Monitor]
intervalSeconds = 5
[Tags]
File = tags.csv
[CertWatch]
Enable = false
[Log]
Debug = False
"""


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "AUTH_", "MONITOR_", "DATABASE", "MIGRATION"))}
    env.update({"PYTHONPATH": str(ROOT), "APP_ENV": "development", "AUTH_MODE": "mock",
                "APP_LOG_DIR": str(tmp_path / "logs"), "APP_DATA_DIR": str(tmp_path / "data"),
                "MONITOR_SETTINGS_FILE": str(tmp_path / "settings.ini"), "MONITOR_TAGS_FILE": str(tmp_path / "tags.csv"),
                "DATABASE_URL": ""})
    env.update(extra)
    return env


def _worker(tmp_path, **extra):
    return subprocess.Popen([sys.executable, str(ROOT / "kepware_monitor.py")], cwd=tmp_path, env=_env(tmp_path, **extra),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")


def test_importing_the_worker_module_does_nothing(tmp_path):
    """沒有設定檔、沒有資料庫：匯入成功，也沒有留下 log 資料夾或任何檔案。"""
    out = subprocess.run([sys.executable, "-c", "import kepware_monitor; print('loaded', callable(kepware_monitor.run))"],
                         cwd=tmp_path, env=_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "loaded True" in out.stdout
    assert not (tmp_path / "logs").exists() and not list(tmp_path.glob("*.log"))


def test_missing_settings_file_exits_immediately_with_a_clear_message(tmp_path):
    proc = _worker(tmp_path)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 1 and "找不到設定檔" in out and "MONITOR_SETTINGS_FILE" in out


def test_missing_database_url_exits_immediately_with_a_clear_message(tmp_path):
    (tmp_path / "settings.ini").write_text(SETTINGS, encoding="utf-8")
    (tmp_path / "tags.csv").write_text("Name,NodeId,Server,Type,Condition,Threshold,CountNeeded,Enable\n", encoding="utf-8")
    proc = _worker(tmp_path)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 1 and "DATABASE_URL" in out


def test_unreachable_database_keeps_the_worker_running_and_retrying(tmp_path):
    """資料庫或 Kepware 連不上是暫時性問題：記錄後繼續常駐重試，不要結束程式。"""
    (tmp_path / "settings.ini").write_text(SETTINGS, encoding="utf-8")
    (tmp_path / "tags.csv").write_text("Name,NodeId,Server,Type,Condition,Threshold,CountNeeded,Enable\n", encoding="utf-8")
    proc = _worker(tmp_path, DATABASE_URL="postgresql://u@127.0.0.1:1/x?connect_timeout=2")
    try:
        time.sleep(6)
        assert proc.poll() is None, f"服務提早結束：{proc.stdout.read()[-600:]}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
