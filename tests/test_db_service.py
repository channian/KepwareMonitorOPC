"""DatabaseService：以真實 PostgreSQL 驗證（需 TEST_DATABASE_URL，沒有就跳過）。"""
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

import timeutil

pytestmark = pytest.mark.db

UTC = timezone.utc


def sql(db, query, params=None, fetch=True):
    with psycopg.connect(db.database_url, autocommit=True) as conn:
        cur = conn.execute(query, params or ())
        return cur.fetchall() if fetch else None


def add_event(db, ts, hash_, server="kepware_a", event="Warning", severity="Warning",
              channel="Ch1", device="Dev1", tag=""):
    return db.write_kepware_event(
        timestamp=ts, event=event, source="src", channel=channel, device=device,
        message="m", dedup_hash=hash_, server_name=server, tag_address=tag, severity=severity)


# ------------------------------------------------------------------ 基本
def test_ping(db):
    assert db.ping() is True


def test_ping_連不上時回傳False():
    from db_service import DatabaseService
    bad = DatabaseService("postgresql://nobody@127.0.0.1:1/none", connect_timeout=1)
    assert bad.ping() is False


def test_沒有連線字串給清楚訊息():
    from db_service import DatabaseService
    with pytest.raises(ValueError, match="DATABASE_URL"):
        DatabaseService("")


# ------------------------------------------------------------------ 監控歷史
def test_寫入與查詢歷史_時間以台北時間字串回傳(db):
    db.write_history("kepware_a", "D1", "ns=2;s=X", 12.5, 10, ">", 1, True, "value", "診斷")
    rows = db.query_history()
    assert len(rows) == 1
    r = rows[0]
    assert (r["server_name"], r["device_name"], r["value"], r["threshold"]) == ("kepware_a", "D1", "12.5", "10")
    assert r["is_alert"] is True
    assert len(r["timestamp"]) == 19 and r["timestamp"][4] == "-"


def test_日期範圍以台北時間的一天為準(db):
    # 台北 2026-11-30 07:49（= UTC 11-29 23:49）屬於台北的 11-30，不是 11-29
    sql(db, "INSERT INTO kepware_monitor.monitor_history(timestamp,server_name,device_name) VALUES (%s,'s','d')",
        (datetime(2026, 11, 29, 23, 49, 29, tzinfo=UTC),), fetch=False)
    sql(db, "INSERT INTO kepware_monitor.monitor_history(timestamp,server_name,device_name) VALUES (%s,'s','d2')",
        (datetime(2026, 11, 30, 16, 0, 0, tzinfo=UTC),), fetch=False)   # 台北 12-01 00:00
    only_1130 = db.query_history(start_date="2026-11-30", end_date="2026-11-30")
    assert [r["device_name"] for r in only_1130] == ["d"]
    assert only_1130[0]["timestamp"] == "2026-11-30 07:49:29"
    both = db.query_history(start_date="2026-11-30", end_date="2026-12-01")
    assert len(both) == 2


def test_最近讀值只取數字且依時間新到舊(db):
    for v in ["1", "2", "abc", "", "4"]:
        db.write_history("s", "dev", "n", v, None, None, 0, False)
    assert db.get_recent_device_values("dev", "s", limit=10) == [4.0, 2.0, 1.0]
    assert db.get_recent_device_values("dev", "other") == []


def test_匯出CSV(db, tmp_path):
    db.write_history("s", "d", "n", 1, None, None, 0, False)
    out = tmp_path / "x" / "h.csv"
    assert db.export_history_csv(str(out)) == 1
    assert "device_name" in out.read_text(encoding="utf-8")


# ------------------------------------------------------------------ 派報紀錄＝寄信佇列
def enqueue(db, **kw):
    args = dict(server_name="kepware_a", device_name="D1", alert_type="value", alert_key="k",
                diagnostic_level="info", diagnostic_msg="msg", recipients_to=["a@b.c"],
                recipients_cc=["c@d.e"], subject="主旨", body_html="<p>內文</p>", is_recovery=False)
    args.update(kw)
    return db.enqueue_alert(**args)


def test_新增待寄信後可被領取且帶有信件內容(db):
    alert_id = enqueue(db)
    claimed = db.claim_pending_alerts()
    assert [c["id"] for c in claimed] == [alert_id]
    c = claimed[0]
    assert c["subject"] == "主旨" and c["body_html"] == "<p>內文</p>"
    assert c["recipients_to"] == ["a@b.c"] and c["recipients_cc"] == ["c@d.e"]
    assert c["send_status"] == "pending"


