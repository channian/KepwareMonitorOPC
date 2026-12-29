"""集中管理環境設定與檔案路徑。

部門部署標準的要求：程式目錄（releases\\<版本>\\app）執行時視為唯讀，
所以「設定檔在哪、log 與資料寫去哪」都由環境變數決定。

  APP_CONFIG_FILE  `.env` 的路徑（正式環境為 shared\\config\\.env）；未設定時讀專案資料夾的 .env
  APP_LOG_DIR      檔案 log 的資料夾
  APP_DATA_DIR     資料檔、狀態檔（本機資料庫、備份排程、日報標記）
  APP_TEMP_DIR     暫存
  APP_UPLOAD_DIR   使用者上傳的檔案（本系統目前沒有上傳功能）
  APP_VERSION      這一版的版本號
  APP_ENV          development（預設）或 production
  DATABASE_URL     PostgreSQL 連線字串（網站與背景服務用的服務帳號）
  AUTH_MODE        off / mock / ad（預設 mock）；production 一律要求 ad
  AUTH_SSO_ENABLED Windows SSO 開關（預設 true）
  AUTH_ADMIN_ACCOUNTS    緊急／第一位管理員的工號（逗號分隔）；名單表讀不到時仍能登入
  SECRET_KEY       簽 Session Cookie 的金鑰（正式環境必填）
  AD_SERVER、AD_DOMAIN、AD_CA_FILE  AD 驗證設定
  EMPLOYEE_TABLE   員工資料表 schema.table（唯讀，選人用）
  SESSION_COOKIE_SECURE  登入 Cookie 加 Secure 旗標（HTTPS 時設 true，預設 false）
  URL_PREFIX       整個網站掛在這個子路徑下，例如 /kepware-monitor

本系統自己的設定檔路徑（名稱由本專案決定，兩個都是選填）：

  MONITOR_SETTINGS_FILE  settings.ini 的路徑
  MONITOR_TAGS_FILE      監控點位清單 tags.csv 的路徑（優先於 settings.ini 的 [Tags] File）

**開發機維持原本的用法**：上面的環境變數都沒設定時，路徑與原本完全相同
（Config/settings.ini、Config/tags.csv、logs/、data/，皆相對於執行目錄）。
"""
import os
from pathlib import Path

from dotenv import load_dotenv

APPLICATION = "kepware-monitor"   # 與 deployment.json 的 application 相同
ROOT = Path(__file__).resolve().parent

DEFAULT_SETTINGS_FILE = "Config/settings.ini"
DEFAULT_TAGS_FILE = "Config/tags.csv"
DEFAULT_LOG_DIR = "logs"
DEFAULT_DATA_DIR = "data"


def _load_env_file():
    """載入 .env；環境變數本身優先於 .env 裡的同名項目。"""
    explicit = os.environ.get("APP_CONFIG_FILE")
    if explicit:
        if not Path(explicit).is_file():
            # 給部署的人看得懂的訊息，不要讓它變成不明的 FileNotFoundError
            raise SystemExit(f"找不到 APP_CONFIG_FILE 指定的設定檔：{explicit}")
        load_dotenv(explicit, encoding="utf-8-sig")
    else:
        load_dotenv(ROOT / ".env", encoding="utf-8-sig")


_load_env_file()

APP_VERSION = os.environ.get("APP_VERSION", "dev")
APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
AUTH_MODE = os.environ.get("AUTH_MODE", "mock").strip().lower()        # off / mock / ad
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()                  # 簽 Session Cookie 用；正式環境必填、至少 32 字元
AUTH_ADMIN_ACCOUNTS = [a.strip() for a in os.environ.get("AUTH_ADMIN_ACCOUNTS", "").replace(";", ",").split(",") if a.strip()]
AD_SERVER = os.environ.get("AD_SERVER", "").strip()                    # 例如 ldaps://dc.example.com
AD_DOMAIN = os.environ.get("AD_DOMAIN", "").strip()                    # 登入時組成 DOMAIN\帳號
AD_CA_FILE = os.environ.get("AD_CA_FILE", "").strip()                  # ldaps 要驗證憑證時的 CA 檔（選填）
EMPLOYEE_TABLE = os.environ.get("EMPLOYEE_TABLE", "").strip()          # 員工資料表 schema.table（唯讀）；沒設定就只能手動輸入
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on")   # 正式環境（HTTPS）請設 true
AUTH_SSO_ENABLED = os.environ.get("AUTH_SSO_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
_prefix = os.environ.get("URL_PREFIX", "").strip().strip("/")
URL_PREFIX = "/" + _prefix if _prefix else ""


def _dir(env_name, default):
    path = Path(os.environ.get(env_name) or default)
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_dir():
    return _dir("APP_DATA_DIR", DEFAULT_DATA_DIR)


def temp_dir():
    return _dir("APP_TEMP_DIR", data_dir() / "tmp")


def upload_dir():
    return _dir("APP_UPLOAD_DIR", data_dir() / "upload")


def log_dir(config=None):
    """APP_LOG_DIR 優先；其次 settings.ini 的 [Log] LogPath；最後 logs。"""
    configured = config.get("Log", "LogPath", fallback="") if config else ""
    return _dir("APP_LOG_DIR", configured.strip() or DEFAULT_LOG_DIR)


def settings_file():
    return Path(os.environ.get("MONITOR_SETTINGS_FILE") or DEFAULT_SETTINGS_FILE)


def tags_file(config=None):
    """MONITOR_TAGS_FILE 優先；其次 settings.ini 的 [Tags] File；最後 Config/tags.csv。"""
    env = os.environ.get("MONITOR_TAGS_FILE")
    if env:
        return Path(env)
    configured = config.get("Tags", "File", fallback="") if config else ""
    return Path(configured.strip() or DEFAULT_TAGS_FILE)


def database_url():
    """PostgreSQL 連線字串（服務帳號）。沒設定回傳空字串，由使用端給出明確的錯誤訊息。"""
    return (os.environ.get("DATABASE_URL") or "").strip()


def validate_auth_settings():
    """正式環境（APP_ENV=production）只允許 AUTH_MODE=ad；否則拒絕啟動，避免誤用開發用登入。"""
    if APP_ENV == "production" and AUTH_MODE != "ad":
        raise SystemExit("APP_ENV=production 時 AUTH_MODE 必須是 ad（目前為 "
                         f"{AUTH_MODE or '空白'}），拒絕啟動")
    if AUTH_MODE not in ("off", "mock", "ad"):
        raise SystemExit(f"AUTH_MODE 只能是 off、mock 或 ad（目前為 {AUTH_MODE}）")
    if AUTH_MODE == "ad" and (not AD_SERVER or not AD_DOMAIN):
        raise SystemExit("AUTH_MODE=ad 需要設定 AD_SERVER 與 AD_DOMAIN")
    if APP_ENV == "production" and len(SECRET_KEY) < 32:
        raise SystemExit("APP_ENV=production 時必須設定 SECRET_KEY（至少 32 字元），拒絕啟動")
