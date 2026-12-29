"""MailOutbox：寄信失敗重試並記錄。"""
import logging
import smtplib

import psycopg
import pytest

from mail_outbox import DEFAULT_RETRY_MINUTES, MailOutbox, parse_retry_minutes


class FakeDb:
    """在記憶體裡模擬派報紀錄佇列（領取時不看時間，到期與否由測試手動控制）。"""

    def __init__(self):
        self.rows = {}
        self.next_id = 1
        self.fail_enqueue = False
        self.due = set()

    def enqueue_alert(self, **kw):
        if self.fail_enqueue:
            raise RuntimeError("資料庫連不上")
        rid = self.next_id
        self.next_id += 1
        self.rows[rid] = dict(kw, id=rid, send_status="pending", attempt_count=0, error_msg=None, retry_after=None)
        self.due.add(rid)
        return rid

    def claim_pending_alerts(self, limit=20):
        claimed = [dict(self.rows[i]) for i in sorted(self.due) if self.rows[i]["send_status"] == "pending"][:limit]
        for c in claimed:
            self.due.discard(c["id"])
        return claimed

    def mark_alert_sent(self, rid):
        r = self.rows[rid]
        r.update(send_status="sent", attempt_count=r["attempt_count"] + 1, error_msg=None)

    def mark_alert_failed(self, rid, error_msg, retry_after_seconds=None):
        r = self.rows[rid]
        r.update(attempt_count=r["attempt_count"] + 1, error_msg=error_msg, retry_after=retry_after_seconds)
        if retry_after_seconds is None:
            r["send_status"] = "failed"


