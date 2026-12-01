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
