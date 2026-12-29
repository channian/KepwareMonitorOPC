"""背景服務與網站的資料庫交接：狀態寫入、手動備份請求的領取與執行。"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from diagnostic_service import DiagnosticResult
from monitor_manager import DeviceConfig, MonitorManager


def make_manager(db, devices=(), connections=None, kepware_logs=()):
    mm = MonitorManager.__new__(MonitorManager)
    mm.db = db
    mm.devices = list(devices)
    mm.connections = connections or {}
    mm.connection_fail_counts = {}
    mm.kepware_logs = list(kepware_logs)
    return mm


def device(name="水塔", server="kepware_a", **kw):
    raw = {"name": name, "nodeid": f"ns=2;s={name}", "server_name": server, "type": "number",
           "condition": "greater", "threshold": 50.0, "accumulate": 3, "enable": True}
    raw.update(kw)
    return DeviceConfig(raw)


# ------------------------------------------------------------------ 狀態寫入（不需要資料庫）
def test_發布狀態_異常旗標與診斷與告警時間():
    db = MagicMock()
    d = device()
    d.counter = 3
    d.last_alert_time = 1_764_460_800            # 2025-11-30 00:00:00 UTC
    d.last_diagnostic = DiagnosticResult(DiagnosticResult.LEVEL_HOST_DOWN, "主機 Ping 不通")
    ok = device("泵浦")
    off = device("停用設備", enable=False)
    off.counter = 9
    mm = make_manager(db, [d, ok, off], {"kepware_a": SimpleNamespace(connected=False)})
    mm.connection_fail_counts = {"kepware_a": 2}
    mm.publish_status()

    rows = {r["device_name"]: r for r in db.replace_device_status.call_args.args[0]}
    assert rows["水塔"]["is_alert"] is True and rows["水塔"]["diagnostic"] == "主機 Ping 不通"
    assert rows["水塔"]["last_alert_at"].isoformat() == "2025-11-30T00:00:00+00:00"
    assert rows["泵浦"]["is_alert"] is False and rows["泵浦"]["last_alert_at"] is None
    assert rows["停用設備"]["is_alert"] is False and rows["停用設備"]["is_enabled"] is False
    db.upsert_connection_status.assert_called_once_with("kepware_a", False, 2)
    db.delete_connection_status_except.assert_called_once_with(["kepware_a"])


def test_發布狀態失敗只記錄不中斷監控(caplog):
    db = MagicMock()
    db.replace_device_status.side_effect = RuntimeError("資料庫連不上")
    make_manager(db, [device()]).publish_status()          # 不丟例外
    assert any("即時狀態寫入資料庫失敗" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ 手動備份請求（不需要資料庫）
def kl(server, result=None, raises=None):
    svc = MagicMock()
    svc.server_name = server
    if raises:
        svc.trigger_backup.side_effect = raises
    else:
        svc.trigger_backup.return_value = result
    return svc


def test_領取請求並執行_成功與失敗都寫回():
    db = MagicMock()
    db.claim_backup_requests.return_value = [
        {"id": 1, "server_name": "kepware_a", "requested_by": "A1001"},
        {"id": 2, "server_name": "kepware_b", "requested_by": "A1002"},
        {"id": 3, "server_name": "不存在", "requested_by": "A1003"},
        {"id": 4, "server_name": "kepware_c", "requested_by": "A1004"},
    ]
    a = kl("kepware_a", {"status": "success", "file_name": "a.json"})
    b = kl("kepware_b", {"status": "failed", "error": "連線逾時"})
    c = kl("kepware_c", raises=RuntimeError("炸了"))
    assert make_manager(db, kepware_logs=[a, b, c]).process_backup_requests() == 4
    a.trigger_backup.assert_called_once_with(trigger_by="manual", request_id=1)
    results = {call.args[0]: call.args[1:] for call in db.finish_backup_request.call_args_list}
    assert results[1] == (True, None)
    assert results[2] == (False, "連線逾時")
    assert results[3][0] is False and "找不到已啟用的 Server" in results[3][1]
    assert results[4] == (False, "炸了")


def test_沒有請求時什麼都不做():
    db = MagicMock()
    db.claim_backup_requests.return_value = []
    assert make_manager(db).process_backup_requests() == 0
    db.finish_backup_request.assert_not_called()


# ------------------------------------------------------------------ 與真實資料庫
@pytest.mark.db
def test_網站送出請求_背景服務領取執行_結果回到請求與備份紀錄(db):
    rid = db.create_backup_request("kepware_a", "A1001")          # 網站端
    svc = kl("kepware_a")
    svc.trigger_backup.side_effect = lambda trigger_by, request_id: (
        db.write_backup_record("kepware_a", "success", file_name="a.json", trigger_by=trigger_by, request_id=request_id)
        or {"status": "success"})
    assert make_manager(db, kepware_logs=[svc]).process_backup_requests() == 1      # 背景服務端
    req = db.list_backup_requests()[0]
    assert (req["id"], req["status"]) == (rid, "success")
    backup = db.query_backups("kepware_a")[0]
    assert backup["request_id"] == rid and backup["trigger_by"] == "manual"


@pytest.mark.db
def test_背景服務發布的狀態網站讀得到(db):
    d = device()
    d.counter = 3
    mm = make_manager(db, [d, device("泵浦")], {"kepware_a": SimpleNamespace(connected=True)})
    mm.publish_status()
    rows = {r["name"]: r for r in db.list_device_status()}
    assert rows["水塔"]["is_alert"] is True and rows["泵浦"]["is_alert"] is False
    assert db.list_connection_status()[0]["is_connected"] is True
    mm.devices = [device("泵浦")]                                  # 清單變了：舊設備隨之移除
    mm.publish_status()
    assert [r["name"] for r in db.list_device_status()] == ["泵浦"]


# ------------------------------------------------------------------ Channel 健康頁：Group 欄與最後讀值
def parser():
    mm = MonitorManager.__new__(MonitorManager)
    mm.global_mail_to, mm.global_mail_cc = [], []
    return mm


def test_Group欄位解析_空白與大小寫與寫錯(caplog):
    mm = parser()
    assert mm._parse_csv_row({"Name": "a", "NodeId": "n"})["group"] == ""                       # 沒有這一欄（舊的點位清單）
    assert mm._parse_csv_row({"Name": "a", "NodeId": "n", "Group": ""})["group"] == ""
    assert mm._parse_csv_row({"Name": "a", "NodeId": "n", "Group": " System "})["group"] == "system"
    assert mm._parse_csv_row({"Name": "a", "NodeId": "n", "Group": "bogus"})["group"] == ""     # 寫錯：忽略並警告
    assert any("bogus" in r.getMessage() for r in caplog.records)


def test_note_read_記錄成功與讀不到():
    d = device()
    assert d.last_read_at is None and d.last_read_ok is None
    d.note_read(12.5)
    assert d.last_read_ok is True and d.last_read_value == "12.5" and d.last_read_at is not None
    d.note_read(None)
    assert d.last_read_ok is False and d.last_read_value is None
    d.note_read("x" * 500)
    assert len(d.last_read_value) == 200


def test_CSV重載保留最後讀值():
    old, new = device(), device()
    old.note_read(7)
    new.inherit_state(old)
    assert new.last_read_value == "7" and new.last_read_ok is True and new.last_read_at == old.last_read_at


def test_發布狀態帶出分類與最後讀值():
    db = MagicMock()
    d = device(group="channel")
    d.note_read(3.0)
    never = device("沒讀過")
    make_manager(db, [d, never], {"kepware_a": SimpleNamespace(connected=True)}).publish_status()
    rows = {r["device_name"]: r for r in db.replace_device_status.call_args.args[0]}
    assert rows["水塔"]["group_name"] == "channel" and rows["水塔"]["last_value"] == "3.0"
    assert rows["水塔"]["last_read_ok"] is True and rows["水塔"]["last_read_at"] is not None
    assert rows["沒讀過"]["last_read_at"] is None and rows["沒讀過"]["last_read_ok"] is None


def test_處理設備時記下最後讀值():
    import asyncio
    mm = make_manager(MagicMock(), [])
    mm.alert_resend_interval = 1800
    mm.send_device_alert = MagicMock()
    mm.diagnostic = MagicMock()
    d = device(accumulate=1)
    asyncio.run(mm._process_device(d, 10.0, "kepware_a", 0))
    assert d.last_read_ok is True and d.last_read_value == "10.0"
    asyncio.run(mm._process_device(d, None, "kepware_a", 0))          # 讀到 None：Tag 不存在或讀取失敗
    assert d.last_read_ok is False and d.last_read_value is None and d.last_read_at is not None
