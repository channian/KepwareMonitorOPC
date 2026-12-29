"""登入、權限、CSRF、Windows SSO、人員與權限管理（需要 PostgreSQL）。"""
import configparser

import psycopg
import pytest
from fastapi.testclient import TestClient

import app_config
from employee_directory import EmployeeDirectory
from web import auth

pytestmark = pytest.mark.db


@pytest.fixture
def employees(pg_url):
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS base CASCADE")
        c.execute("CREATE SCHEMA base")
        c.execute("""CREATE TABLE base.kh_ad_employees(empno varchar(20) primary key, empname text, email text,
                     department_name text, title text)""")
        c.execute("""INSERT INTO base.kh_ad_employees VALUES
            ('A1001','王小明','a1001@example.com','資訊部','工程師'),
            ('A1002','李大華','a1002@example.com','資訊部','經理'),
            ('B2001','陳美麗','b2001@example.com','人資部','專員')""")
    yield pg_url
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS base CASCADE")


def build(db, monkeypatch, *, mode="mock", admins=("boss",), directory=None):
    from web import api
    monkeypatch.setattr(app_config, "AUTH_MODE", mode)
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    monkeypatch.setattr(app_config, "AUTH_ADMIN_ACCOUNTS", list(admins))
    monkeypatch.setattr(app_config, "AUTH_SSO_ENABLED", True)
    api.init_app(db, configparser.ConfigParser(), directory)
    return api


@pytest.fixture
def api(db, monkeypatch):
    return build(db, monkeypatch)


@pytest.fixture
def client(api):
    with TestClient(api.app, follow_redirects=False) as c:
        yield c


def login(client, account, password="x"):
    r = client.post("/api/auth/login", json={"account": account, "password": password})
    if r.status_code == 200:
        client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return r


def add_person(db, account, roles, active=True, name=None):
    return db.save_person(account, name or f"人員{account}", f"{account.lower()}@example.com", roles, active, "測試", "SYSTEM")


def actions(db):
    return [a["action"] for a in db.list_audit(50)]


# ------------------------------------------------------------------ 登入：AD／mock 成功不等於開通
class TestLogin:
    def test_沒開通的帳號登入被拒_回403並稽核(self, client, db):
        r = login(client, "A9999")
        assert r.status_code == 403 and r.json()["error"] == "no_access"
        assert "login_denied" in actions(db)
        assert client.get("/api/auth/me").status_code == 401           # 沒有建立 Session

    def test_已開通的檢視者可登入(self, client, db):
        add_person(db, "A1001", ["viewer"], name="王小明")
        r = login(client, "A1001")
        assert r.status_code == 200
        body = r.json()
        assert body["roles"] == ["viewer"] and body["is_admin"] is False and body["display_name"] == "王小明"
        assert body["csrf_token"] and "login_success" in actions(db)

    def test_已停用的人不能登入(self, client, db):
        add_person(db, "A1001", ["admin"], active=False)
        assert login(client, "A1001").status_code == 403

    def test_緊急管理員不在名單也能以管理員登入(self, client):
        r = login(client, "boss")
        assert r.status_code == 200 and r.json()["is_admin"] is True

    def test_帳號不分大小寫_網域會被去掉(self, client, db):
        add_person(db, "A1001", ["viewer"])
        assert login(client, "DOMAIN\\a1001").status_code == 200
        assert client.get("/api/auth/me").json()["account"] == "A1001"

    @pytest.mark.parametrize("account", ["", "   ", "a b", "a;b", "x" * 80, "../etc"])
    def test_不合法的帳號(self, client, account):
        assert login(client, account).status_code == 401

    def test_AD模式_密碼錯誤401_並稽核(self, db, monkeypatch):
        api = build(db, monkeypatch, mode="ad")
        monkeypatch.setattr(auth, "verify_ad", lambda account, secret: False)
        with TestClient(api.app, follow_redirects=False) as c:
            r = login(c, "boss", "wrong")
            assert r.status_code == 401 and r.json()["message"] == "帳號或密碼錯誤"
        assert "login_failed" in actions(db)

    def test_AD模式_密碼正確但沒開通仍是403(self, db, monkeypatch):
        api = build(db, monkeypatch, mode="ad")
        monkeypatch.setattr(auth, "verify_ad", lambda account, secret: True)
        with TestClient(api.app, follow_redirects=False) as c:
            assert login(c, "A9999", "right").status_code == 403

    def test_AD模式_密碼不會寫進稽核或回應(self, db, monkeypatch):
        api = build(db, monkeypatch, mode="ad")
        monkeypatch.setattr(auth, "verify_ad", lambda account, secret: False)
        with TestClient(api.app, follow_redirects=False) as c:
            r = login(c, "boss", "SuperSecret99")
        assert "SuperSecret99" not in r.text
        assert all("SuperSecret99" not in str(a) for a in db.list_audit(50))

    def test_登入後換新的Session(self, client, db):
        add_person(db, "A1001", ["viewer"])
        first = login(client, "A1001").json()["csrf_token"]
        second = login(client, "A1001").json()["csrf_token"]
        assert first != second


