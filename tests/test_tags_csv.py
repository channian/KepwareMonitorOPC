"""點位清單 tags.csv：編碼（UTF-8、UTF-8 含 BOM、Excel 的 Big5）與讀不懂時的行為。"""
import logging
import os
from unittest.mock import MagicMock

import psycopg
import pytest

import app_config
import tags_csv
from monitor_manager import MonitorManager
from test_web_api import client, logged_in  # noqa: F401  共用的登入 fixture

TEXT = "Name,NodeId,Description,Type,Enable,Server\r\n水塔,ns=2;s=A.B.C,水位許功蓋,number,TRUE,kepware_a\r\n"


def manager(path, *servers):
    mm = MonitorManager.__new__(MonitorManager)
    mm.tags_csv, mm._csv_mtime, mm.devices = str(path), None, []
    mm.global_mail_to, mm.global_mail_cc = [], []
    mm.connections = {name: MagicMock() for name in servers or ("kepware_a",)}
    return mm


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp950"])
def test_三種編碼讀到的內容相同(tmp_path, encoding):
    path = tmp_path / "tags.csv"
    path.write_bytes(TEXT.encode(encoding))
    headers, rows = tags_csv.read(path)
    assert headers[0] == "Name"
    assert rows[0]["Name"] == "水塔" and rows[0]["Description"] == "水位許功蓋"
    mm = manager(path)
    mm.reload_csv_if_needed()
    assert [d.name for d in mm.devices] == ["水塔"]


def test_寫出的檔案含BOM_再讀回來相同(tmp_path):
    path = tmp_path / "tags.csv"
    rows = [{"Name": "水塔,一號", "NodeId": 'ns=2;s="A"'}]
    tags_csv.write(path, ["Name", "NodeId"], rows)
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert tags_csv.read(path) == (["Name", "NodeId"], rows)


def test_欄位不足_多出來的格子_空白列都不影響其他點位(tmp_path):
    path = tmp_path / "tags.csv"
    path.write_text("Name,NodeId,Server,MailTo,Enable\na,n1\n,,,,\nb,n2,kepware_a,,TRUE,多的\n", encoding="utf-8")
    mm = manager(path)
    mm.reload_csv_if_needed()
    assert [d.name for d in mm.devices] == ["a", "b"]


@pytest.mark.parametrize("data", [b"\xff\xff\xff", "名稱;點位\na;b\n".encode("utf-8")])
def test_讀不懂時保留原本的點位並記錄原因(tmp_path, caplog, data):
    path = tmp_path / "tags.csv"
    path.write_text(TEXT, encoding="utf-8", newline="")
    mm = manager(path)
    mm.reload_csv_if_needed()
    path.write_bytes(data)
    os.utime(path, (1, 1))
    with caplog.at_level(logging.ERROR):
        mm.reload_csv_if_needed()
    assert [d.name for d in mm.devices] == ["水塔"]
    assert "載入失敗，繼續使用原本的 1 個點位" in caplog.text


def test_重載時Server名稱對不上也會警告(tmp_path, caplog):
    path = tmp_path / "tags.csv"
    path.write_text(TEXT, encoding="utf-8", newline="")
    with caplog.at_level(logging.WARNING):
        manager(path, "k1", "k2").reload_csv_if_needed()
    assert "未匹配的 Server 名稱" in caplog.text


def test_資料表比程式舊時說明要執行migration(tmp_path, caplog):
    mm = manager(tmp_path / "x.csv")
    mm.db = MagicMock()
    mm.db.replace_device_status.side_effect = psycopg.errors.UndefinedColumn('column "group_name" does not exist')
    with caplog.at_level(logging.ERROR):
        assert mm.publish_status() is False
    assert "db_migrate.py" in caplog.text


def test_網頁讀取與儲存(logged_in, tmp_path, monkeypatch):  # noqa: F811
    path = tmp_path / "tags.csv"
    monkeypatch.setattr(app_config, "tags_file", lambda config=None: path)
    path.write_bytes(TEXT.encode("cp950"))
    body = logged_in.get("/api/tags").json()
    assert body["rows"][0]["Name"] == "水塔"
    assert logged_in.post("/api/tags", json=body).json()["ok"]
    assert tags_csv.read(path)[1] == body["rows"]
    path.write_bytes(b"\xff\xff\xff")
    r = logged_in.get("/api/tags")
    assert r.status_code == 422 and "CSV UTF-8" in r.json()["error"]
