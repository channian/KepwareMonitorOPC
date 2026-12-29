"""Channel 健康頁與 Dashboard 的分類與狀態判定（純函式，不碰資料庫與網頁，方便測試）。

規則（使用者已確認，見手冊 04 的 D20）：

- 「正常／異常」只看 OPC 通訊；監控的數值與 Kepware 事件不計入通訊狀態（點位與系統指標各自顯示自己的狀態）。
- 每個監控點位（點位清單的一列）依 NodeId 自動分成三類，也可用點位清單的選填欄位 Group 強制指定：
    channel  (A) 設備通訊：`<Channel>.<Device>._System._Error`／`_SecondsInError`／`_NoError`
    tag      (B) 單點數據：其餘 `<Channel>.<Device>.<Tag...>`
    system   (C) 系統指標：沒有 Channel／Device 的 NodeId（`ns=0;i=2277` 這類標準節點，或 `_System._ClientCount`）
- NodeId 的前兩段是 Channel 與 Device（Kepware 的命名規則：Channel、Device 名稱不能含句點、不能以底線開頭）。
- 狀態由點位清單自己的 Condition／Threshold／CountNeeded 判定（與 Tags 頁一致）。
- 設備通訊（A）有 `_Error` 與 `_SecondsInError` 兩個指標時，**任一個異常就算異常**；兩個結論不一致時另外標示
  「指標不一致」（只是提醒，不改變異常的判定）。
- Server 連不上、或背景服務的資料過期時，這些狀態已不可信，一律標為「無法判斷」。
- 可用率只算設備通訊（A）：取最近 24 小時／7 天的讀值紀錄，異常的讀值次數占全部讀值次數的比例；
  沒有讀值紀錄的時段（例如 Server 連不上）不列入分母。
"""
import re

CATEGORIES = ("channel", "tag", "system")
ERROR_INDICATORS = ("_Error", "_SecondsInError", "_NoError")
NODEID_RE = re.compile(r"^(?:ns=(\d+);)?([sigb])=(.+)$", re.IGNORECASE)

# 狀態的嚴重程度（數字越大越嚴重）；彙整多個項目時取最嚴重的
STATE_RANK = {"alert": 5, "warn": 4, "unknown": 3, "ok": 2, "info": 1, "disabled": 0, "nodata": -1}


def parse_nodeid(nodeid):
    """'ns=2;s=Ch.Dev.Tag' → (2, 's', 'Ch.Dev.Tag')；格式不對回傳 None。沒寫 ns 視為 0。"""
    m = NODEID_RE.match((nodeid or "").strip())
    if not m:
        return None
    return int(m.group(1) or 0), m.group(2).lower(), m.group(3)


def normalize_group(value):
    """點位清單 Group 欄位：channel／tag／system（不分大小寫）；空白回傳 ''；不認得回傳 None。"""
    text = (value or "").strip().lower()
    if not text:
        return ""
    return text if text in CATEGORIES else None


def classify(nodeid, group=""):
    """回傳 dict：category、channel、device、indicator（_Error 等，否則 ''）。

    channel／device 沒有時為 ''（例如系統指標、或 Channel 層級的 `Ch._System._Error` 沒有 device）。
    """
    info = {"category": "tag", "channel": "", "device": "", "indicator": ""}
    parsed = parse_nodeid(nodeid)
    if parsed is not None:
        _, kind, ident = parsed
        segments = ident.split(".") if kind == "s" else []
        if kind != "s" or not segments or segments[0].startswith("_"):
            info["category"] = "system"
        else:
            info["channel"] = segments[0]
            # 設備名稱不會以底線開頭；第二段是 _System 之類表示這是 Channel 層級的標籤
            if len(segments) >= 3 and not segments[1].startswith("_"):
                info["device"] = segments[1]
            if len(segments) >= 3 and segments[-2] == "_System" and segments[-1] in ERROR_INDICATORS:
                info["category"] = "channel"
                info["indicator"] = segments[-1]
    override = normalize_group(group)
    if override:
        info["category"] = override
    return info


def resolve_server(server_name, connection_names):
    """點位清單的 Server 名稱 → 實際的連線名稱。

    只有一台連線時，背景服務不論清單寫什麼名稱都歸到這台（單台模式），這裡與它一致；
    多台時要名稱完全相同，對不上就保持原名（找不到連線資訊，狀態為無法判斷）。
    """
    names = list(connection_names)
    if server_name in names:
        return server_name
    if len(names) == 1:
        return names[0]
    return server_name


