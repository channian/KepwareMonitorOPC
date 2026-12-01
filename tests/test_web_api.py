"""網站 API 冒煙測試：以真實 PostgreSQL 驗證查詢結果的格式與過渡期登入。"""
import configparser
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app_config

pytestmark = pytest.mark.db

GATEWAY_INI = """[Monitor]
intervalSeconds = 120
[KepwareLog.kepware_a]
Enable = true
ApiBaseUrl = http://192.0.2.10:8000
Username = u
Password = p
[KepwareLog.kepware_off]
Enable = false
ApiBaseUrl = http://192.0.2.11:8000
"""


@pytest.fixture
def client(db, monkeypatch):
    from web import api
    from web.auth import SessionManager
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    cfg = configparser.ConfigParser()
    cfg.read_string(GATEWAY_INI)
    api.init_app(SessionManager(), db, cfg)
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


# ------------------------------------------------------------------ 看板：資料來自資料庫（背景服務寫入）
def test_看板讀的是背景服務寫進資料庫的狀態(logged_in, db):
    db.replace_device_status([dict(server_name="kepware_a", device_name="水塔", nodeid="ns=2;s=X", device_type="number",
                                   condition=">", threshold=50, counter=3, accumulate=3, is_enabled=True,
                                   is_alert=True, diagnostic="主機離線")])
    db.upsert_connection_status("kepware_a", False, 2)
    data = logged_in.get("/api/dashboard/status").json()
    assert data["connections"] == {"kepware_a": {"connected": False}}
    assert data["check_interval"] == 120
    d = data["devices"][0]
    assert (d["name"], d["server_name"], d["is_alert"], d["diagnostic"], d["enable"]) == ("水塔", "kepware_a", True, "主機離線", True)


def test_背景服務還沒寫入時看板是空的不報錯_並標示資料過期(logged_in):
    data = logged_in.get("/api/dashboard/status").json()
    assert data["devices"] == [] and data["connections"] == {}
    assert data["stale"] is True and data["status_time"] == ""


def test_資料新鮮與過期的判斷(logged_in, db):
    import psycopg
    db.upsert_connection_status("kepware_a", True)
    assert logged_in.get("/api/dashboard/status").json()["stale"] is False
    with psycopg.connect(db.database_url, autocommit=True) as c:        # 間隔 120 秒 → 超過 2×120+180=420 秒才算過期
        c.execute("UPDATE kepware_monitor.connection_status SET updated_at = now() - interval '300 seconds'")
        assert logged_in.get("/api/dashboard/status").json()["stale"] is False
        c.execute("UPDATE kepware_monitor.connection_status SET updated_at = now() - interval '500 seconds'")
    assert logged_in.get("/api/dashboard/status").json()["stale"] is True


def test_看板需要登入(client):
    assert client.get("/api/dashboard/status").status_code in (302, 401)


# ------------------------------------------------------------------ 手動備份：寫入請求，由背景服務執行
def test_手動備份只寫入請求不直接呼叫Kepware(logged_in, db):
    r = logged_in.post("/api/kepware/backup/trigger", json={"server_name": "kepware_a"}).json()
    assert r["ok"] is True and r["queued"] is True
    req = db.list_backup_requests()[0]
    assert (req["id"], req["server_name"], req["requested_by"], req["status"]) == (r["request_id"], "kepware_a", "tester", "pending")


def test_手動備份未啟用或不存在的Server被拒絕(logged_in, db):
    for name in ("kepware_off", "不存在"):
        r = logged_in.post("/api/kepware/backup/trigger", json={"server_name": name}).json()
        assert r["ok"] is False
    assert db.list_backup_requests() == []


def test_查詢備份請求結果(logged_in, db):
    rid = db.create_backup_request("kepware_a", "tester")
    assert logged_in.get(f"/api/kepware/backup/request/{rid}").json()["status"] == "pending"
    db.claim_backup_requests()
    db.finish_backup_request(rid, False, "連線逾時")
    body = logged_in.get(f"/api/kepware/backup/request/{rid}").json()
    assert (body["status"], body["error"]) == ("failed", "連線逾時")
    assert logged_in.get("/api/kepware/backup/request/99999").status_code == 404


def test_排程備份設定存在資料庫(logged_in, db):
    assert logged_in.get("/api/kepware/backup/schedule").json() == {"day_of_week": 6, "time": "02:00"}
    assert logged_in.post("/api/kepware/backup/schedule", json={"day_of_week": 2, "time": "4:05"}).json()["ok"] is True
    assert db.get_backup_schedule() == {"day_of_week": 2, "time": "04:05"}
    assert logged_in.post("/api/kepware/backup/schedule", json={"day_of_week": 9, "time": "02:00"}).json()["ok"] is False
    assert logged_in.post("/api/kepware/backup/schedule", json={"day_of_week": 1, "time": "25:00"}).json()["ok"] is False


# ------------------------------------------------------------------ Webhook 測試與 Gateway 健康：網站自己用設定檔處理
def test_Webhook未啟用時的測試回應(logged_in):
    body = logged_in.post("/api/webhook/test").json()
    assert body["ok"] is False and "未啟用" in body["detail"]


def test_Kepware健康檢查列出已啟用的Server(logged_in, monkeypatch):
    from web import api
    monkeypatch.setattr(api.GatewayClient, "_api_get", lambda self, path: {"status": "ok", "server": self.server_name})
    body = logged_in.get("/api/kepware/health").json()
    assert body["enabled"] is True
    assert [(s["server_name"], s["health"]["status"]) for s in body["servers"]] == [("kepware_a", "ok")]