def test_領取後有租約_不會被重複領取(db):
    enqueue(db)
    assert len(db.claim_pending_alerts()) == 1
    assert db.claim_pending_alerts() == []          # 租約內，另一個程序拿不到


def test_租約到期後可重新領取_程序當掉不會遺失信件(db):
    alert_id = enqueue(db)
    db.claim_pending_alerts(lease_seconds=300)
    sql(db, "UPDATE kepware_monitor.alert_log SET next_attempt_at = now() - interval '1 second' WHERE id=%s",
        (alert_id,), fetch=False)
    assert [c["id"] for c in db.claim_pending_alerts()] == [alert_id]


def test_寄送成功標示sent(db):
    alert_id = enqueue(db)
    db.claim_pending_alerts()
    db.mark_alert_sent(alert_id)
    row = db.query_alerts()[0]
    assert (row["send_status"], row["attempt_count"], row["next_attempt_at"], row["error_msg"]) == ("sent", 1, None, None)
    assert row["last_attempt_at"] is not None
    assert db.claim_pending_alerts() == []
    assert db.count_pending_alerts() == 0


def test_寄送失敗_記錄原因並排下次重試(db):
    alert_id = enqueue(db)
    db.claim_pending_alerts()
    db.mark_alert_failed(alert_id, "SMTP 連線逾時", retry_after_seconds=60)
    row = db.query_alerts()[0]
    assert row["send_status"] == "pending" and row["attempt_count"] == 1
    assert row["error_msg"] == "SMTP 連線逾時" and row["next_attempt_at"] is not None
    assert db.claim_pending_alerts() == []          # 還沒到重試時間
    sql(db, "UPDATE kepware_monitor.alert_log SET next_attempt_at = now() - interval '1 second'", fetch=False)
    assert len(db.claim_pending_alerts()) == 1


def test_次數用盡標示failed_不再領取(db):
    alert_id = enqueue(db)
    db.mark_alert_failed(alert_id, "重試用盡", retry_after_seconds=None)
    row = db.query_alerts()[0]
    assert (row["send_status"], row["next_attempt_at"]) == ("failed", None)
    assert db.claim_pending_alerts() == []


def test_查詢結果的收件人是JSON字串_網頁端JSON_parse(db):
    enqueue(db, recipients_to=["王@x.com"])
    assert db.query_alerts()[0]["recipients_to"] == '["王@x.com"]'


def test_冷卻查詢_待寄與已寄算已派報_失敗不算(db):
    assert db.last_alert_time("kepware_a", "value", "k") is None
    a = enqueue(db)
    assert db.last_alert_time("kepware_a", "value", "k") is not None      # pending 算
    db.mark_alert_failed(a, "用盡", retry_after_seconds=None)
    assert db.last_alert_time("kepware_a", "value", "k") is None          # failed 不算
    b = enqueue(db)
    db.mark_alert_sent(b)
    assert db.last_alert_time("kepware_a", "value", "k") is not None
    assert db.last_alert_time("kepware_b", "value", "k") is None          # 不同 Server 互不影響
    assert db.last_alert_time("kepware_a", "value", "other") is None      # 不同對象互不影響


# ------------------------------------------------------------------ Kepware 事件
def test_事件去重_同Server同雜湊只寫一次_不同Server可各一筆(db):
    ts = datetime(2026, 7, 3, 10, 0, 0, tzinfo=UTC)
    assert add_event(db, ts, "h1") is True
    assert add_event(db, ts, "h1") is False
    assert add_event(db, ts, "h1", server="kepware_b") is True
    assert db.kepware_event_exists("kepware_a", "h1") and db.kepware_event_exists("kepware_b", "h1")
    assert not db.kepware_event_exists("kepware_c", "h1")


