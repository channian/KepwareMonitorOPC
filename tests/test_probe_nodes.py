"""probe_nodes.py：節點探測（唯讀）。判定邏輯、Server 清單解析，以及對本機 OPC UA 伺服器的端對端讀取。"""
import asyncio
import configparser
import os
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

import probe_nodes


@pytest.mark.parametrize("node_class,data_type,value,ok,expected", [
    ("Variable", "UInt32", 3, True, "可監控"),
    ("Variable", "Boolean", False, True, "可監控"),
    ("Variable", "Double", 0.5, True, "可監控"),
    ("Variable", "UInt32", None, True, "沒有值"),
    ("Variable", "UInt32", 0, False, "Bad"),
    ("Variable", "ExtensionObject", None, True, "不是數值"),
    ("Variable", "UInt32", [1, 2], True, "不是數值"),
    ("Variable", "String", "abc", True, "不是數值"),
    ("Variable", "DateTime", datetime(2026, 12, 8, tzinfo=timezone.utc), True, "時間"),
    ("Object", None, None, True, "不是變數"),
    ("ObjectType", None, None, True, "不是變數"),
])
def test_classify(node_class, data_type, value, ok, expected):
    assert probe_nodes.classify(node_class, data_type, value, ok)[0] == expected


def _config(text):
    cfg = configparser.ConfigParser()
    cfg.read_string(text)
    return cfg


def test_parse_servers_multi_single_and_legacy():
    assert probe_nodes.parse_servers(_config("[OPC]\nServers = a|opc.tcp://h1:1, b|opc.tcp://h2:2\n")) == \
        [("a", "opc.tcp://h1:1"), ("b", "opc.tcp://h2:2")]
    assert probe_nodes.parse_servers(_config("[OPC]\nServers = opc.tcp://h1:1\n")) == [("opc.tcp://h1:1", "opc.tcp://h1:1")]
    assert probe_nodes.parse_servers(_config("[OPC]\nServerUrl = opc.tcp://h3:3\n")) == [("default", "opc.tcp://h3:3")]
    assert probe_nodes.parse_servers(_config("[OPC]\n")) == []


def test_default_nodes_include_the_ones_the_user_supplied():
    for nodeid in ("ns=0;i=2285", "ns=0;i=2286", "ns=0;i=2288", "ns=0;i=2290", "ns=0;i=11551"):
        assert nodeid in probe_nodes.DEFAULT_NODES


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_reads_standard_nodes_from_a_local_server_without_writing(capsys):
    """對本機標準 OPC UA 伺服器：確認名稱、型別判定都符合標準定義；密碼不會被印出。"""
    from asyncua import Server

    port = _free_port()

    async def scenario():
        server = Server()
        await server.init()
        server.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
        async with server:
            cfg = _config(f"[OPC]\nServers = ref|opc.tcp://127.0.0.1:{port}\nPassword = secret-should-not-print\n")
            conn = probe_nodes.build_connection(cfg, "ref", f"opc.tcp://127.0.0.1:{port}")
            await conn.connect()
            try:
                return {n: await probe_nodes.read_node(conn.client, n) for n in
                        ("ns=0;i=2277", "ns=0;i=2285", "ns=0;i=2290", "ns=0;i=11551", "ns=0;i=11705", "ns=0;i=999999")}
            finally:
                await conn.disconnect()

    rows = asyncio.run(scenario())
    # 標準定義：2277 是 Session 數、2285 是 Subscription 數（不是 Session），2290 是結構陣列，11551 是物件
    assert rows["ns=0;i=2277"]["name"] == "CurrentSessionCount"
    assert rows["ns=0;i=2285"]["name"] == "CurrentSubscriptionCount"
    assert rows["ns=0;i=2290"]["name"] == "SubscriptionDiagnosticsArray"
    assert rows["ns=0;i=11551"]["node_class"] == "Object"
    assert rows["ns=0;i=11705"]["name"] == "MaxNodesPerRead" and rows["ns=0;i=11705"]["value"] == 10000
    verdicts = {n: probe_nodes.classify(r["node_class"], r["data_type"], r["value"], r["status_ok"])[0] for n, r in rows.items()
                if r["node_class"]}
    assert verdicts["ns=0;i=2290"] == "不是數值" and verdicts["ns=0;i=11551"] == "不是變數" and verdicts["ns=0;i=11705"] == "可監控"
    # 不存在的節點：不丟例外，轉成可讀的結果
    assert rows["ns=0;i=999999"]["status_ok"] is False
    assert "secret-should-not-print" not in capsys.readouterr().out


