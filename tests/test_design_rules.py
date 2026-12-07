"""網頁設計規範（Design System）的靜態檢查：防止介面改回違規寫法。

只檢查「看檔案就能判斷」的規則；版面是否溢出、視覺是否正確，要用真實瀏覽器看
（見 docs/manual/04-設計決策與假設.md 的 D19）。
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DS_CSS = ROOT / "Design System" / "colors_and_type.css"
SITE_CSS = ROOT / "web" / "static" / "css" / "style.css"
TEMPLATES = sorted((ROOT / "web" / "templates").glob("*.html"))
APP_JS = ROOT / "web" / "static" / "js" / "app.js"
FONT_DIR = ROOT / "web" / "static" / "fonts"


def _read(path):
    return path.read_text(encoding="utf-8")


def _root_tokens(css):
    """:root 區塊裡的 --變數 → 值（空白正規化、小寫）。"""
    tokens = {}
    for block in re.findall(r":root\s*\{([^}]*)\}", css):
        for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block):
            tokens[name] = re.sub(r"\s+", " ", value.strip()).lower()
    return tokens


# ---------------------------------------------------------------- 設計變數

@pytest.mark.skipif(not DS_CSS.exists(), reason="沒有 Design System 資料夾")
def test_design_tokens_match_design_system():
    ds, site = _root_tokens(_read(DS_CSS)), _root_tokens(_read(SITE_CSS))
    assert ds, "解析不到 Design System 的 :root 變數"
    missing = sorted(set(ds) - set(site))
    different = sorted(n for n in ds if n in site and ds[n] != site[n])
    assert not missing, f"style.css 缺少規範的設計變數：{missing}"
    assert not different, "設計變數與規範的值不同：" + "; ".join(
        f"{n}（規範 {ds[n]} / 網站 {site[n]}）" for n in different)


def test_no_hardcoded_hex_colors_outside_root():
    """顏色一律用變數。唯一例外：規範範例套件自己的 .log 區顏色（見 D19）。"""
    css = re.sub(r":root\s*\{[^}]*\}", "", _read(SITE_CSS))
    offenders = []
    for lineno, line in enumerate(css.splitlines(), 1):
        if re.search(r"#[0-9a-fA-F]{3,8}\b", line) and not re.match(r"\s*\.log\b", line):
            offenders.append(f"style.css 第 {lineno} 行：{line.strip()[:80]}")
    assert not offenders, "請改用設計變數：\n" + "\n".join(offenders)


# ------------------------------------------------------- 離線（內網不連外）

def test_no_external_resources():
    """內網連不到外網：CSS、JS、模板都不能引用外部網址（SVG 的 xmlns 不算）。"""
    offenders = []
    for path in [SITE_CSS, APP_JS, *TEMPLATES]:
        text = _read(path)
        if "@import" in text:
            offenders.append(f"{path.name}: @import")
        for url in re.findall(r"https?://[^\s'\"<>)]+", text):
            if "www.w3.org" in url:
                continue
            offenders.append(f"{path.name}: {url}")
    assert not offenders, "不得引用外部網址：" + "; ".join(offenders)


def test_font_files_exist_with_licenses():
    css = _read(SITE_CSS)
    files = re.findall(r"url\(['\"]?\.\./fonts/([^'\")]+)['\"]?\)", css)
    assert files, "style.css 沒有本機 @font-face"
    missing = [f for f in files if not (FONT_DIR / f).is_file()]
    assert not missing, f"字型檔不存在：{missing}"
    for lic in ("LICENSE-Inter.txt", "LICENSE-JetBrainsMono.txt"):
        assert (FONT_DIR / lic).is_file(), f"缺授權檔 {lic}"


# ------------------------------------------------------- 模板與互動

def test_no_symbols_or_emoji_as_ui_chrome():
    """規範：介面不用表情或符號當圖示（改用 Lucide）。允許出現在 Jinja 註解與文字說明的中文標點。"""
    pattern = re.compile("[＋✓✗✔✘•→←▲▼●○★☆☀-➿\U0001F300-\U0001FAFF]|&middot;|&bull;")
    offenders = []
    for path in [*TEMPLATES, APP_JS]:
        text = re.sub(r"\{#.*?#\}|<!--.*?-->", "", _read(path), flags=re.S)       # Jinja 與 HTML 註解（使用者看不到）
        text = re.sub(r"(?m)^\s*//.*$", "", text)                       # JS 單行註解
        for lineno, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()[:70]}")
    assert not offenders, "請改用 Lucide 圖示或文字：\n" + "\n".join(offenders)


def test_no_clickable_div_or_span():
    """能點的東西要用 button 或 a（鍵盤可操作）。"""
    offenders = []
    for path in TEMPLATES:
        for lineno, line in enumerate(_read(path).splitlines(), 1):
            if re.search(r"<(div|span|td|tr|li)\b[^>]*\sonclick=", line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()[:80]}")
    assert not offenders, "請改用 <button> 或 <a>：\n" + "\n".join(offenders)


def test_modals_are_accessible():
    """每個 Modal：role=dialog、aria-modal、aria-labelledby 指向存在的標題，關閉鈕有 aria-label。"""
    seen = 0
    for path in TEMPLATES:
        text = _read(path)
        for box in re.findall(r'<div class="modal-box"[^>]*>', text):
            seen += 1
            assert 'role="dialog"' in box and 'aria-modal="true"' in box, f"{path.name}: {box}"
            m = re.search(r'aria-labelledby="([^"]+)"', box)
            assert m and f'id="{m.group(1)}"' in text, f"{path.name}: aria-labelledby 指向不存在的 id"
        for btn in re.findall(r'<button[^>]*class="modal-close"[^>]*>', text):
            assert 'aria-label="關閉"' in btn and 'type="button"' in btn, f"{path.name}: {btn}"
    assert seen >= 2, "應該至少檢查到人員與憑證兩個 Modal"


def test_tabs_are_buttons():
    for path in TEMPLATES:
        for tag in re.findall(r'<(\w+)[^>]*class="[^"]*\bctab\b[^"]*"', _read(path)):
            assert tag == "button", f"{path.name}: 頁籤要用 <button role=tab>，不是 <{tag}>"


def test_static_assets_have_cache_busting_version():
    """所有模板（含不繼承 base 的登入頁）引用 style.css、app.js 都要帶 ?v=，且版本一致。"""
    versions = {}
    for path in TEMPLATES:
        for name, ver in re.findall(r"static/(?:css|js)/(style\.css|app\.js)(\?v=\w+)?", _read(path)):
            assert ver, f"{path.name}: {name} 沒有 ?v= 版本參數"
            versions.setdefault(name, set()).add(ver)
    assert {"style.css", "app.js"} <= set(versions), "模板應該引用 style.css 與 app.js"
    assert all(len(v) == 1 for v in versions.values()), f"各頁面引用的版本不一致：{versions}"


def test_theme_and_drawer_logic_is_inline_in_base_template():
    """專案規則：主題與導覽互動邏輯 inline 在 HTML，不放外部 JS（避免載入順序問題）。"""
    base = _read(ROOT / "web" / "templates" / "base.html")
    assert "menuToggle" in base and "sidebarScrim" in base
    assert 'name="color-scheme" content="dark"' in base
    assert "menuToggle" not in _read(APP_JS), "抽屜邏輯不應放進 app.js"


def test_js_helpers_log_errors_to_console():
    """專案規則：JS helper 失敗要有 console 輸出，不要靜默。"""
    js = _read(APP_JS)
    assert "console.error" in js or "console.warn" in js
