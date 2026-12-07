"""探測 OPC UA 節點（唯讀）：確認某個 NodeId 在你的 Kepware 上「真的存在、是什麼、有沒有值」。

用途：想把系統層級的節點（例如 Session 連線數）加進監控點位清單前，先看 Kepware 實際回報什麼。
標準節點的定義只能告訴你「規格怎麼寫」，Kepware 有沒有實作、有沒有填值，只有連上去讀才知道。

  python probe_nodes.py                        讀 settings.ini 裡所有 Server，檢查內建的候選節點
  python probe_nodes.py --server kepware_a     只檢查指定的 Server（名稱同 [OPC] Servers）
  python probe_nodes.py --node "ns=0;i=2277"   指定節點（可重複；有指定時不讀內建候選清單）
  python probe_nodes.py --browse               另外列出 ServerDiagnosticsSummary 底下實際存在的節點

只讀取，不寫入任何東西；連線與認證設定沿用 settings.ini 的 [OPC]，不會顯示密碼。
結果的「判定」欄：
  可監控      數值型，可以放進監控點位清單用 Condition／Threshold 判斷
  不是數值    結構或陣列（例如 SubscriptionDiagnosticsArray），不能直接設閾值
  不是變數    節點存在但是物件或型別定義，沒有值可讀（例如 i=11551）
  沒有值      變數存在，但伺服器沒有填值（值是空的）
  Bad         讀取回傳錯誤狀態（常見：Kepware 沒有實作這個節點）
"""
import argparse
import asyncio
import configparser
import sys

import app_config
from opc_connection import OPCConnection

CONNECT_TIMEOUT = 10

# 候選節點：OPC UA 標準 Server 診斷（ns=0）。前五個是使用者提供的清單，其餘是標準裡對應「Session」的節點。
DEFAULT_NODES = [
    "ns=0;i=2285", "ns=0;i=2286", "ns=0;i=2288", "ns=0;i=2290", "ns=0;i=11551",   # 使用者提供
    "ns=0;i=2277", "ns=0;i=2278", "ns=0;i=2279", "ns=0;i=3705", "ns=0;i=2281", "ns=0;i=2282",
    "ns=0;i=2287", "ns=0;i=2294", "ns=0;i=11705",
]
SUMMARY_NODE = "ns=0;i=2275"      # Server_ServerDiagnostics_ServerDiagnosticsSummary

NUMERIC_TYPES = {"Byte", "SByte", "UInt16", "Int16", "UInt32", "Int32", "UInt64", "Int64", "Float", "Double", "Boolean"}


def classify(node_class, data_type, value, status_ok):
    """依讀到的結果判定能不能拿來監控；回傳 (代碼, 說明)。純函式，方便測試。"""
    if node_class is not None and node_class != "Variable":
        return "不是變數", f"節點類別是 {node_class}，沒有值可讀"
    if not status_ok:
        return "Bad", "讀取回傳錯誤狀態"
    if data_type == "ExtensionObject" or isinstance(value, (list, tuple, dict)):
        return "不是數值", "結構或陣列，不能直接設閾值"
    if value is None:
        return "沒有值", "變數存在但伺服器沒有填值"
    if data_type in NUMERIC_TYPES or isinstance(value, (int, float)):
        return "可監控", "數值型"
    return "不是數值", f"型別 {data_type}"


def parse_servers(config):
    """[OPC] Servers = 名稱|網址, ...；沒有時退回舊的單一 ServerUrl。回傳 [(名稱, 網址)]。"""
    raw = config.get("OPC", "Servers", fallback="").strip()
    servers = []
    if raw:
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            name, url = entry.split("|", 1) if "|" in entry else (entry, entry)
            servers.append((name.strip(), url.strip()))
    else:
        url = config.get("OPC", "ServerUrl", fallback="").strip()
        if url:
            servers.append(("default", url))
    return servers


def build_connection(config, name, url):
    return OPCConnection(
        name=name, url=url,
        security_policy=config.get("OPC", "SecurityPolicy", fallback="None").strip(),
        security_mode=config.get("OPC", "SecurityMode", fallback="None").strip(),
        authentication=config.get("OPC", "Authentication", fallback="anonymous").strip(),
        username=config.get("OPC", "Username", fallback="").strip() or None,
        password=config.get("OPC", "Password", fallback="").strip() or None,
    )