def test_unreachable_server_reports_clearly_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    ini = tmp_path / "s.ini"
    ini.write_text("[OPC]\nServers = dead|opc.tcp://127.0.0.1:1\n", encoding="utf-8")
    monkeypatch.setenv("MONITOR_SETTINGS_FILE", str(ini))
    monkeypatch.setattr(probe_nodes, "CONNECT_TIMEOUT", 3)
    assert asyncio.run(probe_nodes.main(["--node", "ns=0;i=2277"])) == 1
    assert "無法連線" in capsys.readouterr().out


# ------------------------------------------------------------------ 顯示與 Session 清單
def test_show_value_variants():
    import enum
    from asyncua import ua

    class Color(enum.IntEnum):
        RED = 1
    assert probe_nodes.show_value(None) == ""
    assert probe_nodes.show_value(datetime(2026, 12, 8, 1, 2, 3, 999)) == "2026-12-08 01:02:03"
    assert probe_nodes.show_value(Color.RED) == "1 RED"
    assert probe_nodes.show_value([1, 2, 3]) == "[3 筆]"
    assert probe_nodes.show_value(0, "ns=0;i=2259") == "0 Running"             # ServerState：0 才是正常
    assert probe_nodes.show_value(ua.ServerState.CommunicationFault.value, "ns=0;i=2259") == "6 CommunicationFault"
    assert probe_nodes.show_value(99, "ns=0;i=2259") == "99"                   # 不認得的值不丟例外
    assert probe_nodes.show_value(7, "ns=0;i=2277") == "7"


def test_default_nodes_cover_liveness_sessions_and_the_session_array():
    for nodeid in ("ns=0;i=2258", "ns=0;i=2257", "ns=0;i=2259",                 # CurrentTime、StartTime、State
                   "ns=0;i=2277", "ns=0;i=2278", "ns=0;i=2281", "ns=0;i=2282", "ns=0;i=2285",
                   "ns=0;i=3707", "ns=0;i=2294"):
        assert nodeid in probe_nodes.DEFAULT_NODES
    assert len(probe_nodes.DEFAULT_NODES) == len(set(probe_nodes.DEFAULT_NODES))


def make_session(**kw):
    from asyncua import ua
    entry = ua.SessionDiagnosticsDataType()
    entry.SessionName = kw.get("name", "FMCS-Collector")
    entry.ClientDescription = ua.ApplicationDescription()
    entry.ClientDescription.ApplicationName = ua.LocalizedText(kw.get("app", "Collector App"))
    entry.ClientDescription.ApplicationUri = kw.get("uri", "urn:collector")
    entry.ClientConnectionTime = kw.get("connected", datetime(2026, 12, 8, 1, 0, 0))              # 沒帶時區：視為 UTC
    entry.ClientLastContactTime = kw.get("last", datetime(2026, 12, 8, 1, 59, 30, tzinfo=timezone.utc))
    entry.ReadCount = ua.ServiceCounterDataType(TotalCount=kw.get("reads", 1234), ErrorCount=0)
    return entry


def test_describe_session_fields_and_idle_seconds():
    now = datetime(2026, 12, 8, 2, 0, 0, tzinfo=timezone.utc)
    info = probe_nodes.describe_session(make_session(), now)
    assert info["name"] == "FMCS-Collector" and info["application"] == "Collector App"
    assert info["connected"] == "2026-12-08 01:00:00Z" and info["last_contact"] == "2026-12-08 01:59:30Z"
    assert info["idle_seconds"] == 30 and info["reads"] == 1234
    # 沒有應用程式名稱時退回 ApplicationUri；最近聯絡時間在未來（時鐘差）不出現負數
    uri_only = probe_nodes.describe_session(make_session(app="", uri="urn:x", last=now + timedelta(seconds=5)), now)
    assert uri_only["application"] == "urn:x" and uri_only["idle_seconds"] == 0


def test_format_session_tolerates_missing_fields():
    from asyncua import ua
    line = probe_nodes.format_session(probe_nodes.describe_session(ua.SessionDiagnosticsDataType()))
    assert isinstance(line, str)                            # 全部欄位都是預設值也不會丟例外
    assert "FMCS-Collector" in probe_nodes.format_session(probe_nodes.describe_session(make_session()))


