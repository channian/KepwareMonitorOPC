import os
import csv
import base64
import binascii
import json
import asyncio
import logging
import time
import configparser
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote as _urlquote
from io import StringIO

from fastapi import Depends, FastAPI, HTTPException, Request, Query
from fastapi.responses import (
    HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from datetime import datetime

import app_config
import app_logging
import channel_health
import timeutil
import webhook_service
import worker_status
from db_service import DatabaseService
from kepware_gateway import GatewayClient, gateway_servers
import cert_watch
import people
from employee_directory import EmployeeDirectory, EmployeeError
from web import auth

WEB_DIR = os.path.dirname(os.path.abspath(__file__))

@asynccontextmanager
async def lifespan(_app):
    """網站程序啟動時，自己準備設定、資料庫與登入工具（不依賴背景服務；測試先呼叫 init_app 就會略過）。"""
    if db_service is None:
        _init_from_environment()
    yield


async def _csrf_dependency(request: Request):
    await csrf_guard(request)


api_app = FastAPI(title="Kepware Monitor", docs_url=None, redoc_url=None, lifespan=lifespan,
                  dependencies=[Depends(_csrf_dependency)])
api_app.mount("/static", StaticFiles(directory=os.path.join(WEB_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(WEB_DIR, "templates"),
                            context_processors=[lambda request: {"csrf_token": request.session.get(auth.SESSION_CSRF, "")}])

# 整個網站掛在這個子路徑下（URL_PREFIX，例如 /kepware-monitor；空字串表示根路徑）
_prefix = app_config.URL_PREFIX
templates.env.globals["base_path"] = _prefix


def set_url_prefix(prefix):
    """變更子路徑（測試用；正式環境由環境變數 URL_PREFIX 決定）。"""
    global _prefix
    _prefix = ("/" + prefix.strip().strip("/")) if prefix and prefix.strip().strip("/") else ""
    templates.env.globals["base_path"] = _prefix


class PrefixMiddleware:
    """IIS 轉給 Uvicorn 的請求路徑仍帶著 /<系統名稱>：這裡設定 root_path 讓路由對得上；
    不在前綴下的路徑一律回 404。

    網址的大小寫：Windows／IIS 比對應用程式路徑不分大小寫（/Kepware-Monitor/ 也會轉進來），
    但 Cookie 的 Path 與頁面連結區分大小寫，所以大小寫不同時導向標準寫法（308，保留後面的路徑與查詢字串），
    不直接回 404，也不在錯誤的大小寫下提供頁面（否則登入 Cookie 會帶不回去）。"""

    def __init__(self, inner):
        self.inner = inner

    @staticmethod
    def _canonical_redirect(scope, prefix):
        raw = scope.get("raw_path")
        rest = raw[len(prefix):].decode("latin-1") if raw else _urlquote(scope["path"][len(prefix):], safe="/")
        query = scope.get("query_string", b"").decode("latin-1")
        location = prefix + rest + ("?" + query if query else "")
        return [(b"location", location.encode("latin-1")), (b"content-length", b"0")]

    async def __call__(self, scope, receive, send):
        prefix = _prefix
        if prefix and scope["type"] in ("http", "websocket"):
            path = scope["path"]
            at_boundary = len(path) == len(prefix) or path[len(prefix):len(prefix) + 1] == "/"
            if path[:len(prefix)] == prefix and at_boundary:
                # ASGI 規格：path 保留完整路徑（含前綴），root_path 指出前綴；Starlette 路由與靜態檔
                # 依 root_path 自己切掉前綴，產生的網址也會帶前綴
                scope = dict(scope)
                scope["root_path"] = prefix
            elif scope["type"] == "http" and at_boundary and path[:len(prefix)].lower() == prefix.lower():
                await send({"type": "http.response.start", "status": 308,
                            "headers": self._canonical_redirect(scope, prefix)})
                await send({"type": "http.response.body", "body": b""})
                return
            else:
                if scope["type"] == "http":
                    await send({"type": "http.response.start", "status": 404,
                                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                    await send({"type": "http.response.body", "body": b"Not Found"})
                return
        await self.inner(scope, receive, send)

class DatabaseUnavailable(RuntimeError):
    """資料庫沒有設定：網站其餘部分照常運作，有用到資料庫的功能回 503 與明確的訊息。"""


class _UnavailableDatabase:
    """DATABASE_URL 沒設定時的替身：任何資料庫操作都丟 DatabaseUnavailable（由下方的處理器轉成 503）。"""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        raise DatabaseUnavailable("資料庫尚未設定，請通知系統管理員")


@api_app.exception_handler(DatabaseUnavailable)
async def _database_unavailable_handler(request, exc):
    return JSONResponse({"error": "service_unavailable", "message": str(exc)}, status_code=503)


# 啟動時準備（見 _init_from_environment；測試用 init_app 注入）
db_service = None
config: configparser.ConfigParser = None
employee_dir: EmployeeDirectory = None        # 員工資料表（唯讀）；沒設定 EMPLOYEE_TABLE 時為 configured=False
employee_problem = ""                         # 員工資料表設定有誤時的說明（網站仍照常啟動）
startup_problems = []                         # 啟動時缺少的必要設定（降級模式）；有的話心跳回報 error


def init_app(_db_service, _config, _employee_dir=None, _employee_problem="", _startup_problems=None):
    """注入共用元件（測試用；正式執行由 _init_from_environment 依環境變數準備）。"""
    global db_service, config, employee_dir, employee_problem, startup_problems
    db_service = _db_service
    config = _config
    employee_dir = _employee_dir
    employee_problem = _employee_problem
    startup_problems = list(_startup_problems or [])
    _availability_cache.update(at=0.0, key=None, data={})     # 換資料庫（測試）時不沿用舊的統計快取


def _init_from_environment():
    """依環境變數準備：settings.ini、log、登入檢查、資料庫連線。

    登入相關設定有誤（例如正式環境用了開發用登入、缺 SECRET_KEY）一律直接結束並說明原因。
    但缺少 settings.ini 或 DATABASE_URL 時網站仍要能啟動（降級模式）：部署標準要求檢查環境沒有資料庫與設定檔
    時 /health 也要回 200。缺什麼會寫進 log，/api/heartbeat 回報 error，用到資料庫的功能回 503。
    """
    problems = []
    cfg = configparser.ConfigParser()
    path = app_config.settings_file()
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            cfg.read_file(f)
    except FileNotFoundError:
        problems.append(f"找不到設定檔 {path}（請確認 .env 的 MONITOR_SETTINGS_FILE），改用預設值")
    app_logging.setup_logging("kepware_monitor_web.log", app_config.log_dir(cfg),
                              debug=cfg.getboolean("Log", "Debug", fallback=False))
    app_config.validate_auth_settings()
    database_url = app_config.database_url()
    directory, problem = None, ""
    if database_url:
        try:
            directory = EmployeeDirectory.from_config(database_url, app_config.EMPLOYEE_TABLE, cfg)
        except EmployeeError as ex:
            problem = str(ex)
            logging.error(f"員工資料表設定有誤，人員管理改為手動輸入: {ex}")
        database = DatabaseService(database_url)
    else:
        problems.append("未設定 DATABASE_URL，資料庫功能無法使用（請見 .env.example）")
        database = _UnavailableDatabase()
    for message in problems:
        logging.error(f"[降級模式] {message}")
    init_app(database, cfg, directory, problem, problems)
    logging.info(f"網站已啟動（版本 {app_config.APP_VERSION}，AUTH_MODE={app_config.AUTH_MODE}"
                 f"{'，降級模式：缺少必要設定' if problems else ''}）")


class _PrefixedSessionMiddleware(SessionMiddleware):
    """簽章 Cookie 的 Session。Cookie 的 Path 與 Secure 旗標每次依目前的 URL_PREFIX 與設定決定。"""

    @property
    def path(self):
        return _prefix or "/"

    @path.setter
    def path(self, _value):
        pass

    @property
    def security_flags(self):
        return "httponly; samesite=lax" + ("; secure" if app_config.SESSION_COOKIE_SECURE else "")

    @security_flags.setter
    def security_flags(self, _value):
        pass


import secrets as _secrets

api_app.add_middleware(_PrefixedSessionMiddleware, secret_key=app_config.SECRET_KEY or _secrets.token_urlsafe(32),
                       max_age=28800)                    # 沒設 SECRET_KEY 時（開發機）每次啟動隨機產生，重啟後需重新登入


# ===========================================
# 共用 helper：登入身分、權限、CSRF
# ===========================================

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_CSRF_EXEMPT = {"/api/auth/login", "/auth/sso"}          # 登入前還沒有權杖


async def csrf_guard(request: Request):
    """所有會修改資料的請求都要帶 X-CSRF-Token，且與 Session 內的相同。"""
    if request.method in _SAFE_METHODS or app_config.AUTH_MODE == "off":
        return
    path = request.scope["path"]
    root = request.scope.get("root_path", "")
    route_path = path[len(root):] if root and path.startswith(root) else path
    if route_path in _CSRF_EXEMPT:
        return
    if not auth.csrf_ok(request.session, request.headers.get("X-CSRF-Token")):
        raise HTTPException(status_code=403, detail={"error": "csrf", "message": "安全驗證失敗，請重新整理頁面再試"})


def _principal(request: Request):
    """依 Session 取得目前使用者並重算權限；沒登入回傳 None。"""
    if app_config.AUTH_MODE == "off":
        return auth.Principal("dev", "開發模式", "", "off", frozenset({auth.ADMIN}))
    stored = request.session.get(auth.SESSION_USER)
    if not stored:
        return None
    return auth.build_principal(db_service, stored["account"], stored.get("display_name", ""),
                                stored.get("email", ""), stored.get("auth_type", ""))


def _user_or_redirect(request: Request):
    """頁面用：未登入導向登入頁；已登入但沒有開通權限回 403。"""
    p = _principal(request)
    if p is None:
        return None, RedirectResponse(_prefix + "/login", status_code=302)
    if not p.roles:
        return None, HTMLResponse(_NO_ACCESS_HTML, status_code=403)
    return p.as_user(), None


def _admin_or_403(request: Request):
    """要求系統管理員：未登入導向登入頁，權限不足回 403。"""
    user, err = _user_or_redirect(request)
    if err:
        return None, err
    if user["role"] != auth.ADMIN:
        return None, HTMLResponse("權限不足：需要「系統管理員」權限", status_code=403)
    return user, None


_NO_ACCESS_HTML = "您的帳號沒有本系統的使用權限，請聯絡系統管理員開通"


def _deny_json(request: Request):
    """API 用：一律回 403（401 會讓 IIS 跳出 Windows 帳密視窗）；前端依 error 決定導向登入或顯示訊息。"""
    p = _principal(request)
    if p is None:
        return JSONResponse({"error": "login_required", "message": "請先登入"}, status_code=403)
    if not p.roles:
        return JSONResponse({"error": "no_access", "message": _NO_ACCESS_HTML}, status_code=403)
    return JSONResponse({"error": "forbidden", "message": "需要「系統管理員」權限才能執行此操作"}, status_code=403)


def _client_ip(request: Request):
    return request.client.host if request.client else ""


# ===========================================
# 健康檢查、版本、心跳（公開，免登入；只回基本資訊，不洩漏內部資料）
# ===========================================

@api_app.get("/health")
async def health():
    return {"status": "ok"}


@api_app.get("/version")
async def version():
    return {"application": app_config.APPLICATION, "version": app_config.APP_VERSION}


@api_app.get("/api/heartbeat")
async def api_heartbeat():
    """服務心跳（給 CIMSENTRY）：讀背景服務寫的狀態檔，不連資料庫、不連 OPC，只讀、免登入。

    status：背景服務回報的 ok／degraded／error；狀態檔不存在或太久沒更新（背景服務可能已停止）一律是 error。
    lastSuccess：背景服務最後一次「完成一輪監控且至少一台 OPC 讀值成功」的時間（帶時區）。
    """
    state = worker_status.read(app_config.data_dir() / worker_status.FILE_NAME)
    interval = (state or {}).get("expected_interval_seconds") or _check_interval()
    now = timeutil.now_utc()

    worker, status, last_success, details = "missing", "error", None, {}
    if state:
        last_success = state.get("last_success")
        updated = worker_status.parse_iso(state.get("updated_at"))
        # 一輪監控可能比間隔更久（斷線重連會多花時間），寬限兩個間隔再加 3 分鐘
        if updated is None or (now - updated).total_seconds() > 2 * interval + 180:
            worker = "stale"
        else:
            worker = "ok"
            status = state.get("status") if state.get("status") in ("ok", "degraded", "error") else "error"
        details = dict(state.get("details") or {})
    details["worker"] = worker
    if startup_problems:                    # 網站缺必要設定（降級模式）：細節只寫在 log，這裡不洩漏路徑或設定名稱
        status = "error"
        details["startup"] = "incomplete"

    return {
        "application": app_config.APPLICATION,
        "status": status,
        "version": app_config.APP_VERSION,
        "lastSuccess": last_success,
        "checkedAt": now.astimezone(timeutil.TAIPEI).isoformat(timespec="seconds"),
        "expectedIntervalSeconds": interval,
        "details": details,
    }


# ===========================================
# 登入 / 登出（AD 帳密、Windows SSO、開發用 mock；同一套 Session 與權限）
# ===========================================

@api_app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = ""):
    return templates.TemplateResponse(request, "login.html", {
        "error": error,
        "auth_mode": app_config.AUTH_MODE,
        "sso_enabled": app_config.AUTH_SSO_ENABLED and app_config.AUTH_MODE == "ad",
        "sso_paused": bool(request.session.get(auth.SESSION_SSO_PAUSED)),
    })


def _sign_in(request: Request, account, auth_type, display_name=""):
    """帳密與 SSO 共用：AD 成功不等於開通——名單裡沒有（或已停用）的人一律 403。"""
    if isinstance(db_service, _UnavailableDatabase):
        # 沒設資料庫就查不到開通名單：明確說是系統問題，不要讓使用者誤以為「尚未開通」
        raise DatabaseUnavailable("資料庫尚未設定，目前無法登入，請通知系統管理員")
    account = auth.plain_account(account)
    if not auth.valid_account(account):
        _audit(request, account, "login_failed", "denied", {"reason": "invalid_account"})
        return JSONResponse({"error": "login_failed", "message": "帳號或密碼錯誤"}, status_code=401)
    principal = auth.build_principal(db_service, account, display_name, "", auth_type)
    if not principal.roles:
        _audit(request, account, "login_denied", "denied", {"reason": "not_activated", "method": auth_type})
        return JSONResponse({"error": "no_access", "message": "此帳號尚未開通本系統的使用權限，請聯絡系統管理員"},
                            status_code=403)
    if not principal.display_name and employee_dir is not None and employee_dir.configured:
        try:
            found = employee_dir.find([account]).get(account)
            if found:
                principal.display_name, principal.email = found.name, found.email
        except EmployeeError:
            pass
    request.session.clear()                                   # 登入後換新的 Session
    request.session[auth.SESSION_USER] = {"account": principal.account, "display_name": principal.display_name,
                                          "email": principal.email, "auth_type": auth_type}
    request.session[auth.SESSION_CSRF] = auth.new_csrf_token()
    _audit(request, principal.account, "login_success", "success", {"method": auth_type})
    return {"authenticated": True, **principal.public(), "csrf_token": request.session[auth.SESSION_CSRF]}


def _audit(request, account, action, result="success", detail=None):
    try:
        db_service.write_audit(account, action, result, _client_ip(request), detail)
    except Exception as ex:
        logging.error(f"稽核紀錄寫入失敗（{action}）: {type(ex).__name__}")


@api_app.post("/api/auth/login")
async def api_auth_login(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    account = auth.plain_account(str(body.get("account", "")))
    secret = str(body.get("password", ""))
    mode = app_config.AUTH_MODE
    if mode == "off":
        return JSONResponse({"error": "login_failed", "message": "目前是免登入的開發模式"}, status_code=404)
    if mode == "mock":
        ok = bool(account)                                    # 開發用：任何非空帳號都視為驗證成功（正式環境不允許）
    else:
        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, auth.verify_ad, account, secret)
    if not ok:
        _audit(request, account, "login_failed", "denied", {"method": "password", "reason": "bad_credentials"})
        return JSONResponse({"error": "login_failed", "message": "帳號或密碼錯誤"}, status_code=401)
    return _sign_in(request, account, "mock" if mode == "mock" else "password")


@api_app.get("/auth/sso")
async def auth_sso(request: Request):
    """Windows SSO：IIS 只對這個路徑做 Windows 驗證，權杖 Handle 在 X-IIS-WindowsAuthToken 標頭。"""
    if not app_config.AUTH_SSO_ENABLED or app_config.AUTH_MODE != "ad":
        return JSONResponse({"authenticated": False, "error": "未啟用 Windows 登入"}, status_code=404)   # 關閉時先擋，不解析標頭
    if request.session.get(auth.SESSION_SSO_PAUSED):
        return JSONResponse({"authenticated": False}, status_code=401)
    handle = auth.parse_token_handle(request.headers.get("X-IIS-WindowsAuthToken", ""))
    if handle is None:
        return JSONResponse({"authenticated": False, "error": "沒有收到 Windows 權杖"}, status_code=401)
    account = auth.windows_account(handle)
    if not account:
        return JSONResponse({"authenticated": False}, status_code=401)
    return _sign_in(request, account, "sso")


@api_app.get("/api/auth/me")
async def api_auth_me(request: Request):
    p = _principal(request)
    if p is None:
        return JSONResponse({"authenticated": False}, status_code=401)        # 未登入不回任何個資
    return {"authenticated": True, **p.public(), "csrf_token": request.session.get(auth.SESSION_CSRF, "")}


@api_app.post("/api/auth/logout")
async def api_auth_logout(request: Request):
    """只接受 POST；CSRF 由全域檢查擋下。登出後暫停自動 SSO，避免立刻又被登入。"""
    stored = request.session.get(auth.SESSION_USER) or {}
    _audit(request, stored.get("account", ""), "logout")
    request.session.clear()
    request.session[auth.SESSION_SSO_PAUSED] = True
    return {"authenticated": False}


# ===========================================
# 狀態看板（首頁）
# ===========================================

@api_app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return redir
    return templates.TemplateResponse(request, "dashboard.html", {
        "user": user,
    })


@api_app.get("/api/dashboard/status")
async def api_dashboard_status(request: Request):
    """取得即時監控狀態（供看板 AJAX / SSE 使用）"""
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)

    return JSONResponse(_dashboard_snapshot())


def _check_interval():
    return config.getint("Monitor", "intervalSeconds", fallback=600) if config else 600


def _status_context():
    """看板與 Channel 健康頁共用：連線狀態、監控間隔、最後更新時間、資料是否過期。"""
    connections = {c["server_name"]: {"connected": c["is_connected"]}
                   for c in db_service.list_connection_status()}
    interval = _check_interval()
    last = db_service.status_last_update()
    # 一輪監控可能比間隔更久（斷線重連會多花時間），所以寬限兩個間隔再加 3 分鐘才算過期
    stale = last is None or (timeutil.now_utc() - last).total_seconds() > 2 * interval + 180
    return connections, interval, last, stale


def _dashboard_snapshot():
    """看板資料：背景服務每輪寫進資料庫的設備與連線狀態。"""
    connections, interval, last, stale = _status_context()
    names = list(connections)
    devices = []
    for row in db_service.list_device_status():
        row = dict(row)
        # state：正常 ok／異常 alert／累積中 warn／僅記錄 info／停用 disabled／無法判斷 unknown（Server 連不上或資料過期）
        server = channel_health.resolve_server(row["server_name"], names)
        row["state"] = channel_health.row_state(row, connections.get(server), stale)
        row["last_read_at"] = timeutil.format_local(row["last_read_at"]) or ""      # datetime 不能直接轉 JSON
        devices.append(row)
    return {
        "devices": devices,
        "connections": connections,
        "check_interval": interval,
        "timestamp": timeutil.format_local(timeutil.now_utc()),
        "status_time": timeutil.format_local(last) or "",
        "stale": stale,
        "certificates": _certificate_summary(db_service.list_certificates()),
    }


@api_app.get("/api/dashboard/sse")
async def api_dashboard_sse(request: Request):
    """SSE 即時推送監控狀態，頻率同步監控間隔"""
    user, err = _user_or_redirect(request)
    if err:
        return _deny_json(request)

    async def event_generator():
        while True:
            if await request.is_disconnected():
                break

            try:
                snapshot = _dashboard_snapshot()
            except Exception as ex:
                logging.warning(f"看板資料讀取失敗: {ex}")
                snapshot = {"devices": [], "connections": {}, "timestamp": timeutil.format_local(timeutil.now_utc())}

            yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"

            # 等待間隔 = 監控間隔，最少 10 秒
            await asyncio.sleep(max(10, _check_interval()))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ===========================================
# Channel 健康
# ===========================================

AVAILABILITY_CACHE_SECONDS = 60
_availability_cache = {"at": 0.0, "key": None, "data": {}}


def _cached_availability(nodeids):
    """可用率要掃 7 天的讀值紀錄，網站每 30 秒就會問一次，所以快取 60 秒（所有使用者共用）。"""
    key = tuple(sorted(set(nodeids)))
    cache = _availability_cache
    if cache["key"] != key or time.monotonic() - cache["at"] > AVAILABILITY_CACHE_SECONDS:
        cache.update(at=time.monotonic(), key=key, data=db_service.device_availability(key))
    return cache["data"]


def _channel_health_snapshot():
    connections, interval, last, stale = _status_context()
    rows = db_service.list_device_status()
    a_nodeids = [r["nodeid"] for r in rows
                 if r["enable"] and r["device_type"] != "log"
                 and channel_health.classify(r["nodeid"], r["group"])["category"] == "channel"]
    availability = channel_health.normalize_availability(_cached_availability(a_nodeids), list(connections))
    view = channel_health.build_view(rows, connections, stale, availability,
                                     fmt_time=lambda v: timeutil.format_local(v) or "")
    view.update(timestamp=timeutil.format_local(timeutil.now_utc()), status_time=timeutil.format_local(last) or "",
                stale=stale, check_interval=interval)
    return view


@api_app.get("/channel-health", response_class=HTMLResponse)
async def channel_health_page(request: Request):
    user, redir = _user_or_redirect(request)      # 所有已開通的使用者都能看
    if redir:
        return redir
    return templates.TemplateResponse(request, "channel_health.html", {"user": user})


@api_app.get("/api/channel-health")
async def api_channel_health(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)
    return JSONResponse(await asyncio.get_running_loop().run_in_executor(None, _channel_health_snapshot))


def _series_points(raw_points, max_points=120):
    points = [(ts, channel_health.to_number(value), alert) for ts, value, alert in raw_points]
    return [[int(ts.timestamp()), value, 1 if alert else 0] for ts, value, alert in channel_health.downsample(points, max_points)]


@api_app.get("/api/channel-health/series")
async def api_channel_health_series(request: Request, server: str = Query(...), channel: str = Query(""),
                                    device: str = Query(""), system: bool = Query(False), hours: int = Query(24)):
    """某個設備（或某台 Server 的系統指標）底下所有點位，最近 N 小時的讀值趨勢。"""
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)
    hours = max(1, min(hours, 168))
    connections = {c["server_name"] for c in db_service.list_connection_status()}
    names = list(connections)
    items = []
    for row in db_service.list_device_status():
        if channel_health.resolve_server(row["server_name"], names) != server:
            continue
        info = channel_health.classify(row["nodeid"], row["group"])
        if system:
            match = info["category"] == "system"
        else:
            match = info["category"] != "system" and info["channel"] == channel and info["device"] == device
        if match:
            items.append(row)
    series = await asyncio.get_running_loop().run_in_executor(
        None, lambda: db_service.history_series(server, [(r["name"], r["nodeid"]) for r in items], hours=hours))
    out = []
    for row in items:
        try:
            threshold = float(row["threshold"]) if row["device_type"] == "number" and row["threshold"] != "" else None
        except ValueError:
            threshold = None
        out.append({"name": row["name"], "nodeid": row["nodeid"], "device_type": row["device_type"],
                    "threshold": threshold, "condition": row["condition"],
                    "points": _series_points(series.get((row["name"], row["nodeid"]), []))})
    return JSONResponse({"hours": hours, "series": out})


# ===========================================
# 監控歷史
# ===========================================

@api_app.get("/history", response_class=HTMLResponse)
async def history_page(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return redir
    return templates.TemplateResponse(request, "history.html", {
        "user": user,
    })


@api_app.get("/api/history")
async def api_history(request: Request,
                      start_date: str = Query(""),
                      end_date: str = Query(""),
                      device_name: str = Query(""),
                      limit: int = Query(500)):
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)

    rows = db_service.query_history(
        start_date=start_date or None,
        end_date=end_date or None,
        device_name=device_name or None,
        limit=max(1, min(limit, 5000)),
    )
    return JSONResponse({"data": rows})


@api_app.get("/api/history/export")
async def api_history_export(request: Request,
                             start_date: str = Query(""),
                             end_date: str = Query("")):
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)

    rows = db_service.query_history(
        start_date=start_date or None,
        end_date=end_date or None,
        limit=100000,
    )
    if not rows:
        return JSONResponse({"error": "no data"}, status_code=404)

    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=history_{timeutil.now_local():%Y%m%d}.csv"},
    )


