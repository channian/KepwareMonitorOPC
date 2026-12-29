"""PostgreSQL 資料存取。

  * 資料庫為部門共用庫 CIM 內的 Schema ``kepware_monitor``（見手冊 03 第 4 節）。
  * 表結構由 ``migrations/*.sql`` 建立（見 ``db_migrate.py``）；本檔只負責讀寫，不建表。
  * 時間欄位是 timestamptz。寫入用帶時區的時間點；讀出時一律轉成台北時間字串
    ``YYYY-MM-DD HH:MM:SS``（見 ``timeutil.py``），查詢的日期範圍也以台北時間的一天為準。
  * 連線帳號是服務帳號（kepware_monitor_svc）：只能對本系統的表讀寫，不能建表。

每個方法各自開關連線（沿用原本的寫法）；需要更高吞吐量時再改連線池。
"""
import csv
import json
import logging
import os
from contextlib import contextmanager
from datetime import datetime, time, timedelta

import psycopg
from psycopg.rows import dict_row

import timeutil

SCHEMA = "kepware_monitor"

# 回傳給呼叫端時序列化成 JSON 字串的 JSONB 欄位（網頁端自己 JSON.parse）
_JSON_STRING_COLUMNS = ("recipients_to", "recipients_cc")


class DatabaseService:
    """資料存取服務。需要 PostgreSQL 連線字串（環境變數 DATABASE_URL）。"""

    def __init__(self, database_url, connect_timeout=10):
        if not database_url:
            raise ValueError("未設定 DATABASE_URL，無法連線資料庫（請見 .env.example）")
        self.database_url = database_url
        self.connect_timeout = connect_timeout

    # ---------------------------------------------------------------- 連線
    @contextmanager
    def _cursor(self):
        """開連線、取游標；區塊正常結束就 commit，發生例外就 rollback，最後一定關閉。"""
        with psycopg.connect(self.database_url, row_factory=dict_row,
                             connect_timeout=self.connect_timeout) as conn:
            with conn.cursor() as cur:
                yield cur

    @staticmethod
    def _t(name):
        return f"{SCHEMA}.{name}"

    @staticmethod
    def _row(row):
        """時間欄位轉成台北時間字串；JSONB 收件人轉成 JSON 字串。"""
        out = {}
        for key, value in row.items():
            if isinstance(value, datetime):
                value = timeutil.format_local(value)
            elif isinstance(value, time):
                value = value.strftime("%H:%M")
            elif key in _JSON_STRING_COLUMNS and value is not None:
                value = json.dumps(value, ensure_ascii=False)
            out[key] = value
        return out

    def _rows(self, cur):
        return [self._row(r) for r in cur.fetchall()]

    @staticmethod
    def _date_range(sql, params, column, start_date, end_date):
        """附加「台北時間的日期範圍」條件：[start 當天 00:00, end 隔天 00:00)。"""
        if start_date:
            sql += f" AND {column} >= %s"
            params.append(timeutil.local_day_bounds(start_date)[0])
        if end_date:
            sql += f" AND {column} < %s"
            params.append(timeutil.local_day_bounds(end_date)[1])
        return sql

    def ping(self):
        """連得上資料庫就回傳 True（供心跳與健康檢查使用）。"""
        try:
            with self._cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        except Exception as ex:
            logging.warning(f"資料庫連線檢查失敗: {type(ex).__name__}")
            logging.debug(f"資料庫連線檢查失敗詳情: {ex}")
            return False

    # ---------------------------------------------------------------- Webhook 紀錄
    def write_webhook_log(self, server_name, device_name, url,
                          request_body, response_code, response_body,
                          is_success, is_recovery=False):
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('webhook_log')}
                    (server_name, device_name, url, request_body, response_code,
                     response_body, is_success, is_recovery)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (server_name or "", device_name or "", url, request_body, response_code,
                 response_body, bool(is_success), bool(is_recovery)),
            )

    def query_webhook_logs(self, start_date=None, end_date=None, limit=200):
        sql, params = f"SELECT * FROM {self._t('webhook_log')} WHERE TRUE", []
        sql = self._date_range(sql, params, "timestamp", start_date, end_date)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur)

    # ---------------------------------------------------------------- 監控歷史
    def write_history(self, server_name, device_name, nodeid, value,
                      threshold, condition, counter, is_alert,
                      alert_type="value", diagnostic=None):
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('monitor_history')}
                    (server_name, device_name, nodeid, value, threshold, condition,
                     counter, is_alert, alert_type, diagnostic)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (server_name, device_name, nodeid or "",
                 str(value) if value is not None else None,
                 str(threshold) if threshold is not None else None,
                 condition, counter or 0, bool(is_alert), alert_type, diagnostic),
            )

    def query_history(self, start_date=None, end_date=None,
                      device_name=None, limit=500):
        sql, params = f"SELECT * FROM {self._t('monitor_history')} WHERE TRUE", []
        sql = self._date_range(sql, params, "timestamp", start_date, end_date)
        if device_name:
            sql += " AND device_name = %s"
            params.append(device_name)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur)

    def export_history_csv(self, output_path, start_date=None, end_date=None):
        rows = self.query_history(start_date=start_date, end_date=end_date, limit=100000)
        if not rows:
            return 0
        folder = os.path.dirname(output_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(output_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        return len(rows)

    def get_recent_device_values(self, device_name, server_name=None, limit=24):
        sql = (f"SELECT value FROM {self._t('monitor_history')} "
               "WHERE device_name = %s AND value IS NOT NULL AND value <> ''")
        params = [device_name]
        if server_name:
            sql += " AND server_name = %s"
            params.append(server_name)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            values = []
            for r in cur.fetchall():
                try:
                    values.append(float(r["value"]))
                except (ValueError, TypeError):
                    pass
            return values

    # ---------------------------------------------------------------- 派報紀錄（兼寄信佇列）
    # 狀態：pending（待寄／重試中）→ sent（已寄出）或 failed（次數用盡）。
    # 設計見手冊 04 的 D14、A13。
    def enqueue_alert(self, server_name, device_name, alert_type, alert_key,
                      diagnostic_level, diagnostic_msg, recipients_to, recipients_cc,
                      subject, body_html, is_recovery=False):
        """新增一封待寄的信，回傳派報紀錄 id。"""
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('alert_log')}
                    (server_name, device_name, alert_type, alert_key, diagnostic_level,
                     diagnostic_msg, recipients_to, recipients_cc, subject, body_html,
                     is_recovery, send_status, next_attempt_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', now())
                    RETURNING id""",
                (server_name or "", device_name or "", alert_type, alert_key or "",
                 diagnostic_level, diagnostic_msg,
                 json.dumps(list(recipients_to or []), ensure_ascii=False),
                 json.dumps(list(recipients_cc or []), ensure_ascii=False),
                 subject, body_html, bool(is_recovery)),
            )
            return cur.fetchone()["id"]

    def claim_pending_alerts(self, limit=20, lease_seconds=300):
        """領取到期待寄的信。

        領取時把「下次嘗試時間」往後推一段租約，所以同時有多個程序（或程序當掉）都不會重複寄：
        FOR UPDATE SKIP LOCKED 讓同一封信同一時間只被一個程序拿到；
        程序若在寄送途中當掉，租約到期後會被重新領取。
        """
        with self._cursor() as cur:
            cur.execute(
                f"""UPDATE {self._t('alert_log')} AS a
                    SET next_attempt_at = now() + make_interval(secs => %s)
                    FROM (SELECT id FROM {self._t('alert_log')}
                          WHERE send_status = 'pending' AND next_attempt_at <= now()
                          ORDER BY next_attempt_at
                          FOR UPDATE SKIP LOCKED
                          LIMIT %s) AS due
                    WHERE a.id = due.id
                    RETURNING a.*""",
                (lease_seconds, limit),
            )
            rows = cur.fetchall()
        # 回傳原始值（收件人保持 list、時間保持 datetime），供寄送程式直接使用
        return sorted(rows, key=lambda r: r["id"])

    def mark_alert_sent(self, alert_id):
        with self._cursor() as cur:
            cur.execute(
                f"""UPDATE {self._t('alert_log')}
                    SET send_status = 'sent', attempt_count = attempt_count + 1,
                        last_attempt_at = now(), next_attempt_at = NULL, error_msg = NULL
                    WHERE id = %s""",
                (alert_id,),
            )

    def mark_alert_failed(self, alert_id, error_msg, retry_after_seconds=None):
        """記錄一次寄送失敗。給了 retry_after_seconds 就排下次重試；None 表示次數用盡，標為 failed。"""
        with self._cursor() as cur:
            if retry_after_seconds is None:
                cur.execute(
                    f"""UPDATE {self._t('alert_log')}
                        SET send_status = 'failed', attempt_count = attempt_count + 1,
                            last_attempt_at = now(), next_attempt_at = NULL, error_msg = %s
                        WHERE id = %s""",
                    (str(error_msg)[:2000], alert_id),
                )
            else:
                cur.execute(
                    f"""UPDATE {self._t('alert_log')}
                        SET attempt_count = attempt_count + 1, last_attempt_at = now(),
                            next_attempt_at = now() + make_interval(secs => %s), error_msg = %s
                        WHERE id = %s""",
                    (retry_after_seconds, str(error_msg)[:2000], alert_id),
                )

    def last_alert_time(self, server_name, alert_type, alert_key=""):
        """同一類告警對同一對象的最近一次派報時間（冷卻用）。

        待寄與已寄出算「已派報」；次數用盡而失敗的不算，免得寄不出去的信吃掉冷卻時間。
        沒有紀錄回傳 None，否則回傳帶時區的時間。
        """
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT max(timestamp) AS ts FROM {self._t('alert_log')}
                    WHERE server_name = %s AND alert_type = %s AND alert_key = %s
                      AND send_status IN ('pending', 'sent')""",
                (server_name or "", alert_type, alert_key or ""),
            )
            return cur.fetchone()["ts"]

    def query_alerts(self, start_date=None, end_date=None, limit=200):
        sql = (f"SELECT id, timestamp, server_name, device_name, alert_type, alert_key, "
               f"diagnostic_level, diagnostic_msg, recipients_to, recipients_cc, subject, "
               f"is_recovery, send_status, attempt_count, last_attempt_at, next_attempt_at, "
               f"error_msg FROM {self._t('alert_log')} WHERE TRUE")
        params = []
        sql = self._date_range(sql, params, "timestamp", start_date, end_date)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur)

    def count_pending_alerts(self):
        with self._cursor() as cur:
            cur.execute(f"SELECT count(*) AS n FROM {self._t('alert_log')} WHERE send_status = 'pending'")
            return cur.fetchone()["n"]

    # ---------------------------------------------------------------- Kepware 事件
    def kepware_event_exists(self, server_name, dedup_hash):
        with self._cursor() as cur:
            cur.execute(
                f"SELECT 1 FROM {self._t('kepware_events')} WHERE server_name = %s AND dedup_hash = %s",
                (server_name or "", dedup_hash),
            )
            return cur.fetchone() is not None

    def write_kepware_event(self, timestamp, event, source, channel, device,
                            message, dedup_hash, is_alert=False, alert_type=None,
                            server_name=None, tag_address=None, severity=None):
        """寫入一筆事件；timestamp 是帶時區的 datetime。已存在（同 Server 同雜湊）回傳 False。"""
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('kepware_events')}
                    (timestamp, server_name, event, source, channel, device, tag_address,
                     severity, message, dedup_hash, is_alert, alert_type)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (server_name, dedup_hash) DO NOTHING""",
                (timestamp, server_name or "", event, source, channel or "", device or "",
                 tag_address or "", severity or "Unclassified", message, dedup_hash,
                 bool(is_alert), alert_type),
            )
            return cur.rowcount == 1

    def query_kepware_events(self, start_date=None, end_date=None,
                             channel=None, event_type=None,
                             server_name=None, severity=None, limit=500):
        sql, params = f"SELECT * FROM {self._t('kepware_events')} WHERE TRUE", []
        if server_name:
            sql += " AND server_name = %s"
            params.append(server_name)
        sql = self._date_range(sql, params, "timestamp", start_date, end_date)
        if channel:
            sql += " AND channel = %s"
            params.append(channel)
        if event_type:
            sql += " AND event = %s"
            params.append(event_type)
        if severity:
            sql += " AND severity = %s"
            params.append(severity)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur)

    # ---------------------------------------------------------------- 事件統計（供閾值告警）
    def warning_baseline(self, server_name, days):
        """各 Channel 最近 N 天「Warning 嚴重度」事件的平均每小時筆數：{channel: 每小時平均}。"""
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT channel, count(*) AS cnt FROM {self._t('kepware_events')}
                    WHERE server_name = %s AND severity = 'Warning'
                      AND event IN ('Warning', 'Error') AND channel <> ''
                      AND timestamp >= now() - make_interval(days => %s)
                    GROUP BY channel""",
                (server_name or "", days),
            )
            hours = days * 24
            return {r["channel"]: r["cnt"] / hours for r in cur.fetchall()}

    def count_recent_events(self, server_name, since, severities):
        """某時間點之後、指定嚴重度的 Warning／Error 事件筆數，依 Channel 分組：{channel: 筆數}。"""
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT channel, count(*) AS cnt FROM {self._t('kepware_events')}
                    WHERE server_name = %s AND timestamp >= %s AND severity = ANY(%s)
                      AND event IN ('Warning', 'Error') AND channel <> ''
                    GROUP BY channel""",
                (server_name or "", since, list(severities)),
            )
            return {r["channel"]: r["cnt"] for r in cur.fetchall()}

    def count_consecutive_tag_errors(self, server_name, channel, device, limit=200):
        """某 Channel.Device 最近連續幾筆 Warning／Error 事件（由新到舊數，遇到其他事件就停）。

        嚴重度是 Critical 或 Advisory 的事件不納入計算（既不計數也不中斷）：
        Critical 本來就會立即告警，Advisory 只記錄。
        """
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT event FROM {self._t('kepware_events')}
                    WHERE server_name = %s AND channel = %s AND device = %s
                      AND severity NOT IN ('Critical', 'Advisory')
                    ORDER BY timestamp DESC, id DESC LIMIT %s""",
                (server_name or "", channel, device, limit),
            )
            count = 0
            for r in cur.fetchall():
                if r["event"] not in ("Warning", "Error"):
                    break
                count += 1
            return count

    # ---------------------------------------------------------------- Kepware 操作紀錄
    def kepware_transaction_exists(self, server_name, dedup_hash):
        with self._cursor() as cur:
            cur.execute(
                f"SELECT 1 FROM {self._t('kepware_transactions')} WHERE server_name = %s AND dedup_hash = %s",
                (server_name or "", dedup_hash),
            )
            return cur.fetchone() is not None

    def write_kepware_transaction(self, timestamp, user, action, endpoint,
                                  source_ip, response, dedup_hash,
                                  is_alert=False, server_name=None):
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('kepware_transactions')}
                    (timestamp, server_name, user_name, action, endpoint, source_ip,
                     response, is_alert, dedup_hash)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (server_name, dedup_hash) DO NOTHING""",
                (timestamp, server_name or "", user or "", action or "", endpoint or "",
                 source_ip or "", response, bool(is_alert), dedup_hash),
            )
            return cur.rowcount == 1

    def query_kepware_transactions(self, start_date=None, end_date=None,
                                   action=None, server_name=None, limit=500):
        # user_name 以 user 的名稱回傳，網頁端沿用原本的欄位名稱
        sql = (f"SELECT id, timestamp, server_name, user_name AS \"user\", action, endpoint, "
               f"source_ip, response, is_alert, created_at "
               f"FROM {self._t('kepware_transactions')} WHERE TRUE")
        params = []
        if server_name:
            sql += " AND server_name = %s"
            params.append(server_name)
        sql = self._date_range(sql, params, "timestamp", start_date, end_date)
        if action:
            sql += " AND action = %s"
            params.append(action)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur)

    # ---------------------------------------------------------------- Kepware 備份
    def write_backup_record(self, server_name, status, file_name=None,
                            file_size=None, duration_ms=None, error_msg=None,
                            trigger_by="schedule", request_id=None):
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('kepware_backups')}
                    (server_name, status, file_name, file_size, duration_ms, error_msg,
                     trigger_by, request_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (server_name, status, file_name, file_size, duration_ms, error_msg,
                 trigger_by, request_id),
            )

    def query_backups(self, server_name=None, limit=50):
        sql, params = f"SELECT * FROM {self._t('kepware_backups')} WHERE TRUE", []
        if server_name:
            sql += " AND server_name = %s"
            params.append(server_name)
        sql += " ORDER BY timestamp DESC LIMIT %s"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur)

    def get_last_backup(self, server_name):
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM {self._t('kepware_backups')}
                    WHERE server_name = %s AND status = 'success'
                    ORDER BY timestamp DESC LIMIT 1""",
                (server_name,),
            )
            row = cur.fetchone()
            return self._row(row) if row else None

    # ---------------------------------------------------------------- 即時狀態（背景服務寫、網站讀）
    def replace_device_status(self, devices):
        """整批覆寫設備即時狀態（同一個交易：網站不會讀到只寫一半的結果，已不在清單的設備也隨之移除）。

        devices：dict 清單，欄位 server_name、device_name、nodeid、device_type、condition、threshold、
        counter、accumulate、is_enabled、is_alert、last_alert_at（datetime 或 None）、diagnostic；
        選填 group_name、last_value、last_read_at（datetime 或 None）、last_read_ok（Channel 健康頁用）。
        """
        rows = [(d["server_name"], d["device_name"], d.get("nodeid") or "", d.get("device_type") or "number",
                 d.get("condition"), None if d.get("threshold") is None else str(d["threshold"]),
                 d.get("counter") or 0, d.get("accumulate") or 1, bool(d.get("is_enabled", True)),
                 bool(d.get("is_alert")), d.get("last_alert_at"), d.get("diagnostic"),
                 d.get("group_name") or None, None if d.get("last_value") is None else str(d["last_value"]),
                 d.get("last_read_at"), d.get("last_read_ok")) for d in devices]
        with self._cursor() as cur:
            cur.execute(f"DELETE FROM {self._t('device_status')}")
            if rows:
                cur.executemany(
                    f"""INSERT INTO {self._t('device_status')}
                        (server_name, device_name, nodeid, device_type, condition, threshold, counter,
                         accumulate, is_enabled, is_alert, last_alert_at, diagnostic,
                         group_name, last_value, last_read_at, last_read_ok)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (server_name, device_name, nodeid) DO UPDATE SET
                          device_type = EXCLUDED.device_type, condition = EXCLUDED.condition,
                          threshold = EXCLUDED.threshold, counter = EXCLUDED.counter,
                          accumulate = EXCLUDED.accumulate, is_enabled = EXCLUDED.is_enabled,
                          is_alert = EXCLUDED.is_alert, last_alert_at = EXCLUDED.last_alert_at,
                          diagnostic = EXCLUDED.diagnostic, group_name = EXCLUDED.group_name,
                          last_value = EXCLUDED.last_value, last_read_at = EXCLUDED.last_read_at,
                          last_read_ok = EXCLUDED.last_read_ok, updated_at = now()""",
                    rows)

    def list_device_status(self):
        """網站看板用：回傳欄位名稱與原本的看板 API 相同（name、enable…）。"""
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('device_status')} ORDER BY server_name, device_name, nodeid")
            out = []
            for r in cur.fetchall():
                out.append({
                    "name": r["device_name"], "server_name": r["server_name"], "nodeid": r["nodeid"],
                    "device_type": r["device_type"], "condition": r["condition"],
                    "threshold": r["threshold"] or "", "counter": r["counter"],
                    "accumulate": r["accumulate"], "enable": r["is_enabled"],
                    "is_alert": bool(r["is_alert"] and r["is_enabled"]),
                    "last_alert_time": timeutil.format_local(r["last_alert_at"]) or "",
                    "diagnostic": r["diagnostic"] or "",
                    "group": r["group_name"] or "", "last_value": r["last_value"],
                    "last_read_at": r["last_read_at"], "last_read_ok": r["last_read_ok"],
                })
            return out

    def status_last_update(self):
        """背景服務最近一次寫入即時狀態的時間（帶時區）；還沒寫過回傳 None。"""
        with self._cursor() as cur:
            cur.execute(f"""SELECT greatest((SELECT max(updated_at) FROM {self._t('device_status')}),
                                             (SELECT max(updated_at) FROM {self._t('connection_status')})) AS ts""")
            return cur.fetchone()["ts"]

    def device_availability(self, nodeids, now=None):
        """設備通訊的可用率統計：最近 24 小時與 7 天，每個點位的讀值次數與異常次數。

        回傳 {(server_name, 點位名稱, nodeid): {'n24','bad24','n7','bad7'}}；沒有讀值紀錄的點位不會出現
        （Server 連不上的時段本來就沒有紀錄，所以不列入分母）。「僅記錄」類型不計入。
        """
        nodeids = list(nodeids)
        if not nodeids:
            return {}
        now = now or timeutil.now_utc()
        since24, since7 = now - timedelta(hours=24), now - timedelta(days=7)
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT server_name, device_name, nodeid,
                           count(*) FILTER (WHERE timestamp >= %s)                  AS n24,
                           count(*) FILTER (WHERE timestamp >= %s AND is_alert)     AS bad24,
                           count(*)                                                  AS n7,
                           count(*) FILTER (WHERE is_alert)                         AS bad7
                    FROM {self._t('monitor_history')}
                    WHERE timestamp >= %s AND alert_type <> 'log' AND nodeid = ANY(%s)
                    GROUP BY server_name, device_name, nodeid""",
                (since24, since24, since7, nodeids))
            return {(r["server_name"], r["device_name"], r["nodeid"]):
                    {"n24": r["n24"], "bad24": r["bad24"], "n7": r["n7"], "bad7": r["bad7"]}
                    for r in cur.fetchall()}

    def history_series(self, server_name, items, hours=24, now=None, limit=5000):
        """趨勢圖用：指定點位最近 N 小時的讀值，依時間排序。

        items：[(點位名稱, nodeid)]；回傳 {(點位名稱, nodeid): [(時間 datetime, 值文字或 None, 是否異常)]}。
        """
        items = list(items)
        if not items:
            return {}
        since = (now or timeutil.now_utc()) - timedelta(hours=hours)
        out = {(n, i): [] for n, i in items}
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT device_name, nodeid, timestamp, value, is_alert
                    FROM {self._t('monitor_history')}
                    WHERE server_name = %s AND timestamp >= %s AND nodeid = ANY(%s)
                    ORDER BY timestamp
                    LIMIT %s""",
                (server_name, since, list({i for _, i in items}), limit * len(items)))
            for r in cur.fetchall():
                key = (r["device_name"], r["nodeid"])
                if key in out:
                    out[key].append((r["timestamp"], r["value"], bool(r["is_alert"])))
        return out

    def upsert_connection_status(self, server_name, is_connected, consecutive_failures=0):
        """更新某台 OPC 連線狀態；連線中才更新「最後連線成功時間」。"""
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('connection_status')}
                    (server_name, is_connected, consecutive_failures, last_connected_at, updated_at)
                    VALUES (%s, %s, %s, CASE WHEN %s THEN now() END, now())
                    ON CONFLICT (server_name) DO UPDATE SET
                      is_connected = EXCLUDED.is_connected,
                      consecutive_failures = EXCLUDED.consecutive_failures,
                      last_connected_at = CASE WHEN EXCLUDED.is_connected THEN now()
                                               ELSE {self._t('connection_status')}.last_connected_at END,
                      updated_at = now()""",
                (server_name, bool(is_connected), consecutive_failures or 0, bool(is_connected)),
            )

    def delete_connection_status_except(self, server_names):
        """移除已不在設定中的 Server。"""
        with self._cursor() as cur:
            cur.execute(f"DELETE FROM {self._t('connection_status')} WHERE NOT (server_name = ANY(%s))",
                        (list(server_names),))

    def list_connection_status(self):
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('connection_status')} ORDER BY server_name")
            return [self._row(r) for r in cur.fetchall()]

    # ---------------------------------------------------------------- 排程備份設定與手動備份請求
    def get_backup_schedule(self):
        """回傳 {"day_of_week": 0-6（週一=0）, "time": "HH:MM"}；表中沒有資料時用預設（週日 02:00）。"""
        with self._cursor() as cur:
            cur.execute(f"SELECT day_of_week, time_of_day FROM {self._t('backup_schedule')} WHERE id = 1")
            row = cur.fetchone()
        if not row:
            return {"day_of_week": 6, "time": "02:00"}
        return {"day_of_week": row["day_of_week"], "time": row["time_of_day"].strftime("%H:%M")}

    def set_backup_schedule(self, day_of_week, time_str, updated_by=""):
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('backup_schedule')} (id, day_of_week, time_of_day, updated_by, updated_at)
                    VALUES (1, %s, %s, %s, now())
                    ON CONFLICT (id) DO UPDATE SET day_of_week = EXCLUDED.day_of_week,
                      time_of_day = EXCLUDED.time_of_day, updated_by = EXCLUDED.updated_by, updated_at = now()""",
                (day_of_week, time_str, updated_by or ""),
            )

    def create_backup_request(self, server_name, requested_by):
        """網站新增一筆手動備份請求，回傳請求 id；背景服務領取後執行。"""
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('backup_request')} (server_name, requested_by)
                    VALUES (%s, %s) RETURNING id""",
                (server_name, requested_by or ""),
            )
            return cur.fetchone()["id"]

    def claim_backup_requests(self, limit=5, stale_minutes=15):
        """背景服務領取待執行的請求（標為 running）。running 超過 stale_minutes 的視為服務中途中斷，標為失敗。"""
        with self._cursor() as cur:
            cur.execute(
                f"""UPDATE {self._t('backup_request')}
                    SET status = 'failed', finished_at = now(),
                        error_msg = '背景服務在執行途中中斷，請重新送出'
                    WHERE status = 'running' AND started_at < now() - make_interval(mins => %s)""",
                (stale_minutes,),
            )
            cur.execute(
                f"""UPDATE {self._t('backup_request')} AS b
                    SET status = 'running', started_at = now()
                    FROM (SELECT id FROM {self._t('backup_request')} WHERE status = 'pending'
                          ORDER BY id FOR UPDATE SKIP LOCKED LIMIT %s) AS due
                    WHERE b.id = due.id
                    RETURNING b.id, b.server_name, b.requested_by""",
                (limit,),
            )
            return sorted(cur.fetchall(), key=lambda r: r["id"])

    def finish_backup_request(self, request_id, success, error_msg=None):
        with self._cursor() as cur:
            cur.execute(
                f"""UPDATE {self._t('backup_request')}
                    SET status = %s, finished_at = now(), error_msg = %s WHERE id = %s""",
                ("success" if success else "failed", error_msg, request_id),
            )

    def list_backup_requests(self, limit=20):
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('backup_request')} ORDER BY id DESC LIMIT %s", (limit,))
            return self._rows(cur)

    # ---------------------------------------------------------------- 人員與權限、稽核
    # 角色與開通狀態存在 person（以工號為主鍵）；每次異動留不可變的版本紀錄（person_history）
    # 並寫稽核（audit_log）。這兩張表由資料庫觸發器擋下 UPDATE／DELETE／TRUNCATE。
    @staticmethod
    def _person_row(row):
        row = dict(row)
        row["roles"] = list(row["roles"] or [])
        for key in ("updated_at",):
            if isinstance(row.get(key), datetime):
                row[key] = timeutil.format_local(row[key])
        return row

    def get_person(self, account):
        """依工號取得人員（工號不分大小寫）；沒有回傳 None。"""
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('person')} WHERE lower(account) = lower(%s)", (account or "",))
            row = cur.fetchone()
            return self._person_row(row) if row else None

    def list_persons(self):
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('person')} ORDER BY account")
            return [self._person_row(r) for r in cur.fetchall()]

    def count_active_admins(self, exclude_account=None):
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT count(*) AS n FROM {self._t('person')}
                    WHERE active AND roles ? 'admin' AND lower(account) <> lower(%s)""",
                (exclude_account or "",),
            )
            return cur.fetchone()["n"]

    def save_person(self, account, display_name, email, roles, active, reason, changed_by, view_as=""):
        """新增或修改人員：鎖定該列 → 更新（版本 +1）→ 新增版本紀錄（完整快照、理由、操作者）→ 寫稽核，
        全部在同一個交易。回傳儲存後的人員。"""
        roles = sorted(set(roles or []))
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('person')} WHERE lower(account) = lower(%s) FOR UPDATE", (account,))
            old = cur.fetchone()
            if old is None:
                version, stored_account = 1, account
                cur.execute(
                    f"""INSERT INTO {self._t('person')}
                        (account, display_name, email, active, roles, version, updated_by)
                        VALUES (%s, %s, %s, %s, %s, 1, %s)""",
                    (account, display_name or "", email or "", bool(active), json.dumps(roles), changed_by),
                )
            else:
                version, stored_account = old["version"] + 1, old["account"]
                cur.execute(
                    f"""UPDATE {self._t('person')}
                        SET display_name = %s, email = %s, active = %s, roles = %s, version = %s,
                            updated_by = %s, updated_at = now()
                        WHERE account = %s""",
                    (display_name or "", email or "", bool(active), json.dumps(roles), version, changed_by, stored_account),
                )
            snapshot = {"account": stored_account, "display_name": display_name or "", "email": email or "",
                        "active": bool(active), "roles": roles, "version": version}
            cur.execute(
                f"""INSERT INTO {self._t('person_history')}
                    (account, version, snapshot, reason, changed_by, view_as)
                    VALUES (%s, %s, %s, %s, %s, %s)""",
                (stored_account, version, json.dumps(snapshot, ensure_ascii=False), reason, changed_by, view_as or ""),
            )
            before = None if old is None else {"roles": list(old["roles"]), "active": old["active"]}
            cur.execute(
                f"""INSERT INTO {self._t('audit_log')} (account, action, detail)
                    VALUES (%s, %s, %s)""",
                (changed_by, "person_create" if old is None else "person_update",
                 json.dumps({"target": stored_account, "version": version, "reason": reason,
                             "before": before, "after": {"roles": roles, "active": bool(active)}}, ensure_ascii=False)),
            )
        return self.get_person(stored_account)

    def list_person_history(self, account):
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT version, snapshot, reason, changed_by, view_as, changed_at
                    FROM {self._t('person_history')} WHERE lower(account) = lower(%s) ORDER BY version DESC""",
                (account,),
            )
            return self._rows(cur)

    def write_audit(self, account, action, result="success", source_ip="", detail=None):
        """寫一筆稽核紀錄（登入成功／失敗、未開通、登出…）。detail 是可 JSON 化的 dict，不要放密碼。"""
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {self._t('audit_log')} (account, action, result, source_ip, detail)
                    VALUES (%s, %s, %s, %s, %s)""",
                (account or "", action, result, source_ip or "",
                 json.dumps(detail, ensure_ascii=False) if detail is not None else None),
            )

    def list_audit(self, limit=100):
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('audit_log')} ORDER BY id DESC LIMIT %s", (limit,))
            return self._rows(cur)

    # ---------------------------------------------------------------- 憑證到期監控
    # 背景服務定期讀取憑證寫進 certificate_status；網站「憑證」頁讀取。手動登錄的（category=manual）由網站寫入。
    def record_certificate_check(self, server_name, category, target_name, endpoint, source,
                                 info=None, status="ok", error_msg=None):
        """記錄一次檢查結果（新增或更新）。info 是讀到的憑證（含 subject、not_before、not_after、fingerprint）；
        失敗時 info 為 None，保留上一次讀到的憑證資料，只更新狀態與原因。"""
        with self._cursor() as cur:
            if info is not None:
                cur.execute(
                    f"""INSERT INTO {self._t('certificate_status')}
                        (server_name, category, target_name, endpoint, source, subject, not_before, not_after,
                         fingerprint, check_status, error_msg, last_checked_at, last_ok_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ok', NULL, now(), now())
                        ON CONFLICT (server_name, category, target_name, endpoint) DO UPDATE SET
                          source = EXCLUDED.source, subject = EXCLUDED.subject, not_before = EXCLUDED.not_before,
                          not_after = EXCLUDED.not_after, fingerprint = EXCLUDED.fingerprint,
                          check_status = 'ok', error_msg = NULL, last_checked_at = now(), last_ok_at = now(),
                          updated_at = now()""",
                    (server_name, category, target_name, endpoint, source, info.subject, info.not_before,
                     info.not_after, info.fingerprint),
                )
            else:
                cur.execute(
                    f"""INSERT INTO {self._t('certificate_status')}
                        (server_name, category, target_name, endpoint, source, check_status, error_msg, last_checked_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                        ON CONFLICT (server_name, category, target_name, endpoint) DO UPDATE SET
                          source = EXCLUDED.source, check_status = EXCLUDED.check_status,
                          error_msg = EXCLUDED.error_msg, last_checked_at = now(), updated_at = now()""",
                    (server_name, category, target_name, endpoint, source, status, (error_msg or "")[:500]),
                )

    def delete_stale_certificates(self, keep):
        """刪除不再被設定或自動列舉到的對象（手動登錄的不受影響）。keep 是 (server, category, target, endpoint) 的集合。"""
        with self._cursor() as cur:
            cur.execute(f"SELECT id, server_name, category, target_name, endpoint FROM {self._t('certificate_status')} "
                        f"WHERE source <> 'manual'")
            stale = [r["id"] for r in cur.fetchall()
                     if (r["server_name"], r["category"], r["target_name"], r["endpoint"]) not in keep]
            if stale:
                cur.execute(f"DELETE FROM {self._t('certificate_status')} WHERE id = ANY(%s)", (stale,))
            return len(stale)

    def list_certificates(self):
        """依到期日排序（最快到期的在前，沒有到期日的排最後）。到期時間以台北時間字串回傳，另附 days_left。"""
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('certificate_status')} "
                        f"ORDER BY not_after NULLS LAST, server_name, category, target_name")
            rows = cur.fetchall()
        now = timeutil.now_utc()
        out = []
        for r in rows:
            row = self._row(r)
            row["days_left"] = (r["not_after"] - now).days if r["not_after"] else None
            if r["not_after"]:
                row["not_after_date"] = timeutil.to_local(r["not_after"]).strftime("%Y-%m-%d")
            out.append(row)
        return out

    def raw_certificates(self):
        """給背景服務判斷提醒用：保留 datetime 原值。"""
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('certificate_status')} WHERE not_after IS NOT NULL")
            return cur.fetchall()

    def save_manual_certificate(self, server_name, target_name, not_after, subject, fingerprint, note, updated_by,
                                cert_id=None, not_before=None):
        """手動登錄或修改一張憑證（category=manual）；有 cert_id 就是修改。回傳 id。"""
        with self._cursor() as cur:
            if cert_id is None:
                cur.execute(
                    f"""INSERT INTO {self._t('certificate_status')}
                        (server_name, category, target_name, endpoint, source, subject, not_before, not_after,
                         fingerprint, check_status, note, last_checked_at, last_ok_at, updated_by)
                        VALUES (%s, 'manual', %s, '', 'manual', %s, %s, %s, %s, 'ok', %s, now(), now(), %s)
                        RETURNING id""",
                    (server_name, target_name, subject, not_before, not_after, fingerprint, note or "", updated_by),
                )
                return cur.fetchone()["id"]
            cur.execute(
                f"""UPDATE {self._t('certificate_status')}
                    SET server_name = %s, target_name = %s, subject = %s, not_before = %s, not_after = %s,
                        fingerprint = %s, note = %s, updated_by = %s, updated_at = now(), last_checked_at = now()
                    WHERE id = %s AND category = 'manual' RETURNING id""",
                (server_name, target_name, subject, not_before, not_after, fingerprint, note or "", updated_by, cert_id),
            )
            row = cur.fetchone()
            return row["id"] if row else None

    def delete_manual_certificate(self, cert_id):
        with self._cursor() as cur:
            cur.execute(f"DELETE FROM {self._t('certificate_status')} WHERE id = %s AND category = 'manual'", (cert_id,))
            return cur.rowcount == 1

    # ---------------------------------------------------------------- 每日事件彙整
    def get_daily_event_summary(self, date_str, server_name=None):
        """某個台北日期的事件彙整。date_str 為 YYYY-MM-DD（台北時間）。"""
        day_start, day_end = timeutil.local_day_bounds(date_str)
        t = self._t("kepware_events")
        where = "WHERE timestamp >= %s AND timestamp < %s AND event IN ('Warning', 'Error')"
        params = [day_start, day_end]
        if server_name:
            where += " AND server_name = %s"
            params.append(server_name)

        severity_counts = {"Critical": 0, "Warning": 0, "Advisory": 0, "Unclassified": 0}

        def bucket(sev):
            return sev if sev in severity_counts else "Unclassified"

        with self._cursor() as cur:
            cur.execute(f"SELECT severity AS sev, count(*) AS cnt FROM {t} {where} GROUP BY severity", params)
            for r in cur.fetchall():
                severity_counts[bucket(r["sev"])] += r["cnt"]

            cur.execute(
                f"""SELECT channel, severity AS sev, count(*) AS cnt FROM {t} {where}
                    AND channel <> '' GROUP BY channel, severity ORDER BY cnt DESC""",
                params,
            )
            by_channel = {}
            for r in cur.fetchall():
                ch = r["channel"]
                entry = by_channel.setdefault(ch, {"channel": ch, "Critical": 0, "Warning": 0,
                                                   "Advisory": 0, "Unclassified": 0, "total": 0})
                entry[bucket(r["sev"])] += r["cnt"]
                entry["total"] += r["cnt"]
            top_channels = sorted(by_channel.values(), key=lambda x: x["total"], reverse=True)[:10]

            cur.execute(
                f"""SELECT channel, device, tag_address, count(*) AS cnt FROM {t} {where}
                    AND tag_address <> '' GROUP BY channel, device, tag_address
                    ORDER BY cnt DESC LIMIT 10""",
                params,
            )
            top_tags = [dict(r) for r in cur.fetchall()]

            avg_where = "WHERE timestamp >= %s AND timestamp < %s AND event IN ('Warning', 'Error')"
            avg_params = [day_start - timedelta(days=7), day_start]
            if server_name:
                avg_where += " AND server_name = %s"
                avg_params.append(server_name)
            cur.execute(f"SELECT count(*) AS cnt FROM {t} {avg_where}", avg_params)
            past_7d_total = cur.fetchone()["cnt"]

        return {
            "date": date_str,
            "severity_counts": severity_counts,
            "today_total": sum(severity_counts.values()),
            "avg_daily_7d": past_7d_total / 7.0 if past_7d_total > 0 else 0,
            "top_channels": top_channels,
            "top_tags": top_tags,
        }

    # ---------------------------------------------------------------- 清理
    def cleanup_old_records(self, days=90):
        """刪除超過保留天數的紀錄。待寄的信不刪；稽核與人員異動紀錄不在清理範圍。"""
        statements = [
            ("monitor_history", "timestamp", ""),
            ("alert_log", "timestamp", " AND send_status <> 'pending'"),
            ("webhook_log", "timestamp", ""),
            ("kepware_events", "timestamp", ""),
            ("kepware_transactions", "timestamp", ""),
            ("kepware_backups", "timestamp", ""),
        ]
        total = 0
        with self._cursor() as cur:
            for table, column, extra in statements:
                cur.execute(
                    f"DELETE FROM {self._t(table)} WHERE {column} < now() - make_interval(days => %s){extra}",
                    (days,),
                )
                total += cur.rowcount
        if total > 0:
            logging.info(f"清理舊紀錄: 刪除 {total} 筆 (超過 {days} 天)")
        return total
