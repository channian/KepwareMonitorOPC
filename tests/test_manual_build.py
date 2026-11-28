"""
針對 docs/manual/tools/build_html.py（手冊 Markdown -> 單一離線 HTML）的測試。

範例 Markdown 一律建在 tmp_path，不會動到 docs/manual/ 內的實際手冊。
"""
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("markdown")

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docs" / "manual" / "tools" / "build_html.py"

_spec = importlib.util.spec_from_file_location("build_html", SCRIPT)
build_html = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_html)

TITLE = "手冊 <測試> & 標題"

SAMPLE = {
    "README.md": (
        "# 總覽\n\n"
        "請見 [待確認](待確認事項.md)，以及 [備份](03-維運手冊.md#備份與還原)。\n"
        "外部連結：[官網](https://example.com/docs?a=1&b=2)。\n\n"
        "## 概述\n\nREADME 的概述。\n"
    ),
    "01-系統概述.md": (
        "# 系統概述\n\n"
        "## 概述\n\n系統概述的內文。\n\n"
        "### 元件表\n\n"
        "| 名稱 | 說明 |\n|---|---|\n| Monitor | 監控 |\n\n"
        "```python\nprint('a < b & c')\n```\n\n"
        "> 引用區塊\n\n"
        "- 項目一\n- 項目二\n\n"
        "## a < b & c\n\n標題含特殊字元。\n\n"
        "## 設定\n\n英文 Kepware 與 KEPWARE。\n"
    ),
    "02-使用者手冊.md": (
        "# 使用者手冊\n\n"
        "## 概述\n\n回到[本檔概述](#概述)；看[維運概述](03-維運手冊.md#概述)；"
        "看[整份待確認](./待確認事項.md)。\n"
    ),
    "03-維運手冊.md": (
        "# 維運手冊\n\n## 概述\n\n維運概述。\n\n## 備份與還原\n\n備份步驟。\n"
    ),
    "待確認事項.md": "# 待確認事項\n\n- 事項一\n",
}


def _write(folder, files):
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")


def _run(source, output, *extra):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(source), "--output", str(output), *extra],
        capture_output=True, text=True, encoding="utf-8",
    )


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    base = tmp_path_factory.mktemp("manual")
    src = base / "src"
    _write(src, SAMPLE)
    (src / "額外筆記.md").write_text("# 不納入\n", encoding="utf-8")
    out = base / "新資料夾" / "dist" / "manual.html"   # 輸出資料夾不存在，應自動建立
    proc = _run(src, out, "--title", TITLE)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return {"proc": proc, "out": out, "html": out.read_text(encoding="utf-8"), "base": base}


def _ids(html):
    return re.findall(r'\bid="([^"]*)"', html)


def test_單一檔案且自動建立輸出資料夾(built):
    out = built["out"]
    assert out.is_file()
    assert [p.name for p in out.parent.iterdir()] == ["manual.html"]


def test_頁面骨架與產生註解(built):
    html = built["html"]
    assert html.startswith("<!-- 本檔由 docs/manual/tools/build_html.py 產生，請勿手改；要修改請改 Markdown 後重新轉換。 -->")
    assert '<html lang="zh-Hant">' in html
    assert '<meta charset="utf-8">' in html
    assert 'name="viewport"' in html
    assert "prefers-color-scheme: dark" in html
    assert "@media print" in html
    footer = re.search(r'<footer class="page-foot">(.*?)</footer>', html, re.S).group(1)
    assert "請勿手改" in footer and re.search(r"產生時間：\d{4}-\d{2}-\d{2}", footer)


def test_有目錄_搜尋框_details_與展開收合按鈕(built):
    html = built["html"]
    assert '<nav id="toc"' in html
    assert 'id="q"' in html and 'id="q-clear"' in html
    assert "<details" in html and html.count("<details") == html.count("</details>")
    assert 'id="expand-all"' in html and 'id="collapse-all"' in html
    # 目錄依檔案分組，並列出 h1/h2/h3
    assert html.count('class="toc-group"') == 5
    assert 'class="toc-item lvl3' in html and 'class="toc-item lvl1' in html


def test_h2_h3_區段巢狀包成_details(built):
    html = built["html"]
    m = re.search(r'<h3 id="doc-2-元件表">', html)
    assert m
    before = html[:m.start()]
    # h3 位於 h2「概述」的 details 之內（開啟的 details 數大於已關閉的）
    assert before.count("<details") - before.count("</details>") == 2


def test_沒有任何外部資源參照(built):
    html = built["html"]
    ext = re.compile(r"""^\s*(?:https?:)?//""", re.I)
    for m in re.finditer(r"<script\b[^>]*\bsrc\s*=\s*[\"']([^\"']*)", html, re.I):
        assert not ext.match(m.group(1)), m.group(0)
    for m in re.finditer(r"<link\b[^>]*\bhref\s*=\s*[\"']([^\"']*)", html, re.I):
        assert not ext.match(m.group(1)), m.group(0)
    for m in re.finditer(r"<img\b[^>]*\bsrc\s*=\s*[\"']([^\"']*)", html, re.I):
        assert not ext.match(m.group(1)), m.group(0)
    style = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", html, re.S | re.I))
    assert "@import" not in style.lower()
    assert "url(" not in style.lower()
    assert "<script src" not in html.lower() and "<link " not in html.lower()
    # 內嵌 JS 不含任何外部網址
    script = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I))
    assert "http://" not in script and "https://" not in script
    assert "eval(" not in script and "innerHTML" not in script