# ===========================================
# 派報紀錄
# ===========================================

@api_app.get("/alerts", response_class=HTMLResponse)
async def alerts_page(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return redir
    return templates.TemplateResponse(request, "alerts.html", {
        "user": user,
    })


@api_app.get("/api/alerts")
async def api_alerts(request: Request,
                     start_date: str = Query(""),
                     end_date: str = Query(""),
                     limit: int = Query(200)):
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)

    rows = db_service.query_alerts(
        start_date=start_date or None,
        end_date=end_date or None,
        limit=max(1, min(limit, 2000)),
    )
    return JSONResponse({"data": rows})


# ===========================================
# Tags 管理 (admin)
# ===========================================

@api_app.get("/tags", response_class=HTMLResponse)
async def tags_page(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return err
    return templates.TemplateResponse(request, "tags.html", {
        "user": user,
    })


@api_app.get("/api/tags")
async def api_tags_get(request: Request):
    """讀取 tags CSV 內容"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    csv_path = str(app_config.tags_file(config))
    if not os.path.exists(csv_path):
        return JSONResponse({"headers": [], "rows": []})

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        headers = reader.fieldnames or []
        rows = [dict(r) for r in reader]

    return JSONResponse({"headers": headers, "rows": rows})


@api_app.post("/api/tags")
async def api_tags_save(request: Request):
    """儲存 tags CSV"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    try:
        body = await request.json()
        headers = body.get("headers", [])
        rows = body.get("rows", [])

        if not headers:
            return JSONResponse({"error": "no headers"}, status_code=400)

        csv_path = str(app_config.tags_file(config))
        Path(csv_path).parent.mkdir(parents=True, exist_ok=True)

        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=headers)
            writer.writeheader()
            for row in rows:
                writer.writerow({h: row.get(h, "") for h in headers})

        logging.info(f"Tags CSV 已由 {user['username']} 更新 ({len(rows)} 筆)")
        return JSONResponse({"ok": True, "count": len(rows)})
    except Exception as ex:
        logging.exception(f"Tags 儲存失敗: {ex}")
        return JSONResponse({"error": str(ex)}, status_code=500)


