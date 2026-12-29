"""「憑證」頁與 API：檢視、手動登錄、權限、CSRF、Dashboard 摘要（需要 PostgreSQL）。"""
import base64
import configparser
import datetime as dt

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

import app_config
import cert_watch as cw

pytestmark = pytest.mark.db
UTC = dt.timezone.utc
INI = "[OPC]\nServers = kepware_a|opc.tcp://h:1, kepware_b|opc.tcp://h:2\n[CertWatch]\nWarnDays = 30,14,7\n"


@pytest.fixture
def app(db, monkeypatch):
    from web import api
    monkeypatch.setattr(app_config, "AUTH_MODE", "mock")
    monkeypatch.setattr(app_config, "APP_ENV", "development")
    monkeypatch.setattr(app_config, "AUTH_ADMIN_ACCOUNTS", ["boss"])
    cfg = configparser.ConfigParser()
    cfg.read_string(INI)
    api.init_app(db, cfg)
    return api


def login(client, account):
    r = client.post("/api/auth/login", json={"account": account, "password": "x"})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return client


@pytest.fixture
def admin(app):
    with TestClient(app.app, follow_redirects=False) as c:
        yield login(c, "boss")


@pytest.fixture
def viewer(app, db):
    db.save_person("V1", "檢視者", "", ["viewer"], True, "測試", "SYSTEM")
    with TestClient(app.app, follow_redirects=False) as c:
        yield login(c, "V1")


def cert_file(days, cn="EAP-Client", fmt="der"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=days, minutes=30)).sign(key, hashes.SHA256()))
    enc = serialization.Encoding.DER if fmt == "der" else serialization.Encoding.PEM
    return base64.b64encode(cert.public_bytes(enc)).decode()


def auto_row(db, server, name, days, category="server", endpoint="opc.tcp://h:1"):
    now = dt.datetime.now(UTC)
    db.record_certificate_check(server, category, name, endpoint, "config",
                                cw.CertInfo("CN=" + name, now - dt.timedelta(days=100), now + dt.timedelta(days=days, minutes=5), "f" * 64))


def create(client, **kw):
    body = {"server_name": "kepware_a", "target_name": "EAP 用戶端", "note": "EAP 系統", "not_after_date": "2027-06-30"}
    body.update(kw)
    return client.post("/api/certificates/manual", json=body)


class TestView:
    def test_檢視者看得到_並含等級與摘要(self, viewer, db):
        auto_row(db, "kepware_a", "OPC UA 伺服器", 400)
        auto_row(db, "kepware_a", "UA_Plant1.Dev1", 20, "channel", "opc.tcp://p:4840")
        auto_row(db, "kepware_b", "OPC UA 伺服器", 3)
        auto_row(db, "kepware_b", "舊憑證", -2, "channel", "opc.tcp://old:1")
        body = viewer.get("/api/certificates").json()
        by = {(r["server_name"], r["target_name"]): r for r in body["data"]}
        assert by[("kepware_a", "OPC UA 伺服器")]["level"] == "ok"
        assert by[("kepware_a", "UA_Plant1.Dev1")]["level"] == "warning"
        assert by[("kepware_b", "OPC UA 伺服器")]["level"] == "critical"
        assert by[("kepware_b", "舊憑證")]["level"] == "expired"
        assert body["summary"] == {"expired": 1, "critical": 1, "warning": 1, "ok": 1, "unknown": 0, "unreachable": 0, "total": 4}
        assert [r["target_name"] for r in body["data"]] == ["舊憑證", "OPC UA 伺服器", "UA_Plant1.Dev1", "OPC UA 伺服器"]     # 已過期、3 天、20 天、400 天
        assert body["warn_days"] == [30, 14, 7] and body["servers"] == ["kepware_a", "kepware_b"] and body["is_admin"] is False

    def test_依到期日排序_最快到期在前(self, viewer, db):
        auto_row(db, "kepware_a", "甲", 100)
        auto_row(db, "kepware_a", "乙", 5, endpoint="opc.tcp://x:1")
        assert [r["target_name"] for r in viewer.get("/api/certificates").json()["data"]] == ["乙", "甲"]

    def test_無法讀取的對象也列出_計入無法讀取(self, viewer, db):
        db.record_certificate_check("kepware_a", "channel", "MES-UA", "opc.tcp://m:1", "config", None, "unreachable", "連線逾時")
        body = viewer.get("/api/certificates").json()
        row = body["data"][0]
        assert (row["check_status"], row["error_msg"], row["not_after"], row["days_left"], row["level"]) == \
               ("unreachable", "連線逾時", None, None, "unknown")
        assert body["summary"]["unreachable"] == 1

    def test_時間以台北時間顯示(self, viewer, db):
        db.save_manual_certificate("kepware_a", "X", dt.datetime(2026, 12, 31, 16, 0, tzinfo=UTC), None, None, "", "A1")
        assert viewer.get("/api/certificates").json()["data"][0]["not_after_date"] == "2027-01-01"      # UTC 16:00 = 台北隔天 00:00

    def test_未登入403(self, app):
        with TestClient(app.app, follow_redirects=False) as c:
            assert c.get("/api/certificates").status_code == 403
            assert c.get("/certificates").status_code == 302

    def test_頁面與導覽列(self, viewer, admin):
        html = viewer.get("/certificates").text
        assert "憑證到期" in html and 'id="certBody"' in html and "/certificates" in viewer.get("/history").text

    def test_Dashboard快照含憑證摘要(self, viewer, db):
        auto_row(db, "kepware_a", "OPC UA 伺服器", 3)
        auto_row(db, "kepware_b", "OPC UA 伺服器", -1)
        snap = viewer.get("/api/dashboard/status").json()["certificates"]
        assert snap["critical"] == 1 and snap["expired"] == 1 and snap["total"] == 2
        assert 'id="certBanner"' in viewer.get("/").text


