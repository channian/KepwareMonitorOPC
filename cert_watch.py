"""憑證到期監控。

監控四類憑證（手冊 04 的 D18）：
  server   Kepware 本身的 OPC UA 伺服器憑證：向 OPC UA 端點要端點清單（GetEndpoints），回傳內容就帶憑證，
           不需要登入、不需要信任憑證、也不建立 Session。
  channel  每個 OPC UA Channel 連到的遠端 OPC UA 伺服器憑證：同上；端點位址來自設定檔的 Targets，
           或用 Kepware Configuration API（唯讀帳號）自動列舉。
  https    HTTPS 憑證（Configuration API、API Gateway…）：TLS 握手後取憑證，不需要帳密。
  manual   協定讀不到的憑證（例如 Trusted Client）：管理員在網頁手動登錄到期日或上傳憑證檔。

提醒：剩餘天數跨過門檻（預設 30、14、7 天）各寄一次，已過期每天寄一次；同一張憑證換新後（指紋改變）重新計算。
"""
import asyncio
import configparser
import hashlib
import logging
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import requests
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

import timeutil
from kepware_gateway import gateway_servers

DEFAULT_WARN_DAYS = (30, 14, 7)
READ_TIMEOUT = 10
ALERT_TYPE = "kepware_cert"


class CertError(Exception):
    """讀取憑證失敗；status 是 certificate_status.check_status 的值。"""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class CertInfo:
    subject: str
    not_before: datetime
    not_after: datetime
    fingerprint: str


