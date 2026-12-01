"""
針對 kepware_log_service.py 中純函式邏輯的單元測試。

涵蓋範圍：
  - _normalize_timestamp：9 種支援格式 + 空字串 fallback + 無法解析字串的 fallback
  - _classify_severity：大小寫不敏感關鍵字比對、Critical/Warning/Advisory 優先順序
  - _parse_channel_device：CHANNEL_DEVICE_RE 匹配 / 不匹配
  - _parse_tag_address：TAG_ADDRESS_RE 匹配 / 不匹配
  - _make_hash：相同輸入 -> 相同 hash，不同輸入 -> 不同 hash

測試資料盡量使用中文情境（設備名稱、告警訊息），符合本系統實際資料型態。
"""
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import timeutil
from kepware_log_service import KepwareLogService


@pytest.fixture
def log_service(tmp_path, monkeypatch):
    """建立最小可用的 KepwareLogService 實例。

    db_service / mailer 用 MagicMock 頂替（建構子不需要它們做任何 I/O）。
    cwd 切到 tmp_path，避免建構子的 Path("data").mkdir() 在專案根目錄留下側寫檔案。
    """
    monkeypatch.chdir(tmp_path)
    svc = KepwareLogService(
        server_name="測試站台",
        base_url="http://10.10.51.81:8000",
        username="admin",
        password="pass",
        db_service=MagicMock(),
        mailer=MagicMock(),
    )
    return svc


# ============================================================
# 事件時間：Gateway 為 UTC，存帶時區的時間點（解析細節見 test_timeutil）
# ============================================================