@pytest.mark.parametrize("before,during,after,expected", [
    (1, 2, 1, "一致"),
    (3, 4, 3, "一致"),
    (1, 2, 2, "不一致"),            # 關閉後沒回到原值
    (1, 1, 1, "不一致"),            # 多開一條卻沒增加：這個數字不可信
    (1, 3, 1, "不一致"),            # 同時有別的連線
    (None, 2, 1, "無法驗證"),       # 讀不到不當成 0
    (1, None, 1, "無法驗證"),
])
def test_session_check_verdict(before, during, after, expected):
    assert probe_nodes.session_check_verdict(before, during, after)[0] == expected


def test_session_check_and_listing_against_a_local_server_that_maintains_the_counter(monkeypatch, capsys):
    """本機伺服器依實際連線數維護 CurrentSessionCount：驗證流程應判定「一致」；Session 清單沒有資料時回傳空清單。"""
    from asyncua import Server, ua

    monkeypatch.setattr(probe_nodes, "SETTLE_SECONDS", 0.4)
    port = _free_port()
    url = f"opc.tcp://127.0.0.1:{port}"

    async def scenario():
        server = Server()
        await server.init()
        server.set_endpoint(url)
        counter = server.get_node(ua.NodeId(2277, 0))
        async with server:
            async def maintain():
                while True:
                    await counter.write_value(ua.DataValue(ua.Variant(len(server.bserver.clients), ua.VariantType.UInt32)))
                    await asyncio.sleep(0.05)
            task = asyncio.create_task(maintain())
            cfg = _config(f"[OPC]\nServers = ref|{url}\n")
            conn = probe_nodes.build_connection(cfg, "ref", url)
            await conn.connect()
            try:
                sessions = await probe_nodes.list_sessions(conn.client)
                await probe_nodes.session_check(lambda n, u: probe_nodes.build_connection(cfg, n, u), "ref", url, conn.client)
                return sessions
            finally:
                await conn.disconnect()
                task.cancel()

    sessions = asyncio.run(scenario())
    out = capsys.readouterr().out
    assert sessions == ([], "")
    assert "結論：一致" in out


def test_session_check_reports_unreadable_counter_without_treating_it_as_zero(monkeypatch, capsys):
    from asyncua import Server

    monkeypatch.setattr(probe_nodes, "SETTLE_SECONDS", 0.1)
    port = _free_port()
    url = f"opc.tcp://127.0.0.1:{port}"

    async def scenario():
        server = Server()
        await server.init()
        server.set_endpoint(url)
        async with server:                                    # asyncua 預設不維護診斷計數：值是空的
            cfg = _config(f"[OPC]\nServers = ref|{url}\n")
            conn = probe_nodes.build_connection(cfg, "ref", url)
            await conn.connect()
            try:
                await probe_nodes.session_check(lambda n, u: probe_nodes.build_connection(cfg, n, u), "ref", url, conn.client)
            finally:
                await conn.disconnect()

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "結論：無法驗證" in out and "結論：一致" not in out


# ------------------------------------------------------------------ 單獨使用（不需要專案的其他檔案）
PROBE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "probe_nodes.py")


def _alone(tmp_path):
    """把 probe_nodes.py 單獨複製到空資料夾，模擬只把這一個檔案放到另一台電腦。"""
    target = tmp_path / "probe_nodes.py"
    target.write_text(open(PROBE_FILE, encoding="utf-8").read(), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "MONITOR_SETTINGS_FILE", "APP_CONFIG_FILE")}
    return target, env


