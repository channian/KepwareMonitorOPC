"""timeutil：事件時間解析與台北時間顯示。"""
from datetime import datetime, timedelta, timezone

import pytest

import timeutil as t


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


class TestParse:
    def test_使用者實際看到的格式_微秒加零偏移(self):
        dt = t.parse_timestamp("2026-04-06T13:46:33.055621+00:00")
        assert dt == utc(2026, 4, 6, 13, 46, 33, 55621)

    def test_結尾Z視為UTC(self):
        assert t.parse_timestamp("2026-07-03T10:15:30Z") == utc(2026, 7, 3, 10, 15, 30)
        assert t.parse_timestamp("2026-07-03T10:15:30.123456Z") == utc(2026, 7, 3, 10, 15, 30, 123456)

    def test_有偏移就依偏移換算(self):
        dt = t.parse_timestamp("2026-07-03T18:15:30+08:00")
        assert dt == utc(2026, 7, 3, 10, 15, 30)

    def test_七位小數不炸(self):
        assert t.parse_timestamp("2026-07-03T10:15:30.1234567Z") == utc(2026, 7, 3, 10, 15, 30, 123456)

    def test_沒有時區標示依預設時區(self):
        assert t.parse_timestamp("2026-07-03T10:15:30") == utc(2026, 7, 3, 10, 15, 30)
        taipei = t.parse_timestamp("2026-07-03 18:15:30", default_tz=t.TAIPEI)
        assert taipei == utc(2026, 7, 3, 10, 15, 30)

    @pytest.mark.parametrize("raw,expected", [
        ("07/03/2026 10:15:30 AM", (2026, 7, 3, 10, 15, 30)),
        ("07/03/2026 02:15:30 PM", (2026, 7, 3, 14, 15, 30)),
        ("07/03/2026 14:15:30", (2026, 7, 3, 14, 15, 30)),
        ("2026/07/03 14:15:30", (2026, 7, 3, 14, 15, 30)),
    ])
    def test_其他舊格式(self, raw, expected):
        assert t.parse_timestamp(raw) == utc(*expected)

    @pytest.mark.parametrize("raw", [None, "", "   ", "不是時間", "2026-13-45T99:99:99Z"])
    def test_無法解析回傳None(self, raw):
        assert t.parse_timestamp(raw) is None


class TestTimezoneName:
    @pytest.mark.parametrize("name", [None, "", "UTC", "utc", "Z"])
    def test_預設是UTC(self, name):
        assert t.tz_from_name(name) == t.UTC

    def test_台北與偏移(self):
        assert t.tz_from_name("Asia/Taipei") == t.TAIPEI
        assert t.tz_from_name("+08:00").utcoffset(None) == timedelta(hours=8)
        assert t.tz_from_name("-0530").utcoffset(None) == -timedelta(hours=5, minutes=30)

    def test_不支援的名稱給清楚訊息(self):
        with pytest.raises(ValueError, match="不支援的時區"):
            t.tz_from_name("Mars/Base")


class TestDisplay:
    def test_UTC轉台北顯示(self):
        # 使用者看到的 UTC 23:49:29，台北時間是隔天 07:49:29
        assert t.format_local(utc(2026, 11, 29, 23, 49, 29)) == "2026-11-30 07:49:29"

    def test_None與無時區(self):
        assert t.format_local(None) is None
        assert t.format_local(datetime(2026, 1, 1, 0, 0, 0)) == "2026-01-01 08:00:00"

    def test_台北一天的邊界(self):
        start, end = t.local_day_bounds("2026-11-30")
        assert start == utc(2026, 11, 29, 16, 0, 0)
        assert end - start == timedelta(days=1)
