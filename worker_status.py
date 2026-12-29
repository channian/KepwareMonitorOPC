"""背景服務的狀態檔（APP_DATA_DIR\\worker-status.json）：背景服務寫、網站心跳 API 讀。

語意（手冊 04 的 D12）：
  * 每完成一輪監控，且至少一台 OPC 讀值成功（沒有設定任何 OPC 時視為成功），就更新「最後成功」。
  * 狀態：所有 OPC 都成功為 ok；部分失敗、或資料庫寫入失敗為 degraded；全部失敗為 error。
  * 失敗的輪次不更新「最後成功」，監測系統才看得出停滯。
"""
import json
import logging
from datetime import datetime, timezone

from timeutil import TAIPEI

FILE_NAME = "worker-status.json"


def _iso(dt):
    """帶時區的 ISO 8601（台北時間，例如 2026-11-30T07:49:29+08:00）。"""
    return dt.astimezone(TAIPEI).isoformat(timespec="seconds") if dt else None


def parse_iso(text):
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else None


def evaluate(opc_results, database_ok=True):
    """由本輪各台 OPC 的結果（{名稱: 是否成功}）算出 (狀態, 本輪是否成功)。"""
    if not opc_results:
        status, round_ok = "ok", True
    else:
        good = sum(1 for ok in opc_results.values() if ok)
        round_ok = good > 0
        status = "ok" if good == len(opc_results) else ("degraded" if good > 0 else "error")
    if not database_ok and status == "ok":
        status = "degraded"
    return status, round_ok


def build(version, opc_results, database_ok, expected_interval, previous_last_success,
          started_at, mail_backlog=None, now=None):
    now = now or datetime.now(timezone.utc)
    status, round_ok = evaluate(opc_results, database_ok)
    last_success = now if round_ok else previous_last_success
    return {
        "scheduler": "running",
        "status": status,
        "version": version,
        "last_success": _iso(last_success),
        "updated_at": _iso(now),
        "started_at": _iso(started_at),
        "expected_interval_seconds": expected_interval,
        "details": {
            "opc": {name: ("ok" if ok else "error") for name, ok in (opc_results or {}).items()},
            "database": "ok" if database_ok else "error",
            "mail_backlog": mail_backlog,
        },
    }


def write(path, state):
    """先寫暫存檔再取代，讀的人不會讀到寫一半的內容。失敗只記錄，不影響監控。"""
    try:
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
        return True
    except Exception as ex:
        logging.warning(f"狀態檔寫入失敗: {type(ex).__name__}: {ex}")
        return False


def read(path):
    """讀狀態檔；不存在或內容壞掉回傳 None（不丟例外）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
