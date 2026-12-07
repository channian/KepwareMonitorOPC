"""probe_nodes.py：節點探測（唯讀）。判定邏輯、Server 清單解析，以及對本機 OPC UA 伺服器的端對端讀取。"""
import asyncio
import configparser
import socket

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