class FakeMailer:
    def __init__(self, fail_times=0, error=None):
        self.fail_times = fail_times
        self.error = error or smtplib.SMTPConnectError(421, "服務暫時無法使用")
        self.sent = []
        self.calls = 0

    def send_or_raise(self, to, subject, body, cc=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        self.sent.append((tuple(to), subject, body, tuple(cc or ())))


def enqueue(outbox, **kw):
    args = dict(server_name="s", device_name="d", alert_type="value", subject="主旨",
                body_html="<p>x</p>", to=["a@b.c"], cc=["c@d.e"])
    args.update(kw)
    return outbox.enqueue(**args)


def make(fail_times=0, **kw):
    db, mailer = FakeDb(), FakeMailer(fail_times)
    return MailOutbox(db, mailer, **kw), db, mailer


# ------------------------------------------------------------------ 成功
def test_寄送成功_立即標示sent():
    outbox, db, mailer = make()
    rid = enqueue(outbox)
    assert db.rows[rid]["send_status"] == "sent"
    assert mailer.sent == [(("a@b.c",), "主旨", "<p>x</p>", ("c@d.e",))]


# ------------------------------------------------------------------ 失敗與重試
def test_失敗時記錄原因並排下次重試_間隔依序加長(caplog):
    outbox, db, mailer = make(fail_times=99)
    rid = enqueue(outbox)
    r = db.rows[rid]
    assert (r["send_status"], r["attempt_count"], r["retry_after"]) == ("pending", 1, 60)
    assert "SMTPConnectError" in r["error_msg"] and "服務暫時無法使用" in r["error_msg"]
    waits = [r["retry_after"]]
    for _ in range(4):
        db.due.add(rid)
        outbox.process_pending()
        waits.append(db.rows[rid]["retry_after"])
    assert waits == [60, 300, 900, 1800, 3600]
    assert db.rows[rid]["send_status"] == "pending"


def test_第六次仍失敗_標示failed並用ERROR等級記錄(caplog):
    outbox, db, mailer = make(fail_times=99)
    rid = enqueue(outbox)
    caplog.set_level(logging.WARNING)
    for _ in range(5):
        db.due.add(rid)
        outbox.process_pending()
    r = db.rows[rid]
    assert (r["send_status"], r["attempt_count"], r["retry_after"]) == ("failed", 6, None)
    assert mailer.calls == outbox.max_attempts == 6
    errors = [x for x in caplog.records if x.levelno == logging.ERROR]
    assert len(errors) == 1 and "不再重試" in errors[0].getMessage()
    db.due.add(rid)
    assert outbox.process_pending() == {"sent": 0, "retry": 0, "failed": 0}      # failed 不再被領取
    assert mailer.calls == 6


def test_重試後成功_標示sent(caplog):
    outbox, db, mailer = make(fail_times=2)
    rid = enqueue(outbox)                       # 第 1 次失敗
    db.due.add(rid)
    outbox.process_pending()                    # 第 2 次失敗
    db.due.add(rid)
    caplog.set_level(logging.INFO)
    assert outbox.process_pending() == {"sent": 1, "retry": 0, "failed": 0}
    r = db.rows[rid]
    assert (r["send_status"], r["attempt_count"]) == ("sent", 3)
    assert any("重試後寄送成功" in x.getMessage() for x in caplog.records)


def test_自訂重試間隔(caplog):
    outbox, db, _ = make(fail_times=99, retry_minutes=(2, 3))
    assert outbox.max_attempts == 3
    rid = enqueue(outbox)
    assert db.rows[rid]["retry_after"] == 120
    db.due.add(rid)
    outbox.process_pending()
    assert db.rows[rid]["retry_after"] == 180
    db.due.add(rid)
    outbox.process_pending()
    assert db.rows[rid]["send_status"] == "failed"


# ------------------------------------------------------------------ 例外情況
def test_沒有收件人直接標示failed不重試(caplog):
    outbox, db, mailer = make()
    rid = enqueue(outbox, to=[])
    r = db.rows[rid]
    assert (r["send_status"], r["error_msg"], r["retry_after"]) == ("failed", "沒有收件人", None)
    assert mailer.calls == 0


def test_資料庫寫入失敗_改為直接寄一次並回傳None(caplog):
    outbox, db, mailer = make()
    db.fail_enqueue = True
    assert enqueue(outbox) is None
    assert mailer.calls == 1 and mailer.sent
    assert any("改為直接寄送一次" in x.getMessage() for x in caplog.records if x.levelno == logging.ERROR)


def test_資料庫與SMTP都失敗不會丟出例外(caplog):
    outbox, db, mailer = make(fail_times=99)
    db.fail_enqueue = True
    assert enqueue(outbox) is None            # 不影響監控流程
    assert any("直接寄送失敗" in x.getMessage() for x in caplog.records)


# ------------------------------------------------------------------ 設定值解析
@pytest.mark.parametrize("raw,expected", [
    (None, DEFAULT_RETRY_MINUTES), ("", DEFAULT_RETRY_MINUTES), ("  ", DEFAULT_RETRY_MINUTES),
    ("1,5,15", (1.0, 5.0, 15.0)), (" 2 , 0.5 ", (2.0, 0.5)), ("3,,4", (3.0, 4.0)),
])
def test_解析重試間隔設定(raw, expected):
    assert parse_retry_minutes(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "1,x", "0", "-5,1"])
def test_重試間隔設定錯誤給清楚訊息(raw):
    with pytest.raises(ValueError, match="RetryIntervalsMinutes"):
        parse_retry_minutes(raw)


# ------------------------------------------------------------------ 真實資料庫
@pytest.mark.db
def test_與真實資料庫整合_失敗_重試_成功(db):
    mailer = FakeMailer(fail_times=1)
    outbox = MailOutbox(db, mailer)
    rid = enqueue(outbox, alert_key="k")
    row = db.query_alerts()[0]
    assert (row["id"], row["send_status"], row["attempt_count"]) == (rid, "pending", 1)
    assert "SMTPConnectError" in row["error_msg"] and row["next_attempt_at"]
    assert db.claim_pending_alerts() == []                              # 還沒到重試時間
    with psycopg.connect(db.database_url, autocommit=True) as c:
        c.execute("UPDATE kepware_monitor.alert_log SET next_attempt_at = now() - interval '1 second'")
    assert outbox.process_pending() == {"sent": 1, "retry": 0, "failed": 0}
    row = db.query_alerts()[0]
    assert (row["send_status"], row["attempt_count"], row["error_msg"]) == ("sent", 2, None)
    assert mailer.sent[0][1] == "主旨"
