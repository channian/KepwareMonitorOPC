"""網站掛在子路徑下時（URL_PREFIX，例如 /kepware-monitor）網址大小寫的處理。

IIS 比對應用程式路徑不分大小寫，使用者打 /Kepware-Monitor/ 也會轉進 Python，但 Cookie 的 Path 與頁面連結
區分大小寫：不能回 404，也不能在錯誤的大小寫下直接提供頁面，所以導向標準寫法。
"""
import configparser

import pytest
from fastapi.testclient import TestClient

from web import api


@pytest.fixture
def client(monkeypatch):
    original = api._prefix
    monkeypatch.setattr(api, "db_service", api._UnavailableDatabase())
    monkeypatch.setattr(api, "config", configparser.ConfigParser())
    api.set_url_prefix("/kepware-monitor")
    with TestClient(api.app, follow_redirects=False) as c:
        yield c
    api.set_url_prefix(original)


def test_exact_case_is_served(client):
    assert client.get("/kepware-monitor/health").json() == {"status": "ok"}


@pytest.mark.parametrize("path,expected", [
    ("/Kepware-Monitor/health", "/kepware-monitor/health"),
    ("/KEPWARE-MONITOR/health", "/kepware-monitor/health"),
    ("/Kepware-Monitor", "/kepware-monitor"),
    ("/Kepware-Monitor/", "/kepware-monitor/"),
    ("/Kepware-Monitor/static/css/style.css", "/kepware-monitor/static/css/style.css"),
])
def test_wrong_case_redirects_to_the_canonical_path(client, path, expected):
    r = client.get(path)
    assert r.status_code == 308 and r.headers["location"] == expected


def test_redirect_keeps_the_query_string_and_encoded_characters(client):
    r = client.get("/Kepware-Monitor/api/history?start_date=2026-12-01&name=%E6%B0%B4%E5%A1%94")
    assert r.status_code == 308
    assert r.headers["location"] == "/kepware-monitor/api/history?start_date=2026-12-01&name=%E6%B0%B4%E5%A1%94"
    r = client.get("/Kepware-Monitor/a%20b")
    assert r.headers["location"] == "/kepware-monitor/a%20b"


def test_a_client_that_follows_redirects_reaches_health(client):
    r = client.get("/Kepware-Monitor/health", follow_redirects=True)
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/kepware-monitorx/health", "/Kepware-Monitorx/health", "/other/health", "/health", "/"])
def test_paths_outside_the_prefix_are_still_404(client, path):
    assert client.get(path).status_code == 404


def test_post_to_a_wrong_case_path_is_redirected_not_executed(client):
    r = client.post("/Kepware-Monitor/api/auth/login", json={"account": "x", "password": "y"})
    assert r.status_code == 308 and r.headers["location"] == "/kepware-monitor/api/auth/login"