# ===========================================
# 系統設定 (admin)
# ===========================================

@api_app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return err
    return templates.TemplateResponse(request, "settings.html", {
        "user": user,
    })


@api_app.get("/api/settings")
async def api_settings_get(request: Request):
    """讀取 settings.ini 內容（隱藏密碼類欄位）"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    sections = {}
    sensitive_keys = {"password", "token", "secret"}
    for section in config.sections():
        sections[section] = {}
        for key, value in config.items(section):
            # 隱藏敏感資訊
            if any(s in key.lower() for s in sensitive_keys):
                sections[section][key] = "********" if value else ""
            else:
                sections[section][key] = value

    return JSONResponse({"sections": sections})


@api_app.post("/api/settings")
async def api_settings_save(request: Request):
    """儲存 settings.ini"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    try:
        body = await request.json()
        sections = body.get("sections", {})

        sensitive_keys = {"password", "token", "secret"}

        # 記錄原始 key 大小寫（configparser 預設會轉小寫）
        config_path = str(app_config.settings_file())
        if not os.path.exists(config_path):
            # 不要憑空建出一份只有幾個區段的設定檔（會被當成正式設定而讓背景服務用錯）
            return JSONResponse({"error": "settings_missing",
                                 "message": "找不到設定檔，無法儲存。請先在伺服器上放好 settings.ini（路徑由 MONITOR_SETTINGS_FILE 指定）"},
                                status_code=409)
        original_lines = []
        with open(config_path, "r", encoding="utf-8-sig") as f:
            original_lines = f.readlines()

        for section, kvs in sections.items():
            if not config.has_section(section):
                config.add_section(section)
            for key, value in kvs.items():
                if any(s in key.lower() for s in sensitive_keys) and value == "********":
                    continue
                config.set(section, key, value)

        # 用原始格式寫回，保留 key 大小寫與註解
        _write_config_preserve_format(config_path, config, original_lines)

        logging.info(f"設定檔已由 {user['username']} 更新")
        return JSONResponse({"ok": True, "message": "設定已儲存。背景服務需重新啟動才會套用新的設定（網站的推播測試立即使用新設定）"})
    except Exception as ex:
        logging.exception(f"設定儲存失敗: {ex}")
        return JSONResponse({"error": str(ex)}, status_code=500)


