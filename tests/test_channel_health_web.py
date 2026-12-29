"""「Channel 健康」頁與 API（需要 PostgreSQL）：權限、分類與狀態、無法判斷、單台模式、可用率、趨勢、Dashboard 狀態欄位。"""
import configparser
import datetime as dt

import pytest
from fastapi.testclient import TestClient

import app_config

pytestmark = pytest.mark.db
UTC = dt.timezone.utc
TWO = "[Monitor]\nintervalSeconds = 600\n[OPC]\nServers = kepware_a|opc.tcp://h:1, kepware_b|opc.tcp://h:2\n"
ONE = "[Monitor]\nintervalSeconds = 600\n[OPC]\nServers = kepware_a|opc.tcp://h:1\n"
SEC = "ns=2;s=K01.GMS._System._SecondsInError"
ERR = "ns=2;s=K01.GMS._System._Error"


def make_app(db, monkeypatch, ini=TWO):
    from web import api
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    monkeypatch.setattr(app_config, "AUTH_ADMIN_ACCOUNTS", ["boss"])
    cfg = configparser.ConfigParser()
    cfg.read_string(ini)
    api.init_app(db, cfg)
    return api


def login(client, account):
    r = client.post("/api/auth/login", json={"account": account, "password": "x"})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return client


@pytest.fixture
def admin(db, monkeypatch):
    api = make_app(db, monkeypatch)
    with TestClient(api.app, follow_redirects=False) as c:
        yield login(c, "boss")


@pytest.fixture
def viewer(db, monkeypatch):
    api = make_app(db, monkeypatch)
    db.save_person("V1", "檢視者", "", ["viewer"], True, "測試", "SYSTEM")
    with TestClient(api.app, follow_redirects=False) as c:
        yield login(c, "V1")


def dev(name, nodeid, **kw):
    now = dt.datetime.now(UTC)
    base = dict(server_name="kepware_a", device_name=name, nodeid=nodeid, device_type="number", condition="greater",
                threshold=300, counter=0, accumulate=1, is_enabled=True, is_alert=False, last_alert_at=None,
                diagnostic=None, group_name="", last_value="0", last_read_at=now, last_read_ok=True)
    base.update(kw)
    return base


def find_device(view, server, channel, device):
    s = next(s for s in view["servers"] if s["name"] == server)
    c = next(c for c in s["channels"] if c["name"] == channel)
    return next(d for d in c["devices"] if d["name"] == device)


# ------------------------------------------------------------------ 權限
def test_未登入頁面導向登入_API回403(db, monkeypatch):
    api = make_app(db, monkeypatch)
    with TestClient(api.app, follow_redirects=False) as c:
        assert c.get("/channel-health").status_code in (302, 303, 307)
        for url in ("/api/channel-health", "/api/channel-health/series?server=kepware_a"):
            r = c.get(url)
            assert r.status_code == 403 and r.json()["error"] == "login_required"


def test_所有已開通的使用者都能看_包含檢視者(viewer, db):
    db.upsert_connection_status("kepware_a", True, 0)
    assert viewer.get("/channel-health").status_code == 200
    assert viewer.get("/api/channel-health").status_code == 200
    assert viewer.get("/api/channel-health/series?server=kepware_a").status_code == 200


def test_頁面有導覽與所需的元素(admin):
    html = admin.get("/channel-health").text
    assert 'id="tree"' in html and 'id="detailBody"' in html and "/api/channel-health" in html
    assert 'href="/channel-health"' in html and "Channel 健康" in html


# ------------------------------------------------------------------ 分類與狀態
def test_三類分開_通訊狀態不受點位異常影響(admin, db):
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([
        dev("K01_sec", SEC),
        dev("K01_err", ERR, device_type="bool", condition="equal", threshold="TRUE", counter=2, accumulate=2, is_alert=True),
        dev("K01_temp", "ns=2;s=K01.GMS.Temp", counter=1, is_alert=True),
        dev("sessions", "ns=0;i=2277", counter=1, is_alert=True),
    ])
    view = admin.get("/api/channel-health").json()
    d = find_device(view, "kepware_a", "K01", "GMS")
    assert d["state"] == "alert" and d["mismatch"] is True               # _Error 異常、_SecondsInError 正常
    assert d["abnormal_other"] == 1                                       # 另有一個點位異常，另外提醒
    s = view["summary"]
    assert s["channel"]["alert"] == 1 and s["tag"]["alert"] == 1 and s["system"]["alert"] == 1
    srv = view["servers"][0]
    assert [i["name"] for i in srv["system"]] == ["sessions"]
    assert {i["name"]: i["category"] for i in d["items"]} == {"K01_sec": "channel", "K01_err": "channel", "K01_temp": "tag"}


def test_Group欄位強制指定分類(admin, db):
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("x", "ns=2;s=K01.GMS.Temp", group_name="system")])
    view = admin.get("/api/channel-health").json()
    assert view["servers"][0]["system"][0]["name"] == "x"


def test_Server連不上時其設備是無法判斷_不沿用舊的異常(admin, db):
    db.upsert_connection_status("kepware_a", True, 0)
    db.upsert_connection_status("kepware_b", False, 3)
    db.replace_device_status([dev("a", SEC), dev("b", SEC, server_name="kepware_b", counter=3, accumulate=3, is_alert=True)])
    view = admin.get("/api/channel-health").json()
    assert find_device(view, "kepware_a", "K01", "GMS")["state"] == "ok"
    assert find_device(view, "kepware_b", "K01", "GMS")["state"] == "unknown"
    assert {s["name"]: s["state"] for s in view["servers"]} == {"kepware_a": "ok", "kepware_b": "alert"}
    assert view["stale"] is False