class TestAuthMe:
    def test_未登入回401且不含個資(self, client):
        r = client.get("/api/auth/me")
        assert r.status_code == 401 and r.json() == {"authenticated": False}

    def test_登入後回角色與CSRF權杖(self, client, db):
        add_person(db, "A1001", ["admin"], name="王小明")
        login(client, "A1001")
        b = client.get("/api/auth/me").json()
        assert b["authenticated"] is True and b["account"] == "A1001" and b["is_admin"] is True
        assert b["role_labels"] == ["系統管理員"] and b["csrf_token"]


# ------------------------------------------------------------------ 權限：每個請求在後端重算、拒絕一律 403
class TestPermissions:
    ADMIN_ONLY_GET = ["/api/tags", "/api/settings", "/api/kepware/events", "/api/kepware/transactions",
                      "/api/kepware/backups", "/api/kepware/backup/schedule", "/api/kepware/health",
                      "/api/admin/people", "/api/admin/employees?q=x", "/api/admin/audit"]
    VIEWER_OK_GET = ["/api/history", "/api/alerts", "/api/dashboard/status"]

    def test_檢視者看得到看板歷史告警_管理功能一律403(self, client, db):
        add_person(db, "V1", ["viewer"])
        login(client, "V1")
        for path in self.VIEWER_OK_GET:
            assert client.get(path).status_code == 200, path
        for path in self.ADMIN_ONLY_GET:
            r = client.get(path)
            assert r.status_code == 403, path
            assert r.json()["error"] == "forbidden"

    def test_檢視者不能呼叫會修改資料的管理API(self, client, db):
        add_person(db, "V1", ["viewer"])
        login(client, "V1")
        assert client.put("/api/admin/people/A1", json={"roles": ["admin"], "reason": "x"}).status_code == 403
        assert client.post("/api/tags", json={"headers": ["a"], "rows": []}).status_code == 403
        assert client.post("/api/settings", json={"sections": {}}).status_code == 403
        assert client.post("/api/webhook/test").status_code == 403
        assert client.post("/api/kepware/backup/trigger", json={"server_name": "x"}).status_code == 403

    def test_管理員可以看管理頁面(self, client, db):
        add_person(db, "AD1", ["admin"])
        login(client, "AD1")
        for page in ("/people", "/settings", "/tags", "/kepware-events", "/kepware-backups"):
            assert client.get(page).status_code == 200, page

    def test_檢視者開管理頁是403頁面_不是導向登入(self, client, db):
        add_person(db, "V1", ["viewer"])
        login(client, "V1")
        r = client.get("/people")
        assert r.status_code == 403 and "系統管理員" in r.text

    def test_沒登入開頁面導向登入頁(self, client):
        r = client.get("/history")
        assert r.status_code == 302 and r.headers["location"] == "/login"

    def test_改權限下一個請求就生效_不必重新登入(self, client, db):
        add_person(db, "A1", ["admin"])
        login(client, "A1")
        assert client.get("/api/admin/people").status_code == 200
        db.save_person("A1", "甲", "", ["viewer"], True, "降級", "boss")
        assert client.get("/api/admin/people").status_code == 403
        assert client.get("/api/history").status_code == 200
        db.save_person("A1", "甲", "", ["viewer"], False, "停用", "boss")
        r = client.get("/api/history")
        assert r.status_code == 403 and r.json()["error"] == "no_access"

    def test_Session不存角色(self, client, db):
        add_person(db, "A1", ["admin"])
        login(client, "A1")
        import base64, json
        raw = client.cookies.get("session")
        payload = json.loads(base64.b64decode(raw.split(".")[0] + "=" * (-len(raw.split(".")[0]) % 4)))
        assert "roles" not in str(payload) and "admin" not in str(payload.get("user", {}))

    def test_名單讀不到時只有緊急管理員能進(self, client, db, monkeypatch):
        add_person(db, "V1", ["viewer"])
        login(client, "V1")
        monkeypatch.setattr(db, "get_person", lambda account: (_ for _ in ()).throw(RuntimeError("表壞了")))
        assert client.get("/api/history").status_code == 403           # 一般人拒絕
        c2 = TestClient(client.app, follow_redirects=False)
        assert c2.post("/api/auth/login", json={"account": "boss", "password": "x"}).status_code == 200   # 緊急入口仍可用

    def test_公開端點不需登入(self, client):
        for path in ("/health", "/version", "/api/heartbeat", "/login"):
            assert client.get(path).status_code == 200, path