def _write_config_preserve_format(config_path, config_obj, original_lines):
    """
    寫入設定檔，盡量保留原始格式（註解、key 大小寫）。
    若原始檔案存在，以原始行為基礎更新值；否則用 configparser 預設寫入。
    """
    if not original_lines:
        with open(config_path, "w", encoding="utf-8") as f:
            config_obj.write(f)
        return

    output = []
    current_section = None

    for line in original_lines:
        stripped = line.strip()

        # 空行或註解：保留
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            output.append(line)
            continue

        # Section header
        if stripped.startswith("[") and "]" in stripped:
            current_section = stripped[1:stripped.index("]")]
            output.append(line)
            continue

        # Key = Value
        if current_section and "=" in stripped:
            key_part = stripped.split("=", 1)[0].strip()
            key_lower = key_part.lower()
            if config_obj.has_option(current_section, key_lower):
                new_value = config_obj.get(current_section, key_lower)
                output.append(f"{key_part} = {new_value}\n")
            else:
                output.append(line)
            continue

        output.append(line)

    # 寫入新增的 section/key（原始檔案沒有的）
    existing_sections = set()
    for line in original_lines:
        s = line.strip()
        if s.startswith("[") and "]" in s:
            existing_sections.add(s[1:s.index("]")])

    for section in config_obj.sections():
        if section not in existing_sections:
            output.append(f"\n[{section}]\n")
            for key, value in config_obj.items(section):
                if key == "__name__":
                    continue
                output.append(f"{key} = {value}\n")

    with open(config_path, "w", encoding="utf-8") as f:
        f.writelines(output)