class TestEventTime:
    def test_使用者實際看到的格式_零偏移(self, log_service):
        ts = log_service._event_time("2026-04-06T13:46:33.055621+00:00")
        assert ts == datetime(2026, 4, 6, 13, 46, 33, 55621, tzinfo=timezone.utc)

    def test_結尾Z(self, log_service):
        assert log_service._event_time("2026-07-03T10:15:30Z") == datetime(2026, 7, 3, 10, 15, 30, tzinfo=timezone.utc)

    def test_沒有時區標示_預設當UTC(self, log_service):
        assert log_service._event_time("2026-07-03 10:15:30") == datetime(2026, 7, 3, 10, 15, 30, tzinfo=timezone.utc)

    def test_沒有時區標示_依各台EventTimeZone(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        svc = KepwareLogService("台北站", "http://x", "u", "p", db_service=MagicMock(), event_timezone="Asia/Taipei")
        assert svc._event_time("2026-07-03 18:15:30") == datetime(2026, 7, 3, 10, 15, 30, tzinfo=timezone.utc)

    def test_空字串或無法解析用現在時間(self, log_service, caplog):
        before = datetime.now(timezone.utc)
        assert log_service._event_time("") >= before
        assert log_service._event_time("不是時間") >= before
        assert any("無法解析事件時間" in r.getMessage() for r in caplog.records)

    def test_時區設定錯誤在建構時就失敗(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ValueError, match="不支援的時區"):
            KepwareLogService("s", "http://x", "u", "p", db_service=MagicMock(), event_timezone="Mars/Base")


# ============================================================
# 輪詢：去重、時間、告警
# ============================================================

def fake_api(events=(), transactions=()):
    def _get(path):
        return {"data": list(events if "events" in path else transactions)}
    return _get


class TestPollEvents:
    def event(self, **kw):
        base = {"timestamp": "2026-04-06T13:46:33.055621+00:00", "source": "Kepware", "event": "Warning",
                "message": "Ch1.Dev1 | Timeout while reading"}
        base.update(kw)
        return base

    def test_新事件寫入帶時區的時間與解析出的欄位(self, log_service):
        log_service.db.kepware_event_exists.return_value = False
        log_service._api_get = fake_api(events=[self.event()])
        log_service._poll_events()
        kw = log_service.db.write_kepware_event.call_args.kwargs
        assert kw["timestamp"] == datetime(2026, 4, 6, 13, 46, 33, 55621, tzinfo=timezone.utc)
        assert (kw["channel"], kw["device"], kw["severity"]) == ("Ch1", "Dev1", "Warning")
        assert kw["server_name"] == "測試站台" and kw["is_alert"] is False

    def test_已存在的事件用Server加雜湊判斷並跳過(self, log_service):
        log_service.db.kepware_event_exists.return_value = True
        log_service._api_get = fake_api(events=[self.event()])
        log_service._poll_events()
        server, dedup = log_service.db.kepware_event_exists.call_args.args
        assert server == "測試站台" and len(dedup) == 16
        log_service.db.write_kepware_event.assert_not_called()

    def test_Critical事件進寄信佇列_信件時間是台北時間(self, log_service):
        log_service.db.kepware_event_exists.return_value = False
        log_service._api_get = fake_api(events=[self.event(message="Ch1.Dev1 | Device not responding")])
        log_service._poll_events()
        kw = log_service.mailer.enqueue.call_args.kwargs
        assert kw["alert_type"] == "kepware_critical" and kw["server_name"] == "測試站台"
        assert "2026-04-06 21:46:33" in kw["body_html"]               # UTC 13:46 → 台北 21:46
        assert log_service.db.write_kepware_event.call_args.kwargs["is_alert"] is True


class TestPollTransactions:
    def tx(self, **kw):
        base = {"timestamp": "2026-04-06T13:46:33+00:00", "user": "admin", "action": "DELETE",
                "endpoint": "/config/v1/project/channels/Ch1", "source": "10.0.0.9", "response": 200}
        base.update(kw)
        return base

    def test_DELETE寫入並寄通知(self, log_service):
        log_service.db.kepware_transaction_exists.return_value = False
        log_service._api_get = fake_api(transactions=[self.tx()])
        log_service._poll_transactions()
        kw = log_service.db.write_kepware_transaction.call_args.kwargs
        assert kw["is_alert"] is True and kw["user"] == "admin" and len(kw["dedup_hash"]) == 16
        assert kw["timestamp"] == datetime(2026, 4, 6, 13, 46, 33, tzinfo=timezone.utc)
        mail = log_service.mailer.enqueue.call_args.kwargs
        assert mail["alert_type"] == "kepware_delete" and "2026-04-06 21:46:33" in mail["body_html"]

    def test_同一筆不會重複寫入或重複通知(self, log_service):
        log_service.db.kepware_transaction_exists.return_value = True
        log_service._api_get = fake_api(transactions=[self.tx()])
        log_service._poll_transactions()
        log_service.db.write_kepware_transaction.assert_not_called()
        log_service.mailer.enqueue.assert_not_called()

    def test_不同使用者或來源IP的雜湊不同(self, log_service):
        log_service.db.kepware_transaction_exists.return_value = False
        log_service._api_get = fake_api(transactions=[self.tx(), self.tx(user="other"), self.tx(source="1.1.1.1")])
        log_service._poll_transactions()
        hashes = {c.kwargs["dedup_hash"] for c in log_service.db.write_kepware_transaction.call_args_list}
        assert len(hashes) == 3


# ============================================================
# 每日彙整：22:00（台北）之後第一次輪詢，成功進入寄信佇列才標記
# ============================================================

class TestDailySummary:
    def _at(self, monkeypatch, hour):
        import kepware_log_service as m
        now = datetime(2026, 11, 30, hour, 5, 0, tzinfo=timeutil.TAIPEI)
        monkeypatch.setattr(m.timeutil, "now_local", lambda: now)

    def summary(self, total=0):
        return {"date": "2026-11-30", "severity_counts": {"Critical": 0, "Warning": total, "Advisory": 0, "Unclassified": 0},
                "today_total": total, "avg_daily_7d": 0, "top_channels": [], "top_tags": []}

    def test_22點前不寄(self, log_service, monkeypatch):
        self._at(monkeypatch, 21)
        log_service._check_daily_summary()
        log_service.mailer.enqueue.assert_not_called()

    def test_22點後寄一次並標記_同一天不再寄(self, log_service, monkeypatch):
        self._at(monkeypatch, 22)
        log_service.db.get_daily_event_summary.return_value = self.summary(0)
        log_service._check_daily_summary()
        log_service._check_daily_summary()
        assert log_service.mailer.enqueue.call_count == 1
        assert log_service.mailer.enqueue.call_args.kwargs["alert_type"] == "kepware_daily_summary"
        assert log_service.db.get_daily_event_summary.call_args.args == ("2026-11-30", "測試站台")
        assert log_service._daily_summary_sent == "2026-11-30"

    def test_產生日報失敗不標記_下次輪詢再試(self, log_service, monkeypatch):
        self._at(monkeypatch, 23)
        log_service.db.get_daily_event_summary.side_effect = RuntimeError("資料庫暫時連不上")
        log_service._check_daily_summary()
        assert log_service._daily_summary_sent is None
        log_service.db.get_daily_event_summary.side_effect = None
        log_service.db.get_daily_event_summary.return_value = self.summary(3)
        log_service._check_daily_summary()
        assert log_service.mailer.enqueue.call_count == 1


# ============================================================
# 排程備份以台北時間判斷
# ============================================================

class TestWeeklyBackup:
    def test_台北時間到點才觸發_當天只觸發一次(self, log_service, monkeypatch):
        import kepware_log_service as m
        log_service.trigger_backup = MagicMock()
        schedule = {"day_of_week": 0, "time": "02:00"}              # 週一 02:00
        monkeypatch.setattr(m.timeutil, "now_local", lambda: datetime(2026, 11, 30, 1, 59, tzinfo=timeutil.TAIPEI))
        log_service.check_weekly_backup(schedule)                   # 2026-11-30 是週一，但還沒到點
        log_service.trigger_backup.assert_not_called()
        monkeypatch.setattr(m.timeutil, "now_local", lambda: datetime(2026, 11, 30, 2, 1, tzinfo=timeutil.TAIPEI))
        log_service.check_weekly_backup(schedule)
        log_service.check_weekly_backup(schedule)
        log_service.trigger_backup.assert_called_once_with(trigger_by="schedule")


# ============================================================
# _classify_severity
# ============================================================

class TestClassifySeverity(object):
    def test_default_critical_keyword(self, log_service):
        msg = "Channel1.Device1 | Device not responding"
        assert log_service._classify_severity(msg) == "Critical"

    def test_critical_case_insensitive(self, log_service):
        msg = "channel1.device1 | DEVICE NOT RESPONDING to poll request"
        assert log_service._classify_severity(msg) == "Critical"

    def test_default_warning_keyword_timeout(self, log_service):
        msg = "Channel1.Device1 | Timeout waiting for response from 設備一"
        assert log_service._classify_severity(msg) == "Warning"

    def test_default_warning_keyword_add_item_failed(self, log_service):
        msg = "Channel1.Device1 | Add item failed for tag 'D100'"
        assert log_service._classify_severity(msg) == "Warning"

    def test_default_advisory_keyword(self, log_service):
        msg = "Channel1.Device1 | Failed to remove item 'ns=2;s=D100' from group"
        assert log_service._classify_severity(msg) == "Advisory"

    def test_unclassified_when_no_keyword_matches(self, log_service):
        msg = "系統已啟動，Channel1.Device1 連線正常"
        assert log_service._classify_severity(msg) == "Unclassified"

    def test_critical_takes_priority_over_warning(self, log_service):
        # 同時包含 critical 與 warning 關鍵字時，critical 應優先命中
        msg = "Device not responding, previous Timeout also occurred"
        assert log_service._classify_severity(msg) == "Critical"

    def test_custom_severity_keywords_are_used(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        svc = KepwareLogService(
            server_name="自訂關鍵字站台",
            base_url="http://10.10.51.81:8000",
            username="admin",
            password="pass",
            db_service=MagicMock(),
            email_service=MagicMock(),
            severity_critical=["設備斷線"],
            severity_warning=["逾時"],
            severity_advisory=["移除項目失敗"],
        )
        assert svc._classify_severity("Channel1.Device1 | 設備斷線警告") == "Critical"
        assert svc._classify_severity("Channel1.Device1 | 讀取逾時") == "Warning"
        assert svc._classify_severity("Channel1.Device1 | 移除項目失敗") == "Advisory"
        assert svc._classify_severity("Channel1.Device1 | 一般訊息") == "Unclassified"


# ============================================================
# _parse_channel_device
# ============================================================

class TestParseChannelDevice:
    def test_matches_standard_message(self, log_service):
        msg = "Channel1.Device1 | Tag address = 'D100' failed to add item"
        assert log_service._parse_channel_device(msg) == ("Channel1", "Device1")

    def test_matches_with_underscore_and_hyphen(self, log_service):
        msg = "PLC_Line-1.Device_02 | Device not responding"
        assert log_service._parse_channel_device(msg) == ("PLC_Line-1", "Device_02")

    def test_no_match_without_pipe_separator(self, log_service):
        msg = "Channel1.Device1 Device not responding"
        assert log_service._parse_channel_device(msg) == ("", "")

    def test_no_match_when_channel_device_use_chinese_chars(self, log_service):
        # regex 字元類別只允許 [A-Za-z0-9_\-]，中文站名/設備名不會匹配
        msg = "一號通道.一號設備 | Device not responding"
        assert log_service._parse_channel_device(msg) == ("", "")

    def test_no_match_empty_message(self, log_service):
        assert log_service._parse_channel_device("") == ("", "")


# ============================================================
# _parse_tag_address
# ============================================================

class TestParseTagAddress:
    def test_matches_tag_address(self, log_service):
        msg = "Channel1.Device1 | Tag address = 'D100' failed to add item"
        assert log_service._parse_tag_address(msg) == "D100"

    def test_matches_with_extra_spaces(self, log_service):
        msg = "Channel1.Device1 | Tag address='400001' invalid"
        assert log_service._parse_tag_address(msg) == "400001"

    def test_no_match_returns_empty_string(self, log_service):
        msg = "Channel1.Device1 | Device not responding"
        assert log_service._parse_tag_address(msg) == ""

    def test_no_match_empty_message(self, log_service):
        assert log_service._parse_tag_address("") == ""


# ============================================================
# _make_hash
# ============================================================

class TestMakeHash:
    def test_same_input_same_hash(self):
        h1 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "Device not responding")
        h2 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "Device not responding")
        assert h1 == h2

    def test_different_message_different_hash(self):
        h1 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "訊息A")
        h2 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "訊息B")
        assert h1 != h2

    def test_different_timestamp_different_hash(self):
        h1 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "訊息A")
        h2 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:31",
                                          "Channel1.Device1", "訊息A")
        assert h1 != h2

    def test_different_server_different_hash(self):
        # 多台 Server 送出 timestamp/source/message 完全相同的事件，
        # 必須算出不同 hash，才不會被跨機誤判成重複而靜默丟棄。
        h1 = KepwareLogService._make_hash("ServerA", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "Device not responding")
        h2 = KepwareLogService._make_hash("ServerB", "2026-07-03 10:15:30",
                                          "Channel1.Device1", "Device not responding")
        assert h1 != h2

    def test_hash_length_is_16(self):
        h = KepwareLogService._make_hash("srv", "ts", "src", "msg")
        assert len(h) == 16
