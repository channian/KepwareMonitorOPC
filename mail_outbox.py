"""寄信佇列：先記錄、再寄送，失敗自動重試並記錄結果。

流程（設計見手冊 04 的 D14、A13）：
  1. enqueue()：把信（主旨、內文、收件人）寫進派報紀錄 alert_log，狀態 pending，並立刻嘗試寄出。
  2. 寄成功 → sent；失敗 → 記錄次數與原因，依間隔排下次重試；次數用盡 → failed，並以 ERROR 等級寫 log。
  3. process_pending()：由背景服務固定週期呼叫，領取到期的信重寄。重啟後仍會接續重試，不會遺失。

資料庫暫時連不上時：enqueue 退而直接寄一次（盡力而為）並記錄 ERROR，不讓監控流程中斷。
"""
import logging

# 重試間隔（分鐘）：第 1 次失敗後 1 分鐘重試，依序 5、15、30、60；共最多嘗試 6 次
DEFAULT_RETRY_MINUTES = (1, 5, 15, 30, 60)


def parse_retry_minutes(raw, default=DEFAULT_RETRY_MINUTES):
    """把設定值（例如 "1,5,15"）轉成分鐘清單；空白用預設，格式錯誤丟出 ValueError。"""
    text = (raw or "").strip()
    if not text:
        return tuple(default)
    values = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            minutes = float(part)
        except ValueError:
            raise ValueError(f"[Mail] RetryIntervalsMinutes 必須是用逗號分隔的數字：{raw}") from None
        if minutes <= 0:
            raise ValueError(f"[Mail] RetryIntervalsMinutes 必須大於 0：{raw}")
        values.append(minutes)
    return tuple(values) if values else tuple(default)


class MailOutbox:
    def __init__(self, db, email_service, retry_minutes=DEFAULT_RETRY_MINUTES, batch_size=20):
        self.db = db
        self.email_service = email_service
        self.retry_minutes = tuple(retry_minutes)
        self.batch_size = batch_size

    @property
    def max_attempts(self):
        """最多嘗試次數（首次＋重試）。"""
        return len(self.retry_minutes) + 1

    def enqueue(self, *, server_name, device_name, alert_type, subject, body_html,
                to, cc=None, alert_key="", diagnostic_level=None, diagnostic_msg=None,
                is_recovery=False):
        """記錄並寄送一封信，回傳派報紀錄 id；資料庫寫入失敗時回傳 None（已改為直接寄一次）。"""
        to = list(to or [])
        cc = list(cc or [])
        try:
            alert_id = self.db.enqueue_alert(
                server_name=server_name, device_name=device_name, alert_type=alert_type,
                alert_key=alert_key, diagnostic_level=diagnostic_level,
                diagnostic_msg=diagnostic_msg, recipients_to=to, recipients_cc=cc,
                subject=subject, body_html=body_html, is_recovery=is_recovery)
        except Exception as ex:
            logging.error(f"派報紀錄寫入失敗，改為直接寄送一次（失敗將不會重試）: {ex}")
            self._send_directly(to, cc, subject, body_html)
            return None
        try:
            self.process_pending()
        except Exception as ex:
            # 信已安全寫入佇列，之後的週期會再寄
            logging.warning(f"立即寄送未完成，稍後由佇列重試: {ex}")
        return alert_id

    def _send_directly(self, to, cc, subject, body_html):
        if not to:
            logging.error(f"沒有收件人，信件未寄出: {subject}")
            return False
        try:
            self.email_service.send_or_raise(to, subject, body_html, cc or None)
            return True
        except Exception as ex:
            logging.error(f"郵件直接寄送失敗: {ex}")
            return False

    def process_pending(self):
        """領取到期的信並寄送，回傳 {"sent": n, "retry": n, "failed": n}。"""
        result = {"sent": 0, "retry": 0, "failed": 0}
        for row in self.db.claim_pending_alerts(limit=self.batch_size):
            outcome = self._deliver(row)
            result[outcome] += 1
        return result

    def _deliver(self, row):
        alert_id = row["id"]
        to = row.get("recipients_to") or []
        cc = row.get("recipients_cc") or []
        subject = row.get("subject") or ""

        if not to:
            # 沒有收件人，重試也沒用：直接標為失敗
            self.db.mark_alert_failed(alert_id, "沒有收件人", retry_after_seconds=None)
            logging.error(f"派報 #{alert_id} 沒有收件人，無法寄出: {subject}")
            return "failed"

        try:
            self.email_service.send_or_raise(to, subject, row.get("body_html") or "", cc or None)
        except Exception as ex:
            return self._record_failure(row, ex)

        self.db.mark_alert_sent(alert_id)
        if row.get("attempt_count"):
            logging.info(f"派報 #{alert_id} 重試後寄送成功（第 {row['attempt_count'] + 1} 次）: {subject}")
        return "sent"

    def _record_failure(self, row, error):
        alert_id = row["id"]
        failures = (row.get("attempt_count") or 0) + 1       # 含這一次
        reason = f"{type(error).__name__}: {error}"
        if failures >= self.max_attempts:
            self.db.mark_alert_failed(alert_id, reason, retry_after_seconds=None)
            logging.error(f"派報 #{alert_id} 寄送失敗，已嘗試 {failures} 次，不再重試: "
                          f"{row.get('subject')}（{reason}）")
            return "failed"
        wait_minutes = self.retry_minutes[failures - 1]
        self.db.mark_alert_failed(alert_id, reason, retry_after_seconds=int(wait_minutes * 60))
        logging.warning(f"派報 #{alert_id} 寄送失敗（第 {failures}/{self.max_attempts} 次），"
                        f"{wait_minutes:g} 分鐘後重試: {reason}")
        return "retry"