def test_跨檔連結改寫成單頁錨點(built):
    html = built["html"]
    ids = set(_ids(html))
    assert 'href="#doc-7"' in html              # 待確認事項.md -> 檔案錨點（編號依固定順序，缺檔不影響）
    assert "待確認事項.md)" not in html and 'href="待確認事項.md"' not in html
    assert 'href="./待確認事項.md"' not in html
    assert 'href="#doc-4-備份與還原"' in html     # 03-維運手冊.md#備份與還原
    assert 'href="#doc-4-概述"' in html           # 03-維運手冊.md#概述 -> 維運手冊的概述，不是別檔的
    assert 'href="#doc-3-概述"' in html           # 同檔 #概述 -> 改寫後 id
    assert not re.search(r'<a [^>]*href="[^"#]*\.md', html)   # 不再有指向 .md 的連結
    for target in re.findall(r'<a [^>]*href="#([^"]+)"', html):
        assert target in ids, target


def test_不同檔案同名標題_id_全文唯一(built):
    ids = _ids(built["html"])
    assert len(ids) == len(set(ids))
    overview = [i for i in ids if i.endswith("-概述")]
    assert len(overview) == 4 and len(set(overview)) == 4


def test_中文標題_id_非空(built):
    for hid in re.findall(r'<h[1-6] id="([^"]*)"', built["html"]):
        slug = hid.split("-", 2)[2]
        assert slug, hid
    assert 'id="doc-2-設定"' in built["html"]


def test_同檔重複標題與純符號標題仍唯一(tmp_path):
    src, out = tmp_path / "s", tmp_path / "o.html"
    _write(src, {"README.md": "# T\n\n## 重複\n\na\n\n## 重複\n\nb\n\n## !!!\n\nc\n\n## 重複\n\nd\n"})
    assert _run(src, out).returncode == 0
    ids = re.findall(r'<h2 id="([^"]*)"', out.read_text(encoding="utf-8"))
    assert len(ids) == 4 and len(set(ids)) == 4 and all(not i.endswith("-") for i in ids)
    assert ids[2].startswith("doc-1-section")


def test_缺檔只警告不失敗(built):
    proc = built["proc"]
    text = proc.stdout + proc.stderr
    assert "警告：缺少來源檔案 04-設計決策與假設.md" in text
    assert "警告：缺少來源檔案 05-版本與變更.md" in text
    assert "額外筆記.md" in text and "未納入" in text
    assert "額外筆記" not in built["html"]


def test_全部缺檔會非零結束(tmp_path):
    src = tmp_path / "empty"
    src.mkdir()
    (src / "隨便.md").write_text("# x\n", encoding="utf-8")
    out = tmp_path / "o" / "manual.html"
    proc = _run(src, out)
    assert proc.returncode != 0
    assert "找不到任何可轉換的來源檔案" in proc.stderr
    assert not out.exists()


def test_來源資料夾不存在會非零結束(tmp_path):
    proc = _run(tmp_path / "nope", tmp_path / "o.html")
    assert proc.returncode != 0 and "來源資料夾不存在" in proc.stderr


def test_表格與程式碼區塊被轉換(built):
    html = built["html"]
    assert '<div class="table-wrap">' in html and "<table>" in html
    assert "<th>名稱</th>" in html and "<td>Monitor</td>" in html
    assert '<pre><code class="language-python">' in html
    assert "print(&#x27;a &lt; b &amp; c&#x27;)" in html or "print('a &lt; b &amp; c')" in html
    assert "<blockquote>" in html and "<li>項目一</li>" in html
    assert "| 名稱 |" not in html and "```" not in html


def test_標題與_title_含特殊字元會_escape(built):
    html = built["html"]
    assert "<title>手冊 &lt;測試&gt; &amp; 標題</title>" in html
    assert "手冊 <測試>" not in html
    assert '<h2 id="doc-2-a-b-c">a &lt; b &amp; c</h2>' in html
    toc = re.search(r'<nav id="toc".*?</nav>', html, re.S).group(0)
    assert ">a &lt; b &amp; c</a>" in toc
    assert "a < b" not in toc


def test_外部連結有_rel_與_target(built):
    html = built["html"]
    m = re.search(r'<a [^>]*href="https://example\.com/docs\?a=1&amp;b=2"[^>]*>', html)
    assert m, "外部連結不見了"
    assert 'rel="noopener noreferrer"' in m.group(0) and 'target="_blank"' in m.group(0)
    # 內部錨點不加 target
    for a in re.findall(r'<a [^>]*href="#[^"]*"[^>]*>', html):
        assert "target=" not in a