# ------------------------------------------------------------------ CSRF 與登出
class TestCsrf:
    def test_沒有權杖的POST被擋(self, client, db):
        add_person(db, "A1", ["admin"])
        login(client, "A1")
        client.headers.pop("X-CSRF-Token")
        r = client.post("/api/kepware/backup/schedule", json={"day_of_week": 1, "time": "02:00"})
        assert r.status_code == 403 and r.json()["detail"]["error"] == "csrf"
        assert db.get_backup_schedule() == {"day_of_week": 6, "time": "02:00"}

    def test_錯誤的權杖被擋_正確的通過(self, client, db):
        add_person(db, "A1", ["admin"])
        login(client, "A1")
        good = client.headers["X-CSRF-Token"]
        client.headers["X-CSRF-Token"] = good + "x"
        assert client.post("/api/kepware/backup/schedule", json={"day_of_week": 1, "time": "02:00"}).status_code == 403
        client.headers["X-CSRF-Token"] = good
        assert client.post("/api/kepware/backup/schedule", json={"day_of_week": 1, "time": "02:00"}).json()["ok"] is True

    @pytest.mark.parametrize("method,path", [("put", "/api/admin/people/A1"), ("post", "/api/tags"),
                                              ("post", "/api/settings"), ("post", "/api/kepware/backup/trigger"),
                                              ("post", "/api/webhook/test"), ("post", "/api/auth/logout")])
    def test_所有會修改資料的端點都要權杖(self, client, db, method, path):
        add_person(db, "A1", ["admin"])
        login(client, "A1")
        client.headers.pop("X-CSRF-Token")
        r = getattr(client, method)(path, json={})
        assert r.status_code == 403 and r.json()["detail"]["error"] == "csrf"

    def test_登入端點不需要權杖(self, client):
        assert client.post("/api/auth/login", json={"account": "boss", "password": "x"}).status_code == 200

    def test_沒登入時的POST也是403(self, client):
        r = client.post("/api/tags", json={})
        assert r.status_code == 403

    def test_頁面會帶出權杖給前端(self, client, db):
        add_person(db, "A1", ["viewer"])
        token = login(client, "A1").json()["csrf_token"]
        assert f'var CSRF_TOKEN = "{token}";' in client.get("/history").text


