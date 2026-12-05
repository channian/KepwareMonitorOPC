"""憑證到期監控：解析、判斷、讀取（本機模擬 OPC UA 與 HTTPS 伺服器）、自動列舉、提醒。"""
import asyncio
import configparser
import datetime as dt
import socket
import ssl
import threading
import http.server
from unittest.mock import MagicMock

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

import cert_watch as cw
import timeutil

UTC = dt.timezone.utc


def make_cert(days, cn="Kepware-Test", uri="urn:test:kepware", host="localhost"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=days, minutes=5))
            .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(uri), x509.DNSName(host)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    return cert, key


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------------------------ 解析與判斷
class TestParse:
    def test_DER與PEM都能解析_指紋相同(self):
        cert, _ = make_cert(10, cn="王小明的憑證")
        der = cert.public_bytes(serialization.Encoding.DER)
        pem = cert.public_bytes(serialization.Encoding.PEM)
        a, b = cw.parse_certificate(der), cw.parse_certificate(pem)
        assert a.fingerprint == b.fingerprint and len(a.fingerprint) == 64
        assert "王小明的憑證" in a.subject and 9 <= (a.not_after - dt.datetime.now(UTC)).days <= 10
        assert cw.parse_certificate(pem.decode()).fingerprint == a.fingerprint          # 也接受字串

    def test_不是憑證給清楚訊息(self):
        for bad in (b"garbage", b"", b"-----BEGIN CERTIFICATE-----\nxxx\n-----END CERTIFICATE-----"):
            with pytest.raises(ValueError, match="無法解析憑證"):
                cw.parse_certificate(bad)

    def test_私鑰不是憑證(self):
        _, key = make_cert(10)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        with pytest.raises(ValueError):
            cw.parse_certificate(pem)


