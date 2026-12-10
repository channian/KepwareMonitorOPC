"""網站在缺少 settings.ini 或 DATABASE_URL 時的啟動行為（降級模式）。

部署標準的檢查環境沒有資料庫與設定檔，但 /health 仍要回 200（HLTH-01）；
同時不能因此放寬安全檢查：正式環境用開發登入、缺 SECRET_KEY 仍然拒絕啟動。
"""
import json
import logging
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app_config

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """沒有設定檔、沒有 DATABASE_URL 的環境；測試結束還原網站的全域狀態與 logging。"""
    from web import api
    for name in ("db_service", "config", "employee_dir"):
        monkeypatch.setattr(api, name, None)
    monkeypatch.setattr(api, "employee_problem", "")
    monkeypatch.setattr(api, "startup_problems", [])
    monkeypatch.setenv("MONITOR_SETTINGS_FILE", str(tmp_path / "missing" / "settings.ini"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("APP_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    root = logging.getLogger()
    before = root.handlers[:]
    yield api
    for handler in root.handlers[:]:
        if handler not in before:
            root.removeHandler(handler)
            handler.close()


def test_health_and_version_work_without_settings_or_database(bare):
    with TestClient(bare.app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        v = client.get("/version").json()
        assert v["application"] == app_config.APPLICATION and v["version"] == app_config.APP_VERSION
    assert len(bare.startup_problems) == 2          # 缺設定檔、沒設 DATABASE_URL


def test_heartbeat_reports_error_without_leaking_details(bare, tmp_path):
    with TestClient(bare.app) as client:
        body = client.get("/api/heartbeat").json()
        text = json.dumps(body, ensure_ascii=False)
    assert body["status"] == "error" and body["details"]["startup"] == "incomplete"
    assert "DATABASE_URL" not in text and "settings.ini" not in text and str(tmp_path) not in text


def test_login_page_renders_and_login_says_the_database_is_not_configured(bare):
    with TestClient(bare.app, follow_redirects=False) as client:
        assert client.get("/login").status_code == 200
        r = client.post("/api/auth/login", json={"account": "A1001", "password": "x"})
        assert r.status_code == 503 and r.json()["error"] == "service_unavailable"
        assert "資料庫" in r.json()["message"]
        # 不是誤導的「尚未開通」(403)，也不是沒有說明的 500
        assert client.get("/api/history").status_code == 403           # 未登入照常擋下
        assert client.get("/").status_code == 302                       # 頁面導向登入


def test_missing_settings_and_database_are_logged_as_errors(bare, tmp_path):
    with TestClient(bare.app):
        pass
    log_text = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (tmp_path / "logs").glob("*.log"))
    assert "降級模式" in log_text and "DATABASE_URL" in log_text and "找不到設定檔" in log_text


def test_security_checks_are_not_bypassed_in_degraded_mode(bare, monkeypatch):
    """即使缺設定檔與資料庫，正式環境用開發登入仍然拒絕啟動。"""
    monkeypatch.setattr(app_config, "APP_ENV", "production")
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    with pytest.raises(SystemExit, match="AUTH_MODE 必須是 ad"):
        bare._init_from_environment()


def test_unavailable_database_double_raises_a_clear_error(bare):
    db = bare._UnavailableDatabase()
    with pytest.raises(bare.DatabaseUnavailable):
        db.get_person("A1")
    with pytest.raises(AttributeError):
        db.__wrapped__                                  # 特殊屬性不攔截（copy／pickle 等不會被誤導）


@pytest.mark.db
def test_settings_missing_but_database_present_still_serves_data(bare, db, monkeypatch):
    """只缺設定檔（有資料庫）：登入與資料頁照常，設定項用預設值；心跳回報 error 提醒補設定檔。"""
    monkeypatch.setenv("DATABASE_URL", db.database_url)
    monkeypatch.setattr(app_config, "AUTH_ADMIN_ACCOUNTS", ["boss"])
    with TestClient(bare.app, follow_redirects=False) as client:
        r = client.post("/api/auth/login", json={"account": "boss", "password": "x"})
        assert r.status_code == 200, r.text
        client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        assert client.get("/api/dashboard/status").status_code == 200
        assert client.get("/api/channel-health").status_code == 200
        assert client.get("/api/heartbeat").json()["status"] == "error"
    assert len(bare.startup_problems) == 1 and "設定檔" in bare.startup_problems[0]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_started_like_the_deployment_helper_health_answers_under_the_prefix(tmp_path):
    """照部署助手的做法：用 uvicorn 在子路徑下啟動，環境只有 selfTest 的設定，沒有設定檔也沒有資料庫。"""
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "AUTH_", "MONITOR_", "DATABASE", "URL_PREFIX", "SECRET"))}
    env.update({"PYTHONPATH": str(ROOT), "APP_ENV": "development", "AUTH_MODE": "mock", "DATABASE_URL": "",
                "URL_PREFIX": "/kepware-monitor", "APP_LOG_DIR": str(tmp_path / "logs"), "APP_DATA_DIR": str(tmp_path / "data"),
                "MONITOR_SETTINGS_FILE": str(tmp_path / "nope.ini")})
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "web.api:app", "--host", "127.0.0.1", "--port", str(port)],
                            cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        body, last_error = None, None
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/kepware-monitor/health", timeout=2) as r:
                    body = (r.status, json.loads(r.read()))
                break
            except (urllib.error.URLError, ConnectionError, OSError) as ex:
                last_error = ex
                time.sleep(0.5)
        assert body == (200, {"status": "ok"}), f"沒有正常回應：{last_error}\n{proc.stdout.read().decode('utf-8', 'replace')[-800:] if proc.poll() is not None else ''}"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/kepware-monitor/version", timeout=2) as r:
            assert json.loads(r.read())["application"] == app_config.APPLICATION
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