class TestManual:
    def test_檢視者不能登錄修改刪除(self, viewer, admin, db):
        assert create(viewer).status_code == 403
        cid = create(admin).json()["id"]
        assert viewer.put(f"/api/certificates/manual/{cid}", json={}).status_code == 403
        assert viewer.delete(f"/api/certificates/manual/{cid}").status_code == 403
        assert viewer.post("/api/certificates/parse", json={}).status_code == 403

    def test_以到期日登錄_當天結束才算到期(self, admin, db):
        r = create(admin, not_after_date="2027-06-30")
        assert r.status_code == 200
        row = db.list_certificates()[0]
        assert (row["category"], row["source"], row["server_name"], row["target_name"], row["note"], row["updated_by"]) == \
               ("manual", "manual", "kepware_a", "EAP 用戶端", "EAP 系統", "boss")
        assert row["not_after"] == "2027-06-30 23:59:59" and row["check_status"] == "ok"

    def test_上傳憑證檔_自動讀到期日_DER與PEM(self, admin, db):
        for fmt in ("der", "pem"):
            b64 = cert_file(40, cn=f"EAP-{fmt}", fmt=fmt)
            parsed = admin.post("/api/certificates/parse", json={"cert_base64": b64}).json()
            assert "EAP-" in parsed["subject"] and 39 <= parsed["days_left"] <= 40
            assert create(admin, target_name=f"檔案-{fmt}", cert_base64=b64, not_after_date="").status_code == 200
        rows = {r["target_name"]: r for r in db.list_certificates()}
        assert "EAP-der" in rows["檔案-der"]["subject"] and rows["檔案-der"]["days_left"] in (39, 40)

    def test_憑證檔優先於手填日期(self, admin, db):
        b64 = cert_file(40)
        create(admin, cert_base64=b64, not_after_date="2030-01-01")
        assert db.list_certificates()[0]["days_left"] in (39, 40)

    @pytest.mark.parametrize("changes,message", [
        ({"server_name": ""}, "Server"), ({"target_name": "  "}, "憑證名稱"), ({"target_name": "x" * 201}, "憑證名稱"),
        ({"not_after_date": ""}, "上傳憑證檔，或填寫到期日"), ({"not_after_date": "2027/06/30"}, "YYYY-MM-DD"),
        ({"cert_base64": "!!!不是base64"}, "憑證檔內容不正確"), ({"cert_base64": base64.b64encode(b"garbage").decode()}, "無法解析憑證"),
    ])
    def test_輸入錯誤回422(self, admin, changes, message):
        r = create(admin, **changes)
        assert r.status_code == 422 and message in r.json()["message"]

    def test_同Server同名重複回409_不同Server可同名(self, admin):
        assert create(admin).status_code == 200
        assert create(admin).status_code == 409
        assert create(admin, server_name="kepware_b").status_code == 200

    def test_修改與刪除(self, admin, db):
        cid = create(admin).json()["id"]
        assert admin.put(f"/api/certificates/manual/{cid}", json={"server_name": "kepware_b", "target_name": "改名後",
                                                                  "not_after_date": "2028-01-31", "note": "新備註"}).status_code == 200
        row = db.list_certificates()[0]
        assert (row["server_name"], row["target_name"], row["note"], row["not_after"]) == ("kepware_b", "改名後", "新備註", "2028-01-31 23:59:59")
        assert admin.delete(f"/api/certificates/manual/{cid}").status_code == 200
        assert db.list_certificates() == []
        assert admin.delete(f"/api/certificates/manual/{cid}").status_code == 404
        assert admin.put(f"/api/certificates/manual/{cid}", json={"server_name": "a", "target_name": "b", "not_after_date": "2028-01-31"}).status_code == 404

    def test_自動檢查的對象不能刪除也不能改(self, admin, db):
        auto_row(db, "kepware_a", "OPC UA 伺服器", 100)
        auto_id = db.list_certificates()[0]["id"]
        assert admin.delete(f"/api/certificates/manual/{auto_id}").status_code == 404
        assert admin.put(f"/api/certificates/manual/{auto_id}", json={"server_name": "a", "target_name": "b", "not_after_date": "2028-01-31"}).status_code == 404
        assert len(db.list_certificates()) == 1

    def test_需要CSRF權杖(self, admin):
        admin.headers.pop("X-CSRF-Token")
        assert create(admin).status_code == 403

    def test_異動寫入稽核(self, admin, db):
        cid = create(admin).json()["id"]
        admin.delete(f"/api/certificates/manual/{cid}")
        actions = [a["action"] for a in db.list_audit(10)]
        assert "certificate_manual_create" in actions and "certificate_manual_delete" in actions

    def test_手動登錄的過期憑證會進提醒(self, admin, db):
        from unittest.mock import MagicMock
        create(admin, not_after_date=(dt.date.today() + dt.timedelta(days=10)).isoformat())
        mailer = MagicMock()
        watcher = cw.CertWatcher(db, mailer, configparser.ConfigParser(), mail_to=["it@x.com"])
        assert watcher.evaluate_alerts() == 1
        assert "EAP 用戶端" in mailer.enqueue.call_args.kwargs["subject"]
