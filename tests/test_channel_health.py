"""channel_health.py：分類、狀態判定、指標不一致、無法判斷、多台 Server、可用率（純函式，不需要資料庫）。"""
import datetime

import pytest

import channel_health as ch

NOW = datetime.datetime(2026, 12, 7, 9, 0, tzinfo=datetime.timezone.utc)


# ------------------------------------------------------------------ 分類
@pytest.mark.parametrize("nodeid,group,expected", [
    # (A) 設備通訊：實際點位清單裡的寫法
    ("ns=2;s=K21GMS.GMS._System._SecondsInError", "", ("channel", "K21GMS", "GMS", "_SecondsInError")),
    ("ns=2;s=ModbusTCP.K18_Notfier31._System._Error", "", ("channel", "ModbusTCP", "K18_Notfier31", "_Error")),
    ("ns=2;s=Ch1.Dev1._System._NoError", "", ("channel", "Ch1", "Dev1", "_NoError")),
    # Channel 層級（沒有 device）
    ("ns=2;s=Ch1._System._Error", "", ("channel", "Ch1", "", "_Error")),
    # (B) 單點數據：Channel.Device.（群組.）標籤
    ("ns=2;s=plc.1.PMS.K_1F_PMS_MP1_5_KWH_TOT", "", ("tag", "plc", "1", "")),
    ("ns=2;s=Ch1.Dev1.Temp", "", ("tag", "Ch1", "Dev1", "")),
    # (C) 系統指標：標準節點、Kepware 系統標籤
    ("ns=0;i=2277", "", ("system", "", "", "")),
    ("i=2277", "", ("system", "", "", "")),
    ("ns=2;s=_System._ClientCount", "", ("system", "", "", "")),
    # Group 欄位強制指定
    ("ns=2;s=Ch1.Dev1.Temp", "channel", ("channel", "Ch1", "Dev1", "")),
    ("ns=2;s=Ch1.Dev1.Temp", "SYSTEM", ("system", "Ch1", "Dev1", "")),
    ("ns=2;s=Ch1.Dev1._System._Error", "tag", ("tag", "Ch1", "Dev1", "_Error")),
    # 認不得的 Group 不生效（交給呼叫端警告）；格式不對的 NodeId 歸為 tag
    ("ns=2;s=Ch1.Dev1.Temp", "bogus", ("tag", "Ch1", "Dev1", "")),
    ("not-a-nodeid", "", ("tag", "", "", "")),
    ("", "", ("tag", "", "", "")),
])
def test_classify(nodeid, group, expected):
    info = ch.classify(nodeid, group)
    assert (info["category"], info["channel"], info["device"], info["indicator"]) == expected


def test_normalize_group():
    assert ch.normalize_group(" Channel ") == "channel"
    assert ch.normalize_group("") == "" and ch.normalize_group(None) == ""
    assert ch.normalize_group("設備") is None


def test_resolve_server_single_and_multi():
    assert ch.resolve_server("kepware_a", ["kepware_a", "kepware_b"]) == "kepware_a"
    assert ch.resolve_server("default", ["kepware_a"]) == "kepware_a"          # 單台模式：不論清單寫什麼都歸到這台
    assert ch.resolve_server("typo", ["kepware_a", "kepware_b"]) == "typo"     # 多台：對不上就保持原名
    assert ch.resolve_server("x", []) == "x"


# ------------------------------------------------------------------ 狀態
def row(**kw):
    base = dict(server_name="kepware_a", name="K01", nodeid="ns=2;s=K01.GMS._System._SecondsInError",
                device_type="number", condition="greater", threshold="300", counter=0, accumulate=1,
                enable=True, is_alert=False, last_value="0", last_read_at=NOW, last_read_ok=True,
                diagnostic="", group="")
    base.update(kw)
    return base


UP = {"kepware_a": {"connected": True}}


@pytest.mark.parametrize("kw,conn,stale,expected", [
    ({}, UP["kepware_a"], False, "ok"),
    ({"counter": 1, "accumulate": 3}, UP["kepware_a"], False, "warn"),
    ({"counter": 3, "accumulate": 3, "is_alert": True}, UP["kepware_a"], False, "alert"),
    ({"enable": False}, UP["kepware_a"], False, "disabled"),
    ({"device_type": "log"}, UP["kepware_a"], False, "info"),
    ({"is_alert": True}, {"connected": False}, False, "unknown"),     # Server 連不上：舊結果不可信
    ({"is_alert": True}, None, False, "unknown"),                      # 找不到連線
    ({"is_alert": True}, UP["kepware_a"], True, "unknown"),            # 背景服務資料過期
    ({"last_read_at": None}, UP["kepware_a"], False, "unknown"),       # 還沒讀過
    ({"enable": False}, {"connected": False}, True, "disabled"),       # 停用優先
])
def test_row_state(kw, conn, stale, expected):
    assert ch.row_state(row(**kw), conn, stale) == expected


