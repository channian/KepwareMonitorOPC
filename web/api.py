import os
import csv
import json
import asyncio
import logging
import configparser
from contextlib import asynccontextmanager
from pathlib import Path
from io import StringIO

from fastapi import FastAPI, Request, Form, Query
from fastapi.responses import (
    HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import app_config
import app_logging
import timeutil
import webhook_service
import worker_status
from db_service import DatabaseService
from kepware_gateway import GatewayClient, gateway_servers
from web.auth import SessionManager, get_current_user, require_admin

WEB_DIR = os.path.dirname(os.path.abspath(__file__))

@asynccontextmanager
async def lifespan(_app):
    """網站程序啟動時，自己準備設定、資料庫與登入工具（不依賴背景服務；測試先呼叫 init_app 就會略過）。"""
    if db_service is None:
        _init_from_environment()
    yield


api_app = FastAPI(title="Kepware Monitor", docs_url=None, redoc_url=None, lifespan=lifespan)
api_app.mount("/static", StaticFiles(directory=os.path.join(WEB_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(WEB_DIR, "templates"))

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
    不在前綴下的路徑一律回 404。"""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        prefix = _prefix
        if prefix and scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if path == prefix or path.startswith(prefix + "/"):
                # ASGI 規格：path 保留完整路徑（含前綴），root_path 指出前綴；Starlette 路由與靜態檔
                # 依 root_path 自己切掉前綴，產生的網址也會帶前綴
                scope = dict(scope)
                scope["root_path"] = prefix
            else:
                if scope["type"] == "http":
                    await send({"type": "http.response.start", "status": 404,
                                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                    await send({"type": "http.response.body", "body": b"Not Found"})
                return
        await self.inner(scope, receive, send)

# 啟動時準備（見 _init_from_environment；測試用 init_app 注入）
session_mgr: SessionManager = None
db_service = None
config: configparser.ConfigParser = None


def init_app(_session_mgr, _db_service, _config):
    """注入共用元件（測試用；正式執行由 _init_from_environment 依環境變數準備）。"""
    global session_mgr, db_service, config
    session_mgr = _session_mgr
    db_service = _db_service
    config = _config


def _init_from_environment():
    """依環境變數準備：settings.ini、log、登入檢查、資料庫連線。設定有誤時直接結束並說明原因。"""
    cfg = configparser.ConfigParser()
    path = app_config.settings_file()
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            cfg.read_file(f)
    except FileNotFoundError:
        raise SystemExit(f"找不到設定檔 {path}，請確認 .env 的 MONITOR_SETTINGS_FILE")
    app_logging.setup_logging("kepware_monitor_web.log", app_config.log_dir(cfg),
                              debug=cfg.getboolean("Log", "Debug", fallback=False))
    app_config.validate_auth_settings()
    database_url = app_config.database_url()
    if not database_url:
        raise SystemExit("未設定 DATABASE_URL，無法連線資料庫（請見 .env.example）")
    init_app(SessionManager(), DatabaseService(database_url), cfg)
    logging.info(f"網站已啟動（版本 {app_config.APP_VERSION}，AUTH_MODE={app_config.AUTH_MODE}）")


# ===========================================
# 共用 helper
# ===========================================

def _user_or_redirect(request: Request):
    """取得當前使用者，未登入則回傳重導向"""
    user = get_current_user(request, session_mgr)
    if not user:
        return None, RedirectResponse(_prefix + "/login", status_code=302)
    return user, None


def _admin_or_403(request: Request):
    """要求 admin，否則回傳 403"""
    user = get_current_user(request, session_mgr)
    if not user:
        return None, RedirectResponse(_prefix + "/login", status_code=302)
    if user["role"] != "admin":
        return None, HTMLResponse("權限不足", status_code=403)
    return user, None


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
# 登入 / 登出
# ===========================================

def _interim_login(username):
    """過渡期的登入：只有開發用的 mock 模式可用（任何帳號都以管理員登入）。
    AD 帳密與 Windows SSO 於後續階段實作，屆時取代這個函式。"""
    username = (username or "").strip()
    if not username or app_config.AUTH_MODE != "mock" or app_config.APP_ENV == "production":
        return None
    return {"id": 0, "username": username, "role": "admin", "display_name": username}


@api_app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = ""):
    return templates.TemplateResponse(request, "login.html", {
        "error": error,
    })


@api_app.post("/login")
async def login_submit(request: Request,
                        username: str = Form(...),
                        password: str = Form(...)):
    user_data = _interim_login(username)
    if not user_data:
        return templates.TemplateResponse(request, "login.html", {
            "error": "登入功能改造中：目前只有開發用的 mock 模式（AUTH_MODE=mock）可登入，AD 登入將於後續版本提供",
        })
    session_id = session_mgr.create_session(user_data)
    response = RedirectResponse(_prefix + "/", status_code=302)
    response.set_cookie("session_id", session_id, httponly=True, max_age=28800, samesite="lax",
                        secure=app_config.SESSION_COOKIE_SECURE, path=_prefix or "/")
    return response


@api_app.get("/logout")
async def logout(request: Request):
    session_id = request.cookies.get("session_id")
    if session_id:
        session_mgr.destroy_session(session_id)
    response = RedirectResponse(_prefix + "/login", status_code=302)
    response.delete_cookie("session_id", path=_prefix or "/")
    return response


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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    return JSONResponse(_dashboard_snapshot())


def _check_interval():
    return config.getint("Monitor", "intervalSeconds", fallback=600) if config else 600


def _dashboard_snapshot():
    """看板資料：背景服務每輪寫進資料庫的設備與連線狀態。"""
    connections = {c["server_name"]: {"connected": c["is_connected"]}
                   for c in db_service.list_connection_status()}
    interval = _check_interval()
    last = db_service.status_last_update()
    # 一輪監控可能比間隔更久（斷線重連會多花時間），所以寬限兩個間隔再加 3 分鐘才算過期
    stale = last is None or (timeutil.now_utc() - last).total_seconds() > 2 * interval + 180
    return {
        "devices": db_service.list_device_status(),
        "connections": connections,
        "check_interval": interval,
        "timestamp": timeutil.format_local(timeutil.now_utc()),
        "status_time": timeutil.format_local(last) or "",
        "stale": stale,
    }


@api_app.get("/api/dashboard/sse")
async def api_dashboard_sse(request: Request):
    """SSE 即時推送監控狀態，頻率同步監控間隔"""
    user = get_current_user(request, session_mgr)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    try:
        body = await request.json()
        sections = body.get("sections", {})

        sensitive_keys = {"password", "token", "secret"}

        # 記錄原始 key 大小寫（configparser 預設會轉小寫）
        config_path = str(app_config.settings_file())
        original_lines = []
        if os.path.exists(config_path):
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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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

@api_app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return err
    return templates.TemplateResponse(request, "users.html", {
        "user": user,
    })


_USERS_GONE = {"error": "使用者管理改版中：登入改為 AD 帳號，人員與角色由「人員與權限」名單維護（後續版本提供）"}


@api_app.get("/api/users")
async def api_users_get(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(_USERS_GONE, status_code=501)


@api_app.post("/api/users")
async def api_users_create(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(_USERS_GONE, status_code=501)


@api_app.put("/api/users/{user_id}")
async def api_users_update(request: Request, user_id: int):
    user, err = _admin_or_403(request)
    if err:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(_USERS_GONE, status_code=501)


@api_app.delete("/api/users/{user_id}")
async def api_users_delete(request: Request, user_id: int):
    user, err = _admin_or_403(request)
    if err:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(_USERS_GONE, status_code=501)


# ===========================================
# 修改自己的密碼（改用 AD 後不再有本系統密碼）
# ===========================================

@api_app.post("/api/change-password")
async def api_change_password(request: Request):
    user, redir = _user_or_redirect(request)
    if redir:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse({"error": "登入改為 AD 帳號後，請在 AD 變更密碼"}, status_code=501)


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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    server_name = request.query_params.get("server_name")
    rows = db_service.query_backups(server_name=server_name)
    return JSONResponse({"data": rows})


@api_app.get("/api/kepware/backup/schedule")
async def api_backup_schedule_get(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    return JSONResponse(db_service.get_backup_schedule())


@api_app.post("/api/kepware/backup/schedule")
async def api_backup_schedule_post(request: Request):
    user, err = _admin_or_403(request)
    if err:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)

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
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    for row in db_service.list_backup_requests(limit=50):
        if row["id"] == request_id:
            return JSONResponse({"ok": True, "status": row["status"], "error": row["error_msg"]})
    return JSONResponse({"ok": False, "error": "找不到這筆請求"}, status_code=404)


# uvicorn 啟動的進入點（deployment.json 的 web.entry）：路由在 api_app，外面包一層處理 URL_PREFIX
app = PrefixMiddleware(api_app)
