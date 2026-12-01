"""閾值告警與真實資料庫、寄信佇列串起來：輪詢 → 寫入事件 → 判斷 → 派報紀錄與冷卻。"""
from datetime import datetime, timezone

import pytest

from kepware_log_service import KepwareLogService
from mail_outbox import MailOutbox

pytestmark = pytest.mark.db


class OkMailer:
    def __init__(self):
        self.sent = []

    def send_or_raise(self, to, subject, body, cc=None):
        self.sent.append(subject)


@pytest.fixture
def svc(db, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    mailer = OkMailer()
    s = KepwareLogService("kepware_a", "http://x", "u", "p", db_service=db,
                          mailer=MailOutbox(db, mailer), mail_to=["it@example.com"],
                          tag_error_consecutive=3, channel_alert_threshold=99)
    s.sent = mailer.sent
    return s


def events(n, message="Ch1.Dev1 | Timeout while reading tag"):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return [{"timestamp": f"{stamp}.{i:06d}+00:00", "source": "Kepware", "event": "Warning",
             "message": message} for i in range(n)]


def test_連續失敗達門檻_寫入派報紀錄並寄出_冷卻內不重複(svc, db):
    svc._api_get = lambda path: {"data": events(5) if "events" in path else []}
    svc._poll_events()
    tag_alerts = [a for a in db.query_alerts() if a["alert_type"] == "kepware_tag_error"]
    assert len(tag_alerts) == 1                                # 第 3 筆起達門檻，之後在冷卻內
    assert tag_alerts[0]["alert_key"] == "Ch1.Dev1" and tag_alerts[0]["send_status"] == "sent"
    assert any("連續讀取失敗" in s for s in svc.sent)

    svc._api_get = lambda path: {"data": events(2, "Ch1.Dev1 | Timeout again") if "events" in path else []}
    svc._poll_events()                                         # 又有新事件，仍在冷卻內
    assert len([a for a in db.query_alerts() if a["alert_type"] == "kepware_tag_error"]) == 1


def test_別的Channel與Device互不影響(svc, db):
    svc._api_get = lambda path: {"data": (events(2, "Ch1.Dev1 | Timeout") + events(2, "Ch1.Dev2 | Timeout")
                                          if "events" in path else [])}
    svc._poll_events()
    assert [a for a in db.query_alerts() if a["alert_type"] == "kepware_tag_error"] == []


def test_自適應告警_Warning筆數超過最低門檻(svc, db):
    svc.tag_error_consecutive = 999                            # 只看自適應
    svc._api_get = lambda path: {"data": events(5, "Ch9.DevX | Timeout") if "events" in path else []}
    svc._poll_events()
    alerts = [a for a in db.query_alerts() if a["alert_type"] == "kepware_adaptive"]
    assert len(alerts) == 1 and alerts[0]["alert_key"] == "Ch9"          # 5 筆 > 最低門檻 3