# ===========================================
# Webhook 測試
# ===========================================

@api_app.post("/api/webhook/test")
async def api_webhook_test(request: Request):
    """測試 Webhook 推播（發送一筆測試訊息）"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    webhook = webhook_service.from_config(config)
    if webhook is None:
        return JSONResponse({
            "ok": False,
            "detail": "Webhook 未啟用或未設定。請確認 settings.ini [Webhook] Enable = true",
        })

    # 在背景執行緒中執行（避免阻塞 event loop）
    import concurrent.futures
    loop = asyncio.get_running_loop()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        ok, detail = await loop.run_in_executor(
            pool, webhook.test_send
        )

    return JSONResponse({"ok": ok, "detail": detail})


# ===========================================
# 帳號管理 (admin)
# ===========================================

# ===========================================
# 人員與權限（系統管理員）：名單、從員工資料表選人、異動理由與版本紀錄
# ===========================================

@api_app.get("/people", response_class=HTMLResponse)
async def people_page(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return err
    return templates.TemplateResponse(request, "people.html", {
        "user": user,
        "roles": [{"value": r, "label": auth.ROLE_LABELS[r]} for r in auth.ALL_ROLES],
    })


@api_app.get("/api/admin/employees")
async def api_admin_employees(request: Request, q: str = Query("")):
    """選人元件的搜尋（員工資料表是全公司通訊錄，只開放系統管理員）。"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    if employee_dir is None or not employee_dir.configured:
        return JSONResponse({"error": "not_configured", "message": employee_problem or "未設定 EMPLOYEE_TABLE：無法查詢員工資料表"},
                            status_code=409)
    if not q.strip():
        return {"results": [], "message": "請輸入工號、姓名或部門"}
    try:
        found = await asyncio.get_running_loop().run_in_executor(None, employee_dir.search, q)
    except EmployeeError as ex:
        return JSONResponse({"error": "employee_table", "message": str(ex)}, status_code=502)     # 不要 500
    existing = {p["account"].lower() for p in db_service.list_persons()}
    from employee_directory import SEARCH_LIMIT
    return {"results": [{**e.as_dict(), "is_person": e.account.lower() in existing} for e in found],
            "limited": len(found) >= SEARCH_LIMIT}