def test_事件查詢條件與台北時間顯示(db):
    add_event(db, datetime(2026, 11, 29, 23, 49, 29, tzinfo=UTC), "h1", channel="ChA", severity="Critical")
    add_event(db, datetime(2026, 11, 30, 1, 0, 0, tzinfo=UTC), "h2", channel="ChB", event="Error")
    rows = db.query_kepware_events(start_date="2026-11-30", end_date="2026-11-30")
    assert {r["channel"] for r in rows} == {"ChA", "ChB"}
    assert rows[1]["timestamp"] == "2026-11-30 07:49:29"                  # UTC 23:49 → 台北隔天 07:49
    assert [r["channel"] for r in db.query_kepware_events(severity="Critical")] == ["ChA"]
    assert [r["channel"] for r in db.query_kepware_events(event_type="Error")] == ["ChB"]
    assert len(db.query_kepware_events(server_name="kepware_b")) == 0


def test_空欄位用預設值不是NULL(db):
    db.write_kepware_event(datetime.now(UTC), "Warning", None, None, None, "m", "h9",
                           server_name="s", tag_address=None, severity=None)
    r = db.query_kepware_events()[0]
    assert (r["channel"], r["device"], r["tag_address"], r["severity"]) == ("", "", "", "Unclassified")


# ------------------------------------------------------------------ Kepware 操作紀錄
def test_操作紀錄去重與欄位名稱沿用user(db):
    ts = datetime(2026, 7, 3, 10, 0, 0, tzinfo=UTC)
    assert db.write_kepware_transaction(ts, "admin", "DELETE", "/config/x", "10.0.0.1", 200, "t1",
                                        is_alert=True, server_name="kepware_a") is True
    assert db.write_kepware_transaction(ts, "admin", "DELETE", "/config/x", "10.0.0.1", 200, "t1",
                                        server_name="kepware_a") is False
    assert db.kepware_transaction_exists("kepware_a", "t1")
    assert not db.kepware_transaction_exists("kepware_b", "t1")
    rows = db.query_kepware_transactions(action="DELETE")
    assert rows[0]["user"] == "admin" and "user_name" not in rows[0] and rows[0]["is_alert"] is True


# ------------------------------------------------------------------ 備份
def test_備份紀錄(db):
    db.write_backup_record("kepware_a", "failed", error_msg="連線失敗", trigger_by="schedule")
    db.write_backup_record("kepware_a", "success", file_name="a.json", duration_ms=1200, trigger_by="manual")
    assert [b["status"] for b in db.query_backups("kepware_a")] == ["success", "failed"]
    assert db.get_last_backup("kepware_a")["file_name"] == "a.json"
    assert db.get_last_backup("kepware_b") is None


# ------------------------------------------------------------------ 每日彙整
def test_每日彙整以台北日期計算且分嚴重度(db):
    d = datetime(2026, 11, 29, 18, 0, 0, tzinfo=UTC)          # 台北 11-30 02:00
    add_event(db, d, "a", severity="Critical", channel="ChA")
    add_event(db, d, "b", severity="Warning", channel="ChA", device="D1", tag="40001")
    add_event(db, d, "c", severity="Warning", channel="ChB", event="Error")
    add_event(db, d, "d", severity="Advisory", event="Info")                    # Info 不計
    add_event(db, datetime(2026, 11, 29, 15, 0, 0, tzinfo=UTC), "e")           # 台北 11-29 23:00，不計
    add_event(db, datetime(2026, 11, 25, 6, 0, 0, tzinfo=UTC), "f")            # 過去 7 天
    s = db.get_daily_event_summary("2026-11-30")
    assert s["severity_counts"] == {"Critical": 1, "Warning": 2, "Advisory": 0, "Unclassified": 0}
    assert s["today_total"] == 3
    assert s["top_channels"][0]["channel"] == "ChA" and s["top_channels"][0]["total"] == 2
    assert s["top_tags"] == [{"channel": "ChA", "device": "D1", "tag_address": "40001", "cnt": 1}]
    assert s["avg_daily_7d"] == pytest.approx(2 / 7.0)                          # e 與 f
    assert db.get_daily_event_summary("2026-11-30", server_name="kepware_b")["today_total"] == 0