# ------------------------------------------------------------------ 憑證解析與判斷
def parse_certificate(data):
    """解析 DER 或 PEM 格式的憑證；格式不對丟出 ValueError。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    try:
        cert = x509.load_pem_x509_certificate(data) if b"-----BEGIN" in data else x509.load_der_x509_certificate(data)
    except Exception:
        raise ValueError("無法解析憑證：請確認是 .cer、.crt、.der 或 .pem 格式的憑證檔（不是私鑰）") from None
    return info_from_certificate(cert)


def info_from_certificate(cert):
    return CertInfo(
        subject=cert.subject.rfc4514_string() or "(無主體)",
        not_before=cert.not_valid_before_utc,
        not_after=cert.not_valid_after_utc,
        fingerprint=hashlib.sha256(cert.public_bytes(Encoding.DER)).hexdigest(),
    )


def parse_warn_days(raw, default=DEFAULT_WARN_DAYS):
    """"30,14,7" → (30, 14, 7)（由大到小）；空白用預設；格式不對丟出 ValueError。"""
    text = (raw or "").strip()
    if not text:
        return tuple(default)
    values = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0:
            raise ValueError(f"[CertWatch] WarnDays 必須是用逗號分隔的正整數：{raw}")
        values.add(int(part))
    return tuple(sorted(values, reverse=True)) if values else tuple(default)


def days_left(not_after, now=None):
    """剩餘整天數（到期時間減現在，無條件捨去）；已過期為負數。"""
    return (not_after - (now or timeutil.now_utc())).days


def alert_bucket(left, warn_days):
    """目前落在哪個提醒門檻：回傳 warn_days 裡「已跨過的最小門檻」，已過期回傳 0，還沒到任何門檻回傳 None。"""
    if left < 0:
        return 0
    crossed = [d for d in warn_days if left <= d]
    return min(crossed) if crossed else None


def status_level(left, warn_days):
    """畫面顏色分級：expired／critical（最小門檻內）／warning（其他門檻內）／ok／unknown。"""
    if left is None:
        return "unknown"
    if left < 0:
        return "expired"
    bucket = alert_bucket(left, warn_days)
    if bucket is None:
        return "ok"
    return "critical" if bucket == min(warn_days) else "warning"


# ------------------------------------------------------------------ 讀取憑證
async def read_opc_certificate(url, timeout=READ_TIMEOUT):
    """向 OPC UA 端點要端點清單，取出伺服器憑證。多張不同憑證時採最早到期的（保守）。"""
    from asyncua import Client
    client = Client(url, timeout=timeout)
    try:
        endpoints = await asyncio.wait_for(client.connect_and_get_server_endpoints(), timeout=timeout + 5)
    except asyncio.TimeoutError:
        raise CertError("unreachable", "連線逾時") from None
    except Exception as ex:
        raise CertError("unreachable", f"無法取得端點清單：{type(ex).__name__}") from None
    certs = {}
    for ep in endpoints:
        if ep.ServerCertificate:
            try:
                info = info_from_certificate(x509.load_der_x509_certificate(ep.ServerCertificate))
            except Exception:
                continue
            certs[info.fingerprint] = info
    if not certs:
        raise CertError("no_certificate", "端點清單沒有伺服器憑證（只有 None 安全性的端點時會這樣）")
    return min(certs.values(), key=lambda c: c.not_after)


def _read_https_sync(url, timeout):
    parsed = urlparse(url)
    host, port = parsed.hostname, parsed.port or 443
    if not host:
        raise CertError("error", "網址格式不正確")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE                      # 只讀憑證內容，不驗證（自簽憑證也要能讀）
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock, ctx.wrap_socket(sock) as tls:
            der = tls.getpeercert(binary_form=True)
    except (socket.timeout, TimeoutError):
        raise CertError("unreachable", "連線逾時") from None
    except Exception as ex:
        raise CertError("unreachable", f"無法連線：{type(ex).__name__}") from None
    if not der:
        raise CertError("no_certificate", "對方沒有提供憑證")
    return info_from_certificate(x509.load_der_x509_certificate(der))


async def read_https_certificate(url, timeout=READ_TIMEOUT):
    return await asyncio.to_thread(_read_https_sync, url, timeout)


async def read_certificate(url, timeout=READ_TIMEOUT):
    scheme = urlparse(url).scheme.lower()
    if scheme == "opc.tcp":
        return await read_opc_certificate(url, timeout)
    if scheme == "https":
        return await read_https_certificate(url, timeout)
    raise CertError("error", f"不支援的網址（只支援 opc.tcp:// 與 https://）：{url}")


# ------------------------------------------------------------------ Config API 自動列舉 OPC UA Channel 端點
def scan_opc_urls(obj, path=""):
    """遞迴找出 JSON 裡所有以 opc.tcp:// 開頭的字串，回傳 [(屬性路徑, 網址)]。
    不依賴特定屬性名稱（Kepware 各驅動的屬性名稱不同），所以通用。"""
    found = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            found += scan_opc_urls(value, f"{path}.{key}" if path else str(key))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            found += scan_opc_urls(value, f"{path}[{i}]")
    elif isinstance(obj, str) and obj.strip().lower().startswith("opc.tcp://"):
        found.append((path, obj.strip()))
    return found


def normalize_url(url):
    """比對用：協定與主機名稱不分大小寫、去掉結尾斜線（路徑與埠號維持原樣）。"""
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    netloc = f"{host}:{p.port}" if p.port else host
    return f"{p.scheme.lower()}://{netloc}{p.path.rstrip('/')}"


def _config_api_get(base_url, path, auth, verify, timeout):
    try:
        resp = requests.get(base_url.rstrip("/") + path, auth=auth, verify=verify, timeout=timeout)
    except requests.RequestException as ex:
        raise CertError("unreachable", f"Config API 連線失敗：{type(ex).__name__}") from None
    if resp.status_code in (401, 403):
        raise CertError("error", "Config API 帳號或密碼錯誤，或帳號沒有讀取權限")
    if resp.status_code >= 400:
        raise CertError("error", f"Config API 回應 HTTP {resp.status_code}（{path}）")
    try:
        return resp.json()
    except ValueError:
        raise CertError("error", f"Config API 回應不是 JSON（{path}）") from None


def discover_channel_endpoints(base_url, username, password, verify_ssl=False, timeout=20):
    """用 Configuration API（唯讀）列出每個 Channel 與 Device 裡的 OPC UA 端點位址。
    回傳 [(顯示名稱, 網址)]，網址重複的只留一筆（名稱合併）。"""
    auth = (username, password)
    channels = _config_api_get(base_url, "/config/v1/project/channels", auth, verify_ssl, timeout)
    if isinstance(channels, dict):
        channels = [channels]
    by_url, display = {}, {}
    for channel in channels or []:
        ch_name = channel.get("common.ALLTYPES_NAME") or ""
        if not ch_name:
            continue
        for _path, url in scan_opc_urls(channel):
            by_url.setdefault(normalize_url(url), []).append(ch_name)
            display.setdefault(normalize_url(url), url)
        devices = _config_api_get(base_url, f"/config/v1/project/channels/{quote(ch_name, safe='')}/devices",
                                  auth, verify_ssl, timeout)
        for device in devices or []:
            dev_name = device.get("common.ALLTYPES_NAME") or ""
            for _path, url in scan_opc_urls(device):
                by_url.setdefault(normalize_url(url), []).append(f"{ch_name}.{dev_name}" if dev_name else ch_name)
                display.setdefault(normalize_url(url), url)
    return [(", ".join(dict.fromkeys(names)), display[key]) for key, names in sorted(by_url.items())]


# ------------------------------------------------------------------ 設定解析
def parse_targets(raw):
    """"名稱|網址, 名稱2|網址2" → [(名稱, 網址)]；沒有名稱的用網址當名稱。"""
    targets = []
    for entry in (raw or "").replace("\n", ",").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, url = entry.split("|", 1) if "|" in entry else (entry, entry)
        targets.append((name.strip(), url.strip()))
    return targets


def category_for(url):
    return "https" if urlparse(url).scheme.lower() == "https" else "channel"


def build_config_targets(config):
    """從 settings.ini 列出固定要檢查的對象：[(server, category, 名稱, 網址, source)]，以及要做自動列舉的設定。"""
    targets, discovery = [], []
    opc_servers = {}
    raw = config.get("OPC", "Servers", fallback="").strip()
    if raw:
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            name, url = entry.split("|", 1) if "|" in entry else (entry, entry)
            opc_servers[name.strip()] = url.strip()
    else:
        url = config.get("OPC", "ServerUrl", fallback="").strip()
        if url:
            opc_servers["default"] = url
    for name, url in opc_servers.items():
        targets.append((name, "server", "OPC UA 伺服器", url, "config"))

    for gw in gateway_servers(config):
        if urlparse(gw["base_url"]).scheme.lower() == "https":
            targets.append((gw["server_name"], "https", "API Gateway", gw["base_url"], "config"))

    for section in [s for s in config.sections() if s.startswith("CertWatch.")]:
        server = section.split(".", 1)[1]
        for name, url in parse_targets(config.get(section, "Targets", fallback="")):
            targets.append((server, category_for(url), name, url, "config"))
        api_url = config.get(section, "ConfigApiUrl", fallback="").strip()
        if api_url:
            targets.append((server, "https", "Configuration API", api_url, "config"))
            user = config.get(section, "ConfigApiUsername", fallback="").strip()
            if user:
                discovery.append({
                    "server": server, "url": api_url, "username": user,
                    "password": config.get(section, "ConfigApiPassword", fallback=""),
                    "verify_ssl": config.getboolean(section, "ConfigApiVerifySsl", fallback=False),
                })
    return targets, discovery


# ------------------------------------------------------------------ 監控主體
class CertWatcher:
    def __init__(self, db, mailer, config, mail_to=None, mail_cc=None):
        self.db = db
        self.mailer = mailer
        self.config = config
        self.mail_to = mail_to or []
        self.mail_cc = mail_cc or []
        section = "CertWatch"
        self.enabled = config.getboolean(section, "Enable", fallback=True)
        self.interval_seconds = max(60, config.getint(section, "IntervalMinutes", fallback=60) * 60)
        self.warn_days = parse_warn_days(config.get(section, "WarnDays", fallback=""))
        self.subject = config.get(section, "Subject", fallback="Kepware 憑證到期通知")

    # --- 一輪檢查 ---
    async def run_once(self):
        """檢查所有對象、寫入資料庫、必要時寄提醒。回傳 {"checked", "failed", "alerts", "removed"}。"""
        targets, discovery = build_config_targets(self.config)
        keep = set()
        for item in discovery:                                # 自動列舉
            try:
                found = await asyncio.to_thread(discover_channel_endpoints, item["url"], item["username"],
                                                item["password"], item["verify_ssl"])
            except CertError as err:
                logging.warning(f"憑證監控[{item['server']}]：Channel 自動列舉失敗：{err.message}")
                self.db.record_certificate_check(item["server"], "https", "Configuration API", item["url"],
                                                 "config", None, err.status, f"Channel 自動列舉失敗：{err.message}")
                continue
            for name, url in found:
                targets.append((item["server"], category_for(url), name, url, "discovered"))
        # 同一台、同一網址的重複對象合併（設定檔優先於自動列舉）
        unique = {}
        for server, category, name, url, source in targets:
            unique.setdefault((server, category, name, url), source)
        failed = 0
        sem = asyncio.Semaphore(5)

        async def check(key, source):
            server, category, name, url = key
            async with sem:
                try:
                    info, status, error = await read_certificate(url), "ok", None
                except CertError as err:
                    info, status, error = None, err.status, err.message
                except Exception as ex:
                    info, status, error = None, "error", f"{type(ex).__name__}"
            await asyncio.to_thread(self.db.record_certificate_check, server, category, name, url, source,
                                    info, status, error)
            return status

        results = await asyncio.gather(*(check(k, s) for k, s in unique.items()))
        failed = sum(1 for r in results if r != "ok")
        removed = await asyncio.to_thread(self.db.delete_stale_certificates, set(unique))
        alerts = await asyncio.to_thread(self.evaluate_alerts)
        logging.info(f"憑證監控：檢查 {len(unique)} 個對象，無法讀取 {failed} 個，寄出提醒 {alerts} 封")
        return {"checked": len(unique), "failed": failed, "alerts": alerts, "removed": removed}

    # --- 提醒 ---
    def evaluate_alerts(self, now=None):
        """依剩餘天數寄提醒（含手動登錄的）；回傳這次新排入佇列的封數。"""
        now = now or timeutil.now_utc()
        sent = 0
        for row in self.db.raw_certificates():
            left = days_left(row["not_after"], now)
            bucket = alert_bucket(left, self.warn_days)
            if bucket is None:
                continue
            fingerprint = (row["fingerprint"] or "nofp")[:12]
            if bucket == 0:                                    # 已過期：每天提醒一次
                key = f"{row['category']}|{row['target_name']}|{fingerprint}|expired|{timeutil.to_local(now):%Y-%m-%d}"
            else:
                key = f"{row['category']}|{row['target_name']}|{fingerprint}|{bucket}"
            key = key[:200]
            if self.db.last_alert_time(row["server_name"], ALERT_TYPE, key) is not None:
                continue
            self._send_alert(row, left, bucket, key)
            sent += 1
        return sent

    CATEGORY_LABELS = {"server": "Kepware OPC UA 伺服器", "channel": "Channel 的 OPC UA 服務",
                       "https": "HTTPS", "manual": "手動登錄"}

    def _send_alert(self, row, left, bucket, key):
        from kepware_log_service import KepwareLogService
        expired = left < 0
        category = self.CATEGORY_LABELS.get(row["category"], row["category"])
        when = timeutil.to_local(row["not_after"]).strftime("%Y-%m-%d %H:%M")
        if expired:
            headline, color, bg, badge = f"憑證已於 {-left} 天前過期", "#dc3545", "#fdf2f2", "EXPIRED"
        else:
            headline, color, bg, badge = f"憑證將在 {left} 天後到期", ("#dc3545" if bucket == min(self.warn_days) else "#f59e0b"), \
                ("#fdf2f2" if bucket == min(self.warn_days) else "#fefce8"), "EXPIRING"
        subject = f"[憑證] {self.subject} - [{row['server_name']}] {row['target_name']} {headline.replace('憑證', '', 1)}"
        rows = [("Server", row["server_name"]), ("類別", category), ("對象", row["target_name"])]
        if row["endpoint"]:
            rows.append(("位址", row["endpoint"]))
        rows += [("憑證主體", row["subject"] or "-"), ("到期時間（台北）", when),
                 ("剩餘天數", "已過期" if expired else f"{left} 天")]
        if row["note"]:
            rows.append(("備註", row["note"]))
        html_body = KepwareLogService._build_email_html(
            badge_color=color, badge_bg=bg, badge_text=badge, title=headline, rows=rows,
            footer="請在到期前到 Kepware 的 OPC UA Configuration Manager 重新簽發或更換憑證；"
                   "憑證不會自動續期，過期後相關的 OPC UA 連線會立刻失敗。")
        if self.mailer is None:
            logging.error(f"憑證監控：未設定寄信佇列，提醒未寄出：{subject}")
            return
        self.mailer.enqueue(
            server_name=row["server_name"], device_name=row["target_name"], alert_type=ALERT_TYPE, alert_key=key,
            diagnostic_level=f"cert_{row['category']}", diagnostic_msg=f"{row['target_name']} {headline}（{when}）",
            to=self.mail_to, cc=self.mail_cc, subject=subject, body_html=html_body)


# ------------------------------------------------------------------ 指令列：只檢查、不寫資料庫、不寄信
async def _dry_run(config):
    targets, discovery = build_config_targets(config)
    for item in discovery:
        print(f"[自動列舉] {item['server']}：{item['url']}")
        try:
            found = await asyncio.to_thread(discover_channel_endpoints, item["url"], item["username"],
                                            item["password"], item["verify_ssl"])
        except CertError as err:
            print(f"    失敗：{err.message}")
            continue
        print(f"    找到 {len(found)} 個 OPC UA 端點")
        for name, url in found:
            print(f"      {name}  →  {url}")
            targets.append((item["server"], category_for(url), name, url, "discovered"))
    print()
    print(f"{'Server':<14}{'類別':<9}{'對象':<28}{'到期日（台北）':<18}{'剩餘':>6}  狀態")
    seen = set()
    for server, category, name, url, _source in targets:
        if (server, category, name, url) in seen:
            continue
        seen.add((server, category, name, url))
        try:
            info = await read_certificate(url)
            left = days_left(info.not_after)
            print(f"{server:<14}{category:<9}{name[:26]:<28}{timeutil.to_local(info.not_after):%Y-%m-%d %H:%M}   {left:>5}  OK")
        except CertError as err:
            print(f"{server:<14}{category:<9}{name[:26]:<28}{'-':<18}{'-':>6}  {err.status}：{err.message}")


if __name__ == "__main__":
    import argparse
    import app_config
    parser = argparse.ArgumentParser(description="憑證到期檢查（只檢查並印出結果，不寫資料庫、不寄信）；"
                                                 "用來確認設定、Config API 自動列舉與網路是否正確")
    parser.parse_args()
    cp = configparser.ConfigParser()
    with open(app_config.settings_file(), "r", encoding="utf-8-sig") as f:
        cp.read_file(f)
    asyncio.run(_dry_run(cp))
