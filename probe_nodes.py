"""探測 OPC UA 節點（唯讀）：確認某個 NodeId 在你的 Kepware 上「真的存在、是什麼、有沒有值」。

用途：想把系統層級的節點（例如 Session 連線數）加進監控點位清單前，先看 Kepware 實際回報什麼。
標準節點的定義只能告訴你「規格怎麼寫」，Kepware 有沒有實作、有沒有填值，只有連上去讀才知道。

  python probe_nodes.py                        讀 settings.ini 裡所有 Server，檢查內建的候選節點
  python probe_nodes.py --server kepware_a     只檢查指定的 Server（名稱同 [OPC] Servers）
  python probe_nodes.py --node "ns=0;i=2277"   指定節點（可重複；有指定時不讀內建候選清單）
  python probe_nodes.py --browse               另外列出 ServerDiagnosticsSummary 底下實際存在的節點
  python probe_nodes.py --sessions             列出目前每一條 Session（名稱、應用程式、最近聯絡時間、Read 請求數）
  python probe_nodes.py --session-check        驗證 Session 數：再開一條測試連線，看數字是否 +1、關閉後是否回到原值

只讀取，不寫入任何東西；連線與認證設定沿用 settings.ini 的 [OPC]，不會顯示密碼。
結果的「判定」欄：
  可監控      數值型，可以放進監控點位清單用 Condition／Threshold 判斷
  時間        時間型（例如 CurrentTime），看是否持續前進；目前的點位清單條件還不能直接判斷
  不是數值    結構或陣列（例如 SubscriptionDiagnosticsArray），不能直接設閾值
  不是變數    節點存在但是物件或型別定義，沒有值可讀（例如 i=11551）
  沒有值      變數存在，但伺服器沒有填值（值是空的）
  Bad         讀取回傳錯誤狀態（常見：Kepware 沒有實作這個節點）
"""
import argparse
import asyncio
import configparser
import enum
import sys
from datetime import datetime, timezone

from asyncua import ua

import app_config
from opc_connection import OPCConnection

CONNECT_TIMEOUT = 10
SETTLE_SECONDS = 1          # Session 診斷計數不一定即時更新，開關連線後稍等再讀

# 候選節點：OPC UA 標準節點（ns=0）。依用途排列：
#   服務是否有回應／是否重啟：CurrentTime 2258、StartTime 2257、State 2259
#   Session：目前數 2277、累計 2278、被拒 2279／3705、逾時 2281、異常中斷 2282
#   訂閱與請求：2285、2286、2287、2288；逐條 Session 清單 3707；診斷開關 2294
#   另外保留使用者先前提供的 2290、11551（確認它們不是可監控的數字）與讀取上限 11705
DEFAULT_NODES = [
    "ns=0;i=2258", "ns=0;i=2257", "ns=0;i=2259",
    "ns=0;i=2277", "ns=0;i=2278", "ns=0;i=2279", "ns=0;i=3705", "ns=0;i=2281", "ns=0;i=2282",
    "ns=0;i=2285", "ns=0;i=2286", "ns=0;i=2287", "ns=0;i=2288",
    "ns=0;i=3707", "ns=0;i=2294", "ns=0;i=2290", "ns=0;i=11551", "ns=0;i=11705",
]
SUMMARY_NODE = "ns=0;i=2275"      # Server_ServerDiagnostics_ServerDiagnosticsSummary
SESSION_COUNT_NODE = "ns=0;i=2277"        # CurrentSessionCount
SESSION_ARRAY_NODE = "ns=0;i=3707"        # SessionsDiagnosticsSummary.SessionDiagnosticsArray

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
    if data_type == "DateTime" or isinstance(value, datetime):
        return "時間", "時間型：看是否持續前進"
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


SERVER_STATE_NODE = "ns=0;i=2259"          # ServerStatus.State（OPC UA 定義的列舉：0 Running 才是正常）