# ------------------------------------------------------------------ 清理
def test_清理舊紀錄_不刪待寄的信與稽核紀錄(db):
    old = datetime.now(UTC) - timedelta(days=100)
    sql(db, "INSERT INTO kepware_monitor.monitor_history(timestamp,server_name,device_name) VALUES (%s,'s','old')", (old,), fetch=False)
    db.write_history("s", "new", "n", 1, None, None, 0, False)
    pending = enqueue(db)
    sent = enqueue(db, alert_key="other")
    db.mark_alert_sent(sent)
    sql(db, "UPDATE kepware_monitor.alert_log SET timestamp = %s", (old,), fetch=False)
    sql(db, "INSERT INTO kepware_monitor.audit_log(account,action,occurred_at) VALUES ('a','login',%s)", (old,), fetch=False)
    assert db.cleanup_old_records(days=90) == 2          # 舊歷史 1 筆 + 已寄出的信 1 筆
    assert [r["device_name"] for r in db.query_history()] == ["new"]
    assert [r["id"] for r in db.query_alerts()] == [pending]
    assert sql(db, "SELECT count(*) FROM kepware_monitor.audit_log")[0][0] == 1


# ------------------------------------------------------------------ Webhook
def test_Webhook紀錄(db):
    db.write_webhook_log("s", "d", "http://x", "{}", 200, "ok", True, False)
    rows = db.query_webhook_logs()
    assert rows[0]["is_success"] is True and rows[0]["response_code"] == 200


# ------------------------------------------------------------------ 事件統計（閾值告警用）
def ago(**kw):
    return datetime.now(UTC) - timedelta(**kw)


def test_Warning基準線_每小時平均且只算該Server的Warning嚴重度(db):
    for i in range(48):                                                   # ChA：48 筆 Warning
        add_event(db, ago(days=1, minutes=i), f"a{i}", channel="ChA", severity="Warning")
    add_event(db, ago(hours=1), "u", channel="ChA", severity="Unclassified")      # 不是 Warning 嚴重度，不算
    add_event(db, ago(hours=1), "o", channel="ChA", severity="Warning", server="kepware_b")   # 別台，不算
    add_event(db, ago(days=10), "old", channel="ChA", severity="Warning")         # 超過 7 天，不算
    add_event(db, ago(hours=1), "i", channel="ChA", severity="Warning", event="Info")         # 不是 Warning／Error 事件，不算
    base = db.warning_baseline("kepware_a", days=7)
    assert base == {"ChA": pytest.approx(48 / (7 * 24))}


def test_近期事件筆數_依Channel分組並依嚴重度與時間篩選(db):
    add_event(db, ago(minutes=10), "1", channel="ChA", severity="Warning")
    add_event(db, ago(minutes=20), "2", channel="ChA", severity="Warning", event="Error")
    add_event(db, ago(minutes=30), "3", channel="ChB", severity="Warning")
    add_event(db, ago(minutes=90), "4", channel="ChA", severity="Warning")        # 視窗外
    add_event(db, ago(minutes=5), "5", channel="ChA", severity="Unclassified")
    add_event(db, ago(minutes=5), "6", channel="ChA", severity="Warning", server="kepware_b")
    add_event(db, ago(minutes=5), "7", channel="", severity="Warning")            # 沒有 Channel 不算
    got = db.count_recent_events("kepware_a", ago(minutes=60), ["Warning"])
    assert got == {"ChA": 2, "ChB": 1}
    assert db.count_recent_events("kepware_a", ago(minutes=60), ["Unclassified"]) == {"ChA": 1}
    assert db.count_recent_events("kepware_a", ago(minutes=60), ["Warning", "Unclassified"])["ChA"] == 3


def test_連續Tag錯誤_遇到其他事件就停_Critical與Advisory不計也不中斷(db):
    seq = [("Info", "Unclassified"),                 # 最舊：被後面的 Info 之前的事件截斷
           ("Warning", "Warning"), ("Warning", "Warning"),
           ("Info", "Unclassified"),                 # 中斷
           ("Error", "Unclassified"), ("Warning", "Critical"),    # Critical：略過
           ("Warning", "Advisory"),                               # Advisory：略過
           ("Warning", "Warning")]
    for i, (event, sev) in enumerate(seq):
        add_event(db, ago(minutes=len(seq) - i), f"s{i}", event=event, severity=sev, channel="Ch1", device="Dev1")
    assert db.count_consecutive_tag_errors("kepware_a", "Ch1", "Dev1") == 2       # 最新的 Warning ＋ Error
    assert db.count_consecutive_tag_errors("kepware_a", "Ch1", "Other") == 0
    assert db.count_consecutive_tag_errors("kepware_b", "Ch1", "Dev1") == 0