def _person_view(person, info):
    row = dict(person)
    row["directory"] = info.get(person["account"])        # None＝沒設定員工表；{"found": False}＝查無此工號
    return row


@api_app.get("/api/admin/people")
async def api_admin_people(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    persons = db_service.list_persons()
    info, problem = {}, employee_problem
    if employee_dir is not None and employee_dir.configured:
        try:
            info = await asyncio.get_running_loop().run_in_executor(
                None, employee_dir.describe, [p["account"] for p in persons])        # 一次查完，不要逐人查
        except EmployeeError as ex:
            problem = str(ex)                                # 員工表壞了，名單頁仍要能開
    return {"people": [_person_view(p, info) for p in persons],
            "roles": [{"value": r, "label": auth.ROLE_LABELS[r]} for r in auth.ALL_ROLES],
            "bootstrap_admins": app_config.AUTH_ADMIN_ACCOUNTS,
            "employee_table": {"configured": bool(employee_dir is not None and employee_dir.configured),
                               "problem": problem}}


@api_app.put("/api/admin/people/{account}")
async def api_admin_save_person(request: Request, account: str):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "內容格式錯誤"}, status_code=400)
    try:
        saved = await asyncio.get_running_loop().run_in_executor(
            None, lambda: people.save_person(
                db_service, employee_dir, user["username"], account, body.get("roles"), bool(body.get("active", True)),
                body.get("reason"), body.get("display_name", ""), body.get("email", "")))
    except people.PeopleError as ex:
        return JSONResponse({"error": "invalid", "message": ex.message}, status_code=ex.status)
    logging.info(f"人員 {saved['account']} 已由 {user['username']} 更新（版本 {saved['version']}）")
    return {"ok": True, "person": saved}


