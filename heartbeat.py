"""外部心跳：定期讀 Kepware 原生點位 `_System._DateTime`，確認 Runtime 還在運作（純函式，方便測試）。

為什麼需要（見手冊 04 的 D22）：
- OPC UA 連得上不代表 Runtime 正常。Runtime 卡住、專案載入中、或 System Monitor 之類的點位
  全部停止更新時，Session 可能還在，現有的連線告警不會觸發。
- `_System._DateTime` 是 Kepware 伺服器本身提供的時間，Runtime 正常時每次讀都會往前走。

判斷順序（任一不符就是異常，由點位清單的 CountNeeded 決定連續幾次才告警）：
1. 讀得到值（讀不到 = Tag 不存在或讀取失敗）
2. 品質良好（OPC UA StatusCode 為 Good；讀不到品質時不判斷這一項）
3. 讀到的是可解讀的時間
4. 時間比上一次讀到的晚（時間沒有前進 = Runtime 可能卡住）
5. 選填：與監控主機時間的差距不超過 Threshold 秒（Threshold 空白就不檢查，兩台主機要先校時）

整台 Server 連不上時不會走到這裡（那一輪不處理任何點位），由既有的連線告警負責，避免重複通知。
"""
from datetime import datetime, timezone

import timeutil

TYPE = "heartbeat"
DEFAULT_NODEID = "ns=2;s=_System._DateTime"
ALERT_TYPE = "heartbeat"


def parse_server_time(raw):
    """Kepware 的時間值 → 帶時區的 datetime；無法解讀回傳 None。

    OPC UA 可能回傳 datetime（DateTime 型別）或字串（Kepware 的 `_DateTime` 是字串，
    例如 `2026-12-24T08:15:30.000`）。沒有時區標示的一律視為 UTC
    （Kepware 文件說明 `_DateTime` 是 GMT；`_DateTimeLocal` 才是當地時間，不要用它當心跳）。
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    return timeutil.parse_timestamp(raw, default_tz=timezone.utc)


def check(raw_value, status_good, previous, now, max_skew_seconds=None):
    """判斷這次心跳是否正常。

    raw_value：讀到的值；status_good：品質是否 Good（None = 不知道，不判斷）；
    previous：上一次讀到的伺服器時間（datetime 或 None）；now：監控主機現在時間（帶時區）；
    max_skew_seconds：與監控主機時間的容許差距（秒），None 或 ≤0 表示不檢查。

    回傳 (ok, server_time, reason)：server_time 解讀不了時為 None；reason 是給人看的說明。
    """
    if raw_value is None:
        return False, None, "讀不到心跳點位（Tag 不存在或讀取失敗）"
    if status_good is False:
        return False, parse_server_time(raw_value), "心跳點位品質不良（Quality 不是 Good）"
    server_time = parse_server_time(raw_value)
    if server_time is None:
        return False, None, f"心跳點位的值不是可解讀的時間：{str(raw_value)[:60]}"
    if previous is not None and server_time <= previous:
        return False, server_time, (
            f"Kepware 時間沒有前進（上次 {timeutil.format_local(previous)}，"
            f"這次 {timeutil.format_local(server_time)}），Runtime 可能停止更新"
        )
    if max_skew_seconds and max_skew_seconds > 0:
        skew = abs((now - server_time).total_seconds())
        if skew > max_skew_seconds:
            return False, server_time, (
                f"Kepware 時間與監控主機相差 {int(skew)} 秒（上限 {int(max_skew_seconds)} 秒），"
                f"請確認 Runtime 是否停止更新或兩台主機的校時"
            )
    return True, server_time, "心跳正常"
