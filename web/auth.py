"""登入與權限：AD／SSO／mock 驗證、每個請求重新計算權限、CSRF。

規則（部門標準與 platform-people-access）：
  * AD 帳密與 Windows SSO 都只證明「你是誰」；能不能用本系統由平台自己的名單（person 表）決定，
    名單裡沒有、或已停用的人一律 403。角色不從 AD 群組來。
  * Session 只存帳號，不存角色；角色每個請求從名單重算，改權限立即生效。
  * 拒絕一律回 403（401 會讓 IIS 跳出 Windows 帳密視窗）。
  * 所有會修改資料的 API 都要 CSRF 權杖。
  * AUTH_ADMIN_ACCOUNTS：第一位管理員、名單讀不到時的緊急入口。
"""
import logging
import re
import secrets
import ssl
import sys
from dataclasses import dataclass, field

import app_config

VIEWER, ADMIN = "viewer", "admin"
ALL_ROLES = (VIEWER, ADMIN)
ROLE_LABELS = {VIEWER: "檢視者", ADMIN: "系統管理員"}
SESSION_USER = "user"
SESSION_CSRF = "csrf"
SESSION_SSO_PAUSED = "sso_paused"


@dataclass
class Principal:
    account: str
    display_name: str
    email: str
    auth_type: str                 # sso / password / mock / off
    roles: frozenset = field(default_factory=frozenset)

    @property
    def is_admin(self):
        return ADMIN in self.roles

    def has_role(self, role):
        return self.is_admin or role in self.roles

    def sorted_roles(self):
        return [r for r in ALL_ROLES if r in self.roles]

    def public(self):
        """/api/auth/me 回傳這個；前端據以停用按鈕（後端仍會檢查）。"""
        roles = self.sorted_roles()
        return {"account": self.account, "display_name": self.display_name, "email": self.email,
                "auth_type": self.auth_type, "roles": roles, "role_labels": [ROLE_LABELS[r] for r in roles],
                "is_admin": self.is_admin}

    def as_user(self):
        """給既有頁面模板與記錄用的簡化物件（username 就是工號）。"""
        return {"username": self.account, "display_name": self.display_name or self.account,
                "role": ADMIN if self.is_admin else VIEWER, "roles": self.sorted_roles()}


def plain_account(raw):
    """去掉網域：DOMAIN\\A1001、a1001@corp.local → A1001。"""
    text = (raw or "").strip()
    if "\\" in text:
        text = text.rsplit("\\", 1)[1]
    if "@" in text:
        text = text.split("@", 1)[0]
    return text.strip()


def is_bootstrap_admin(account):
    return account.lower() in {a.lower() for a in app_config.AUTH_ADMIN_ACCOUNTS}


def build_principal(db, account, display_name="", email="", auth_type=""):
    """每個請求從名單重算權限。名單表讀不到時，只有 AUTH_ADMIN_ACCOUNTS 的帳號能進（緊急入口）。"""
    roles = set()
    try:
        person = db.get_person(account)
    except Exception as ex:
        logging.error(f"讀取人員名單失敗，只允許緊急管理員: {type(ex).__name__}")
        person = None
    if person and person["active"]:
        roles = {r for r in person["roles"] if r in ALL_ROLES}
        display_name = person["display_name"] or display_name
        email = person["email"] or email
    if is_bootstrap_admin(account):
        roles.add(ADMIN)
    return Principal(person["account"] if person else account, display_name, email, auth_type, frozenset(roles))


def new_csrf_token():
    return secrets.token_urlsafe(32)


def csrf_ok(session, token):
    expected = session.get(SESSION_CSRF)
    return bool(expected and token and secrets.compare_digest(str(expected), str(token)))


# ------------------------------------------------------------------ AD 帳密
def verify_ad(account, secret):
    """以 SIMPLE bind 驗證 AD 帳密。空密碼先擋（AD 可能把空密碼的 bind 當匿名成功）；不記錄密碼。"""
    if not account or not secret:
        return False
    from ldap3 import Connection, Server, Tls
    try:
        use_ssl = app_config.AD_SERVER.lower().startswith("ldaps://")
        tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=app_config.AD_CA_FILE) if (use_ssl and app_config.AD_CA_FILE) else None
        server = Server(app_config.AD_SERVER, use_ssl=use_ssl, tls=tls, connect_timeout=8)
        with Connection(server, user=f"{app_config.AD_DOMAIN}\\{account}", password=secret) as conn:
            return bool(conn.bound)
    except Exception as ex:
        # 例外訊息可能含伺服器位址等資訊，只記類型
        logging.warning(f"AD 驗證發生錯誤: {type(ex).__name__}")
        return False


# ------------------------------------------------------------------ Windows SSO
def parse_token_handle(header_value):
    """X-IIS-WindowsAuthToken 的值是權杖 Handle（十六進位數字），不是帳號。解析失敗回傳 None。"""
    try:
        handle = int((header_value or "").strip(), 16)
    except ValueError:
        return None
    return handle if handle > 0 else None


def windows_account(handle):
    """由權杖 Handle 取得帳號（只能在 Windows 上執行）；每次都會 CloseHandle，不然每次登入洩漏一個。"""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    advapi32, kernel32 = ctypes.windll.advapi32, ctypes.windll.kernel32
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(wintypes.HANDLE(handle), 1, None, 0, ctypes.byref(size))   # 1 = TokenUser
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(wintypes.HANDLE(handle), 1, buffer, size, ctypes.byref(size)):
            return None
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
        name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
        n, d, use = wintypes.DWORD(256), wintypes.DWORD(256), wintypes.DWORD(0)
        if not advapi32.LookupAccountSidW(None, sid, name, ctypes.byref(n), domain, ctypes.byref(d), ctypes.byref(use)):
            return None
        return name.value
    except Exception as ex:
        logging.warning(f"解析 Windows 權杖失敗: {type(ex).__name__}")
        return None
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(handle))


_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


def valid_account(account):
    return bool(_ACCOUNT_RE.match(account or ""))
