"""網站 API 冒煙測試：以真實 PostgreSQL 驗證查詢結果的格式與過渡期登入。"""
import configparser
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app_config

pytestmark = pytest.mark.db


@pytest.fixture
def client(db, monkeypatch):
    from web import api
    from web.auth import SessionManager
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    api.init_app(SessionManager(), db, None, configparser.ConfigParser())
    with TestClient(api.app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def logged_in(client):
    r = client.post("/login", data={"username": "tester", "password": "x"})
    assert r.status_code == 302 and "session_id" in r.cookies
    return client


def test_未登入的API回401(client):
    assert client.get("/api/history").status_code == 401


def test_mock登入成功_正式環境一律拒絕(client, monkeypatch):
    assert client.post("/login", data={"username": "a", "password": "b"}).status_code == 302
    monkeypatch.setattr(app_config, "APP_ENV", "production")
    r = client.post("/login", data={"username": "a", "password": "b"})
    assert r.status_code == 200 and "登入功能改造中" in r.text


def test_AUTH_MODE不是mock也不能登入(client, monkeypatch):
    monkeypatch.setattr(app_config, "AUTH_MODE", "ad")
    assert "登入功能改造中" in client.post("/login", data={"username": "a", "password": "b"}).text


def test_歷史查詢回傳台北時間(logged_in, db):
    import psycopg
    with psycopg.connect(db.database_url, autocommit=True) as c:
        c.execute("INSERT INTO kepware_monitor.monitor_history(timestamp,server_name,device_name,value,is_alert) "
                  "VALUES (%s,'kepware_a','D1','7',true)", (datetime(2026, 11, 29, 23, 49, 29, tzinfo=timezone.utc),))
    rows = logged_in.get("/api/history", params={"start_date": "2026-11-30", "end_date": "2026-11-30"}).json()["data"]
    assert rows[0]["timestamp"] == "2026-11-30 07:49:29" and rows[0]["is_alert"] is True


def test_派報紀錄含寄送狀態_收件人為JSON字串(logged_in, db):
    db.enqueue_alert("kepware_a", "D1", "value", "k", "info", "msg", ["a@b.c"], [], "主旨", "<p>x</p>")
    row = logged_in.get("/api/alerts").json()["data"][0]
    assert row["send_status"] == "pending" and row["recipients_to"] == '["a@b.c"]'
    assert "body_html" not in row                                     # 信件本文不外露到列表


def test_Kepware事件與操作紀錄(logged_in, db):
    ts = datetime(2026, 4, 6, 13, 46, 33, tzinfo=timezone.utc)
    db.write_kepware_event(ts, "Warning", "src", "Ch1", "Dev1", "m", "h1", server_name="kepware_a", severity="Warning")
    db.write_kepware_transaction(ts, "admin", "DELETE", "/x", "10.0.0.1", 200, "t1", True, "kepware_a")
    ev = logged_in.get("/api/kepware/events").json()["data"][0]
    tx = logged_in.get("/api/kepware/transactions").json()["data"][0]
    assert ev["timestamp"] == "2026-04-06 21:46:33" and ev["channel"] == "Ch1"
    assert tx["user"] == "admin" and tx["timestamp"] == "2026-04-06 21:46:33"


def test_備份紀錄(logged_in, db):
    db.write_backup_record("kepware_a", "success", file_name="a.json")
    assert logged_in.get("/api/kepware/backups").json()["data"][0]["file_name"] == "a.json"


def test_舊的使用者管理端點回501(logged_in):
    assert logged_in.get("/api/users").status_code == 501
    assert logged_in.post("/api/change-password", json={"old_password": "a", "new_password": "b"}).status_code == 501


def test_健康檢查不洩漏資料庫路徑(client):
    body = client.get("/api/health").json()
    assert body["database"] == {"status": "ok"}