def test_worst_orders_by_severity():
    assert ch.worst(["ok", "alert", "warn"]) == "alert"
    assert ch.worst(["ok", "unknown"]) == "unknown"
    assert ch.worst(["ok", "disabled"]) == "ok"
    assert ch.worst([]) == "nodata"


# ------------------------------------------------------------------ 樹與摘要
def find(view, server, channel, device):
    s = next(s for s in view["servers"] if s["name"] == server)
    c = next(c for c in s["channels"] if c["name"] == channel)
    return next(d for d in c["devices"] if d["name"] == device)


A_ERR = "ns=2;s=K01.GMS._System._Error"
A_SEC = "ns=2;s=K01.GMS._System._SecondsInError"


def test_either_indicator_abnormal_means_device_abnormal_and_mismatch_is_flagged():
    rows = [row(name="K01_err", nodeid=A_ERR, device_type="bool", condition="equal", threshold="TRUE",
                counter=2, accumulate=2, is_alert=True),
            row(name="K01_sec", nodeid=A_SEC, counter=0)]
    view = ch.build_view(rows, UP, stale=False)
    dev = find(view, "kepware_a", "K01", "GMS")
    assert dev["state"] == "alert"            # OR：任一個異常就算異常
    assert dev["mismatch"] is True            # 兩個結論不一致，另外提醒
    assert view["summary"]["channel"]["alert"] == 1 and view["summary"]["mismatch"] == 1


def test_both_indicators_agree_no_mismatch():
    both_bad = [row(name="e", nodeid=A_ERR, counter=1, accumulate=1, is_alert=True),
                row(name="s", nodeid=A_SEC, counter=1, accumulate=1, is_alert=True)]
    both_ok = [row(name="e", nodeid=A_ERR), row(name="s", nodeid=A_SEC)]
    assert find(ch.build_view(both_bad, UP, False), "kepware_a", "K01", "GMS")["mismatch"] is False
    dev = find(ch.build_view(both_ok, UP, False), "kepware_a", "K01", "GMS")
    assert dev["mismatch"] is False and dev["state"] == "ok"


def test_single_indicator_never_mismatch_and_unknown_indicator_is_ignored():
    assert find(ch.build_view([row(name="s", nodeid=A_SEC, is_alert=True, counter=1)], UP, False),
                "kepware_a", "K01", "GMS")["mismatch"] is False
    # 其中一個無法判斷（尚未讀到）時不算不一致
    rows = [row(name="e", nodeid=A_ERR, last_read_at=None), row(name="s", nodeid=A_SEC, is_alert=True, counter=1)]
    assert find(ch.build_view(rows, UP, False), "kepware_a", "K01", "GMS")["mismatch"] is False


def test_accumulating_counts_as_abnormal_now_for_mismatch():
    rows = [row(name="e", nodeid=A_ERR, counter=1, accumulate=3), row(name="s", nodeid=A_SEC)]
    dev = find(ch.build_view(rows, UP, False), "kepware_a", "K01", "GMS")
    assert dev["state"] == "warn" and dev["mismatch"] is True


def test_device_state_is_communication_only_tag_abnormal_does_not_change_it():
    rows = [row(name="comm", nodeid=A_SEC),
            row(name="temp", nodeid="ns=2;s=K01.GMS.Temp", counter=3, accumulate=3, is_alert=True)]
    view = ch.build_view(rows, UP, False)
    dev = find(view, "kepware_a", "K01", "GMS")
    assert dev["state"] == "ok"                       # 通訊正常
    assert dev["abnormal_other"] == 1                 # 但有一個點位異常，提醒但不混進通訊狀態
    assert view["summary"]["channel"]["ok"] == 1
    assert view["summary"]["tag"]["alert"] == 1       # 點位自己的摘要


def test_device_without_communication_indicator_has_nodata_state():
    view = ch.build_view([row(name="temp", nodeid="ns=2;s=K01.GMS.Temp")], UP, False)
    assert find(view, "kepware_a", "K01", "GMS")["state"] == "nodata"
    assert view["summary"]["channel"]["total"] == 0


def test_system_items_belong_to_server_and_have_their_own_summary():
    rows = [row(name="sessions", nodeid="ns=0;i=2277", counter=1, accumulate=1, is_alert=True)]
    view = ch.build_view(rows, UP, False)
    srv = view["servers"][0]
    assert srv["system"][0]["state"] == "alert" and srv["channels"] == []
    assert view["summary"]["system"]["alert"] == 1 and view["summary"]["channel"]["total"] == 0


def test_disconnected_server_children_are_unknown_not_normal_or_abnormal():
    connections = {"kepware_a": {"connected": True}, "kepware_b": {"connected": False}}
    rows = [row(server_name="kepware_a", nodeid=A_SEC),
            row(server_name="kepware_b", nodeid=A_SEC, is_alert=True, counter=3, accumulate=3)]
    view = ch.build_view(rows, connections, stale=False)
    assert find(view, "kepware_a", "K01", "GMS")["state"] == "ok"
    assert find(view, "kepware_b", "K01", "GMS")["state"] == "unknown"     # 舊的「異常」不可信
    states = {s["name"]: s["state"] for s in view["servers"]}
    assert states == {"kepware_a": "ok", "kepware_b": "alert"}              # Server 本身連不上才是真的異常
    assert view["summary"]["channel"] == {"ok": 1, "warn": 0, "alert": 0, "unknown": 1, "info": 0, "disabled": 0, "total": 2}