def row_state(row, connection, stale):
    """單一點位的狀態：disabled／unknown／info／alert／warn／ok。

    row：列表需有 enable、device_type、is_alert、counter、last_read_at；
    connection：該 Server 的連線資訊 {"connected": bool}，找不到為 None；
    stale：背景服務資料是否過期。
    """
    if not row.get("enable", True):
        return "disabled"
    if stale or connection is None or not connection.get("connected"):
        return "unknown"
    if not row.get("last_read_at"):
        return "unknown"          # 連線正常但還沒讀過（剛啟動或剛新增）
    if row.get("device_type") == "log":
        return "info"
    if row.get("is_alert"):
        return "alert"
    if (row.get("counter") or 0) > 0:
        return "warn"             # 已偵測到異常但累積次數還沒達 CountNeeded
    return "ok"


def worst(states, default="nodata"):
    """多個狀態取最嚴重的；沒有任何項目回傳 default。"""
    states = list(states)
    return max(states, key=lambda s: STATE_RANK.get(s, 0)) if states else default


def _abnormal_now(item):
    """這一輪讀到的就是異常（含還在累積次數的）；用來比較 _Error 與 _SecondsInError 是否一致。"""
    return item["state"] in ("alert", "warn")


def indicators_mismatch(items):
    """設備通訊的兩個指標（不同種類）是否對「現在是否異常」有不同結論。

    只比較已經讀到、可判斷的項目；少於兩種指標、或其中一個無法判斷就不算不一致。
    """
    by_kind = {}
    for it in items:
        if it["category"] != "channel" or not it["indicator"] or it["state"] not in ("ok", "warn", "alert"):
            continue
        by_kind.setdefault(it["indicator"], []).append(_abnormal_now(it))
    if len(by_kind) < 2:
        return False
    verdicts = {any(v) for v in by_kind.values()}
    return len(verdicts) > 1


def normalize_availability(raw, connection_names):
    """資料庫的可用率統計 {(history 的 server_name, 名稱, nodeid): stats} → 鍵換成對應的連線名稱（與 build_view 一致）。"""
    out = {}
    for (server, name, nodeid), stats in raw.items():
        out[(resolve_server(server, connection_names), name, nodeid)] = stats
    return out


def _percent(bad, total):
    return None if not total else round(100.0 * (total - bad) / total, 2)


def availability_of(stats):
    """stats：{'n24','bad24','n7','bad7'} → {'h24': %, 'd7': %}（沒有讀值紀錄為 None）。"""
    if not stats:
        return {"h24": None, "d7": None}
    return {"h24": _percent(stats["bad24"], stats["n24"]), "d7": _percent(stats["bad7"], stats["n7"])}


def combine_availability(stats_list):
    """多個項目的可用率合併（依讀值次數加權）。"""
    n24 = sum(s["n24"] for s in stats_list)
    n7 = sum(s["n7"] for s in stats_list)
    return {"h24": _percent(sum(s["bad24"] for s in stats_list), n24),
            "d7": _percent(sum(s["bad7"] for s in stats_list), n7)}


def _counts(states):
    out = {k: 0 for k in ("ok", "warn", "alert", "unknown", "info", "disabled")}
    for s in states:
        if s in out:
            out[s] += 1
    out["total"] = sum(out.values())
    return out