# ------------------------------------------------------------------ 即時狀態
def dev(name, **kw):
    base = dict(server_name="kepware_a", device_name=name, nodeid=f"ns=2;s={name}", device_type="number",
                condition=">", threshold=10, counter=0, accumulate=3, is_enabled=True, is_alert=False,
                last_alert_at=None, diagnostic=None)
    base.update(kw)
    return base


def test_設備即時狀態整批覆寫_已不在清單的移除(db):
    db.replace_device_status([dev("D1"), dev("D2", counter=3, is_alert=True, diagnostic="主機離線",
                                              last_alert_at=datetime(2026, 11, 29, 23, 49, 29, tzinfo=UTC))])
    rows = {r["name"]: r for r in db.list_device_status()}
    assert set(rows) == {"D1", "D2"}
    assert rows["D2"]["is_alert"] is True and rows["D2"]["diagnostic"] == "主機離線"
    assert rows["D2"]["last_alert_time"] == "2026-11-30 07:49:29" and rows["D1"]["last_alert_time"] == ""
    assert rows["D1"]["threshold"] == "10" and rows["D1"]["enable"] is True
    db.replace_device_status([dev("D1", counter=1)])
    rows = db.list_device_status()
    assert [r["name"] for r in rows] == ["D1"] and rows[0]["counter"] == 1


def test_停用的設備不顯示為異常(db):
    db.replace_device_status([dev("D1", is_enabled=False, is_alert=True)])
    r = db.list_device_status()[0]
    assert r["enable"] is False and r["is_alert"] is False


def test_兩台Server同名設備互不覆蓋(db):
    db.replace_device_status([dev("D1", server_name="kepware_a", counter=1), dev("D1", server_name="kepware_b", counter=2)])
    assert sorted((r["server_name"], r["counter"]) for r in db.list_device_status()) == [("kepware_a", 1), ("kepware_b", 2)]


def test_空清單會清空狀態(db):
    db.replace_device_status([dev("D1")])
    db.replace_device_status([])
    assert db.list_device_status() == []


def test_連線狀態_連線中才更新最後連線時間(db):
    db.upsert_connection_status("kepware_a", True, 0)
    first = db.list_connection_status()[0]
    assert first["is_connected"] is True and first["last_connected_at"]
    db.upsert_connection_status("kepware_a", False, 2)
    again = db.list_connection_status()[0]
    assert again["is_connected"] is False and again["consecutive_failures"] == 2
    assert again["last_connected_at"] == first["last_connected_at"]          # 斷線不改最後連線成功時間
    db.upsert_connection_status("kepware_b", False, 1)
    assert db.list_connection_status()[1]["last_connected_at"] is None


def test_即時狀態最後更新時間(db):
    assert db.status_last_update() is None
    db.upsert_connection_status("kepware_a", True)
    first = db.status_last_update()
    assert first is not None
    sql(db, "UPDATE kepware_monitor.connection_status SET updated_at = now() - interval '1 hour'", fetch=False)
    db.replace_device_status([dev("D1")])                                      # 設備狀態較新
    assert db.status_last_update() > first - timedelta(hours=1)


def test_移除不在設定中的Server(db):
    db.upsert_connection_status("kepware_a", True)
    db.upsert_connection_status("kepware_old", True)
    db.delete_connection_status_except(["kepware_a"])
    assert [r["server_name"] for r in db.list_connection_status()] == ["kepware_a"]
    db.delete_connection_status_except([])
    assert db.list_connection_status() == []


# ------------------------------------------------------------------ 排程備份設定與手動備份請求
def test_排程備份設定_預設與更新(db):
    assert db.get_backup_schedule() == {"day_of_week": 6, "time": "02:00"}
    db.set_backup_schedule(1, "03:30", updated_by="A1001")
    assert db.get_backup_schedule() == {"day_of_week": 1, "time": "03:30"}
    with pytest.raises(psycopg.errors.CheckViolation):
        db.set_backup_schedule(7, "03:30")


def test_手動備份請求_建立領取完成(db):
    rid = db.create_backup_request("kepware_a", "A1001")
    assert db.list_backup_requests()[0]["status"] == "pending"
    claimed = db.claim_backup_requests()
    assert [(c["id"], c["server_name"], c["requested_by"]) for c in claimed] == [(rid, "kepware_a", "A1001")]
    assert db.claim_backup_requests() == []                                   # 已領取，不會重複領取
    assert db.list_backup_requests()[0]["status"] == "running"
    db.finish_backup_request(rid, True)
    row = db.list_backup_requests()[0]
    assert row["status"] == "success" and row["finished_at"] and row["error_msg"] is None