class TestLogout:
    def test_只接受POST(self, client, db):
        add_person(db, "A1", ["viewer"])
        login(client, "A1")
        assert client.get("/api/auth/logout").status_code == 405
        assert client.get("/logout").status_code == 404

    def test_登出後Session失效_並暫停自動SSO_並稽核(self, client, db):
        add_person(db, "A1", ["viewer"])
        login(client, "A1")
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/history").status_code == 403
        assert "logout" in actions(db)


# ------------------------------------------------------------------ Windows SSO
class TestSso:
    def sso_client(self, db, monkeypatch, mode="ad"):
        api = build(db, monkeypatch, mode=mode)
        return TestClient(api.app, follow_redirects=False)

    def test_權杖Handle解析(self):
        assert auth.parse_token_handle("1A4") == 0x1A4
        assert auth.parse_token_handle(" ff ") == 255
        for bad in ("", "xyz", "0", "-5", None):
            assert auth.parse_token_handle(bad) is None

    def test_沒收到權杖401(self, db, monkeypatch):
        with self.sso_client(db, monkeypatch) as c:
            assert c.get("/auth/sso").status_code == 401
            assert c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "not-hex"}).status_code == 401

    def test_權杖解析出帳號_走同一個開通檢查(self, db, monkeypatch):
        add_person(db, "A1001", ["viewer"])
        monkeypatch.setattr(auth, "windows_account", lambda handle: "a1001")
        with self.sso_client(db, monkeypatch) as c:
            r = c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"})
            assert r.status_code == 200 and r.json()["account"] == "A1001"
            assert c.get("/api/auth/me").json()["auth_type"] == "sso"

    def test_Windows帳號沒開通是403(self, db, monkeypatch):
        monkeypatch.setattr(auth, "windows_account", lambda handle: "nobody")
        with self.sso_client(db, monkeypatch) as c:
            assert c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"}).status_code == 403

    def test_權杖解析不出帳號401(self, db, monkeypatch):
        monkeypatch.setattr(auth, "windows_account", lambda handle: None)
        with self.sso_client(db, monkeypatch) as c:
            assert c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"}).status_code == 401

    def test_SSO關閉或不是AD模式_先擋_不解析標頭(self, db, monkeypatch):
        called = []
        monkeypatch.setattr(auth, "windows_account", lambda handle: called.append(handle) or "boss")
        with self.sso_client(db, monkeypatch, mode="mock") as c:
            assert c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"}).status_code == 404
        api = build(db, monkeypatch, mode="ad")
        monkeypatch.setattr(app_config, "AUTH_SSO_ENABLED", False)
        with TestClient(api.app, follow_redirects=False) as c:
            assert c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"}).status_code == 404
        assert called == []

    def test_登出後不會立刻又被自動登入(self, db, monkeypatch):
        monkeypatch.setattr(auth, "windows_account", lambda handle: "boss")
        with self.sso_client(db, monkeypatch) as c:
            r = c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"})
            c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
            c.post("/api/auth/logout")
            assert c.get("/auth/sso", headers={"X-IIS-WindowsAuthToken": "1a4"}).status_code == 401

    def test_非Windows系統不解析權杖(self):
        assert auth.windows_account(123) is None