@api_app.get("/api/admin/people/{account}/history")
async def api_admin_person_history(request: Request, account: str):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    return {"history": db_service.list_person_history(account)}


@api_app.get("/api/admin/audit")
async def api_admin_audit(request: Request, limit: int = Query(100)):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    return {"data": db_service.list_audit(max(1, min(limit, 500)))}


# ===========================================
# 憑證到期監控（檢視者可看；手動登錄限系統管理員）
# ===========================================

def _warn_days():
    try:
        return cert_watch.parse_warn_days(config.get("CertWatch", "WarnDays", fallback="")) if config else cert_watch.DEFAULT_WARN_DAYS
    except ValueError:
        return cert_watch.DEFAULT_WARN_DAYS


def _certificate_summary(rows):
    """各等級的憑證數量（供「憑證」頁與 Dashboard 摘要）。"""
    warn = _warn_days()
    counts = {"expired": 0, "critical": 0, "warning": 0, "ok": 0, "unknown": 0, "unreachable": 0, "total": len(rows)}
    for r in rows:
        counts[cert_watch.status_level(r["days_left"], warn)] += 1
        if r["check_status"] not in ("ok", "pending"):
            counts["unreachable"] += 1
    return counts


def _known_servers():
    servers = []
    if config:
        raw = config.get("OPC", "Servers", fallback="")
        for entry in raw.split(","):
            name = entry.split("|", 1)[0].strip()
            if name:
                servers.append(name)
        if not servers and config.get("OPC", "ServerUrl", fallback="").strip():
            servers.append("default")
    return servers