def test_手動備份請求失敗會記錄原因(db):
    rid = db.create_backup_request("kepware_a", "A1001")
    db.claim_backup_requests()
    db.finish_backup_request(rid, False, "連線逾時")
    row = db.list_backup_requests()[0]
    assert (row["status"], row["error_msg"]) == ("failed", "連線逾時")


def test_執行途中中斷的請求_逾時後標為失敗(db):
    rid = db.create_backup_request("kepware_a", "A1001")
    db.claim_backup_requests()
    sql(db, "UPDATE kepware_monitor.backup_request SET started_at = now() - interval '20 minutes'", fetch=False)
    db.claim_backup_requests()
    row = db.list_backup_requests()[0]
    assert row["status"] == "failed" and "中斷" in row["error_msg"]


def test_備份紀錄可關聯請求(db):
    rid = db.create_backup_request("kepware_a", "A1001")
    db.write_backup_record("kepware_a", "success", file_name="a.json", trigger_by="manual", request_id=rid)
    assert db.query_backups("kepware_a")[0]["request_id"] == rid


# ------------------------------------------------------------------ 人員與權限、稽核
def test_新增人員_寫入版本紀錄與稽核(db):
    p = db.save_person("A1001", "王小明", "a1001@example.com", ["admin"], True, "初始匯入", "SYSTEM")
    assert (p["account"], p["roles"], p["active"], p["version"]) == ("A1001", ["admin"], True, 1)
    h = db.list_person_history("a1001")
    assert len(h) == 1 and h[0]["reason"] == "初始匯入" and h[0]["changed_by"] == "SYSTEM"
    import json as _json
    snap = h[0]["snapshot"]
    assert snap["roles"] == ["admin"] and snap["version"] == 1
    audit = db.list_audit()[0]
    assert audit["action"] == "person_create" and audit["account"] == "SYSTEM"


def test_修改人員_版本加一_歷史保留每一版(db):
    db.save_person("A1001", "王小明", "a@x.com", ["viewer"], True, "新增", "A0001")
    p = db.save_person("a1001", "王小明", "a@x.com", ["viewer", "admin"], False, "升級後停用", "A0001")
    assert p["version"] == 2 and p["active"] is False and p["roles"] == ["admin", "viewer"]
    assert p["account"] == "A1001"                                     # 工號大小寫維持第一次的寫法
    assert [h["version"] for h in db.list_person_history("A1001")] == [2, 1]
    assert [a["action"] for a in db.list_audit()[:2]] == ["person_update", "person_create"]


def test_工號不分大小寫查詢(db):
    db.save_person("A1001", "王", "", ["viewer"], True, "r", "x")
    assert db.get_person("a1001")["account"] == "A1001"
    assert db.get_person("nope") is None
    assert [p["account"] for p in db.list_persons()] == ["A1001"]


def test_啟用中的管理員人數(db):
    db.save_person("A1", "甲", "", ["admin"], True, "r", "x")
    db.save_person("A2", "乙", "", ["admin", "viewer"], True, "r", "x")
    db.save_person("A3", "丙", "", ["admin"], False, "r", "x")            # 停用不算
    db.save_person("A4", "丁", "", ["viewer"], True, "r", "x")            # 不是管理員
    assert db.count_active_admins() == 2
    assert db.count_active_admins(exclude_account="a1") == 1


def test_異動紀錄與稽核不可修改不可刪除(db):
    db.save_person("A1", "甲", "", ["viewer"], True, "r", "x")
    db.write_audit("A1", "login_success", source_ip="10.0.0.1", detail={"method": "ad"})
    row = db.list_audit()[0]
    assert row["action"] == "login_success" and row["source_ip"] == "10.0.0.1" and row["result"] == "success"
    for statement in ("UPDATE kepware_monitor.audit_log SET result='x'", "DELETE FROM kepware_monitor.audit_log",
                      "UPDATE kepware_monitor.person_history SET reason='x'", "DELETE FROM kepware_monitor.person_history"):
        with pytest.raises(psycopg.errors.RaiseException):
            sql(db, statement, fetch=False)