class TestAccountHelpers:
    @pytest.mark.parametrize("raw,expected", [("A1001", "A1001"), ("DOMAIN\\A1001", "A1001"), ("a1001@corp.local", "a1001"),
                                              ("  A1001 ", "A1001"), ("", "")])
    def test_去掉網域(self, raw, expected):
        assert auth.plain_account(raw) == expected

    def test_AD空密碼不去連線(self, monkeypatch):
        import sys
        monkeypatch.setitem(sys.modules, "ldap3", None)               # 若被呼叫就會 ImportError
        assert auth.verify_ad("A1", "") is False and auth.verify_ad("", "x") is False

    def test_AD_bind結果(self, monkeypatch):
        import ldap3
        monkeypatch.setattr(app_config, "AD_SERVER", "ldap://dc.example.com")
        monkeypatch.setattr(app_config, "AD_DOMAIN", "CORP")
        seen = {}

        class FakeConn:
            def __init__(self, server, user, password):
                seen.update(user=user)
                self.bound = password == "good"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        monkeypatch.setattr(ldap3, "Connection", FakeConn)
        monkeypatch.setattr(ldap3, "Server", lambda *a, **k: object())
        assert auth.verify_ad("A1", "good") is True and seen["user"] == "CORP\\A1"
        assert auth.verify_ad("A1", "bad") is False

    def test_AD連線錯誤不洩漏細節_回False(self, monkeypatch, caplog):
        import ldap3
        def boom(*a, **k):
            raise RuntimeError("ldap://secret-host 連不上")
        monkeypatch.setattr(ldap3, "Server", boom)
        assert auth.verify_ad("A1", "x") is False
        assert "secret-host" not in caplog.text


class TestStartupChecks:
    def test_正式環境只允許ad(self, monkeypatch):
        monkeypatch.setattr(app_config, "APP_ENV", "production")
        monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
        with pytest.raises(SystemExit, match="AUTH_MODE 必須是 ad"):
            app_config.validate_auth_settings()

    def test_正式環境必須有SECRET_KEY(self, monkeypatch):
        monkeypatch.setattr(app_config, "APP_ENV", "production")
        monkeypatch.setattr(app_config, "AUTH_MODE", "ad")
        monkeypatch.setattr(app_config, "AD_SERVER", "ldaps://dc")
        monkeypatch.setattr(app_config, "AD_DOMAIN", "CORP")
        monkeypatch.setattr(app_config, "SECRET_KEY", "短")
        with pytest.raises(SystemExit, match="SECRET_KEY"):
            app_config.validate_auth_settings()
        monkeypatch.setattr(app_config, "SECRET_KEY", "x" * 32)
        app_config.validate_auth_settings()

    def test_ad模式需要AD設定(self, monkeypatch):
        monkeypatch.setattr(app_config, "AUTH_MODE", "ad")
        monkeypatch.setattr(app_config, "AD_SERVER", "")
        with pytest.raises(SystemExit, match="AD_SERVER"):
            app_config.validate_auth_settings()

    def test_不認得的模式(self, monkeypatch):
        monkeypatch.setattr(app_config, "AUTH_MODE", "weird")
        with pytest.raises(SystemExit, match="AUTH_MODE 只能是"):
            app_config.validate_auth_settings()


# ------------------------------------------------------------------ 人員與權限管理
@pytest.fixture
def admin(db, monkeypatch, employees):
    api = build(db, monkeypatch, directory=EmployeeDirectory(employees, "base.kh_ad_employees"))
    with TestClient(api.app, follow_redirects=False) as c:
        login(c, "boss")
        yield c


def put(client, account, **body):
    body.setdefault("reason", "新進人員")
    body.setdefault("roles", ["viewer"])
    body.setdefault("active", True)
    return client.put(f"/api/admin/people/{account}", json=body)


