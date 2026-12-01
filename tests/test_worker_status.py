"""worker_status：背景服務狀態檔（心跳 API 的資料來源）。"""
from datetime import datetime, timedelta, timezone

import pytest

import worker_status as ws

NOW = datetime(2026, 11, 30, 0, 40, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("opc,db_ok,expected", [
    ({}, True, ("ok", True)),                                   # 沒設定 OPC：視為成功
    ({"a": True, "b": True}, True, ("ok", True)),
    ({"a": True, "b": False}, True, ("degraded", True)),        # 部分斷線：降級，但本輪仍算成功
    ({"a": False, "b": False}, True, ("error", False)),         # 全斷線：錯誤，本輪不算成功
    ({"a": True}, False, ("degraded", True)),                   # 資料庫寫入失敗：降級
    ({"a": False}, False, ("error", False)),
])
def test_狀態與本輪是否成功(opc, db_ok, expected):
    assert ws.evaluate(opc, db_ok) == expected


def build(opc, previous=None, **kw):
    return ws.build("1.0.0", opc, kw.pop("database_ok", True), 600, previous,
                    NOW - timedelta(hours=1), mail_backlog=kw.pop("mail_backlog", 0), now=NOW)


def test_成功的輪次更新最後成功_時間帶台北時區():
    state = build({"kepware_a": True})
    assert state["last_success"] == "2026-11-30T08:40:00+08:00"
    assert state["updated_at"] == "2026-11-30T08:40:00+08:00" and state["started_at"] == "2026-11-30T07:40:00+08:00"
    assert state["status"] == "ok" and state["scheduler"] == "running" and state["expected_interval_seconds"] == 600
    assert state["details"] == {"opc": {"kepware_a": "ok"}, "database": "ok", "mail_backlog": 0}


def test_失敗的輪次保留上一次的最後成功():
    previous = NOW - timedelta(hours=3)
    state = build({"kepware_a": False}, previous=previous)
    assert state["status"] == "error"
    assert ws.parse_iso(state["last_success"]) == previous
    assert state["updated_at"] == "2026-11-30T08:40:00+08:00"          # 更新時間仍會更新，才知道服務還活著


def test_從未成功時最後成功是null():
    assert build({"a": False}, previous=None)["last_success"] is None


def test_寫入與讀取_不留下暫存檔(tmp_path):
    path = tmp_path / ws.FILE_NAME
    assert ws.write(path, build({"a": True})) is True
    assert ws.read(path)["status"] == "ok"
    assert [p.name for p in tmp_path.iterdir()] == [ws.FILE_NAME]


def test_讀不到或壞掉的檔案回傳None(tmp_path):
    assert ws.read(tmp_path / "none.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{壞掉", encoding="utf-8")
    assert ws.read(bad) is None
    arr = tmp_path / "arr.json"
    arr.write_text("[1]", encoding="utf-8")
    assert ws.read(arr) is None


def test_寫入失敗只回傳False不丟例外(tmp_path, caplog):
    assert ws.write(tmp_path / "不存在的資料夾" / ws.FILE_NAME, {"a": 1}) is False
    assert any("狀態檔寫入失敗" in r.getMessage() for r in caplog.records)


def test_解析時間_沒有時區的不接受():
    assert ws.parse_iso("2026-11-30T08:40:00+08:00") == NOW
    assert ws.parse_iso("2026-11-30T08:40:00") is None
    assert ws.parse_iso("") is None and ws.parse_iso(None) is None and ws.parse_iso("亂") is None