def test_same_device_names_on_two_servers_do_not_mix():
    connections = {"kepware_a": {"connected": True}, "kepware_b": {"connected": True}}
    rows = [row(server_name="kepware_a", name="K01", nodeid=A_SEC),
            row(server_name="kepware_b", name="K01", nodeid=A_SEC, is_alert=True, counter=1, accumulate=1)]
    view = ch.build_view(rows, connections, False)
    assert find(view, "kepware_a", "K01", "GMS")["state"] == "ok"
    assert find(view, "kepware_b", "K01", "GMS")["state"] == "alert"


def test_stale_data_makes_everything_unknown():
    view = ch.build_view([row(nodeid=A_SEC, is_alert=True, counter=1)], UP, stale=True)
    assert find(view, "kepware_a", "K01", "GMS")["state"] == "unknown"
    assert view["servers"][0]["state"] == "unknown"


def test_single_connection_maps_any_csv_server_name_to_it():
    """單台模式：點位清單的 Server 寫 default（或其他）也歸到唯一的那台，不會被當成找不到連線。"""
    view = ch.build_view([row(server_name="default", nodeid=A_SEC)], {"kepware_a": {"connected": True}}, False)
    assert [s["name"] for s in view["servers"]] == ["kepware_a"]
    assert find(view, "kepware_a", "K01", "GMS")["state"] == "ok"


def test_server_without_rows_is_still_listed_in_configured_order():
    view = ch.build_view([], {"b": {"connected": True}, "a": {"connected": False}}, False)
    assert [s["name"] for s in view["servers"]] == ["b", "a"]


def test_channel_level_items_get_empty_device_name():
    view = ch.build_view([row(nodeid="ns=2;s=K01._System._Error")], UP, False)
    chn = view["servers"][0]["channels"][0]
    assert chn["name"] == "K01" and chn["devices"][0]["name"] == ""


# ------------------------------------------------------------------ 可用率
def test_availability_percentages_and_no_data_is_excluded():
    assert ch.availability_of({"n24": 100, "bad24": 5, "n7": 700, "bad7": 70}) == {"h24": 95.0, "d7": 90.0}
    assert ch.availability_of({"n24": 0, "bad24": 0, "n7": 10, "bad7": 0}) == {"h24": None, "d7": 100.0}
    assert ch.availability_of(None) == {"h24": None, "d7": None}


def test_device_availability_takes_the_lower_indicator_and_summary_is_weighted():
    stats = {("kepware_a", "e", A_ERR): {"n24": 100, "bad24": 10, "n7": 100, "bad7": 10},
             ("kepware_a", "s", A_SEC): {"n24": 100, "bad24": 0, "n7": 100, "bad7": 0}}
    rows = [row(name="e", nodeid=A_ERR), row(name="s", nodeid=A_SEC)]
    view = ch.build_view(rows, UP, False, availability=stats)
    assert find(view, "kepware_a", "K01", "GMS")["availability"] == {"h24": 90.0, "d7": 90.0}
    assert view["summary"]["availability"] == {"h24": 95.0, "d7": 95.0}


def test_availability_only_counts_communication_items():
    stats = {("kepware_a", "temp", "ns=2;s=K01.GMS.Temp"): {"n24": 10, "bad24": 10, "n7": 10, "bad7": 10}}
    view = ch.build_view([row(name="temp", nodeid="ns=2;s=K01.GMS.Temp")], UP, False, availability=stats)
    assert view["summary"]["availability"] == {"h24": None, "d7": None}
    assert view["servers"][0]["channels"][0]["devices"][0]["items"][0]["availability"] is None


def test_normalize_availability_maps_history_server_to_connection_name():
    raw = {("kepware_a", "K01", A_SEC): {"n24": 1, "bad24": 0, "n7": 1, "bad7": 0}}
    assert list(ch.normalize_availability(raw, ["kepware_a"])) == [("kepware_a", "K01", A_SEC)]
    assert list(ch.normalize_availability({("legacy", "K01", A_SEC): raw[("kepware_a", "K01", A_SEC)]}, ["only"])) == \
        [("only", "K01", A_SEC)]


# ------------------------------------------------------------------ 趨勢資料
def test_to_number():
    assert ch.to_number("12.5") == 12.5 and ch.to_number("TRUE") == 1.0 and ch.to_number("False") == 0.0
    assert ch.to_number(None) is None and ch.to_number("abc") is None and ch.to_number("1") == 1.0


def test_downsample_keeps_abnormal_markers_and_limits_size():
    pts = [(i, float(i), i == 57) for i in range(1000)]
    out = ch.downsample(pts, 100)
    assert len(out) == 100 and any(p[2] for p in out) and out[-1][0] == 999
    small = [(1, 1.0, False), (2, None, True)]
    assert ch.downsample(small, 100) == small