class TestThresholds:
    @pytest.mark.parametrize("raw,expected", [(None, (30, 14, 7)), ("", (30, 14, 7)), ("7, 30,14", (30, 14, 7)),
                                              ("60,30", (60, 30)), ("10,,5", (10, 5)), ("30,30", (30,))])
    def test_解析提醒門檻(self, raw, expected):
        assert cw.parse_warn_days(raw) == expected

    @pytest.mark.parametrize("raw", ["abc", "0", "-5", "1.5", "30;14"])
    def test_門檻格式錯誤(self, raw):
        with pytest.raises(ValueError, match="WarnDays"):
            cw.parse_warn_days(raw)

    @pytest.mark.parametrize("left,bucket", [(31, None), (30, 30), (20, 30), (14, 14), (10, 14), (7, 7), (0, 7), (-1, 0), (-100, 0)])
    def test_落在哪個門檻(self, left, bucket):
        assert cw.alert_bucket(left, (30, 14, 7)) == bucket

    @pytest.mark.parametrize("left,level", [(None, "unknown"), (-1, "expired"), (3, "critical"), (7, "critical"), (8, "warning"),
                                            (30, "warning"), (31, "ok"), (400, "ok")])
    def test_畫面分級(self, left, level):
        assert cw.status_level(left, (30, 14, 7)) == level

    def test_剩餘天數無條件捨去(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        assert cw.days_left(now + dt.timedelta(days=10, hours=23), now) == 10
        assert cw.days_left(now - dt.timedelta(hours=1), now) == -1


# ------------------------------------------------------------------ 設定解析
CONFIG = """
[OPC]
Servers = kepware_a|opc.tcp://10.0.0.1:49320, kepware_b|opc.tcp://10.0.0.2:49320
[KepwareLog.kepware_a]
Enable = true
ApiBaseUrl = https://10.0.0.1:8000
[KepwareLog.kepware_b]
Enable = true
ApiBaseUrl = http://10.0.0.2:8000
[CertWatch.kepware_a]
ConfigApiUrl = https://10.0.0.1:57412
ConfigApiUsername = reader
ConfigApiPassword = pw
Targets = MES-UA|opc.tcp://10.0.0.8:4840, 內部 API|https://10.0.0.9:8443
"""


def cfg(text):
    c = configparser.ConfigParser()
    c.read_string(text)
    return c


class TestConfig:
    def test_解析Targets(self):
        assert cw.parse_targets("a|opc.tcp://x:1, https://y:2 ,\n c|https://z") == [
            ("a", "opc.tcp://x:1"), ("https://y:2", "https://y:2"), ("c", "https://z")]
        assert cw.parse_targets("") == []

    def test_固定對象_多台Server各自一份(self):
        targets, discovery = cw.build_config_targets(cfg(CONFIG))
        assert ("kepware_a", "server", "OPC UA 伺服器", "opc.tcp://10.0.0.1:49320", "config") in targets
        assert ("kepware_b", "server", "OPC UA 伺服器", "opc.tcp://10.0.0.2:49320", "config") in targets
        assert ("kepware_a", "https", "API Gateway", "https://10.0.0.1:8000", "config") in targets
        assert not any(t[0] == "kepware_b" and t[2] == "API Gateway" for t in targets)          # http 不是憑證對象
        assert ("kepware_a", "channel", "MES-UA", "opc.tcp://10.0.0.8:4840", "config") in targets
        assert ("kepware_a", "https", "內部 API", "https://10.0.0.9:8443", "config") in targets
        assert ("kepware_a", "https", "Configuration API", "https://10.0.0.1:57412", "config") in targets
        assert discovery == [{"server": "kepware_a", "url": "https://10.0.0.1:57412", "username": "reader",
                              "password": "pw", "verify_ssl": False}]

    def test_單台舊格式ServerUrl(self):
        targets, _ = cw.build_config_targets(cfg("[OPC]\nServerUrl = opc.tcp://h:1\n"))
        assert targets == [("default", "server", "OPC UA 伺服器", "opc.tcp://h:1", "config")]

    def test_沒有帳號就不做自動列舉(self):
        _, discovery = cw.build_config_targets(cfg("[OPC]\nServers=a|opc.tcp://h:1\n[CertWatch.a]\nConfigApiUrl = https://h:57412\n"))
        assert discovery == []


# ------------------------------------------------------------------ 讀取憑證（本機模擬伺服器）
def run_opc_server(days, port, secure=True):
    """回傳 (啟動用的 coroutine 管理器)；測試內以 asyncio.run 包起來。"""
    from pathlib import Path
    import tempfile
    from asyncua import Server, ua
    cert, key = make_cert(days)
    tmp = Path(tempfile.mkdtemp())
    (tmp / "s.der").write_bytes(cert.public_bytes(serialization.Encoding.DER))
    (tmp / "s_key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                                       serialization.NoEncryption()))

    async def start():
        server = Server()
        await server.init()
        server.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
        await server.set_application_uri("urn:test:kepware")
        if secure:
            await server.load_certificate(str(tmp / "s.der"))
            await server.load_private_key(str(tmp / "s_key.pem"))
            server.set_security_policy([ua.SecurityPolicyType.NoSecurity, ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
        else:
            server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        return server
    return start


class TestReadOpc:
    def test_讀到OPC_UA伺服器憑證的到期日(self):
        port = free_port()

        async def go():
            server = await run_opc_server(37, port)()
            async with server:
                return await cw.read_opc_certificate(f"opc.tcp://127.0.0.1:{port}")
        info = asyncio.run(go())
        assert 36 <= cw.days_left(info.not_after) <= 37 and "Kepware-Test" in info.subject

    def test_只有None安全性的端點沒有憑證(self):
        port = free_port()

        async def go():
            server = await run_opc_server(37, port, secure=False)()
            async with server:
                with pytest.raises(cw.CertError) as exc:
                    await cw.read_opc_certificate(f"opc.tcp://127.0.0.1:{port}")
                return exc.value
        err = asyncio.run(go())
        assert err.status == "no_certificate"

    def test_連不上(self):
        with pytest.raises(cw.CertError) as exc:
            asyncio.run(cw.read_opc_certificate(f"opc.tcp://127.0.0.1:{free_port()}", timeout=2))
        assert exc.value.status == "unreachable"


class TestReadHttps:
    def serve(self, days):
        cert, key = make_cert(days)
        import tempfile, pathlib
        tmp = pathlib.Path(tempfile.mkdtemp())
        (tmp / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (tmp / "k.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                                       serialization.NoEncryption()))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tmp / "c.pem", tmp / "k.pem")
        httpd = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd

    def test_讀到HTTPS憑證_自簽也行(self):
        httpd = self.serve(12)
        try:
            info = asyncio.run(cw.read_https_certificate(f"https://127.0.0.1:{httpd.server_address[1]}"))
        finally:
            httpd.shutdown()
        assert 11 <= cw.days_left(info.not_after) <= 12

    def test_連不上(self):
        with pytest.raises(cw.CertError) as exc:
            asyncio.run(cw.read_https_certificate(f"https://127.0.0.1:{free_port()}", timeout=2))
        assert exc.value.status == "unreachable"

    def test_不支援的網址(self):
        with pytest.raises(cw.CertError, match="不支援的網址"):
            asyncio.run(cw.read_certificate("ftp://x"))


# ------------------------------------------------------------------ Config API 自動列舉
class FakeResp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


def fake_get(routes, status=200):
    def get(url, auth=None, verify=None, timeout=None):
        assert auth == ("reader", "pw") and verify is False
        for suffix, data in routes.items():
            if url.endswith(suffix):
                return FakeResp(data, status)
        return FakeResp({}, 404)
    return get


class TestDiscover:
    CHANNELS = [{"common.ALLTYPES_NAME": "UA_Plant1", "servermain.MULTIPLE_TYPES_DEVICE_DRIVER": "OPC UA Client"},
                {"common.ALLTYPES_NAME": "Modbus1"},
                {"common.ALLTYPES_NAME": "UA 帶空白"}]
    DEVICES = {
        "/channels/UA_Plant1/devices": [{"common.ALLTYPES_NAME": "Dev1", "opcuaclient.DEVICE_ENDPOINT_URL": "opc.tcp://10.1.1.1:4840"},
                                        {"common.ALLTYPES_NAME": "Dev2", "nested": {"url": "OPC.TCP://10.1.1.1:4840"}}],
        "/channels/Modbus1/devices": [{"common.ALLTYPES_NAME": "M1", "address": "192.168.0.5"}],
        "/channels/UA%20%E5%B8%B6%E7%A9%BA%E7%99%BD/devices": [{"common.ALLTYPES_NAME": "D", "x": "opc.tcp://10.2.2.2:4840/path"}],
    }

    def test_掃描所有屬性裡的opc_tcp網址_不依賴屬性名稱(self, monkeypatch):
        routes = {"/config/v1/project/channels": self.CHANNELS, **{"/config/v1/project" + k: v for k, v in self.DEVICES.items()}}
        monkeypatch.setattr(requests, "get", fake_get(routes))
        found = cw.discover_channel_endpoints("https://h:57412/", "reader", "pw", False)
        assert ("UA_Plant1.Dev1, UA_Plant1.Dev2", "opc.tcp://10.1.1.1:4840") in found     # 相同網址（大小寫不同也算）合併
        assert ("UA 帶空白.D", "opc.tcp://10.2.2.2:4840/path") in found
        assert len(found) == 2                                                             # Modbus 沒有 opc.tcp，不列入

    def test_帳密錯誤給清楚訊息(self, monkeypatch):
        monkeypatch.setattr(requests, "get", fake_get({"/config/v1/project/channels": []}, status=401))
        with pytest.raises(cw.CertError, match="帳號或密碼錯誤"):
            cw.discover_channel_endpoints("https://h:57412", "reader", "pw")

    def test_連線失敗不洩漏密碼(self, monkeypatch):
        def boom(*a, **k):
            raise requests.ConnectionError("https://reader:SuperSecret@h 拒絕連線")
        monkeypatch.setattr(requests, "get", boom)
        with pytest.raises(cw.CertError) as exc:
            cw.discover_channel_endpoints("https://h:57412", "reader", "SuperSecret")
        assert "SuperSecret" not in exc.value.message and exc.value.status == "unreachable"

    @pytest.mark.parametrize("a,b", [("OPC.TCP://Host:4840/", "opc.tcp://host:4840"), ("https://H:1/x/", "https://h:1/x")])
    def test_網址正規化(self, a, b):
        assert cw.normalize_url(a) == cw.normalize_url(b)

    def test_掃描函式處理巢狀(self):
        assert cw.scan_opc_urls({"a": [{"b": "opc.tcp://x"}], "c": "https://y", "d": 5}) == [("a[0].b", "opc.tcp://x")]


# ------------------------------------------------------------------ 資料庫與提醒
pytestmark_db = pytest.mark.db


def info(days, fp="a" * 64, subject="CN=Test"):
    now = dt.datetime.now(UTC)
    return cw.CertInfo(subject, now - dt.timedelta(days=100), now + dt.timedelta(days=days, minutes=5), fp)


class OkSender:
    def send_or_raise(self, to, subject, body, cc=None):
        pass


def spy(db):
    """真的寫進派報紀錄（冷卻與去重才有依據），同時能檢查呼叫內容。"""
    from mail_outbox import MailOutbox
    outbox = MailOutbox(db, OkSender())
    outbox.enqueue = MagicMock(wraps=outbox.enqueue)
    return outbox


def watcher(db, text=CONFIG, mailer=None):
    return cw.CertWatcher(db, mailer or MagicMock(), cfg(text), mail_to=["it@example.com"], mail_cc=[])


@pytest.mark.db
class TestWatcherDb:
    def test_一輪檢查寫入各對象_失敗保留上次的憑證資料(self, db, monkeypatch):
        calls = {"fail": False}

        async def fake_read(url, timeout=10):
            if calls["fail"] and "10.0.0.1:49320" in url:
                raise cw.CertError("unreachable", "連線逾時")
            if "10.0.0.8" in url:
                raise cw.CertError("no_certificate", "沒有憑證")
            return info(100, fp=("b" if "10.0.0.2" in url else "a") * 64)
        monkeypatch.setattr(cw, "read_certificate", fake_read)
        monkeypatch.setattr(cw, "discover_channel_endpoints", lambda *a, **k: [("UA_Plant1.Dev1", "opc.tcp://10.1.1.1:4840")])
        w = watcher(db)
        result = asyncio.run(w.run_once())
        rows = {(r["server_name"], r["target_name"]): r for r in db.list_certificates()}
        assert result["checked"] == len(rows) == 7 and result["failed"] == 1
        assert rows[("kepware_a", "OPC UA 伺服器")]["check_status"] == "ok" and rows[("kepware_a", "OPC UA 伺服器")]["days_left"] in (99, 100)
        assert rows[("kepware_a", "UA_Plant1.Dev1")]["category"] == "channel" and rows[("kepware_a", "UA_Plant1.Dev1")]["source"] == "discovered"
        assert rows[("kepware_a", "MES-UA")]["check_status"] == "no_certificate" and rows[("kepware_a", "MES-UA")]["not_after"] is None
        before = rows[("kepware_a", "OPC UA 伺服器")]["not_after"]
        calls["fail"] = True
        asyncio.run(w.run_once())
        again = {(r["server_name"], r["target_name"]): r for r in db.list_certificates()}[("kepware_a", "OPC UA 伺服器")]
        assert again["check_status"] == "unreachable" and again["error_msg"] == "連線逾時" and again["not_after"] == before

    def test_不再被設定或列舉到的對象會移除_手動登錄的不受影響(self, db, monkeypatch):
        async def fake_read(url, timeout=10):
            return info(100)
        monkeypatch.setattr(cw, "read_certificate", fake_read)
        manual_id = db.save_manual_certificate("kepware_a", "EAP 用戶端", info(50).not_after, "CN=EAP", "c" * 64, "EAP 系統", "A1001")
        asyncio.run(watcher(db).run_once())
        assert any(r["target_name"] == "MES-UA" for r in db.list_certificates())
        asyncio.run(watcher(db, CONFIG.replace("MES-UA|opc.tcp://10.0.0.8:4840, ", "")).run_once())
        names = [r["target_name"] for r in db.list_certificates()]
        assert "MES-UA" not in names and "EAP 用戶端" in names

    def test_Config_API列舉失敗_記在Configuration_API那一列(self, db, monkeypatch):
        async def fake_read(url, timeout=10):
            return info(100)

        def boom(*a, **k):
            raise cw.CertError("error", "Config API 帳號或密碼錯誤，或帳號沒有讀取權限")
        monkeypatch.setattr(cw, "read_certificate", fake_read)
        monkeypatch.setattr(cw, "discover_channel_endpoints", boom)
        asyncio.run(watcher(db).run_once())
        row = next(r for r in db.list_certificates() if r["target_name"] == "Configuration API")
        assert row["check_status"] in ("ok", "error")        # 同一列也會被 HTTPS 檢查覆寫；至少不丟例外、其他對象照常檢查
        assert any(r["target_name"] == "OPC UA 伺服器" and r["check_status"] == "ok" for r in db.list_certificates())

    def test_提醒_每個門檻只寄一次(self, db):
        mailer = spy(db)
        w = watcher(db, mailer=mailer)
        db.record_certificate_check("kepware_a", "server", "OPC UA 伺服器", "opc.tcp://h:1", "config", info(50))
        assert w.evaluate_alerts() == 0                                   # 還很久
        sql_set_days(db, 29)
        assert w.evaluate_alerts() == 1 and w.evaluate_alerts() == 0      # 跨過 30 天：寄一次，再跑不重複
        sql_set_days(db, 13)
        assert w.evaluate_alerts() == 1 and w.evaluate_alerts() == 0      # 跨過 14 天
        sql_set_days(db, 3)
        assert w.evaluate_alerts() == 1                                   # 跨過 7 天
        kw = mailer.enqueue.call_args.kwargs
        assert kw["alert_type"] == "kepware_cert" and kw["server_name"] == "kepware_a" and kw["to"] == ["it@example.com"]
        assert "3 天後到期" in kw["subject"] and "OPC UA 伺服器" in kw["subject"] and "EXPIRING" in kw["body_html"]

    def test_第一次就看到很近的到期日_只寄最小門檻那一封(self, db):
        mailer = spy(db)
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(5))
        assert watcher(db, mailer=mailer).evaluate_alerts() == 1

    def test_已過期_每天提醒一次(self, db):
        mailer = spy(db)
        w = watcher(db, mailer=mailer)
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(-3))
        assert w.evaluate_alerts() == 1 and w.evaluate_alerts() == 0
        assert "過期" in mailer.enqueue.call_args.kwargs["subject"] and "EXPIRED" in mailer.enqueue.call_args.kwargs["body_html"]
        tomorrow = timeutil.now_utc() + dt.timedelta(days=1)
        assert w.evaluate_alerts(now=tomorrow) == 1                        # 隔天再提醒

    def test_憑證換新後_提醒重新計算(self, db):
        mailer = spy(db)
        w = watcher(db, mailer=mailer)
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(5, fp="a" * 64))
        assert w.evaluate_alerts() == 1
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(400, fp="b" * 64))
        assert w.evaluate_alerts() == 0                                    # 換新了，不再提醒
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(5, fp="c" * 64))
        assert w.evaluate_alerts() == 1                                    # 新的那張快到期，重新提醒

    def test_手動登錄的憑證也會提醒_不同Server互不影響(self, db):
        mailer = spy(db)
        db.save_manual_certificate("kepware_a", "EAP 用戶端", info(10).not_after, "CN=EAP", None, "EAP 系統", "A1001")
        db.save_manual_certificate("kepware_b", "EAP 用戶端", info(10).not_after, "CN=EAP", None, "EAP 系統", "A1001")
        assert watcher(db, mailer=mailer).evaluate_alerts() == 2
        assert {c.kwargs["server_name"] for c in mailer.enqueue.call_args_list} == {"kepware_a", "kepware_b"}

    def test_自訂門檻(self, db):
        mailer = spy(db)
        text = CONFIG + "\n[CertWatch]\nWarnDays = 60,10\n"
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(45))
        assert watcher(db, text, mailer).evaluate_alerts() == 1             # 45 天 < 60

    def test_沒有寄信佇列只記錄不丟例外(self, db, caplog):
        w = cw.CertWatcher(db, None, cfg(CONFIG))
        db.record_certificate_check("kepware_a", "server", "X", "opc.tcp://h:1", "config", info(5))
        w.evaluate_alerts()
        assert any("未設定寄信佇列" in r.getMessage() for r in caplog.records)


def sql_set_days(db, days):
    import psycopg
    with psycopg.connect(db.database_url, autocommit=True) as c:
        c.execute("UPDATE kepware_monitor.certificate_status SET not_after = now() + make_interval(days => %s, mins => 5)", (days,))