def test_背景服務資料過期時全部是無法判斷(admin, db):
    import psycopg
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("a", SEC)])
    with psycopg.connect(db.database_url, autocommit=True) as c:
        c.execute("UPDATE kepware_monitor.device_status SET updated_at = now() - interval '2 hours'")
        c.execute("UPDATE kepware_monitor.connection_status SET updated_at = now() - interval '2 hours'")
    view = admin.get("/api/channel-health").json()
    assert view["stale"] is True and find_device(view, "kepware_a", "K01", "GMS")["state"] == "unknown"


def test_單台模式_點位清單的Server名稱不同也歸到唯一的連線(db, monkeypatch):
    api = make_app(db, monkeypatch, ONE)
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("a", SEC, server_name="default")])        # 清單寫 default，背景服務單台模式照樣讀取
    with TestClient(api.app, follow_redirects=False) as c:
        login(c, "boss")
        view = c.get("/api/channel-health").json()
        assert find_device(view, "kepware_a", "K01", "GMS")["state"] == "ok"
        # Dashboard 同一套判定：不會因為名稱對不上就變成無法判斷
        assert c.get("/api/dashboard/status").json()["devices"][0]["state"] == "ok"


def test_Dashboard的設備帶state且最後讀取時間可轉成JSON(admin, db):
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("a", SEC), dev("never", "ns=2;s=K02.GMS._System._Error", last_read_at=None, last_read_ok=None)])
    rows = {r["name"]: r for r in admin.get("/api/dashboard/status").json()["devices"]}
    assert rows["a"]["state"] == "ok" and rows["a"]["last_read_at"]
    assert rows["never"]["state"] == "unknown"                              # 連線正常但還沒讀過


# ------------------------------------------------------------------ 可用率與趨勢
def hist(db, ts, name, nodeid, is_alert, value="1"):
    import psycopg
    db.write_history("kepware_a", name, nodeid, value, 300, "greater", 0, is_alert)
    with psycopg.connect(db.database_url, autocommit=True) as c:
        c.execute("UPDATE kepware_monitor.monitor_history SET timestamp = %s WHERE id = (SELECT max(id) FROM kepware_monitor.monitor_history)", (ts,))


def test_可用率只算通訊指標_沒有紀錄的不列入(admin, db):
    now = dt.datetime.now(UTC)
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("sec", SEC), dev("temp", "ns=2;s=K01.GMS.Temp")])
    for i in range(10):
        hist(db, now - dt.timedelta(hours=i + 1), "sec", SEC, is_alert=i == 0)
        hist(db, now - dt.timedelta(hours=i + 1), "temp", "ns=2;s=K01.GMS.Temp", is_alert=True)
    view = admin.get("/api/channel-health").json()
    assert view["summary"]["availability"] == {"h24": 90.0, "d7": 90.0}
    d = find_device(view, "kepware_a", "K01", "GMS")
    assert d["availability"] == {"h24": 90.0, "d7": 90.0}
    assert next(i for i in d["items"] if i["name"] == "temp")["availability"] is None


def test_沒有任何讀值紀錄時可用率是空的(admin, db):
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("sec", SEC)])
    assert admin.get("/api/channel-health").json()["summary"]["availability"] == {"h24": None, "d7": None}


def test_趨勢資料_設備與系統指標(admin, db):
    now = dt.datetime.now(UTC)
    db.upsert_connection_status("kepware_a", True, 0)
    db.replace_device_status([dev("sec", SEC), dev("err", ERR, device_type="bool", threshold="TRUE"),
                              dev("sessions", "ns=0;i=2277", threshold=50)])
    hist(db, now - dt.timedelta(hours=2), "sec", SEC, False, value="5")
    hist(db, now - dt.timedelta(hours=1), "sec", SEC, True, value="400")
    hist(db, now - dt.timedelta(hours=1), "err", ERR, True, value="True")
    hist(db, now - dt.timedelta(hours=1), "sessions", "ns=0;i=2277", False, value="3")
    r = admin.get("/api/channel-health/series", params={"server": "kepware_a", "channel": "K01", "device": "GMS", "hours": 24}).json()
    by = {s["name"]: s for s in r["series"]}
    assert set(by) == {"sec", "err"} and by["sec"]["threshold"] == 300.0 and by["err"]["threshold"] is None
    assert [p[1] for p in by["sec"]["points"]] == [5.0, 400.0] and [p[2] for p in by["sec"]["points"]] == [0, 1]
    assert [p[1] for p in by["err"]["points"]] == [1.0]                        # TRUE 轉成 1，可以畫圖
    sysr = admin.get("/api/channel-health/series", params={"server": "kepware_a", "system": "true"}).json()
    assert [s["name"] for s in sysr["series"]] == ["sessions"] and sysr["series"][0]["threshold"] == 50.0
    # 小時數被限制在 1～168
    assert admin.get("/api/channel-health/series", params={"server": "kepware_a", "hours": 99999}).json()["hours"] == 168
    assert admin.get("/api/channel-health/series").status_code == 422          # 一定要指定 server


def test_背景服務還沒寫過任何狀態時不出錯(admin):
    """剛部署、背景服務還沒完成第一輪：沒有 Server 與設備，資料視為過期（頁面顯示提醒與空狀態）。"""
    view = admin.get("/api/channel-health").json()
    assert view["servers"] == [] and view["stale"] is True
    assert view["summary"]["channel"]["total"] == 0 and view["summary"]["availability"] == {"h24": None, "d7": None}


def test_有連線但沒有點位的Server仍會列出(admin, db):
    db.upsert_connection_status("kepware_a", True, 0)
    view = admin.get("/api/channel-health").json()
    assert [s["name"] for s in view["servers"]] == ["kepware_a"] and view["servers"][0]["channels"] == []
