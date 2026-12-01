"""時間處理。

原則（見手冊 04 的 D15、A1、A2）：
  * 資料庫存「帶時區的時間點」（timestamptz），與時區無關。
  * 顯示與排程固定用台北時間（UTC+8，固定偏移，不依賴時區資料庫與伺服器的 Windows 時區）。
  * Kepware API Gateway 回傳的事件時間為 UTC：
      - 字串有時區標示（結尾 Z、+00:00 等）→ 依標示換算；
      - 沒有標示 → 依各台設定 EventTimeZone 解讀（預設 UTC）。
"""
import re
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")

DISPLAY_FORMAT = "%Y-%m-%d %H:%M:%S"

# 沒有時區標示時支援的格式（順序即優先序）
_NAIVE_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
)
_HAS_TZ = re.compile(r"(Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)
_OFFSET = re.compile(r"^([+-])(\d{1,2})(?::?(\d{2}))?$")


def now_utc():
    return datetime.now(UTC)


def now_local():
    return datetime.now(TAIPEI)


def tz_from_name(name):
    """把設定值轉成時區。支援 UTC、Z、+HH:MM／-HH:MM、Asia/Taipei（固定 +08:00）。"""
    text = (name or "").strip()
    if not text or text.upper() in ("UTC", "Z", "GMT"):
        return UTC
    if text.lower() in ("asia/taipei", "taipei"):
        return TAIPEI
    m = _OFFSET.match(text)
    if m:
        sign = -1 if m.group(1) == "-" else 1
        delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
        return timezone(sign * delta)
    raise ValueError(f"不支援的時區設定「{name}」；可用 UTC、+08:00、Asia/Taipei")


def parse_timestamp(raw, default_tz=UTC):
    """解析事件時間字串，回傳帶時區的 datetime；無法解析（含空字串）回傳 None。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if _HAS_TZ.search(text) and re.match(r"^\d{4}-\d{2}-\d{2}[T ]", text):
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is not None:
                return dt
        except ValueError:
            pass
        # 少數 fromisoformat 不吃的寫法（例如七位小數）：截到微秒再試
        trimmed = re.sub(r"(\.\d{6})\d+", r"\1", text)
        try:
            dt = datetime.fromisoformat(trimmed)
            if dt.tzinfo is not None:
                return dt
        except ValueError:
            return None
    for fmt in _NAIVE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=default_tz)
        except ValueError:
            continue
    return None


def to_local(dt):
    """任何時間 → 台北時間；沒有時區的視為 UTC（資料庫一律回傳帶時區，這只是保險）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(TAIPEI)


def format_local(dt):
    """顯示用字串（台北時間）：YYYY-MM-DD HH:MM:SS；None 回傳 None。"""
    if dt is None:
        return None
    return to_local(dt).strftime(DISPLAY_FORMAT)


def local_day_bounds(date_str):
    """台北時間的某一天：回傳 [當天 00:00, 隔天 00:00) 兩個帶時區的時間點。"""
    start = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=TAIPEI)
    return start, start + timedelta(days=1)
