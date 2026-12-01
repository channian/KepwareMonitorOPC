"""Kepware API Gateway：連線客戶端與設定解析（網站與背景服務共用）。"""
import logging

import requests


class GatewayClient:
    """以 JWT 登入並呼叫某一台 Kepware API Gateway（token 過期自動重新登入一次）。"""

    def __init__(self, server_name, base_url, username, password):
        self.server_name = server_name
        self.base_url = base_url.strip().rstrip("/")
        self.username = username
        self.password = password
        self._token = None
        self._headers = {}
        self._session = requests.Session()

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


def gateway_servers(config):
    """settings.ini 中已啟用的 Kepware API Gateway：[{section, server_name, base_url, username, password}]。

    支援單台（[KepwareLog] + ServerName）與多台（[KepwareLog.<名稱>]）；缺少 ApiBaseUrl 的會略過。
    """
    servers = []
    for section in [s for s in config.sections() if s.startswith("KepwareLog")]:
        if not config.getboolean(section, "Enable", fallback=False):
            continue
        base_url = config.get(section, "ApiBaseUrl", fallback="").strip()
        if not base_url:
            logging.warning(f"[{section}] 設定不完整（缺少 ApiBaseUrl），已跳過")
            continue
        if "." in section:
            server_name = section.split(".", 1)[1]
        else:
            server_name = config.get(section, "ServerName", fallback="KepwareAPI").strip()
        servers.append({
            "section": section, "server_name": server_name, "base_url": base_url,
            "username": config.get(section, "Username", fallback=""),
            "password": config.get(section, "Password", fallback=""),
        })
    return servers
