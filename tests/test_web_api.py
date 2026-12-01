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


def test_舊的公開健康檢查端點已移除(client):
    assert client.get("/api/health").status_code == 404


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


# ------------------------------------------------------------------ /health、/version、心跳
def test_health與version免登入(client):
    assert client.get("/health").json() == {"status": "ok"}
    body = client.get("/version").json()
    assert body == {"application": "kepware-monitor", "version": app_config.APP_VERSION}


def write_state(tmp_path, **override):
    import worker_status as ws
    from datetime import datetime, timezone
    state = ws.build("1.0.0", {"kepware_a": True}, True, 120, None, datetime.now(timezone.utc), mail_backlog=0)
    state.update(override)
    ws.write(tmp_path / ws.FILE_NAME, state)
    return state


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    return tmp_path


def test_心跳免登入_欄位符合約定(client, data_dir):
    write_state(data_dir)
    r = client.get("/api/heartbeat")
    assert r.status_code == 200
    b = r.json()
    assert b["application"] == "kepware-monitor" and b["status"] == "ok" and b["version"] == app_config.APP_VERSION
    assert b["lastSuccess"].endswith("+08:00") and b["checkedAt"].endswith("+08:00")
    assert b["expectedIntervalSeconds"] == 120
    assert b["details"]["worker"] == "ok" and b["details"]["opc"] == {"kepware_a": "ok"}


def test_心跳反映背景服務的降級與錯誤(client, data_dir):
    write_state(data_dir, status="degraded")
    assert client.get("/api/heartbeat").json()["status"] == "degraded"
    write_state(data_dir, status="error")
    assert client.get("/api/heartbeat").json()["status"] == "error"


def test_背景服務停止_狀態檔太久沒更新就是error_但保留最後成功(client, data_dir):
    import worker_status as ws
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(hours=2))
    state = write_state(data_dir, updated_at=ws._iso(old), last_success=ws._iso(old))
    b = client.get("/api/heartbeat").json()
    assert b["status"] == "error" and b["details"]["worker"] == "stale"
    assert b["lastSuccess"] == state["last_success"]


def test_沒有狀態檔_背景服務從未啟動(client, data_dir):
    b = client.get("/api/heartbeat").json()
    assert (b["status"], b["lastSuccess"], b["details"]["worker"]) == ("error", None, "missing")


def test_狀態檔壞掉不丟500(client, data_dir):
    (data_dir / "worker-status.json").write_text("{壞", encoding="utf-8")
    assert client.get("/api/heartbeat").json()["status"] == "error"


def test_心跳不洩漏連線字串路徑或主機(client, data_dir, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://svc:Secret99@dbhost/CIM")
    write_state(data_dir)
    text = client.get("/api/heartbeat").text
    for leak in ("Secret99", "dbhost", str(data_dir), "postgresql", "\\", "settings.ini"):
        assert leak not in text


def test_心跳不連資料庫(client, data_dir, monkeypatch):
    from web import api
    write_state(data_dir)
    monkeypatch.setattr(api.db_service, "ping", lambda: (_ for _ in ()).throw(AssertionError("不應連資料庫")))
    assert client.get("/api/heartbeat").status_code == 200


# ------------------------------------------------------------------ URL_PREFIX
@pytest.fixture
def prefixed(db, monkeypatch):
    from web import api
    from web.auth import SessionManager
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    cfg = configparser.ConfigParser()
    cfg.read_string(GATEWAY_INI)
    api.init_app(SessionManager(), db, cfg)
    api.set_url_prefix("/kepware-monitor")
    with TestClient(api.app, follow_redirects=False) as c:
        yield c
    api.set_url_prefix("")


def test_前綴下的路徑可用_沒有前綴的路徑是404(prefixed):
    assert prefixed.get("/kepware-monitor/health").status_code == 200
    assert prefixed.get("/health").status_code == 404
    assert prefixed.get("/kepware-monitor/version").status_code == 200
    assert prefixed.get("/kepware-monitorx/health").status_code == 404          # 只是前綴字串相同，不算
    assert prefixed.get("/kepware-monitor/api/heartbeat").status_code == 200


def test_前綴下未登入導向帶前綴的登入頁(prefixed):
    r = prefixed.get("/kepware-monitor/history")
    assert r.status_code == 302 and r.headers["location"] == "/kepware-monitor/login"


def test_登入後Cookie路徑限定在前綴_並有HttpOnly與SameSite(prefixed):
    r = prefixed.post("/kepware-monitor/login", data={"username": "u", "password": "p"})
    assert r.status_code == 302 and r.headers["location"] == "/kepware-monitor/"
    cookie = r.headers["set-cookie"]
    assert "Path=/kepware-monitor" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Secure" not in cookie


def test_Cookie的Secure旗標可由設定開啟(prefixed, monkeypatch):
    monkeypatch.setattr(app_config, "SESSION_COOKIE_SECURE", True)
    r = prefixed.post("/kepware-monitor/login", data={"username": "u", "password": "p"})
    assert "Secure" in r.headers["set-cookie"]


def test_頁面裡的連結_靜態檔與API路徑都帶前綴(prefixed):
    prefixed.post("/kepware-monitor/login", data={"username": "u", "password": "p"})
    import re
    for page in ("/", "/history", "/alerts", "/tags", "/settings", "/users", "/kepware-events", "/kepware-backups"):
        r = prefixed.get("/kepware-monitor" + page)
        assert r.status_code == 200, page
        html = r.text
        assert 'var APP_BASE = "/kepware-monitor";' in html
        assert not re.search(r'(href|src|action)="/(?!kepware-monitor/|kepware-monitor")', html), f"{page} 有沒帶前綴的絕對路徑"
        assert not re.search(r"(fetch|EventSource)\('/", html), f"{page} 有沒帶前綴的 fetch"
    assert prefixed.get("/kepware-monitor/static/css/style.css").status_code == 200
    login = prefixed.get("/kepware-monitor/login").text
    assert 'action="/kepware-monitor/login"' in login and 'href="/kepware-monitor/static/css/style.css"' in login


def test_登出導回前綴下的登入頁並清除Cookie(prefixed):
    prefixed.post("/kepware-monitor/login", data={"username": "u", "password": "p"})
    r = prefixed.get("/kepware-monitor/logout")
    assert r.headers["location"] == "/kepware-monitor/login"
    assert "Path=/kepware-monitor" in r.headers["set-cookie"]


def test_沒有前綴時網址維持原樣(logged_in):
    assert 'action="/login"' in logged_in.get("/login").text
    html = logged_in.get("/history").text
    assert 'var APP_BASE = "";' in html and 'href="/alerts"' in html and 'src="/static/js/app.js' in html
