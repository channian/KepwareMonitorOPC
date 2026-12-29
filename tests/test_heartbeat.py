"""外部心跳（Type = heartbeat，讀 Kepware 的 _System._DateTime）：判斷規則、派報、讀值品質。"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import channel_health
import heartbeat
from monitor_manager import DeviceConfig, MonitorManager
from opc_connection import OPCConnection, _status_good

UTC = timezone.utc
T0 = datetime(2026, 12, 24, 8, 0, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 時間解讀
@pytest.mark.parametrize("raw, expected", [
    ("2026-12-24T08:00:00.000", T0),                          # Kepware _DateTime 的字串格式，無時區視為 UTC
    ("2026-12-24T08:00:00", T0),
    ("2026-12-24 16:00:00+08:00", T0),                        # 有時區標示依標示
    (datetime(2026, 12, 24, 8, 0, 0), T0),                    # 沒有時區的 datetime 視為 UTC
    (T0, T0),
])
def test_解讀伺服器時間(raw, expected):
    assert heartbeat.parse_server_time(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "abc", 12345, True])
def test_解讀不了的值回傳None(raw):
    assert heartbeat.parse_server_time(raw) is None


# ------------------------------------------------------------------ 判斷規則
def test_時間有前進就是正常():
    ok, t, reason = heartbeat.check("2026-12-24T08:10:00.000", True, T0, T0 + timedelta(minutes=10))
    assert ok and t == T0 + timedelta(minutes=10) and reason == "心跳正常"


def test_第一次讀值沒有上一筆_只看能不能解讀():
    ok, t, _ = heartbeat.check("2026-12-24T08:00:00.000", None, None, T0)
    assert ok and t == T0


def test_讀不到值():
    ok, t, reason = heartbeat.check(None, None, T0, T0)
    assert not ok and t is None and "讀不到" in reason


def test_品質不良():
    ok, t, reason = heartbeat.check("2026-12-24T08:10:00.000", False, T0, T0)
    assert not ok and "品質不良" in reason


def test_時間沒有前進():
    ok, t, reason = heartbeat.check("2026-12-24T08:00:00.000", True, T0, T0 + timedelta(minutes=10))
    assert not ok and t == T0 and "沒有前進" in reason


def test_時間倒退也算沒有前進():
    ok, _, reason = heartbeat.check("2026-12-24T07:59:00.000", True, T0, T0)
    assert not ok and "沒有前進" in reason


def test_格式無法解讀():
    ok, t, reason = heartbeat.check("not-a-time", True, None, T0)
    assert not ok and t is None and "不是可解讀的時間" in reason


def test_時間差超過上限():
    ok, _, reason = heartbeat.check("2026-12-24T08:00:00.000", True, None, T0 + timedelta(seconds=301), 300)
    assert not ok and "相差 301 秒" in reason


def test_時間差在上限內或未設定都不檢查():
    assert heartbeat.check("2026-12-24T08:00:00.000", True, None, T0 + timedelta(seconds=299), 300)[0]
    assert heartbeat.check("2026-12-24T08:00:00.000", True, None, T0 + timedelta(days=1), None)[0]
    assert heartbeat.check("2026-12-24T08:00:00.000", True, None, T0 + timedelta(days=1), 0)[0]


def test_心跳點位歸類為系統指標():
    assert channel_health.classify(heartbeat.DEFAULT_NODEID)["category"] == "system"


# ------------------------------------------------------------------ 點位清單解析
def test_點位清單的Threshold解讀為秒數():
    mm = MonitorManager.__new__(MonitorManager)
    mm.global_mail_to, mm.global_mail_cc = ["it@example.com"], []
    row = {"Name": "Kepware心跳", "NodeId": heartbeat.DEFAULT_NODEID, "Type": "heartbeat",
           "Condition": "", "Threshold": "300", "CountNeeded": "2", "Enable": "TRUE",
           "Server": "kepware_a", "MailTo": "kepware@example.com"}
    raw = mm._parse_csv_row(row)
    assert raw["type"] == "heartbeat" and raw["threshold"] == 300.0 and raw["accumulate"] == 2
    assert raw["mail_to"] == ["it@example.com", "kepware@example.com"]
    row["Threshold"] = ""
    assert mm._parse_csv_row(row)["threshold"] is None


# ------------------------------------------------------------------ 處理流程與派報
def make_manager():
    mm = MonitorManager.__new__(MonitorManager)
    mm.db = MagicMock()
    mm.mail_outbox = MagicMock()
    mm.webhook = None
    mm.mail_subject = "Kepware 設備監控通知"
    mm.alert_resend_interval = 1800
    mm.diagnostic = MagicMock()
    return mm


def hb_device(accumulate=2, threshold=None):
    return DeviceConfig({"name": "Kepware心跳", "nodeid": heartbeat.DEFAULT_NODEID, "server_name": "kepware_a",
                         "type": "heartbeat", "condition": "", "threshold": threshold,
                         "accumulate": accumulate, "enable": True, "mail_to": ["it@example.com"]})


def run(mm, d, raw, ts, status=True):
    asyncio.run(mm._process_device(d, raw, "kepware_a", ts, status_good=status))


def iso(minutes):
    return (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000")


def test_連續停住達CountNeeded才告警_恢復寄復歸():
    mm, d = make_manager(), hb_device(accumulate=2)
    run(mm, d, iso(0), 0)
    run(mm, d, iso(10), 600)
    assert d.counter == 0 and mm.mail_outbox.enqueue.call_count == 0

    run(mm, d, iso(10), 1200)                              # 第一次停住：還沒達 CountNeeded
    assert d.counter == 1 and mm.mail_outbox.enqueue.call_count == 0
    run(mm, d, iso(10), 1800)                              # 第二次：告警
    assert d.counter == 2 and mm.mail_outbox.enqueue.call_count == 1
    sent = mm.mail_outbox.enqueue.call_args.kwargs
    assert sent["alert_type"] == "heartbeat" and sent["subject"].startswith("[心跳異常]")
    assert "kepware_a" in sent["subject"] and sent["to"] == ["it@example.com"] and not sent["is_recovery"]

    run(mm, d, iso(10), 2400)                              # 仍停住，但在冷卻時間內：不重寄
    assert mm.mail_outbox.enqueue.call_count == 1

    run(mm, d, iso(50), 3000)                              # 恢復
    assert d.counter == 0 and d.last_alert_time == 0
    recovery = mm.mail_outbox.enqueue.call_args.kwargs
    assert recovery["is_recovery"] and recovery["subject"].startswith("[心跳復歸]")
    assert mm.mail_outbox.enqueue.call_count == 2


def test_寫入歷史與即時狀態():
    mm, d = make_manager(), hb_device(accumulate=1)
    run(mm, d, iso(0), 0)
    kw = mm.db.write_history.call_args.kwargs
    assert kw["alert_type"] == "heartbeat" and kw["is_alert"] is False and kw["value"] == T0.isoformat()
    assert d.last_read_ok is True and d.last_diagnostic is None

    run(mm, d, iso(0), 600)
    kw = mm.db.write_history.call_args.kwargs
    assert kw["is_alert"] is True and "沒有前進" in kw["diagnostic"]
    assert "沒有前進" in d.last_diagnostic.message


def test_讀不到值走心跳告警而不是一般讀值告警():
    mm, d = make_manager(), hb_device(accumulate=1)
    mm.send_device_alert = MagicMock()
    run(mm, d, None, 0, status=None)
    mm.send_device_alert.assert_not_called()
    assert mm.mail_outbox.enqueue.call_args.kwargs["subject"].startswith("[心跳異常]")
    assert d.last_read_ok is False


def test_資料庫連不上時心跳告警仍要寄出():
    from mail_outbox import MailOutbox
    mm, d = make_manager(), hb_device(accumulate=1)
    mm.db.write_history.side_effect = RuntimeError("資料庫連不上")
    mm.db.enqueue_alert.side_effect = RuntimeError("資料庫連不上")
    email = MagicMock()
    mm.mail_outbox = MailOutbox(mm.db, email)
    run(mm, d, None, 1000)
    email.send_or_raise.assert_called_once()
    assert d.last_alert_time == 1000


def test_品質不良不更新比較基準():
    mm, d = make_manager(), hb_device(accumulate=1)
    run(mm, d, iso(0), 0)
    run(mm, d, iso(10), 600, status=False)                 # 品質不良的值不能當基準
    assert d.last_value == T0 and d.counter == 1
    run(mm, d, iso(5), 1200)                               # 比上一個「好的」值晚，就算正常
    assert d.counter == 0


def test_時間倒退後以新值為基準_下一輪可恢復():
    mm, d = make_manager(), hb_device(accumulate=1)
    run(mm, d, iso(10), 0)
    run(mm, d, iso(5), 600)                                # 例如主機校時往回調
    assert d.counter == 1
    run(mm, d, iso(15), 1200)
    assert d.counter == 0


def test_一般點位不受影響():
    mm = make_manager()
    mm.send_device_alert = MagicMock()
    d = DeviceConfig({"name": "水塔", "nodeid": "ns=2;s=Ch.Dev.Level", "server_name": "kepware_a",
                      "type": "number", "condition": "greater", "threshold": 50.0, "accumulate": 1})
    run(mm, d, 80.0, 0, status=True)
    assert mm.db.write_history.call_args.kwargs["alert_type"] == "value"
    mm.send_device_alert.assert_called_once()


# ------------------------------------------------------------------ 讀值品質（OPCConnection）
def test_取出品質_數量不符時全部視為不知道():
    conn = SimpleNamespace(last_read_status=[True, False])
    assert MonitorManager._read_statuses(conn, 2) == [True, False]
    assert MonitorManager._read_statuses(conn, 3) == [None, None, None]
    assert MonitorManager._read_statuses(SimpleNamespace(), 1) == [None]


def _dv(value, good=True):
    status = SimpleNamespace(is_good=lambda: good)
    return SimpleNamespace(Value=SimpleNamespace(Value=value), StatusCode=status)


def test_讀值同時記下品質_無法建立的node對應None():
    conn = OPCConnection.__new__(OPCConnection)
    conn.name = "kepware_a"
    bad_node = object()

    async def read_attributes(nodes, attr=None):
        return [_dv("2026-12-24T08:00:00.000", True), _dv(3.5, False)]

    def get_node(nodeid):
        if nodeid == "壞的":
            raise ValueError("NodeId 格式錯誤")
        return bad_node

    conn.client = SimpleNamespace(get_node=get_node, read_attributes=read_attributes)
    values = asyncio.run(conn.read_values([{"nodeid": "a", "name": "a"}, {"nodeid": "壞的", "name": "x"},
                                           {"nodeid": "b", "name": "b"}]))
    assert values == ["2026-12-24T08:00:00.000", None, 3.5]
    assert conn.last_read_status == [True, None, False]


def test_舊版client沒有read_attributes時退回read_values():
    conn = OPCConnection.__new__(OPCConnection)
    conn.name = "kepware_a"

    async def read_values(nodes):
        return [1, 2]

    conn.client = SimpleNamespace(get_node=lambda nodeid: object(), read_values=read_values)
    assert asyncio.run(conn.read_values([{"nodeid": "a", "name": "a"}, {"nodeid": "b", "name": "b"}])) == [1, 2]
    assert conn.last_read_status == [None, None]


def test_StatusCode判讀():
    assert _status_good(_dv(1, True)) is True
    assert _status_good(_dv(1, False)) is False
    assert _status_good(SimpleNamespace(Value=None, StatusCode=None)) is True   # 規範：沒帶 StatusCode 代表 Good
    assert _status_good(None) is None