def show_value(value, nodeid=""):
    """值的顯示文字：時間顯示到秒，列舉（例如 ServerState）顯示「數字 名稱」，陣列顯示筆數。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, enum.Enum):
        return f"{int(value.value)} {value.name}"
    if nodeid == SERVER_STATE_NODE and isinstance(value, int):
        try:
            return f"{value} {ua.ServerState(value).name}"
        except ValueError:
            return str(value)
    if isinstance(value, (list, tuple)):
        return f"[{len(value)} 筆]"
    return str(value)


def format_row(row):
    verdict, why = classify(row["node_class"], row["data_type"], row["value"], row["status_ok"])
    if row["error"]:
        verdict, why = "Bad", row["status"] or row["error"]
    shown = show_value(row["value"], row["nodeid"])
    return (f"  {row['nodeid']:<14s} {row['name'] or '-':<34s} {row['node_class'] or '-':<9s} "
            f"{row['data_type'] or '-':<10s} {shown[:19]:<19s} {row['status'] or '-':<12s} {verdict}（{why}）")


def _as_utc(dt):
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clock(dt):
    dt = _as_utc(dt)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") + "Z" if dt else "-"


def describe_session(entry, now=None):
    """SessionDiagnosticsDataType → 一列要顯示的資料。時間一律顯示 UTC（結尾 Z），避免和本機時區混淆。"""
    now = now or datetime.now(timezone.utc)
    desc = getattr(entry, "ClientDescription", None)
    app = ""
    if desc is not None:
        name = getattr(desc, "ApplicationName", None)
        app = (getattr(name, "Text", "") or "") or (getattr(desc, "ApplicationUri", "") or "")
    last = _as_utc(getattr(entry, "ClientLastContactTime", None))
    reads = getattr(getattr(entry, "ReadCount", None), "TotalCount", None)
    return {
        "name": getattr(entry, "SessionName", "") or "", "application": app,
        "connected": _clock(getattr(entry, "ClientConnectionTime", None)),
        "last_contact": _clock(last),
        "idle_seconds": None if last is None else max(0, int((now - last).total_seconds())),
        "reads": reads,
    }


def format_session(info):
    idle = "-" if info["idle_seconds"] is None else str(info["idle_seconds"])
    reads = "-" if info["reads"] is None else str(info["reads"])
    return (f"  {info['name'][:28]:<28s} {info['application'][:26]:<26s} {info['connected']:<21s} "
            f"{info['last_contact']:<21s} {idle:>8s} {reads:>10s}")


async def list_sessions(client):
    """列出逐條 Session。讀不到（沒有實作、診斷關閉、帳號沒有權限）時回傳 (None, 原因)。"""
    try:
        entries = await client.get_node(SESSION_ARRAY_NODE).read_value()
    except Exception as ex:
        return None, f"{type(ex).__name__}: {ex}"
    return [describe_session(e) for e in (entries or [])], ""


def session_check_verdict(before, during, after):
    """Session 數驗證：基準 → 多開一條測試連線 → 關閉後。回傳 (結論, 說明)。"""
    if before is None or during is None or after is None:
        return "無法驗證", "Session 數讀不到值（伺服器沒有實作、診斷關閉，或帳號沒有權限）；請先看上面的『判定』與狀態"
    if during == before + 1 and after == before:
        return "一致", "多開一條連線數字 +1，關閉後回到原值：Session 數可信，可以拿來監控"
    return "不一致", (f"{before} → {during} → {after}，不是預期的 +1 再回到原值；"
                      "可能期間有其他 client 連線或斷線，請在安靜的時段重試，仍不一致就不要依賴這個數字")


async def session_check(config, name, url, client):
    """依官方資料的現場驗證步驟 2：保留原連線，另開一條測試 Session，再正常中斷，觀察 Session 數。"""
    node = client.get_node(SESSION_COUNT_NODE)
    await asyncio.sleep(SETTLE_SECONDS)              # 本工具剛連上，先等計數更新再讀基準，否則可能漏算自己這一條
    try:
        before = await node.read_value()
    except Exception as ex:
        print(f"  Session 數驗證：讀不到 CurrentSessionCount（{type(ex).__name__}）")
        return
    second = build_connection(config, name, url)
    try:
        await asyncio.wait_for(second.connect(), timeout=CONNECT_TIMEOUT)
        await asyncio.sleep(SETTLE_SECONDS)
        during = await node.read_value()
    except Exception as ex:
        print(f"  Session 數驗證：無法建立測試連線（{type(ex).__name__}）")
        return
    finally:
        await second.disconnect()
    await asyncio.sleep(SETTLE_SECONDS)
    after = await node.read_value()
    verdict, why = session_check_verdict(before, during, after)
    print(f"  Session 數驗證：基準 {before}（含本工具自己的連線）→ 多開一條 {during} → 關閉後 {after}")
    print(f"  結論：{verdict}。{why}")


async def browse_summary(client):
    """列出 ServerDiagnosticsSummary 的子節點與其值，看 Kepware 實際提供哪些。"""
    out = []
    for child in await client.get_node(SUMMARY_NODE).get_children():
        out.append(await read_node(client, child.nodeid.to_string()))
    return out


async def probe_server(config, name, url, nodes, browse, sessions=False, check=False):
    conn = build_connection(config, name, url)
    print(f"\n=== {name} ===")
    try:
        await asyncio.wait_for(conn.connect(), timeout=CONNECT_TIMEOUT)
    except Exception as ex:
        print(f"  無法連線（{type(ex).__name__}）：請確認 Server 位址、安全設定與 Kepware 的 OPC UA 服務")
        return False
    try:
        print(f"  {'NodeId':<14s} {'BrowseName（伺服器回報）':<34s} {'類別':<9s} {'型別':<10s} {'值':<19s} {'狀態':<12s} 判定")
        for nodeid in nodes:
            print(format_row(await read_node(conn.client, nodeid)))
        if browse:
            print("\n  ServerDiagnosticsSummary 底下實際存在的節點：")
            for row in await browse_summary(conn.client):
                print(format_row(row))
        if sessions:
            infos, why = await list_sessions(conn.client)
            print("\n  目前的 Session（時間為 UTC）：")
            if infos is None:
                print(f"  讀不到逐條 Session 清單（{why}）；請確認伺服器有提供、診斷已開啟、帳號可讀")
            elif not infos:
                print("  清單是空的（伺服器沒有填入資料，或診斷未開啟）")
            else:
                print(f"  {'Session 名稱':<28s} {'應用程式':<26s} {'建立時間':<21s} {'最近聯絡':<21s} {'距今(秒)':>8s} {'Read 請求':>10s}")
                for info in infos:
                    print(format_session(info))
        if check:
            print()
            await session_check(config, name, url, conn.client)
    finally:
        await conn.disconnect()
    return True


async def main(argv=None):
    parser = argparse.ArgumentParser(description="探測 OPC UA 節點（唯讀）")
    parser.add_argument("--server", help="只檢查這個 Server 名稱")
    parser.add_argument("--node", action="append", help='要檢查的 NodeId，例如 "ns=0;i=2277"；可重複')
    parser.add_argument("--browse", action="store_true", help="另外列出 ServerDiagnosticsSummary 的子節點")
    parser.add_argument("--sessions", action="store_true", help="列出目前每一條 Session（SessionDiagnosticsArray）")
    parser.add_argument("--session-check", action="store_true", help="驗證 Session 數：多開一條測試連線，看是否 +1")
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
    results = [await probe_server(config, name, url, nodes, args.browse, args.sessions, args.session_check)
               for name, url in servers]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