async def read_node(client, nodeid):
    """讀一個節點的 BrowseName、NodeClass、資料型別與值；任何一步失敗都轉成可讀的說明。"""
    row = {"nodeid": nodeid, "name": "", "node_class": None, "data_type": None, "value": None,
           "status": "", "status_ok": True, "error": ""}
    try:
        node = client.get_node(nodeid)
        row["name"] = (await node.read_browse_name()).Name
        row["node_class"] = (await node.read_node_class()).name
    except Exception as ex:
        row["error"] = f"{type(ex).__name__}: {ex}"
        row["status_ok"] = False
        row["status"] = "節點不存在或讀不到"
        return row
    if row["node_class"] != "Variable":
        return row
    try:
        row["data_type"] = (await node.read_data_type_as_variant_type()).name
        dv = await node.read_data_value()
        row["value"] = dv.Value.Value if dv.Value is not None else None
        row["status"] = dv.StatusCode.name
        row["status_ok"] = dv.StatusCode.is_good()
    except Exception as ex:
        row["error"] = f"{type(ex).__name__}: {ex}"
        row["status_ok"] = False
        row["status"] = "讀值失敗"
    return row


def format_row(row):
    verdict, why = classify(row["node_class"], row["data_type"], row["value"], row["status_ok"])
    if row["error"]:
        verdict, why = "Bad", row["status"] or row["error"]
    value = row["value"]
    shown = "" if value is None else (f"[{len(value)} 筆]" if isinstance(value, (list, tuple)) else str(value))
    return (f"  {row['nodeid']:<14s} {row['name'] or '-':<34s} {row['node_class'] or '-':<9s} "
            f"{row['data_type'] or '-':<10s} {shown[:16]:<16s} {row['status'] or '-':<12s} {verdict}（{why}）")


async def browse_summary(client):
    """列出 ServerDiagnosticsSummary 的子節點與其值，看 Kepware 實際提供哪些。"""
    out = []
    for child in await client.get_node(SUMMARY_NODE).get_children():
        out.append(await read_node(client, child.nodeid.to_string()))
    return out


async def probe_server(config, name, url, nodes, browse):
    conn = build_connection(config, name, url)
    print(f"\n=== {name} ===")
    try:
        await asyncio.wait_for(conn.connect(), timeout=CONNECT_TIMEOUT)
    except Exception as ex:
        print(f"  無法連線（{type(ex).__name__}）：請確認 Server 位址、安全設定與 Kepware 的 OPC UA 服務")
        return False
    try:
        print(f"  {'NodeId':<14s} {'BrowseName（伺服器回報）':<34s} {'類別':<9s} {'型別':<10s} {'值':<16s} {'狀態':<12s} 判定")
        for nodeid in nodes:
            print(format_row(await read_node(conn.client, nodeid)))
        if browse:
            print("\n  ServerDiagnosticsSummary 底下實際存在的節點：")
            for row in await browse_summary(conn.client):
                print(format_row(row))
    finally:
        await conn.disconnect()
    return True


async def main(argv=None):
    parser = argparse.ArgumentParser(description="探測 OPC UA 節點（唯讀）")
    parser.add_argument("--server", help="只檢查這個 Server 名稱")
    parser.add_argument("--node", action="append", help='要檢查的 NodeId，例如 "ns=0;i=2277"；可重複')
    parser.add_argument("--browse", action="store_true", help="另外列出 ServerDiagnosticsSummary 的子節點")
    args = parser.parse_args(argv)

    config = configparser.ConfigParser()
    path = app_config.settings_file()
    try:
        with open(path, encoding="utf-8-sig") as f:
            config.read_file(f)
    except FileNotFoundError:
        print(f"找不到設定檔 {path}，請確認 MONITOR_SETTINGS_FILE")
        return 2

    servers = parse_servers(config)
    if args.server:
        servers = [s for s in servers if s[0] == args.server]
    if not servers:
        print("沒有可檢查的 Server（確認 [OPC] Servers，或 --server 的名稱是否相符）")
        return 2
    nodes = args.node or DEFAULT_NODES
    results = [await probe_server(config, name, url, nodes, args.browse) for name, url in servers]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
