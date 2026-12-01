import os
import re
import hashlib
import logging
import threading
from datetime import timedelta

import requests

import app_config
import timeutil


class KepwareLogService:
    """
    Kepware API Gateway Event/Transaction Log 監控服務：
      - JWT 認證 + 自動重新登入
      - 定期 polling events 和 transactions
      - 去重（timestamp + hash）
      - CriticalKeywords / Critical severity → 立即派報
      - 其餘事件僅記錄，每日 23:50 彙整報告
      - 支援多台 Kepware（每台獨立 section: [KepwareLog.server_name]）
    """

    CHANNEL_DEVICE_RE = re.compile(r"^([A-Za-z0-9_\-]+)\.([A-Za-z0-9_\-]+)\s*\|")
    TAG_ADDRESS_RE = re.compile(r"Tag address\s*=\s*'([^']+)'")

    SEVERITY_LEVELS = ("Critical", "Warning", "Advisory", "Unclassified")

    DEFAULT_SEVERITY_CRITICAL = ["Device not responding"]
    DEFAULT_SEVERITY_WARNING = ["Timeout", "Add item failed"]
    DEFAULT_SEVERITY_ADVISORY = ["Failed to remove item"]

    def __init__(self, server_name, base_url, username, password,
                 db_service, mailer=None, webhook_service=None,
                 poll_interval=600, retention_days=90,
                 critical_keywords=None,
                 severity_critical=None, severity_warning=None,
                 severity_advisory=None,
                 mail_to=None, mail_cc=None, event_subject=None,
                 event_timezone="UTC",
                 adaptive_baseline_days=7, adaptive_multiplier=3.0, adaptive_min_threshold=3,
                 channel_alert_window=3600, channel_alert_threshold=5,
                 tag_error_consecutive=6, alert_cooldown=1800,
                 **_ignored):
        self.server_name = server_name
        self.db = db_service
        self.mailer = mailer          # MailOutbox：寄信佇列（先記錄、再寄送、失敗重試）
        self.webhook = webhook_service

        self.base_url = base_url.strip().rstrip("/")
        self.username = username
        self.password = password
        self.poll_interval = poll_interval
        self.retention_days = retention_days

        self.critical_keywords = critical_keywords or [
            "Runtime stopped", "License error", "Server shutdown"
        ]

        self.severity_critical = severity_critical or self.DEFAULT_SEVERITY_CRITICAL
        self.severity_warning = severity_warning or self.DEFAULT_SEVERITY_WARNING
        self.severity_advisory = severity_advisory or self.DEFAULT_SEVERITY_ADVISORY

        self.global_mail_to = mail_to or []
        self.global_mail_cc = mail_cc or []
        self.mail_subject = event_subject or "Kepware 事件監控通知"
        # Gateway 回傳的時間沒有時區標示時依此解讀（預設 UTC；有標示的依標示）
        self.event_tz = timeutil.tz_from_name(event_timezone)

        # 閾值告警（手冊 04 的 A14～A16）；冷卻沿用 [Monitor] alertResendInterval
        self.adaptive_baseline_days = adaptive_baseline_days
        self.adaptive_multiplier = adaptive_multiplier
        self.adaptive_min_threshold = adaptive_min_threshold
        self.channel_alert_window = channel_alert_window          # 秒
        self.channel_alert_threshold = channel_alert_threshold
        self.tag_error_consecutive = tag_error_consecutive
        self.alert_cooldown = alert_cooldown                      # 秒
        for name, value in (("AdaptiveBaselineDays", adaptive_baseline_days),
                            ("AdaptiveMultiplier", adaptive_multiplier),
                            ("ChannelAlertWindow", channel_alert_window),
                            ("ChannelAlertThreshold", channel_alert_threshold),
                            ("TagErrorConsecutive", tag_error_consecutive)):
            if value <= 0:
                raise ValueError(f"[KepwareLog.{server_name}] {name} 必須大於 0（目前為 {value}）")
        if adaptive_min_threshold < 0:
            raise ValueError(f"[KepwareLog.{server_name}] AdaptiveMinThreshold 不可小於 0")
        self._baseline = None                                     # {channel: 每小時平均}，記憶體快取
        self._baseline_time = None

        self._token = None
        self._headers = {}
        self._last_event_ts = None
        self._last_tx_ts = None
        self._session = requests.Session()

        self._summary_marker_dir = app_config.data_dir()
        self._summary_marker_path = (
            self._summary_marker_dir / f".daily_summary_sent_{self.server_name}"
        )
        self._daily_summary_sent = self._load_summary_marker()

        logging.info(f"KepwareLogService[{self.server_name}] 初始化: "
                     f"base_url={self.base_url}, poll={self.poll_interval}s")

    def _load_summary_marker(self):
        try:
            return self._summary_marker_path.read_text().strip()
        except FileNotFoundError:
            return None

    def _save_summary_marker(self, date_str):
        self._summary_marker_path.write_text(date_str)
        self._daily_summary_sent = date_str

    # ===========================================
    # JWT 認證
    # ===========================================

    def _login(self):
        try:
            resp = self._session.post(
                f"{self.base_url}/api/auth/login",
                json={"username": self.username, "password": self.password},
                timeout=15,
            )
            resp.raise_for_status()
            self._token = resp.json()["access_token"]
            self._headers = {"Authorization": f"Bearer {self._token}"}
            self._session.headers.update(self._headers)
            logging.info(f"KepwareLogService[{self.server_name}]: JWT 登入成功")
        except Exception as ex:
            logging.error(f"KepwareLogService[{self.server_name}]: JWT 登入失敗: {ex}")
            raise

    def _api_get(self, path):
        if not self._token:
            self._login()

        url = f"{self.base_url}{path}"
        resp = self._session.get(url, timeout=30)

        if resp.status_code == 401:
            logging.info(f"KepwareLogService[{self.server_name}]: Token 過期，重新登入")
            self._login()
            resp = self._session.get(url, timeout=30)

        resp.raise_for_status()
        return resp.json()

    def _api_post(self, path, params=None, timeout=60):
        if not self._token:
            self._login()

        url = f"{self.base_url}{path}"
        resp = self._session.post(url, params=params, timeout=timeout)

        if resp.status_code == 401:
            logging.info(f"KepwareLogService[{self.server_name}]: Token 過期，重新登入")
            self._login()
            resp = self._session.post(url, params=params, timeout=timeout)

        resp.raise_for_status()
        return resp.json()

    # ===========================================
    # Polling
    # ===========================================

    def poll(self):
        try:
            self._poll_events()
            self._poll_transactions()
            self._check_daily_summary()
        except Exception as ex:
            logging.error(f"KepwareLogService[{self.server_name}] polling 失敗: {ex}")

    def _poll_events(self):
        data = self._api_get("/api/monitor/events")
        events = data.get("data", [])

        new_count = 0
        for ev in events:
            raw_ts = ev.get("timestamp", "")
            source = ev.get("source", "")
            message = ev.get("message", "")
            event_type = ev.get("event", "")

            dedup_hash = self._make_hash(self.server_name, raw_ts, source, message)
            if self.db.kepware_event_exists(self.server_name, dedup_hash):
                continue
            ts = self._event_time(raw_ts)

            channel, device = self._parse_channel_device(message)
            tag_address = self._parse_tag_address(message)
            severity = self._classify_severity(message)

            is_alert, alert_type = self._evaluate_event(
                event_type, message, severity, event_time=ts
            )

            self.db.write_kepware_event(
                timestamp=ts, event=event_type, source=source,
                channel=channel, device=device, message=message,
                dedup_hash=dedup_hash, is_alert=is_alert, alert_type=alert_type,
                server_name=self.server_name, tag_address=tag_address,
                severity=severity,
            )
            new_count += 1
            self._check_tag_errors(event_type, severity, channel, device, ts)

        if new_count > 0:
            logging.info(f"KepwareLogService[{self.server_name}]: 寫入 {new_count} 筆新事件")
            self._check_rate_alerts()

    def _poll_transactions(self):
        data = self._api_get("/api/monitor/transactions")
        transactions = data.get("data", [])

        new_count = 0
        for tx in transactions:
            raw_ts = tx.get("timestamp", "")
            user = tx.get("user", "")
            action = tx.get("action", "")
            endpoint = tx.get("endpoint", "")
            source_ip = tx.get("source", "")
            response = tx.get("response", 0)

            dedup_hash = self._make_hash(self.server_name, raw_ts,
                                         f"{user}|{action}|{source_ip}", endpoint)
            if self.db.kepware_transaction_exists(self.server_name, dedup_hash):
                continue
            ts = self._event_time(raw_ts)

            is_alert = action == "DELETE"

            self.db.write_kepware_transaction(
                timestamp=ts, user=user, action=action,
                endpoint=endpoint, source_ip=source_ip,
                response=response, dedup_hash=dedup_hash, is_alert=is_alert,
                server_name=self.server_name,
            )
            new_count += 1

            if is_alert:
                self._send_transaction_alert(tx)

        if new_count > 0:
            logging.info(f"KepwareLogService[{self.server_name}]: 寫入 {new_count} 筆新交易紀錄")

    # ===========================================
    # 解析 & 去重
    # ===========================================

    @staticmethod
    def _make_hash(server_name, timestamp, source, message):
        raw = f"{server_name}|{timestamp}|{source}|{message}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _event_time(self, raw_ts):
        """Gateway 的時間字串 → 帶時區的時間點。有時區標示依標示，沒有依 EventTimeZone；
        空白或無法解析時用現在時間（並留下紀錄，方便發現格式變了）。"""
        ts = timeutil.parse_timestamp(raw_ts, self.event_tz)
        if ts is None:
            if raw_ts:
                logging.warning(f"KepwareLogService[{self.server_name}]: 無法解析事件時間「{raw_ts}」，改用現在時間")
            return timeutil.now_utc()
        return ts

    def _parse_channel_device(self, message):
        m = self.CHANNEL_DEVICE_RE.match(message)
        if m:
            return m.group(1), m.group(2)
        return "", ""

    def _parse_tag_address(self, message):
        m = self.TAG_ADDRESS_RE.search(message)
        return m.group(1) if m else ""

    # ===========================================
    # 事件分類
    # ===========================================

    def _classify_severity(self, message):
        msg_lower = message.lower()
        for kw in self.severity_critical:
            if kw.lower() in msg_lower:
                return "Critical"
        for kw in self.severity_warning:
            if kw.lower() in msg_lower:
                return "Warning"
        for kw in self.severity_advisory:
            if kw.lower() in msg_lower:
                return "Advisory"
        return "Unclassified"

    def _evaluate_event(self, event_type, message, severity, event_time=None):
        if event_type not in ("Warning", "Error"):
            return False, None

        when = timeutil.format_local(event_time or timeutil.now_utc())

        if severity == "Critical":
            self._send_critical_alert(event_type, message, when)
            return True, "critical_event"

        for kw in self.critical_keywords:
            if kw.lower() in message.lower():
                self._send_critical_alert(event_type, message, when)
                return True, "critical_keyword"

        return False, None

    # ===========================================
    # 閾值告警：自適應 Warning、Channel 異常累積、Tag 連續讀取失敗
    # ===========================================

    # 太舊的事件（例如第一次輪詢拿到的歷史資料）不觸發連續失敗告警
    _FRESH_SECONDS = 3600
    _BASELINE_REFRESH_SECONDS = 24 * 3600
    _ADAPTIVE_WINDOW_MINUTES = 60

    def _in_cooldown(self, alert_type, alert_key):
        """同一類告警對同一對象，冷卻時間內不重複派報（以派報紀錄為準，重啟後仍有效）。"""
        last = self.db.last_alert_time(self.server_name, alert_type, alert_key)
        if last is None:
            return False
        return (timeutil.now_utc() - last).total_seconds() < self.alert_cooldown

    def _check_tag_errors(self, event_type, severity, channel, device, event_time):
        """同一 Channel.Device 連續 N 筆 Warning／Error（Critical、Advisory 不計）就告警。"""
        if event_type not in ("Warning", "Error") or severity in ("Critical", "Advisory"):
            return
        if not channel or not device:
            return
        if (timeutil.now_utc() - event_time).total_seconds() > self._FRESH_SECONDS:
            return
        try:
            count = self.db.count_consecutive_tag_errors(self.server_name, channel, device)
            if count < self.tag_error_consecutive:
                return
            key = f"{channel}.{device}"
            if self._in_cooldown("kepware_tag_error", key):
                return
            subject = f"[Tag 異常] {self.mail_subject} - [{self.server_name}] {key} 連續讀取失敗"
            html_body = self._build_email_html(
                badge_color="#f59e0b", badge_bg="#fefce8",
                badge_text="TAG ERROR", title="Tag 連續讀取失敗",
                rows=[
                    ("Server", self.server_name),
                    ("Channel.Device", key),
                    ("連續失敗次數", f"{count}（門檻 {self.tag_error_consecutive}）"),
                    ("最近事件時間", timeutil.format_local(event_time)),
                ],
                footer="同一裝置連續出現讀取失敗事件，請確認該裝置與 Tag 位址設定。",
            )
            self._do_send_alert(subject, html_body, "kepware_tag_error",
                                f"{key} 連續 {count} 次", alert_key=key)
        except Exception as ex:
            logging.error(f"KepwareLogService[{self.server_name}] Tag 連續失敗檢查錯誤: {ex}")

    def _refresh_baseline(self):
        now = timeutil.now_utc()
        if (self._baseline is None or self._baseline_time is None or
                (now - self._baseline_time).total_seconds() >= self._BASELINE_REFRESH_SECONDS):
            self._baseline = self.db.warning_baseline(self.server_name, self.adaptive_baseline_days)
            self._baseline_time = now
        return self._baseline

    def _adaptive_threshold(self, channel):
        """閾值 ＝ max（基準線 × 倍數，最低門檻）；沒有歷史資料的 Channel 基準線為 0，用最低門檻。"""
        base = self._refresh_baseline().get(channel, 0.0)
        return max(base * self.adaptive_multiplier, self.adaptive_min_threshold)

    def _check_rate_alerts(self):
        """每次輪詢寫入新事件後檢查：自適應 Warning 閾值、Unclassified Channel 異常累積。"""
        now = timeutil.now_utc()
        try:
            recent = self.db.count_recent_events(
                self.server_name, now - timedelta(minutes=self._ADAPTIVE_WINDOW_MINUTES), ["Warning"])
            for channel, count in recent.items():
                threshold = self._adaptive_threshold(channel)
                if count > threshold and not self._in_cooldown("kepware_adaptive", channel):
                    self._send_adaptive_alert(channel, count, threshold)
        except Exception as ex:
            logging.error(f"KepwareLogService[{self.server_name}] 自適應閾值檢查錯誤: {ex}")

        try:
            counts = self.db.count_recent_events(
                self.server_name, now - timedelta(seconds=self.channel_alert_window), ["Unclassified"])
            for channel, count in counts.items():
                if count >= self.channel_alert_threshold and not self._in_cooldown("kepware_channel", channel):
                    self._send_channel_alert(channel, count)
        except Exception as ex:
            logging.error(f"KepwareLogService[{self.server_name}] Channel 異常累積檢查錯誤: {ex}")

    def _send_adaptive_alert(self, channel, count, threshold):
        base = self._refresh_baseline().get(channel, 0.0)
        subject = f"[警告] {self.mail_subject} - [{self.server_name}] Channel {channel} Warning 事件異常增加"
        html_body = self._build_email_html(
            badge_color="#f59e0b", badge_bg="#fefce8",
            badge_text="WARNING", title="Warning 事件異常增加",
            rows=[
                ("Server", self.server_name),
                ("Channel", channel),
                (f"最近 {self._ADAPTIVE_WINDOW_MINUTES} 分鐘", f"{count} 筆"),
                ("閾值", f"{threshold:.1f} 筆"
                         f"（過去 {self.adaptive_baseline_days} 天平均每小時 {base:.2f} 筆 × {self.adaptive_multiplier:g}，"
                         f"最低 {self.adaptive_min_threshold}）"),
            ],
            footer="此 Channel 的 Warning 事件明顯多於平常，請確認通訊狀況。",
        )
        self._do_send_alert(subject, html_body, "kepware_adaptive",
                            f"{channel} {count} 筆 > 閾值 {threshold:.1f}", alert_key=channel)

    def _send_channel_alert(self, channel, count):
        subject = f"[警告] {self.mail_subject} - [{self.server_name}] Channel {channel} 未分類事件累積"
        html_body = self._build_email_html(
            badge_color="#f59e0b", badge_bg="#fefce8",
            badge_text="CHANNEL", title="Channel 未分類事件累積",
            rows=[
                ("Server", self.server_name),
                ("Channel", channel),
                (f"最近 {self.channel_alert_window} 秒", f"{count} 筆未分類 Warning／Error 事件"),
                ("門檻", f"{self.channel_alert_threshold} 筆"),
            ],
            footer="此 Channel 短時間內累積多筆未分類事件，請確認是否為新型態的異常。",
        )
        self._do_send_alert(subject, html_body, "kepware_channel",
                            f"{channel} {count} 筆 ≥ 門檻 {self.channel_alert_threshold}", alert_key=channel)

    # ===========================================
    # 每日彙整報告（22:00 後首次 poll 觸發）
    # ===========================================

    def _check_daily_summary(self):
        now = timeutil.now_local()          # 日報以台北時間 22:00 為準
        if now.hour < 22:
            return
        today_str = now.strftime("%Y-%m-%d")
        if self._daily_summary_sent == today_str:
            return
        try:
            self._send_daily_summary(today_str)
            self._save_summary_marker(today_str)
        except Exception as ex:
            logging.error(f"KepwareLogService[{self.server_name}] "
                          f"每日彙整失敗: {ex}")

    # 每日彙整信件的深色主題色票（沿用另一專案 HVM 樣式語言，改為純 inline
    # style 寫法——企業 Outlook/webmail 環境常會整段砍掉 <head>/<style>，
    # 只有 inline style 屬性能保證版面不跑掉，這點與本檔案其他信件一致）
    _DAILY_BG = "#0f172a"
    _DAILY_CARD_BG = "#172033"
    _DAILY_BORDER = "#1e293b"
    _DAILY_TEXT = "#e2e8f0"
    _DAILY_MUTED = "#94a3b8"
    _DAILY_MUTED2 = "#64748b"
    _DAILY_MUTED3 = "#475569"
    _DAILY_FOOTER_TEXT = "#334155"

    def _daily_summary_header(self, accent, date_str):
        return f"""
  <div style="background:{self._DAILY_BG};border-bottom:2px solid {accent};padding:20px 24px;border-radius:8px 8px 0 0;">
    <table style="width:100%;border-collapse:collapse;">
      <tr>
        <td style="width:44px;">
          <div style="background:{self._DAILY_CARD_BG};border:1.5px solid {accent};border-radius:8px;
                      width:40px;height:40px;text-align:center;line-height:40px;
                      font-weight:800;font-size:12px;color:#e6edf7;">KEP</div>
        </td>
        <td style="padding-left:12px;">
          <div style="color:#e6edf7;font-size:15px;font-weight:700;">Kepware Monitor</div>
          <div style="color:{accent};font-size:10px;font-family:monospace;
                      letter-spacing:0.1em;text-transform:uppercase;">
            Daily Event Report · {self.server_name}</div>
        </td>
      </tr>
    </table>
    <div style="color:{self._DAILY_MUTED3};font-size:12px;font-family:monospace;margin-top:8px;">
      報告日期：{date_str}</div>
  </div>"""

    def _daily_summary_banner(self, accent, banner_bg, icon, headline, sub_desc):
        return f"""
    <table style="width:100%;border-collapse:collapse;background:{banner_bg};
                  border-left:4px solid {accent};border-radius:8px;margin-bottom:20px;">
      <tr>
        <td style="width:32px;padding:14px 0 14px 16px;font-size:20px;vertical-align:top;">{icon}</td>
        <td style="padding:14px 16px 14px 8px;">
          <div style="font-size:16px;font-weight:700;color:{self._DAILY_TEXT};margin-bottom:4px;">{headline}</div>
          <div style="font-size:13px;color:{self._DAILY_MUTED};line-height:1.6;">{sub_desc}</div>
        </td>
      </tr>
    </table>"""

    def _daily_summary_footer(self):
        return f"""
  <div style="text-align:center;color:{self._DAILY_FOOTER_TEXT};font-size:11px;
              font-family:monospace;margin-top:20px;padding-top:16px;
              border-top:1px solid {self._DAILY_BORDER};">
    Kepware Monitor · 自動產生，請勿直接回覆<br>
    此為每日自動彙整報告，詳細紀錄請至 Web UI 查詢</div>"""

    def _daily_summary_section_title(self, text):
        return (f'<div style="font-size:11px;font-weight:600;text-transform:uppercase;'
                f'letter-spacing:0.1em;color:{self._DAILY_MUTED2};margin:20px 0 8px;">{text}</div>')

    def _send_daily_summary(self, date_str):
        summary = self.db.get_daily_event_summary(date_str, self.server_name)
        today = summary["today_total"]

        subject = f"[日報] {self.mail_subject} - [{self.server_name}] {date_str}"

        if today == 0:
            accent = "#22c55e"
            html_body = f"""<html><body style="margin:0;padding:0;background:{self._DAILY_BG};
    font-family:'Microsoft JhengHei',Arial,sans-serif;">
<div style="max-width:640px;margin:0 auto;padding:24px 16px;">
{self._daily_summary_header(accent, date_str)}
  <div style="background:{self._DAILY_BG};padding:24px;border-radius:0 0 8px 8px;
              border:1px solid {self._DAILY_BORDER};border-top:none;">
{self._daily_summary_banner(accent, "rgba(34,197,94,0.08)", "🟢",
                            "今日無異常事件",
                            "系統運作正常，過去 24 小時內未偵測到任何 Warning / Critical 等級事件。")}
  </div>
{self._daily_summary_footer()}
</div>
</body></html>"""
            self._do_send_alert(subject, html_body, "kepware_daily_summary",
                                f"{date_str} total=0 (無異常)")
            logging.info(f"KepwareLogService[{self.server_name}] "
                         f"每日彙整已發送: {date_str}, 今日無異常")
            return

        sc = summary["severity_counts"]
        avg = summary["avg_daily_7d"]

        if avg > 0:
            pct = ((today - avg) / avg) * 100
            if pct > 0:
                trend = f"↑ {pct:.0f}%（7日均值 {avg:.0f}）"
            elif pct < 0:
                trend = f"↓ {abs(pct):.0f}%（7日均值 {avg:.0f}）"
            else:
                trend = f"— 持平（7日均值 {avg:.0f}）"
        else:
            trend = "無歷史資料"

        if sc.get("Critical", 0) > 0:
            accent, banner_bg, icon = "#ef4444", "rgba(239,68,68,0.08)", "🔴"
            headline = f"今日共 {today} 筆異常事件（含 Critical 等級）"
        elif sc.get("Warning", 0) > 0:
            accent, banner_bg, icon = "#f59e0b", "rgba(245,158,11,0.08)", "🟡"
            headline = f"今日共 {today} 筆異常事件"
        else:
            accent, banner_bg, icon = "#3b82f6", "rgba(59,130,246,0.08)", "🔵"
            headline = f"今日共 {today} 筆異常事件（Advisory / 一般記錄）"
        sub_desc = f"與過去 7 日均值相比：{trend}"

        sev_html = ""
        sev_colors = {"Critical": "#ef4444", "Warning": "#f59e0b",
                      "Advisory": "#3b82f6", "Unclassified": "#6b7280"}
        for sev in ("Critical", "Warning", "Advisory", "Unclassified"):
            cnt = sc.get(sev, 0)
            if cnt == 0:
                continue
            color = sev_colors[sev]
            sev_html += (
                f'<span style="display:inline-block;margin:2px 6px 2px 0;'
                f'padding:3px 10px;background:{color};color:#fff;'
                f'border-radius:999px;font-size:12px;font-weight:600;">'
                f'{sev} {cnt}</span>'
            )

        th_style = (f'background:{self._DAILY_CARD_BG};color:{self._DAILY_MUTED2};'
                    f'font-weight:600;font-size:11px;text-transform:uppercase;'
                    f'letter-spacing:0.06em;padding:8px 10px;')
        td_style = (f'padding:8px 10px;border-bottom:1px solid {self._DAILY_BORDER};'
                    f'color:{self._DAILY_TEXT};')

        ch_html = ""
        if summary["top_channels"]:
            ch_html = (
                '<table style="border-collapse:collapse;width:100%;font-size:13px;margin:8px 0 4px;">'
                f'<tr><th style="{th_style}text-align:left;">Channel</th>'
                f'<th style="{th_style}text-align:right;">Critical</th>'
                f'<th style="{th_style}text-align:right;">Warning</th>'
                f'<th style="{th_style}text-align:right;">Advisory</th>'
                f'<th style="{th_style}text-align:right;">Other</th>'
                f'<th style="{th_style}text-align:right;">Total</th></tr>'
            )
            for ch in summary["top_channels"]:
                ch_html += (
                    f'<tr><td style="{td_style}">{ch["channel"]}</td>'
                    f'<td style="{td_style}text-align:right;">{ch["Critical"]}</td>'
                    f'<td style="{td_style}text-align:right;">{ch["Warning"]}</td>'
                    f'<td style="{td_style}text-align:right;">{ch["Advisory"]}</td>'
                    f'<td style="{td_style}text-align:right;">{ch["Unclassified"]}</td>'
                    f'<td style="{td_style}text-align:right;font-weight:700;">'
                    f'{ch["total"]}</td></tr>'
                )
            ch_html += "</table>"
        else:
            ch_html = f'<p style="color:{self._DAILY_MUTED3};font-size:13px;margin:4px 0 16px;">無 Channel 異常</p>'

        tag_html = ""
        if summary["top_tags"]:
            tag_html = (
                '<table style="border-collapse:collapse;width:100%;font-size:13px;margin:8px 0 4px;">'
                f'<tr><th style="{th_style}text-align:left;">Channel.Device</th>'
                f'<th style="{th_style}text-align:left;">Tag Address</th>'
                f'<th style="{th_style}text-align:right;">次數</th></tr>'
            )
            for t in summary["top_tags"]:
                tag_html += (
                    f'<tr><td style="{td_style}">{t["channel"]}.{t["device"]}</td>'
                    f'<td style="{td_style}font-family:monospace;font-size:12px;color:{self._DAILY_MUTED};">'
                    f'{t["tag_address"]}</td>'
                    f'<td style="{td_style}text-align:right;">{t["cnt"]}</td></tr>'
                )
            tag_html += "</table>"
        else:
            tag_html = f'<p style="color:{self._DAILY_MUTED3};font-size:13px;margin:4px 0 16px;">無 Tag 讀取異常</p>'

        html_body = f"""<html><body style="margin:0;padding:0;background:{self._DAILY_BG};
    font-family:'Microsoft JhengHei',Arial,sans-serif;">
<div style="max-width:640px;margin:0 auto;padding:24px 16px;">
{self._daily_summary_header(accent, date_str)}
  <div style="background:{self._DAILY_BG};padding:24px;border-radius:0 0 8px 8px;
              border:1px solid {self._DAILY_BORDER};border-top:none;">
{self._daily_summary_banner(accent, banner_bg, icon, headline, sub_desc)}

    <div style="text-align:center;padding:16px;background:{self._DAILY_CARD_BG};
                border-radius:8px;border:1px solid {self._DAILY_BORDER};margin-bottom:8px;">
      <div style="font-size:11px;color:{self._DAILY_MUTED2};text-transform:uppercase;
                  letter-spacing:0.1em;margin-bottom:6px;">今日異常事件</div>
      <div style="font-size:40px;font-weight:800;font-family:monospace;color:{accent};">{today}</div>
      <div style="font-size:12px;color:{self._DAILY_MUTED3};margin-top:4px;">{trend}</div>
    </div>

{self._daily_summary_section_title("嚴重等級分佈")}
    <div>{sev_html}</div>

{self._daily_summary_section_title("Channel 異常排行")}
    {ch_html}

{self._daily_summary_section_title("Tag 讀取異常")}
    {tag_html}
  </div>
{self._daily_summary_footer()}
</div>
</body></html>"""

        self._do_send_alert(subject, html_body, "kepware_daily_summary",
                            f"{date_str} total={today}")
        logging.info(f"KepwareLogService[{self.server_name}] "
                     f"每日彙整已發送: {date_str}, 事件={today}")

    # ===========================================
    # 專案備份
    # ===========================================

    def trigger_backup(self, trigger_by="schedule"):
        """呼叫 Kepware API Gateway 執行專案備份"""
        import time as _time
        start = _time.time()

        try:
            resp = self._api_post("/api/backup/save", timeout=60)
            elapsed = int((_time.time() - start) * 1000)

            if resp.get("success"):
                file_name = resp.get("message", "")
                self.db.write_backup_record(
                    server_name=self.server_name,
                    status="success",
                    file_name=file_name,
                    trigger_by=trigger_by,
                    duration_ms=elapsed,
                )
                logging.info(f"KepwareLogService[{self.server_name}] "
                             f"備份成功: {file_name} ({elapsed}ms)")
                return {"status": "success", "file_name": file_name}

            error_msg = resp.get("message", "未知錯誤")
            self.db.write_backup_record(
                server_name=self.server_name,
                status="failed",
                error_msg=error_msg,
                trigger_by=trigger_by,
                duration_ms=elapsed,
            )
            logging.error(f"KepwareLogService[{self.server_name}] "
                          f"備份失敗: {error_msg}")
            return {"status": "failed", "error": error_msg}

        except Exception as ex:
            elapsed = int((_time.time() - start) * 1000)
            self.db.write_backup_record(
                server_name=self.server_name,
                status="failed",
                error_msg=str(ex),
                trigger_by=trigger_by,
                duration_ms=elapsed,
            )
            logging.error(f"KepwareLogService[{self.server_name}] "
                          f"備份失敗: {ex}")
            return {"status": "failed", "error": str(ex)}

    def check_weekly_backup(self, schedule):
        """由 monitor_manager 的 poll loop 呼叫，檢查是否到達排程時間"""
        now = timeutil.now_local()          # 排程備份以台北時間為準
        if now.weekday() != schedule.get("day_of_week", 6):
            return

        sched_time = schedule.get("time", "02:00")
        parts = sched_time.split(":")
        sched_hour, sched_min = int(parts[0]), int(parts[1])

        if now.hour < sched_hour or (now.hour == sched_hour and now.minute < sched_min):
            return

        marker_path = self._summary_marker_dir / f".backup_done_{self.server_name}"
        today_str = now.strftime("%Y-%m-%d")
        try:
            last = marker_path.read_text().strip()
            if last == today_str:
                return
        except FileNotFoundError:
            pass

        logging.info(f"KepwareLogService[{self.server_name}] 排程備份觸發")
        marker_path.write_text(today_str)
        self.trigger_backup(trigger_by="schedule")

    # ===========================================
    # 派報
    # ===========================================

    _SEVERITY_COLORS = {
        "Critical": ("#dc3545", "#fdf2f2"),
        "Warning":  ("#f59e0b", "#fefce8"),
        "Advisory": ("#3b82f6", "#eff6ff"),
    }

    @staticmethod
    def _build_email_html(badge_color, badge_bg, badge_text, title,
                          rows, message="", footer=""):
        rows_html = ""
        for label, value in rows:
            rows_html += (
                f'<tr><td style="padding:6px 12px;font-weight:bold;'
                f'white-space:nowrap;vertical-align:top;">{label}</td>'
                f'<td style="padding:6px 12px;">{value}</td></tr>'
            )
        msg_html = ""
        if message:
            msg_html = (
                f'<div style="margin:16px 0;padding:12px 16px;'
                f'background:#f8f9fa;border-left:4px solid {badge_color};'
                f'font-family:monospace;font-size:13px;word-break:break-all;">'
                f'{message}</div>'
            )
        return f"""<html><body style="font-family:Arial,sans-serif;color:#333;margin:0;padding:0;">
<div style="max-width:640px;margin:20px auto;">
  <div style="padding:12px 20px;background:{badge_bg};border-left:5px solid {badge_color};margin-bottom:16px;">
    <span style="display:inline-block;padding:2px 10px;background:{badge_color};color:#fff;
          border-radius:3px;font-size:12px;font-weight:bold;letter-spacing:1px;">{badge_text}</span>
    <span style="margin-left:10px;font-size:16px;font-weight:bold;color:{badge_color};">{title}</span>
  </div>
  <table style="border-collapse:collapse;width:100%;font-size:14px;">
    {rows_html}
  </table>
  {msg_html}
  <hr style="border:none;border-top:1px solid #e0e0e0;margin:16px 0;">
  <p style="font-size:13px;color:#666;">{footer}</p>
</div>
</body></html>"""

    def _send_critical_alert(self, event_type, message, timestamp):
        subject = f"[緊急] {self.mail_subject} - [{self.server_name}] 關鍵事件"
        color, bg = self._SEVERITY_COLORS["Critical"]
        html_body = self._build_email_html(
            badge_color=color, badge_bg=bg,
            badge_text="CRITICAL", title="關鍵事件告警",
            rows=[
                ("Server", self.server_name),
                ("時間", timestamp),
                ("事件等級", event_type),
            ],
            message=message,
            footer="此事件符合關鍵字即時告警條件，請立即確認設備狀態。",
        )
        self._do_send_alert(subject, html_body, "kepware_critical", message)

    def _display_time(self, raw_ts):
        """Gateway 時間字串 → 台北時間的顯示字串（信件用）。"""
        return timeutil.format_local(self._event_time(raw_ts))

    def _send_transaction_alert(self, tx):
        subject = f"[操作] {self.mail_subject} - [{self.server_name}] DELETE 操作通知"
        html_body = self._build_email_html(
            badge_color="#f59e0b", badge_bg="#fefce8",
            badge_text="DELETE", title="設定刪除操作通知",
            rows=[
                ("Server", self.server_name),
                ("時間", self._display_time(tx.get("timestamp", ""))),
                ("操作者", tx.get("user", "")),
                ("操作", "DELETE"),
                ("目標", f'<code>{tx.get("endpoint", "")}</code>'),
                ("來源 IP", tx.get("source", "")),
                ("回應碼", str(tx.get("response", ""))),
            ],
            footer="有人對 Kepware 執行了刪除操作，請確認是否為預期行為。",
        )
        self._do_send_alert(subject, html_body, "kepware_delete",
                            f"{tx.get('user')} DELETE {tx.get('endpoint')}")

    def _do_send_alert(self, subject, html_body, alert_type, diagnostic_msg, alert_key=""):
        """記錄並寄送（失敗會自動重試，結果記在派報紀錄）。回傳派報紀錄 id；沒有寄信佇列時回傳 None。"""
        logging.info(f"KepwareLogService[{self.server_name}] 派報: {subject}")
        if self.mailer is None:
            logging.error(f"KepwareLogService[{self.server_name}] 未設定寄信佇列，信件未寄出: {subject}")
            return None
        return self.mailer.enqueue(
            server_name=self.server_name,
            device_name="",
            alert_type=alert_type,
            alert_key=alert_key,
            diagnostic_level=alert_type,
            diagnostic_msg=diagnostic_msg,
            to=self.global_mail_to,
            cc=self.global_mail_cc,
            subject=subject,
            body_html=html_body,
        )