@api_app.get("/certificates", response_class=HTMLResponse)
async def certificates_page(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return redir
    return templates.TemplateResponse(request, "certificates.html", {"user": user})


@api_app.get("/api/certificates")
async def api_certificates(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return _deny_json(request)
    warn = _warn_days()
    rows = db_service.list_certificates()
    for r in rows:
        r["level"] = cert_watch.status_level(r["days_left"], warn)
    return {"data": rows, "summary": _certificate_summary(rows), "warn_days": list(warn),
            "servers": _known_servers(), "is_admin": user["role"] == auth.ADMIN}


def _parse_expiry_input(body):
    """手動登錄的到期資訊：上傳憑證檔（優先，從檔案讀）或直接填到期日。回傳 (subject, not_before, not_after, fingerprint)。"""
    cert_b64 = (body.get("cert_base64") or "").strip()
    if cert_b64:
        try:
            info = cert_watch.parse_certificate(base64.b64decode(cert_b64, validate=True))
        except (ValueError, binascii.Error) as ex:
            raise ValueError(str(ex) if isinstance(ex, ValueError) and "憑證" in str(ex) else "憑證檔內容不正確")
        return info.subject, info.not_before, info.not_after, info.fingerprint
    date_text = (body.get("not_after_date") or "").strip()
    if not date_text:
        raise ValueError("請上傳憑證檔，或填寫到期日")
    try:
        day = datetime.strptime(date_text, "%Y-%m-%d")
    except ValueError:
        raise ValueError("到期日格式要是 YYYY-MM-DD") from None
    not_after = day.replace(hour=23, minute=59, second=59, tzinfo=timeutil.TAIPEI)     # 到期日當天結束（台北時間）
    return (body.get("subject") or "").strip() or None, None, not_after, None


@api_app.post("/api/certificates/parse")
async def api_certificates_parse(request: Request):
    """上傳憑證檔後先解析，讓前端預填主體與到期日（不寫入）。"""
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    body = await request.json()
    try:
        subject, not_before, not_after, fingerprint = _parse_expiry_input({"cert_base64": body.get("cert_base64", "")})
    except ValueError as ex:
        return JSONResponse({"error": "invalid", "message": str(ex)}, status_code=422)
    return {"subject": subject, "not_after_date": timeutil.to_local(not_after).strftime("%Y-%m-%d"),
            "days_left": cert_watch.days_left(not_after)}


def _manual_fields(body):
    server = (body.get("server_name") or "").strip()
    name = (body.get("target_name") or "").strip()
    if not server or len(server) > 100:
        raise ValueError("請選擇或填寫 Server 名稱")
    if not name or len(name) > 200:
        raise ValueError("請填寫憑證名稱（200 字以內）")
    subject, not_before, not_after, fingerprint = _parse_expiry_input(body)
    return server, name, subject, not_before, not_after, fingerprint, (body.get("note") or "").strip()[:500]


@api_app.post("/api/certificates/manual")
async def api_certificates_manual_create(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    try:
        server, name, subject, not_before, not_after, fp, note = _manual_fields(await request.json())
        cert_id = db_service.save_manual_certificate(server, name, not_after, subject, fp, note, user["username"],
                                                     not_before=not_before)
    except ValueError as ex:
        return JSONResponse({"error": "invalid", "message": str(ex)}, status_code=422)
    except Exception as ex:
        if "uq_certificate_status_target" in str(ex):
            return JSONResponse({"error": "duplicate", "message": "這台 Server 已有同名的手動登錄憑證，請改名或直接修改"}, status_code=409)
        raise
    _audit(request, user["username"], "certificate_manual_create", "success", {"id": cert_id, "server": server, "name": name})
    return {"ok": True, "id": cert_id}


@api_app.put("/api/certificates/manual/{cert_id}")
async def api_certificates_manual_update(request: Request, cert_id: int):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    try:
        server, name, subject, not_before, not_after, fp, note = _manual_fields(await request.json())
        saved = db_service.save_manual_certificate(server, name, not_after, subject, fp, note, user["username"],
                                                   cert_id=cert_id, not_before=not_before)
    except ValueError as ex:
        return JSONResponse({"error": "invalid", "message": str(ex)}, status_code=422)
    except Exception as ex:
        if "uq_certificate_status_target" in str(ex):
            return JSONResponse({"error": "duplicate", "message": "這台 Server 已有同名的手動登錄憑證"}, status_code=409)
        raise
    if saved is None:
        return JSONResponse({"error": "not_found", "message": "找不到這筆手動登錄的憑證"}, status_code=404)
    _audit(request, user["username"], "certificate_manual_update", "success", {"id": cert_id, "server": server, "name": name})
    return {"ok": True}


@api_app.delete("/api/certificates/manual/{cert_id}")
async def api_certificates_manual_delete(request: Request, cert_id: int):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    if not db_service.delete_manual_certificate(cert_id):
        return JSONResponse({"error": "not_found", "message": "找不到這筆手動登錄的憑證（自動檢查的對象不能刪除）"}, status_code=404)
    _audit(request, user["username"], "certificate_manual_delete", "success", {"id": cert_id})
    return {"ok": True}


# ===========================================
# Kepware Events / Transactions (admin)
# ===========================================

@api_app.get("/kepware-events", response_class=HTMLResponse)
async def kepware_events_page(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return err
    return templates.TemplateResponse(request, "kepware_events.html", {
        "user": user,
    })


@api_app.get("/api/kepware/events")
async def api_kepware_events(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    start_date = request.query_params.get("start_date")
    end_date = request.query_params.get("end_date")
    channel = request.query_params.get("channel")
    event_type = request.query_params.get("event_type")
    server_name = request.query_params.get("server_name")
    severity = request.query_params.get("severity")

    rows = db_service.query_kepware_events(
        start_date=start_date, end_date=end_date,
        channel=channel, event_type=event_type,
        server_name=server_name, severity=severity,
    )
    return JSONResponse({"data": rows})


@api_app.get("/api/kepware/transactions")
async def api_kepware_transactions(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    start_date = request.query_params.get("start_date")
    end_date = request.query_params.get("end_date")
    action = request.query_params.get("action")
    server_name = request.query_params.get("server_name")

    rows = db_service.query_kepware_transactions(
        start_date=start_date, end_date=end_date,
        action=action, server_name=server_name,
    )
    return JSONResponse({"data": rows})


@api_app.get("/api/kepware/health")
async def api_kepware_health(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    servers = gateway_servers(config)
    if not servers:
        return JSONResponse({"enabled": False})

    loop = asyncio.get_running_loop()
    results = []
    for gw in servers:
        client = _gateway_client(gw)
        try:
            data = await loop.run_in_executor(None, client._api_get, "/api/health")
            results.append({"server_name": gw["server_name"], "health": data})
        except Exception as ex:
            results.append({"server_name": gw["server_name"], "health": None, "error": str(ex)})

    return JSONResponse({"enabled": True, "servers": results})


_gateway_clients = {}


def _gateway_client(gw):
    """同一台 Gateway 重複使用已登入的客戶端；設定（位址、帳密）改變就重建。"""
    key = (gw["server_name"], gw["base_url"], gw["username"], gw["password"])
    client = _gateway_clients.get(key)
    if client is None:
        client = _gateway_clients[key] = GatewayClient(gw["server_name"], gw["base_url"],
                                                       gw["username"], gw["password"])
    return client


# ===========================================
# Kepware 專案備份
# ===========================================

@api_app.get("/kepware-backups", response_class=HTMLResponse)
async def kepware_backups_page(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return err
    return templates.TemplateResponse(request, "kepware_backups.html", {
        "user": user,
    })


@api_app.get("/api/kepware/backups")
async def api_kepware_backups(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    server_name = request.query_params.get("server_name")
    rows = db_service.query_backups(server_name=server_name)
    return JSONResponse({"data": rows})


@api_app.get("/api/kepware/backup/schedule")
async def api_backup_schedule_get(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    return JSONResponse(db_service.get_backup_schedule())


@api_app.post("/api/kepware/backup/schedule")
async def api_backup_schedule_post(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    try:
        body = await request.json()
        day = int(body.get("day_of_week", 6))
        time_str = body.get("time", "02:00")
        if day < 0 or day > 6:
            return JSONResponse({"ok": False, "error": "day_of_week 須為 0-6"})
        parts = time_str.split(":")
        if len(parts) != 2 or not (0 <= int(parts[0]) <= 23) or not (0 <= int(parts[1]) <= 59):
            return JSONResponse({"ok": False, "error": "time 格式錯誤"})

        db_service.set_backup_schedule(day, f"{int(parts[0]):02d}:{int(parts[1]):02d}", user["username"])
        return JSONResponse({"ok": True})
    except Exception as ex:
        return JSONResponse({"ok": False, "error": str(ex)})


@api_app.post("/api/kepware/backup/trigger")
async def api_backup_trigger(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)

    body = await request.json()
    server_name = body.get("server_name")
    if not server_name:
        return JSONResponse({"ok": False, "error": "缺少 server_name"})

    if server_name not in [gw["server_name"] for gw in gateway_servers(config)]:
        return JSONResponse({"ok": False, "error": f"找不到已啟用的 server: {server_name}"})

    # 網站不直接呼叫 Kepware：請求寫進資料庫，由背景服務領取執行（約 30 秒內開始）
    try:
        request_id = db_service.create_backup_request(server_name, user["username"])
    except Exception as ex:
        logging.exception(f"手動備份請求寫入失敗: {ex}")
        return JSONResponse({"ok": False, "error": "請求寫入資料庫失敗"})
    logging.info(f"手動備份請求 #{request_id}（{server_name}）已由 {user['username']} 送出")
    return JSONResponse({"ok": True, "queued": True, "request_id": request_id})


@api_app.get("/api/kepware/backup/request/{request_id}")
async def api_backup_request_status(request: Request, request_id: int):
    user, err = _admin_or_403(request)
    if err:
        return _deny_json(request)
    for row in db_service.list_backup_requests(limit=50):
        if row["id"] == request_id:
            return JSONResponse({"ok": True, "status": row["status"], "error": row["error_msg"]})
    return JSONResponse({"ok": False, "error": "找不到這筆請求"}, status_code=404)


# uvicorn 啟動的進入點（deployment.json 的 web.entry）：路由在 api_app，外面包一層處理 URL_PREFIX
app = PrefixMiddleware(api_app)