def test_缺檔連結與壞錨點只警告不失敗(tmp_path):
    src, out = tmp_path / "s", tmp_path / "o.html"
    _write(src, {"README.md": "# T\n\n[去 04](04-設計決策與假設.md) [壞錨點](#不存在) [他檔](別的.md)\n"})
    proc = _run(src, out)
    assert proc.returncode == 0
    text = proc.stdout + proc.stderr
    assert "指向缺少的檔案" in text and "找不到對應標題" in text and "未納入手冊的 Markdown" in text


def test_原始_html_允許通過(tmp_path):
    src, out = tmp_path / "s", tmp_path / "o.html"
    _write(src, {"README.md": "# T\n\n<div class=\"note\">原始 <b>HTML</b></div>\n\n```html\n<h2>不要被當標題</h2>\n```\n"})
    assert _run(src, out).returncode == 0
    html = out.read_text(encoding="utf-8")
    assert '<div class="note">原始 <b>HTML</b></div>' in html
    assert "&lt;h2&gt;不要被當標題&lt;/h2&gt;" in html


def test_預設路徑以專案根目錄為基準():
    assert build_html.PROJECT_ROOT == ROOT
    assert build_html.DEFAULT_SOURCE == ROOT / "docs" / "manual"
    assert build_html.DEFAULT_OUTPUT == ROOT / "docs" / "manual" / "dist" / "manual.html"
    assert build_html.MANUAL_FILES[0] == "README.md" and build_html.MANUAL_FILES[-1] == "待確認事項.md"
    # 附錄排在手冊檔案之後
    assert build_html.SOURCE_FILES[:len(build_html.MANUAL_FILES)] == build_html.MANUAL_FILES
    assert build_html.SOURCE_FILES[len(build_html.MANUAL_FILES):] == list(build_html.APPENDIX_FILES)


def test_slugify_支援中文且不為空():
    assert build_html.slugify("備份與還原") == "備份與還原"
    assert build_html.slugify("Hello World!") == "hello-world"
    assert build_html.slugify("!!!") == "section"
    assert build_html.slugify("  ") == "section"


def test_不依賴目前工作目錄(tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    src = tmp_path / "s"
    _write(src, {"README.md": "# T\n"})
    out = tmp_path / "o.html"
    proc = subprocess.run([sys.executable, str(SCRIPT), "--source", str(src), "--output", str(out)],
                          capture_output=True, text=True, encoding="utf-8", cwd=str(other))
    assert proc.returncode == 0 and out.is_file()


def test_缺_markdown_套件時印出中文提示並非零結束(tmp_path):
    # 用一個會讓 import markdown 失敗的目錄蓋住真正的套件
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "markdown.py").write_text("raise ImportError('blocked for test')\n", encoding="utf-8")
    src = tmp_path / "s"
    _write(src, {"README.md": "# T\n"})
    env = {"PYTHONPATH": str(fake), "PATH": ""}
    proc = subprocess.run([sys.executable, str(SCRIPT), "--source", str(src), "--output", str(tmp_path / "o.html")],
                          capture_output=True, text=True, encoding="utf-8", env=env)
    assert proc.returncode != 0
    assert "pip install markdown" in proc.stderr + proc.stdout


# ------------------------------------------------------------------ 附錄（資料字典）

def _write_appendix(tmp_path):
    """來源在 tmp/s，附錄在 tmp/db/data-dictionary.md（對應真實專案的 docs/manual 與 docs/db）。"""
    db = tmp_path / "db"
    db.mkdir()
    (db / "data-dictionary.md").write_text(
        "# 資料字典\n\n## 監控紀錄\n\n| 欄位 | 說明 |\n|---|---|\n| `server_name` | Kepware 名稱 |\n",
        encoding="utf-8")


def test_附錄被納入且手冊內連到它的連結改成單頁錨點(tmp_path):
    src, out = tmp_path / "s", tmp_path / "o.html"
    _write(src, {"README.md": "# T\n\n看 [資料字典](../db/data-dictionary.md)\n"})
    _write_appendix(tmp_path)
    proc = _run(src, out)
    assert proc.returncode == 0
    html = out.read_text(encoding="utf-8")
    assert "Kepware 名稱" in html                       # 附錄內容真的收進單檔
    assert 'href="../db/data-dictionary.md"' not in html  # 不再是離線點不開的死連結
    assert "指向未納入手冊的 Markdown" not in proc.stdout + proc.stderr


def test_沒有附錄時不警告也不失敗(tmp_path):
    src, out = tmp_path / "s", tmp_path / "o.html"
    _write(src, {"README.md": "# T\n\n內容\n"})
    proc = _run(src, out)
    assert proc.returncode == 0
    assert "data-dictionary" not in proc.stdout + proc.stderr


def test_附錄標題與手冊標題_id_仍然唯一(tmp_path):
    src, out = tmp_path / "s", tmp_path / "o.html"
    _write(src, {"README.md": "# T\n\n## 監控紀錄\n\n內容\n"})
    _write_appendix(tmp_path)                           # 附錄也有「監控紀錄」標題
    assert _run(src, out).returncode == 0
    ids = re.findall(r'\bid="([^"]+)"', out.read_text(encoding="utf-8"))
    assert len(ids) == len(set(ids))