def build_view(rows, connections, stale, availability=None, fmt_time=lambda v: v or ""):
    """把點位狀態列彙整成 Server → Channel → Device 的樹，以及三類與可用率的摘要。

    rows：資料庫的 device_status 列表（db_service.list_device_status 的輸出，含 group、last_value、last_read_at）；
    connections：{連線名稱: {"connected": bool}}；
    availability：{(連線名稱, 點位名稱, nodeid): {'n24','bad24','n7','bad7'}}，缺少代表沒有讀值紀錄；
    fmt_time：把 last_read_at（datetime）轉成顯示文字。
    """
    availability = availability or {}
    names = list(connections)
    servers = {}

    def server_node(name):
        if name not in servers:
            conn = connections.get(name)
            if stale:
                state = "unknown"
            elif conn is None:
                state = "unknown"
            else:
                state = "ok" if conn.get("connected") else "alert"
            servers[name] = {"name": name, "connected": None if conn is None else bool(conn.get("connected")),
                             "state": state, "channels": {}, "system": []}
        return servers[name]

    for name in names:               # 先依設定順序建立，沒有任何點位的 Server 也要看得到
        server_node(name)

    a_units, b_items, c_items, a_stats = [], [], [], []
    for row in rows:
        server = resolve_server(row["server_name"], names)
        conn = connections.get(server)
        info = classify(row["nodeid"], row.get("group", ""))
        state = row_state(row, conn, stale)
        item = {
            "name": row["name"], "nodeid": row["nodeid"], "category": info["category"],
            "indicator": info["indicator"], "device_type": row["device_type"],
            "condition": row["condition"], "threshold": row["threshold"],
            "counter": row["counter"], "accumulate": row["accumulate"], "state": state,
            "enabled": bool(row["enable"]), "value": row.get("last_value"),
            "read_ok": row.get("last_read_ok"), "read_at": fmt_time(row.get("last_read_at")),
            "diagnostic": row.get("diagnostic") or "", "availability": None,
        }
        if info["category"] == "channel" and row["device_type"] != "log" and row["enable"]:
            stats = availability.get((server, row["name"], row["nodeid"]))
            item["availability"] = availability_of(stats)
            if stats:
                a_stats.append(stats)
        node = server_node(server)
        if info["category"] == "system":
            node["system"].append(item)
            c_items.append(item)
            continue
        channel = node["channels"].setdefault(info["channel"] or "(未分類)", {"name": info["channel"] or "(未分類)", "devices": {}})
        device = channel["devices"].setdefault(info["device"], {"name": info["device"], "items": []})
        device["items"].append(item)
        if info["category"] == "tag":
            b_items.append(item)

    # 設備與 Channel 的狀態：只看通訊（A）
    for node in servers.values():
        channels = []
        for channel in node["channels"].values():
            devices = []
            for device in channel["devices"].values():
                a_items = [i for i in device["items"] if i["category"] == "channel"]
                other = [i for i in device["items"] if i["category"] != "channel"]
                comm = worst([i["state"] for i in a_items if i["state"] != "info"], default="nodata") if a_items else "nodata"
                device["state"] = comm
                device["mismatch"] = indicators_mismatch(a_items)
                device["availability"] = (combine_min([i["availability"] for i in a_items if i["availability"]])
                                          if a_items else None)
                device["abnormal_other"] = sum(1 for i in other if i["state"] == "alert")
                if a_items:
                    a_units.append(comm)
                devices.append(device)
            devices.sort(key=lambda d: (d["name"] == "", d["name"]))
            channel["devices"] = devices
            channel["state"] = worst([d["state"] for d in devices if d["state"] != "nodata"])
            channels.append(channel)
        channels.sort(key=lambda c: c["name"])
        node["channels"] = channels
        node["device_count"] = sum(len(c["devices"]) for c in channels)

    summary = {
        "channel": _counts(a_units),
        "tag": _counts([i["state"] for i in b_items]),
        "system": _counts([i["state"] for i in c_items]),
        "availability": combine_availability(a_stats),
        "mismatch": sum(1 for s in servers.values() for c in s["channels"] for d in c["devices"] if d["mismatch"]),
    }
    return {"servers": list(servers.values()), "summary": summary}


def combine_min(avails):
    """設備的可用率：取各通訊指標中較低者（保守，與「任一指標異常就算異常」一致）。"""
    out = {}
    for key in ("h24", "d7"):
        values = [a[key] for a in avails if a.get(key) is not None]
        out[key] = min(values) if values else None
    return out


def to_number(text):
    """歷史值（文字）→ 可畫圖的數字：數字照轉、TRUE/FALSE 轉 1/0，其他回傳 None。"""
    if text is None:
        return None
    t = str(text).strip().lower()
    if t in ("true", "yes"):
        return 1.0
    if t in ("false", "no"):
        return 0.0
    try:
        return float(t)
    except ValueError:
        return None


def downsample(points, max_points=120):
    """趨勢圖用：超過 max_points 時等分成區間，每區間留最後一點，只要區間內有異常就標為異常。

    points：[(時間, 數值或 None, 是否異常)]，時間已排序。
    """
    if len(points) <= max_points:
        return list(points)
    size = len(points) / max_points
    out = []
    for i in range(max_points):
        chunk = points[int(i * size):int((i + 1) * size)] or points[-1:]
        last = chunk[-1]
        out.append((last[0], last[1], any(p[2] for p in chunk)))
    return out