def test_runs_alone_without_project_modules_or_dotenv(tmp_path):
    target, env = _alone(tmp_path)
    code = ("import sys, runpy; sys.argv = ['probe_nodes.py', '--help']\n"
            "try:\n    runpy.run_path('probe_nodes.py', run_name='not_main')\nexcept SystemExit:\n    pass\n"
            "print([m for m in ('app_config', 'opc_connection', 'diagnostic_service', 'dotenv') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().endswith("[]"), out.stdout          # 沒有載入任何專案模組或 python-dotenv


def test_alone_without_url_or_settings_explains_what_to_do(tmp_path):
    target, env = _alone(tmp_path)
    out = subprocess.run([sys.executable, str(target)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 2 and "--url" in out.stdout


def test_alone_with_url_reads_a_local_server_end_to_end(tmp_path):
    from asyncua import Server

    target, env = _alone(tmp_path)
    port = _free_port()
    url = f"opc.tcp://127.0.0.1:{port}"

    async def scenario():
        server = Server()
        await server.init()
        server.set_endpoint(url)
        async with server:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(target), "--url", url, "--node", "ns=0;i=11705", "--node", "ns=0;i=11551",
                cwd=tmp_path, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
            return proc.returncode, out.decode("utf-8", "replace")

    code, text = asyncio.run(scenario())
    assert code == 0, text
    assert "MaxNodesPerRead" in text and "可監控" in text and "OperationLimits" in text and "不是變數" in text


def test_alone_with_unreachable_url_exits_nonzero_with_a_reason(tmp_path):
    target, env = _alone(tmp_path)
    out = subprocess.run([sys.executable, str(target), "--url", "opc.tcp://127.0.0.1:1"], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 1 and "無法連線" in out.stdout and "防火牆" in out.stdout


def test_user_requires_url(monkeypatch, capsys):
    assert asyncio.run(probe_nodes.main(["--user", "someone"])) == 2
    assert "--url" in capsys.readouterr().out


def test_resolve_password_never_comes_from_the_command_line():
    asked = []
    assert probe_nodes.resolve_password(None, env={}, ask=lambda p: asked.append(p)) is None and not asked
    assert probe_nodes.resolve_password("u", env={"OPC_PASSWORD": "from-env"}, ask=lambda p: asked.append(p)) == "from-env"
    assert not asked                                               # 有環境變數就不詢問
    assert probe_nodes.resolve_password("u", env={}, ask=lambda p: "typed") == "typed"
    # 沒有任何命令列參數可以直接帶密碼
    help_text = subprocess.run([sys.executable, PROBE_FILE, "--help"], capture_output=True, text=True, timeout=60).stdout
    assert "--password" not in help_text and "OPC_PASSWORD" in help_text


def test_connection_sets_credentials_only_when_given():
    anon = probe_nodes.Connection("opc.tcp://h:1")
    assert getattr(anon.client, "_username", None) in (None, "")
    with_user = probe_nodes.Connection("opc.tcp://h:1", "None", "u1", "p1")
    assert with_user.client._username == "u1" and with_user.client._password == "p1"
    # settings.ini 模式：Authentication 不是 username 時，即使有帳號密碼也不使用（與背景服務一致）
    cfg = _config("[OPC]\nAuthentication = anonymous\nUsername = u\nPassword = p\n")
    assert getattr(probe_nodes.build_connection(cfg, "x", "opc.tcp://h:1").client, "_username", None) in (None, "")
    cfg2 = _config("[OPC]\nAuthentication = username\nUsername = u\nPassword = p\n")
    assert probe_nodes.build_connection(cfg2, "x", "opc.tcp://h:1").client._username == "u"


def test_settings_path_explicit_then_project_then_default(monkeypatch, tmp_path):
    assert str(probe_nodes.settings_path(str(tmp_path / "a.ini"))) == str(tmp_path / "a.ini")
    # 單獨複製（找不到 app_config）時：環境變數，再退回 Config/settings.ini
    monkeypatch.setitem(sys.modules, "app_config", None)           # 讓 import app_config 丟 ImportError
    monkeypatch.setenv("MONITOR_SETTINGS_FILE", str(tmp_path / "b.ini"))
    assert str(probe_nodes.settings_path()) == str(tmp_path / "b.ini")
    monkeypatch.delenv("MONITOR_SETTINGS_FILE")
    assert str(probe_nodes.settings_path()) == os.path.join("Config", "settings.ini")


def test_label_for():
    assert probe_nodes.label_for("opc.tcp://kep01:49320") == "kep01:49320"
    assert probe_nodes.label_for("kep01") == "kep01"


def test_diagnostics_hint_by_enabled_flag():
    assert "沒有開啟診斷" in probe_nodes.diagnostics_hint(False) and "不會寫入" in probe_nodes.diagnostics_hint(False)
    assert "沒有實作" in probe_nodes.diagnostics_hint(True)
    assert "無法判斷" in probe_nodes.diagnostics_hint(None)


def test_sessions_listing_failure_prints_enabled_flag_hint(tmp_path, monkeypatch, capsys):
    """本機伺服器的 Session 清單是空的、EnabledFlag 沒有值：輸出要帶判讀線索，且整體仍成功（結束碼 0）。"""
    from asyncua import Server

    port = _free_port()
    url = f"opc.tcp://127.0.0.1:{port}"
    monkeypatch.setenv("MONITOR_SETTINGS_FILE", str(tmp_path / "none.ini"))

    async def scenario():
        server = Server()
        await server.init()
        server.set_endpoint(url)
        async with server:
            return await probe_nodes.main(["--url", url, "--node", "ns=0;i=2259", "--sessions"])

    assert asyncio.run(scenario()) == 0
    out = capsys.readouterr().out
    assert "目前的 Session" in out and "EnabledFlag" in out
