"""監控迴圈的韌性：資料庫連不上時告警照常寄出；真的讀到值才寄連線復歸。"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest

import monitor_manager
from diagnostic_service import DiagnosticResult
from mail_outbox import MailOutbox
from monitor_manager import DeviceConfig, MonitorManager


def device(name="水塔", **kw):
    raw = {"name": name, "nodeid": f"ns=2;s=Ch.Dev.{name}", "server_name": "kepware_a", "type": "number",
           "condition": "greater", "threshold": 50.0, "accumulate": 1, "mail_to": ["it@example.com"]}
    raw.update(kw)
    return DeviceConfig(raw)


def make_manager(devices=()):
    mm = MonitorManager.__new__(MonitorManager)
    mm.db = MagicMock()
    mm.db.get_backup_schedule.return_value = None
    mm.mail_outbox = MagicMock()
    mm.webhook = None
    mm.mail_subject = "Kepware 設備監控通知"
    mm.global_mail_to, mm.global_mail_cc = ["it@example.com"], []
    mm.alert_resend_interval = 1800
    mm.check_interval = 600
    mm.csv_reload_seconds = 30
    mm.devices = list(devices)
    mm.connections = {}
    mm.connection_fail_counts = {}
    mm.kepware_logs = []
    mm._is_alive_missing_warned = set()
    mm._round_ok = {}
    mm.reload_csv_if_needed = MagicMock()
    mm.publish_status = MagicMock(return_value=True)
    mm.write_worker_status = MagicMock()
    return mm


# ------------------------------------------------------------------ 資料庫連不上
@pytest.mark.parametrize("value", [80.0, None])
def test_資料庫連不上時數值告警仍要寄出(value):
    mm, d, email = make_manager(), device(), MagicMock()
    down = psycopg.OperationalError("connection refused")
    mm.db.write_history.side_effect = down
    mm.db.enqueue_alert.side_effect = down
    mm.mail_outbox = MailOutbox(mm.db, email)
    asyncio.run(mm._process_device(d, value, "kepware_a", 1000))
    email.send_or_raise.assert_called_once()
    assert d.last_alert_time == 1000


def test_資料庫連不上時暫停寫歷史_時間到再試(monkeypatch):
    mm = make_manager()
    clock = [100.0]
    monkeypatch.setattr(monitor_manager.time, "monotonic", lambda: clock[0])
    mm.db.write_history.side_effect = psycopg.OperationalError("timeout")
    for _ in range(50):
        mm._write_history(server_name="kepware_a", device_name="x")
    assert mm.db.write_history.call_count == 1          # 不會每個點位都等一次連線逾時
    clock[0] += monitor_manager.HISTORY_RETRY_SECONDS
    mm.db.write_history.side_effect = None
    mm._write_history(server_name="kepware_a", device_name="x")
    mm._write_history(server_name="kepware_a", device_name="x")
    assert mm.db.write_history.call_count == 3


def test_單筆資料有問題不影響其他點位寫歷史():
    mm = make_manager()
    mm.db.write_history.side_effect = [psycopg.DataError("bad"), None]
    mm._write_history(server_name="kepware_a", device_name="x")
    mm._write_history(server_name="kepware_a", device_name="y")
    assert mm.db.write_history.call_count == 2


# ------------------------------------------------------------------ 連線異常與復歸
class FakeConn:
    connected = True

    def __init__(self, reads, reconnects=True):
        self.reads = list(reads)                      # 每次讀值的結果：例外就丟出，否則回傳
        self.reconnect = AsyncMock(return_value=reconnects)
        self.last_read_status = []

    async def is_alive(self):
        return True

    async def read_values(self, nodes):
        result = self.reads.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def diagnose_kepware(self):
        return DiagnosticResult(DiagnosticResult.LEVEL_OK, "正常")


class Stop(BaseException):
    """結束無窮迴圈用。"""


def run_rounds(mm, conn, rounds, monkeypatch):
    mm.connections = {"kepware_a": conn}
    done = [0]

    async def fake_sleep(seconds):
        if seconds == mm.check_interval:
            done[0] += 1
            if done[0] >= rounds:
                raise Stop

    monkeypatch.setattr(monitor_manager.asyncio, "sleep", fake_sleep)
    with pytest.raises(Stop):
        asyncio.run(mm._monitor_loop())
    return [(c.kwargs["is_recovery"], c.kwargs["diagnostic_msg"]) for c in mm.mail_outbox.enqueue.call_args_list]


ERR = ConnectionError("斷線")


def test_重連成功但讀值失敗不寄復歸_讀到值才寄(monkeypatch):
    mm = make_manager([device()])
    # 第 1 輪：讀失敗、重讀也失敗；第 2 輪：同樣；第 3 輪：直接讀到
    sent = run_rounds(mm, FakeConn([ERR, ERR, ERR, ERR, [10.0]]), 3, monkeypatch)
    assert [r for r, _ in sent] == [False, True]
    assert "讀值失敗" in sent[0][1]
    assert mm.connection_fail_counts["kepware_a"] == 0


def test_重連後立刻讀到值_沒寄過異常就不寄復歸(monkeypatch):
    mm = make_manager([device()])
    assert run_rounds(mm, FakeConn([ERR, [10.0]]), 1, monkeypatch) == []


def test_重連不上只寄一次_達門檻再寄一次_恢復寄復歸(monkeypatch):
    mm = make_manager([device()])
    conn = FakeConn([ERR] * 6 + [[10.0]], reconnects=False)
    sent = run_rounds(mm, conn, 7, monkeypatch)
    assert [r for r, _ in sent] == [False, False, True]
    assert "已連續失敗 5 次" in sent[1][1]