class TestPeopleApi:
    def test_搜尋員工_標示是否已在名單(self, admin, db):
        add_person(db, "A1001", ["viewer"])
        results = admin.get("/api/admin/employees", params={"q": "資訊部"}).json()["results"]
        assert {(r["account"], r["is_person"]) for r in results} == {("A1001", True), ("A1002", False)}
        assert admin.get("/api/admin/employees", params={"q": ""}).json()["results"] == []

    def test_沒設定員工表_搜尋回409(self, db, monkeypatch):
        api = build(db, monkeypatch, directory=EmployeeDirectory("x", ""))
        with TestClient(api.app, follow_redirects=False) as c:
            login(c, "boss")
            r = c.get("/api/admin/employees", params={"q": "王"})
            assert r.status_code == 409 and r.json()["error"] == "not_configured"

    def test_員工表讀不到_搜尋回502說明原因_名單頁照常(self, db, monkeypatch, pg_url):
        api = build(db, monkeypatch, directory=EmployeeDirectory(pg_url, "base.not_exists"))
        add_person(db, "A1001", ["viewer"])
        with TestClient(api.app, follow_redirects=False) as c:
            login(c, "boss")
            r = c.get("/api/admin/employees", params={"q": "王"})
            assert r.status_code == 502 and "找不到員工資料表" in r.json()["message"]
            page = c.get("/api/admin/people")
            assert page.status_code == 200 and page.json()["employee_table"]["problem"]
            assert [p["account"] for p in page.json()["people"]] == ["A1001"]

    def test_新增人員_姓名與Email由員工表帶入_表單送的不採用(self, admin, db):
        r = put(admin, "a1001", display_name="亂填的名字", email="evil@x.com", roles=["admin"])
        assert r.status_code == 200
        p = r.json()["person"]
        assert (p["account"], p["display_name"], p["email"], p["roles"], p["version"]) == \
               ("A1001", "王小明", "a1001@example.com", ["admin"], 1)          # 工號採用員工表的大小寫

    def test_員工表查無的工號不能新增(self, admin):
        r = put(admin, "Z9999")
        assert r.status_code == 422 and "查無工號 Z9999" in r.json()["message"]

    def test_必須填理由(self, admin):
        for reason in ("", "   ", None):
            assert put(admin, "A1001", reason=reason).status_code == 422

    def test_角色必須合法_啟用者至少一個角色(self, admin):
        assert "不支援的角色" in put(admin, "A1001", roles=["operator"]).json()["message"]
        assert "至少要選一個角色" in put(admin, "A1001", roles=[]).json()["message"]
        assert put(admin, "A1001", roles=[], active=False).status_code == 200      # 停用時可以沒有角色

    def test_每次異動留版本紀錄與稽核(self, admin, db):
        put(admin, "A1001", reason="新進")
        put(admin, "A1001", roles=["viewer", "admin"], reason="升為管理員")
        history = admin.get("/api/admin/people/A1001/history").json()["history"]
        assert [(h["version"], h["reason"], h["changed_by"]) for h in history] == [(2, "升為管理員", "boss"), (1, "新進", "boss")]
        assert history[0]["snapshot"]["roles"] == ["admin", "viewer"]
        audit = [a for a in admin.get("/api/admin/audit").json()["data"] if a["action"].startswith("person_")]
        assert [a["action"] for a in audit[:2]] == ["person_update", "person_create"]

    def test_已在名單但員工表查無_權限與快照保留(self, admin, db):
        add_person(db, "L0001", ["admin"], name="離職的人")
        listing = admin.get("/api/admin/people").json()["people"]
        assert next(p for p in listing if p["account"] == "L0001")["directory"] == {"found": False}
        r = put(admin, "L0001", roles=["viewer"], reason="降級", display_name="亂填")
        assert r.status_code == 200
        p = r.json()["person"]
        assert p["display_name"] == "離職的人" and p["roles"] == ["viewer"]        # 姓名維持快照

    def test_名單頁附員工表現況(self, admin, db):
        add_person(db, "A1001", ["viewer"], name="舊名字")
        body = admin.get("/api/admin/people").json()
        row = body["people"][0]
        assert row["directory"]["found"] is True and row["directory"]["name"] == "王小明"
        assert body["employee_table"] == {"configured": True, "problem": ""}
        assert body["bootstrap_admins"] == ["boss"]

    def test_沒設定員工表時接受手動輸入(self, db, monkeypatch):
        api = build(db, monkeypatch, directory=EmployeeDirectory("x", ""))
        with TestClient(api.app, follow_redirects=False) as c:
            login(c, "boss")
            r = put(c, "M0001", display_name="手動人員", email="m@x.com")
            assert r.status_code == 200 and r.json()["person"]["display_name"] == "手動人員"
            assert "請填寫姓名" in put(c, "M0002").json()["message"]

    def test_工號格式不合法(self, admin):
        assert put(admin, "bad account").status_code in (404, 422)
        assert put(admin, "a;b").status_code == 422