def test_稽核失敗的登入也會記錄(db):
    db.write_audit("A9", "login_failed", result="denied", detail={"reason": "bad_password"})
    assert db.list_audit()[0]["result"] == "denied"


# ------------------------------------------------------------------ Channel 健康頁用的欄位與統計
def test_設備即時狀態帶最後讀值與分類欄位(db):
    read_at = datetime(2026, 12, 7, 1, 2, 3, tzinfo=UTC)
    db.replace_device_status([dev("D1", group_name="channel", last_value=12.5, last_read_at=read_at, last_read_ok=True),
                              dev("D2")])
    rows = {r["name"]: r for r in db.list_device_status()}
    assert rows["D1"]["group"] == "channel" and rows["D1"]["last_value"] == "12.5"
    assert rows["D1"]["last_read_at"] == read_at and rows["D1"]["last_read_ok"] is True
    # 沒給這幾個欄位（例如舊版背景服務）：空字串／None，不會出錯
    assert rows["D2"]["group"] == "" and rows["D2"]["last_value"] is None
    assert rows["D2"]["last_read_at"] is None and rows["D2"]["last_read_ok"] is None


def hist(db, ts, name, nodeid, is_alert, value="1", alert_type="value", server="kepware_a"):
    db.write_history(server, name, nodeid, value, 300, "greater", 0, is_alert, alert_type=alert_type)
    sql(db, "UPDATE kepware_monitor.monitor_history SET timestamp = %s WHERE id = (SELECT max(id) FROM kepware_monitor.monitor_history)",
        (ts,), fetch=False)


def test_可用率只算有讀值紀錄的時段_log與其他點位不計入(db):
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    nid = "ns=2;s=K01.GMS._System._SecondsInError"
    for i in range(10):                                      # 24 小時內 10 筆，其中 2 筆異常
        hist(db, now - timedelta(hours=i + 1), "K01", nid, is_alert=i in (3, 5))
    for i in range(5):                                       # 3 天前 5 筆（只在 7 天內），其中 1 筆讀值失敗
        hist(db, now - timedelta(days=3, hours=i), "K01", nid, is_alert=i == 0,
             value=None if i == 0 else "1", alert_type="read_error" if i == 0 else "value")
    hist(db, now - timedelta(days=10), "K01", nid, is_alert=True)               # 超過 7 天不計
    hist(db, now - timedelta(hours=1), "K01", nid, is_alert=False, alert_type="log", server="kepware_a")
    hist(db, now - timedelta(hours=1), "Other", "ns=2;s=Other.X", is_alert=True)  # 不在要求的 nodeid 清單
    stats = db.device_availability([nid], now=now)
    assert stats == {("kepware_a", "K01", nid): {"n24": 10, "bad24": 2, "n7": 15, "bad7": 3}}
    assert db.device_availability([], now=now) == {}
    assert db.device_availability(["ns=2;s=沒有紀錄"], now=now) == {}          # 沒有紀錄的點位不會出現


def test_可用率兩台Server同名點位分開統計(db):
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    nid = "ns=2;s=K01.GMS._System._Error"
    hist(db, now - timedelta(hours=1), "K01", nid, is_alert=True, server="kepware_a")
    hist(db, now - timedelta(hours=1), "K01", nid, is_alert=False, server="kepware_b")
    stats = db.device_availability([nid], now=now)
    assert stats[("kepware_a", "K01", nid)]["bad24"] == 1 and stats[("kepware_b", "K01", nid)]["bad24"] == 0


def test_趨勢資料依時間排序且只含該Server與時間範圍(db):
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    nid = "ns=2;s=K01.GMS._System._SecondsInError"
    hist(db, now - timedelta(hours=3), "K01", nid, False, value="5")
    hist(db, now - timedelta(hours=1), "K01", nid, True, value="400")
    hist(db, now - timedelta(hours=30), "K01", nid, False, value="9")                     # 超過 24 小時
    hist(db, now - timedelta(hours=2), "K01", nid, True, value="1", server="kepware_b")   # 別台
    series = db.history_series("kepware_a", [("K01", nid)], hours=24, now=now)
    assert [(v, a) for _, v, a in series[("K01", nid)]] == [("5", False), ("400", True)]
    assert db.history_series("kepware_a", [], now=now) == {}
