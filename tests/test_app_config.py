"""app_config：環境變數優先、沒設定時維持原本的開發機預設位置。"""
import configparser
import importlib
import os
import sys
from pathlib import Path

import pytest

ENV_NAMES = ["APP_CONFIG_FILE", "APP_LOG_DIR", "APP_DATA_DIR", "APP_TEMP_DIR", "APP_UPLOAD_DIR",
             "APP_VERSION", "APP_ENV", "URL_PREFIX", "MONITOR_SETTINGS_FILE", "MONITOR_TAGS_FILE"]
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _restore_app_config_module():
    """這個檔案會反覆重新載入 app_config；測完還原原本的模組物件，
    否則其他已經 import app_config 的模組（例如 web.api）會和測試拿到不同的模組實例。"""
    original = sys.modules.get("app_config")
    yield
    if original is not None:
        sys.modules["app_config"] = original


@pytest.fixture
def load(monkeypatch, tmp_path):
    """乾淨環境下重新載入 app_config；工作目錄換成暫存資料夾，才看得出相對路徑。"""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    # 專案根目錄若有開發者自己的 .env，不能影響測試
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)

    def _load():
        sys.modules.pop("app_config", None)
        return importlib.import_module("app_config")
    return _load


def ini(text=""):
    cp = configparser.ConfigParser()
    cp.read_string(text)
    return cp


def test_沒設定環境變數時維持原本的開發機預設位置(load, tmp_path):
    m = load()
    assert m.settings_file() == Path("Config/settings.ini")
    assert m.tags_file() == Path("Config/tags.csv")
    assert m.log_dir() == Path("logs")
    assert m.data_dir() == Path("data")
    assert m.backup_schedule_file() == Path("data/backup_schedule.json")
    assert (tmp_path / "logs").is_dir() and (tmp_path / "data").is_dir()
    assert (m.APP_VERSION, m.APP_ENV, m.URL_PREFIX) == ("dev", "development", "")


def test_環境變數指定資料與日誌資料夾(load, monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "shared" / "data"))
    monkeypatch.setenv("APP_LOG_DIR", str(tmp_path / "shared" / "logs"))
    m = load()
    assert m.data_dir() == tmp_path / "shared" / "data"
    assert m.log_dir() == tmp_path / "shared" / "logs"
    assert m.backup_schedule_file() == tmp_path / "shared" / "data" / "backup_schedule.json"
    assert m.temp_dir() == tmp_path / "shared" / "data" / "tmp"
    assert (tmp_path / "shared" / "logs").is_dir()


def test_日誌資料夾優先序_環境變數_ini_預設(load, monkeypatch, tmp_path):
    m = load()
    cfg = ini("[Log]\nLogPath = custom_logs\n")
    assert m.log_dir(cfg) == Path("custom_logs")
    monkeypatch.setenv("APP_LOG_DIR", str(tmp_path / "env_logs"))
    assert m.log_dir(cfg) == tmp_path / "env_logs"


def test_點位清單路徑優先序(load, monkeypatch, tmp_path):
    m = load()
    cfg = ini("[Tags]\nFile = from_ini.csv\n")
    assert m.tags_file(cfg) == Path("from_ini.csv")
    assert m.tags_file(ini("[Tags]\nFile =\n")) == Path("Config/tags.csv")
    monkeypatch.setenv("MONITOR_TAGS_FILE", str(tmp_path / "env.csv"))
    assert m.tags_file(cfg) == tmp_path / "env.csv"


def test_設定檔路徑可由環境變數指定(load, monkeypatch, tmp_path):
    monkeypatch.setenv("MONITOR_SETTINGS_FILE", str(tmp_path / "x.ini"))
    assert load().settings_file() == tmp_path / "x.ini"


@pytest.mark.parametrize("raw,expected", [("/kepware-monitor", "/kepware-monitor"),
                                          ("kepware-monitor/", "/kepware-monitor"),
                                          ("/", ""), ("", "")])
def test_子路徑前綴正規化(load, monkeypatch, raw, expected):
    monkeypatch.setenv("URL_PREFIX", raw)
    assert load().URL_PREFIX == expected


def test_版本與環境名稱(load, monkeypatch):
    monkeypatch.setenv("APP_VERSION", "1.2.3")
    monkeypatch.setenv("APP_ENV", " Production ")
    m = load()
    assert (m.APP_VERSION, m.APP_ENV) == ("1.2.3", "production")


def test_APP_CONFIG_FILE指到不存在的檔案給清楚訊息(load, monkeypatch, tmp_path):
    monkeypatch.setenv("APP_CONFIG_FILE", str(tmp_path / "missing.env"))
    with pytest.raises(SystemExit) as exc:
        load()
    assert "APP_CONFIG_FILE" in str(exc.value)


def test_APP_CONFIG_FILE會被載入且環境變數優先(monkeypatch, tmp_path):
    """不替換 load_dotenv，驗證真的讀了 .env，而且真正的環境變數不被 .env 蓋掉。"""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "shared.env"
    env_file.write_text("﻿APP_VERSION=9.9.9\nURL_PREFIX=/from-env-file\nAPP_ENV=production\n",
                        encoding="utf-8")
    monkeypatch.setenv("APP_CONFIG_FILE", str(env_file))
    monkeypatch.setenv("APP_ENV", "development")          # 真正的環境變數
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("app_config", None)
    try:
        m = importlib.import_module("app_config")
        assert m.APP_VERSION == "9.9.9"
        assert m.URL_PREFIX == "/from-env-file"
        assert m.APP_ENV == "development"
    finally:
        # load_dotenv 直接寫進 os.environ，不經 monkeypatch；手動清掉避免影響其他測試
        for name in ("APP_VERSION", "URL_PREFIX"):
            os.environ.pop(name, None)