class TestSelfProtection:
    @pytest.fixture
    def me(self, db, monkeypatch, employees):
        """以名單中的管理員 A1001 登入（沒有緊急管理員，才驗得到「最後一位管理員」規則）。"""
        api = build(db, monkeypatch, admins=(), directory=EmployeeDirectory(employees, "base.kh_ad_employees"))
        db.save_person("A1001", "王小明", "a1001@example.com", ["admin"], True, "初始", "SYSTEM")
        with TestClient(api.app, follow_redirects=False) as c:
            login(c, "A1001")
            yield c

    def test_不能停用自己(self, me):
        r = put(me, "A1001", roles=["admin"], active=False, reason="x")
        assert r.status_code == 422 and "不能停用自己" in r.json()["message"]

    def test_不能移除自己的管理員角色(self, me):
        r = put(me, "A1001", roles=["viewer"], reason="x")
        assert r.status_code == 422 and "不能移除自己" in r.json()["message"]

    def test_最後一位管理員不能被停用或降級(self, me, db):
        db.save_person("A1002", "李大華", "", ["admin"], True, "r", "SYSTEM")
        assert put(me, "A1002", roles=["admin"], active=False, reason="x").status_code == 200      # 還有 A1001
        db.save_person("A1002", "李大華", "", ["admin"], True, "r", "SYSTEM")
        db.save_person("A1001", "王小明", "", ["viewer"], True, "r", "SYSTEM")                      # A1001 不再是管理員
        c2 = TestClient(me.app, follow_redirects=False)
        # 此時唯一的管理員是 A1002；用 A1002 登入嘗試降級自己以外的唯一管理員
        assert login(c2, "A1002").status_code == 200
        r = put(c2, "A1002", roles=["viewer"], reason="x")
        assert r.status_code == 422                                                              # 自己降級被拒

    def test_最後一位管理員規則_有緊急管理員時放行(self, db, monkeypatch, employees):
        api = build(db, monkeypatch, admins=("boss",), directory=EmployeeDirectory(employees, "base.kh_ad_employees"))
        db.save_person("A1002", "李大華", "", ["admin"], True, "r", "SYSTEM")
        with TestClient(api.app, follow_redirects=False) as c:
            login(c, "boss")
            assert put(c, "A1002", roles=["viewer"], reason="降級").status_code == 200


# ------------------------------------------------------------------ 頁面
class TestPeoplePage:
    def test_頁面結構(self, admin):
        html = admin.get("/people").text
        assert "人員與權限" in html and "person-picker.js" in html and 'id="roleBoxes"' in html
        assert "系統管理員" in html and "檢視者" in html

    def test_導覽列對管理員顯示人員與權限_對檢視者不顯示(self, client, db):
        add_person(db, "V1", ["viewer"])
        login(client, "V1")
        assert "/people" not in client.get("/history").text
        add_person(db, "AD1", ["admin"])
        c2 = TestClient(client.app, follow_redirects=False)
        login(c2, "AD1")
        assert "/people" in c2.get("/history").text

    def test_舊的帳號管理與修改密碼已移除(self, admin):
        assert admin.get("/users").status_code == 404
        assert admin.get("/api/users").status_code == 404
        assert admin.post("/api/change-password", json={}).status_code == 404
