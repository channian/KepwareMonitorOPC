#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 docs/manual/ 的手冊 Markdown 轉成「單一離線 HTML」。

Markdown 是唯一來源（可直接貼進公司的類 Notion 系統）；本腳本產生的 HTML 只是
給人離線瀏覽的產出物，不可手改，要修改請改 Markdown 後重新執行本腳本。

用法：
    python docs/manual/tools/build_html.py [--source docs/manual]
        [--output docs/manual/dist/manual.html] [--title 標題]

預設路徑以「本腳本所在位置推算的專案根目錄」為基準，不依賴目前工作目錄；
明確指定的相對路徑則依一般慣例相對於目前工作目錄。

安全說明（請留意）：
    Markdown 內文裡的原始 HTML 會「原樣通過」、不做消毒。理由是手冊的作者就是
    我們自己，來源 Markdown 是受信任的內容。若日後要納入外部人員撰寫的內容，
    必須先加上消毒（例如 bleach）再轉換。標題、檔名、--title 等由本腳本自行
    輸出到 HTML 的文字則一律做 HTML escape；頁面內的 JS 不使用 eval，
    也不用 innerHTML 組字串（搜尋字串只經由 textContent / DOM API 處理）。

相依：僅 Python 標準函式庫與 `markdown` 套件（pip install markdown，僅開發端需要）。
"""
from __future__ import annotations

import argparse
import datetime
import html
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote

try:
    import markdown  # type: ignore
except ImportError:  # 於 main()/build_manual() 內輸出清楚的中文提示
    markdown = None

# 專案根目錄：docs/manual/tools/build_html.py -> parents[3]
PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SOURCE = PROJECT_ROOT / "docs" / "manual"
DEFAULT_OUTPUT = DEFAULT_SOURCE / "dist" / "manual.html"
DEFAULT_TITLE = "Kepware Monitor OPC 手冊"

# 來源檔案與順序（固定）
MANUAL_FILES = [
    "README.md",
    "01-系統概述.md",
    "02-使用者手冊.md",
    "03-維運手冊.md",
    "04-設計決策與假設.md",
    "05-版本與變更.md",
    "待確認事項.md",
]

# 附錄：不在來源資料夾內、但單檔 HTML 需要一併收錄的檔案。
# 手冊內會連到它（例如資料字典），但離線單檔裡連到別的檔案是點不開的，所以直接納入。
# 鍵＝手冊內被連結時的檔名；值＝相對於來源資料夾的實際路徑。附錄是選用的：找不到就略過，不警告。
APPENDIX_FILES = {
    "data-dictionary.md": "../db/data-dictionary.md",
}

SOURCE_FILES = MANUAL_FILES + list(APPENDIX_FILES)

GENERATED_NOTICE = ("本檔由 docs/manual/tools/build_html.py 產生，請勿手改；"
                    "要修改請改 Markdown 後重新轉換。")

EXIT_NO_SOURCE = 1
EXIT_NO_MARKDOWN = 2

MARKDOWN_MISSING_MESSAGE = ("錯誤：找不到 Python 套件 markdown，無法轉換。"
                            "請先執行：pip install markdown")


class ManualBuildError(Exception):
    """可預期的建置錯誤，訊息為給使用者看的中文。"""

    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = exit_code


# ---------------------------------------------------------------- Markdown 轉換

_HEADING_TAG = re.compile(r"^h([1-6])$")


def _make_markdown():
    """建立轉換器。段落收合與表格外框在 treeprocessor 內完成，以免誤判巢狀結構。"""
    from markdown.extensions import Extension
    from markdown.treeprocessors import Treeprocessor
    import xml.etree.ElementTree as ET

    class SectionTreeprocessor(Treeprocessor):
        """h2/h3 區段包成 <details open>；<table> 外包可橫向捲動的容器。

        標題 id 先放暫時佔位（__h<n>__ 為最上層標題、__x<n>__ 為巢狀標題），
        待整份 HTML 產生後再統一換成全文唯一的 id。
        """

        def run(self, root):
            self._wrap_tables(root)
            counter = 0
            top_ids = {id(c) for c in root}
            for el in root.iter():
                if isinstance(el.tag, str) and _HEADING_TAG.match(el.tag):
                    counter += 1
                    kind = "h" if id(el) in top_ids else "x"
                    el.set("id", "__%s%d__" % (kind, counter))

            top = []
            stack = []  # (level, 該區段的 body 元素)
            for el in list(root):
                m = _HEADING_TAG.match(el.tag) if isinstance(el.tag, str) else None
                level = int(m.group(1)) if m else 0
                if level in (2, 3):
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    details = ET.Element("details", {"class": "sec", "open": "open"})
                    summary = ET.SubElement(details, "summary")
                    summary.append(el)
                    body = ET.SubElement(details, "div", {"class": "sec-body"})
                    (stack[-1][1].append if stack else top.append)(details)
                    stack.append((level, body))
                    continue
                if level == 1:
                    stack.clear()
                (stack[-1][1].append if stack else top.append)(el)
            for child in list(root):
                root.remove(child)
            root.extend(top)

        def _wrap_tables(self, parent):
            for i, child in enumerate(list(parent)):
                if not isinstance(child.tag, str):
                    continue
                if child.tag == "table":
                    wrap = ET.Element("div", {"class": "table-wrap"})
                    wrap.append(child)
                    parent.remove(child)
                    parent.insert(i, wrap)
                else:
                    self._wrap_tables(child)

    class ManualExtension(Extension):
        def extendMarkdown(self, md):
            # 優先序 15：在 inline 處理（20）之後、prettify（10）之前
            md.treeprocessors.register(SectionTreeprocessor(md), "manual_sections", 15)

    return markdown.Markdown(
        extensions=["tables", "fenced_code", "sane_lists", ManualExtension()],
        output_format="html",
    )


# ------------------------------------------------------------------- 標題與 id

_TAG_RE = re.compile(r"<[^>]+>")
_HEADING_OUT_RE = re.compile(r'<h([1-6]) id="__([hx])\d+__">(.*?)</h\1>', re.S)


def slugify(text):
    """GitHub 風格 slug：保留各語系文字（含中文）、數字、底線、連字號。

    結果不會是空字串（全為符號時回傳 "section"）。
    """
    s = unicodedata.normalize("NFKC", text).strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"\s+", "-", s).strip("-")
    return s or "section"


def _norm(text):
    return unicodedata.normalize("NFKC", text).strip().lower()


def _ascii_slug(text):
    """Python-Markdown toc 擴充的預設 slug（中文會被濾成空字串，僅供連結對應）。"""
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^\w\s-]", "", s).strip().lower()
    return re.sub(r"[-\s]+", "-", s)


class Heading:
    __slots__ = ("level", "title", "id", "nav")

    def __init__(self, level, title, hid, nav):
        self.level, self.title, self.id, self.nav = level, title, hid, nav


class Doc:
    """一份來源檔案的轉換結果。"""

    def __init__(self, index, name, html_body, headings, keymap):
        self.index = index          # 1-based，依 SOURCE_FILES 位置，id 穩定
        self.name = name
        self.html = html_body
        self.headings = headings
        self.keymap = keymap        # 正規化後的連結錨點 -> 最終 id

    @property
    def anchor(self):
        return "doc-%d" % self.index

    @property
    def label(self):
        return self.name[:-3] if self.name.lower().endswith(".md") else self.name


def render_doc(index, name, text, used_ids):
    md = _make_markdown()
    raw = md.convert(text)
    headings = []
    keymap = {}
    slug_count = {}
    ascii_count = {}

    def register(key, hid):
        if key:
            keymap.setdefault(_norm(key), hid)

    def repl(m):
        level = int(m.group(1))
        nav = m.group(2) == "h"
        inner = m.group(3)
        title = html.unescape(_TAG_RE.sub("", inner)).strip()
        slug = slugify(title)
        hid = base = "doc-%d-%s" % (index, slug)
        n = 1
        while hid in used_ids:  # 同檔同名、或與其他 id 撞到時加流水號
            n += 1
            hid = "%s-%d" % (base, n)
        used_ids.add(hid)
        headings.append(Heading(level, title, hid, nav))

        # 連結對應：與 GitHub 一樣，同檔重複標題為 slug、slug-1、slug-2…
        c = slug_count.get(slug, 0)
        slug_count[slug] = c + 1
        register(slug if c == 0 else "%s-%d" % (slug, c), hid)
        register(title, hid)
        register(_norm(title).replace(" ", "-"), hid)
        a = _ascii_slug(title)
        if a:
            ac = ascii_count.get(a, 0)
            ascii_count[a] = ac + 1
            register(a if ac == 0 else "%s_%d" % (a, ac), hid)
        register(hid, hid)
        return '<h%d id="%s">%s</h%d>' % (level, html.escape(hid, quote=True), inner, level)

    body = _HEADING_OUT_RE.sub(repl, raw)
    return Doc(index, name, body, headings, keymap)


# ------------------------------------------------------------------ 連結改寫

_A_TAG_RE = re.compile(r"<a\b([^>]*)>", re.I)
_HREF_RE = re.compile(r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
_TARGET_REL_RE = re.compile(r"""\s(?:target|rel)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.I)
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)


def _resolve_fragment(doc, frag):
    frag = unquote(frag)
    return doc.keymap.get(_norm(frag)) or doc.keymap.get(_norm(frag).replace(" ", "-"))


def rewrite_links(doc, docs_by_name, warn):
    """把指向來源 .md 的連結改成單頁錨點；外部連結加 rel/target。"""
    lower_names = {n.lower(): n for n in SOURCE_FILES}

    def classify(href):
        """回傳 (新 href, 是否外部連結)。"""
        h = href.strip()
        if not h:
            return href, False
        if h.startswith("#"):
            frag = h[1:]
            if not frag:
                return href, False
            tid = _resolve_fragment(doc, frag)
            if tid:
                return "#" + tid, False
            warn("警告：%s 內的錨點連結 %s 找不到對應標題，已保留原樣" % (doc.name, href))
            return href, False
        if re.match(r"^(?:https?:)?//", h, re.I):
            return href, True
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:", h):  # mailto:、tel: 等
            return href, False
        path, _, frag = h.partition("#")
        path = unquote(path.split("?")[0]).replace("\\", "/")
        base = path.rsplit("/", 1)[-1]
        if not base.lower().endswith(".md"):
            return href, False
        name = lower_names.get(base.lower())
        if name is None:
            warn("警告：%s 的連結 %s 指向未納入手冊的 Markdown，已保留原樣" % (doc.name, href))
            return href, False
        target = docs_by_name.get(name)
        if target is None:
            warn("警告：%s 的連結 %s 指向缺少的檔案 %s，已保留原樣" % (doc.name, href, name))
            return href, False
        if frag:
            tid = _resolve_fragment(target, frag)
            if tid:
                return "#" + tid, False
            warn("警告：%s 的連結 %s 在 %s 內找不到對應標題，改為連到該檔開頭" % (doc.name, href, name))
        return "#" + target.anchor, False

    def repl(m):
        attrs = m.group(1)
        hm = _HREF_RE.search(attrs)
        if not hm:
            return m.group(0)
        href = html.unescape(hm.group(1) if hm.group(1) is not None else hm.group(2))
        new_href, external = classify(href)
        if new_href != href:
            attrs = attrs[:hm.start()] + 'href="%s"' % html.escape(new_href, quote=True) + attrs[hm.end():]
        if external:
            attrs = _TARGET_REL_RE.sub("", attrs) + ' target="_blank" rel="noopener noreferrer"'
        return "<a%s>" % attrs

    doc.html = _A_TAG_RE.sub(repl, doc.html)

    for m in _IMG_SRC_RE.finditer(doc.html):
        src = html.unescape(m.group(1) if m.group(1) is not None else m.group(2))
        if not src.lower().startswith("data:"):
            warn("警告：%s 含圖片 %s；單檔離線 HTML 不會內嵌圖片，離線時可能無法顯示" % (doc.name, src))


# ---------------------------------------------------------------------- 目錄

def _build_toc(docs):
    out = []
    for doc in docs:
        nodes = [h for h in doc.headings if h.nav and h.level <= 3]
        out.append(
            '<section class="toc-group" data-doc="%s"><div class="row group-row">'
            '<button type="button" class="tw" aria-label="展開或收合" aria-expanded="true"></button>'
            '<a class="toc-link toc-doc" href="#%s">%s</a></div>'
            % (doc.anchor, doc.anchor, html.escape(doc.label)))
        out.append(_toc_list(nodes))
        out.append("</section>")
    return "".join(out)


def _toc_list(nodes):
    """依標題層級（h1/h2/h3）組成巢狀清單。"""
    root = {"children": [], "level": 0}
    stack = [root]
    for h in nodes:
        item = {"h": h, "children": [], "level": h.level}
        while len(stack) > 1 and stack[-1]["level"] >= h.level:
            stack.pop()
        stack[-1]["children"].append(item)
        stack.append(item)

    def render(children):
        if not children:
            return ""
        parts = ["<ul>"]
        for it in children:
            h = it["h"]
            has_kids = bool(it["children"])
            toggle = ('<button type="button" class="tw" aria-label="展開或收合" aria-expanded="true"></button>'
                      if has_kids else '<span class="tw-spacer"></span>')
            parts.append(
                '<li class="toc-item lvl%d%s" data-target="%s"><div class="row">%s'
                '<a class="toc-link" href="#%s">%s</a></div>%s</li>'
                % (h.level, " has-kids" if has_kids else "",
                   html.escape(h.id, quote=True), toggle,
                   html.escape(h.id, quote=True), html.escape(h.title or "（無標題）"),
                   render(it["children"])))
        parts.append("</ul>")
        return "".join(parts)

    return render(root["children"])


# --------------------------------------------------------------------- 建置主流程

def collect_sources(source_dir, out=print):
    """依固定順序收集存在且非空的來源檔；缺檔、空檔印警告，其他 .md 印提示。"""
    if not source_dir.is_dir():
        raise ManualBuildError("錯誤：來源資料夾不存在：%s" % source_dir, EXIT_NO_SOURCE)
    found = []
    for pos, name in enumerate(SOURCE_FILES, start=1):
        path = source_dir / APPENDIX_FILES.get(name, name)
        if not path.is_file():
            if name not in APPENDIX_FILES:      # 附錄是選用的，缺了不警告
                out("警告：缺少來源檔案 %s，已略過" % name)
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ManualBuildError("錯誤：%s 不是 UTF-8 編碼（%s）" % (path, exc), EXIT_NO_SOURCE)
        if not text.strip():
            out("警告：來源檔案 %s 內容為空，已略過" % name)
            continue
        found.append((pos, name, text))
    others = sorted(p.name for p in source_dir.glob("*.md") if p.name not in SOURCE_FILES)
    if others:
        out("提示：下列 Markdown 不在固定來源清單內，未納入：%s" % "、".join(others))
    if not found:
        raise ManualBuildError(
            "錯誤：在 %s 找不到任何可轉換的來源檔案（至少需要其中一個：%s）"
            % (source_dir, "、".join(MANUAL_FILES)), EXIT_NO_SOURCE)
    return found


def render_page(docs, title, generated_at):
    toc = _build_toc(docs)
    articles = []
    for d in docs:
        articles.append('<article class="doc" id="%s" data-file="%s">\n%s\n</article>'
                        % (d.anchor, html.escape(d.name, quote=True), d.html))
    parts = {
        "NOTICE": GENERATED_NOTICE,
        "TITLE": html.escape(title),
        "CSS": CSS,
        "JS": JS,
        "TOC": toc,
        "BODY": "\n".join(articles),
        "TIME": html.escape(generated_at),
    }
    # 單次替換：內文中即使出現 @@X@@ 也不會被再次展開
    return re.sub(r"@@([A-Z]+)@@", lambda m: parts[m.group(1)], PAGE_TEMPLATE)


def build_manual(source_dir, output_path, title=DEFAULT_TITLE, out=print, now=None):
    """轉換並寫出 HTML；回傳輸出檔 Path。錯誤以 ManualBuildError 表示。"""
    if markdown is None:
        raise ManualBuildError(MARKDOWN_MISSING_MESSAGE, EXIT_NO_MARKDOWN)
    source_dir, output_path = Path(source_dir), Path(output_path)
    sources = collect_sources(source_dir, out)

    used_ids = set()
    docs = [render_doc(pos, name, text, used_ids) for pos, name, text in sources]
    by_name = {d.name: d for d in docs}
    for d in docs:
        rewrite_links(d, by_name, out)

    now = now or datetime.datetime.now().astimezone()
    page = render_page(docs, title, now.strftime("%Y-%m-%d %H:%M:%S %Z").strip())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(page, encoding="utf-8", newline="\n")
    sections = sum(1 for d in docs for h in d.headings if h.nav and h.level <= 3)
    out("已輸出：%s（%d 個檔案、%d 個章節、%.1f KB）"
        % (output_path, len(docs), sections, output_path.stat().st_size / 1024))
    return output_path


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:  # 避免非 UTF-8 主控台印中文時拋例外
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(
        description="把手冊 Markdown 轉成單一離線 HTML（來源為 Markdown，HTML 為產出物，請勿手改）。")
    ap.add_argument("--source", default=str(DEFAULT_SOURCE),
                    help="Markdown 來源資料夾（預設：專案根目錄下的 docs/manual；"
                         "明確指定的相對路徑相對於目前工作目錄）")
    ap.add_argument("--output", default=str(DEFAULT_OUTPUT),
                    help="輸出 HTML 路徑（預設：docs/manual/dist/manual.html；資料夾不存在會自動建立）")
    ap.add_argument("--title", default=DEFAULT_TITLE, help="頁面標題（預設：%s）" % DEFAULT_TITLE)
    args = ap.parse_args(argv)
    try:
        build_manual(args.source, args.output, args.title,
                     out=lambda msg: print(msg, file=sys.stderr if msg.startswith("錯誤") else sys.stdout))
    except ManualBuildError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    return 0


# ------------------------------------------------------------- 內嵌樣式與腳本

PAGE_TEMPLATE = r"""<!-- @@NOTICE@@ -->
<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="docs/manual/tools/build_html.py">
<title>@@TITLE@@</title>
<style>
@@CSS@@
</style>
</head>
<body>
<header id="topbar">
  <button id="menu-btn" type="button" aria-controls="sidebar" aria-expanded="false" aria-label="開啟目錄與搜尋">&#9776;</button>
  <span class="topbar-title">@@TITLE@@</span>
</header>
<div id="backdrop"></div>
<aside id="sidebar" aria-label="目錄與搜尋">
  <div class="side-head">
    <div class="side-title">@@TITLE@@</div>
    <div class="search-row">
      <input id="q" type="text" inputmode="search" autocomplete="off" spellcheck="false"
             placeholder="搜尋手冊內容…" aria-label="全文搜尋">
      <button id="q-clear" type="button">清除</button>
    </div>
    <div id="search-status" role="status" aria-live="polite"></div>
    <div class="tools">
      <button id="expand-all" type="button">全部展開</button>
      <button id="collapse-all" type="button">全部收合</button>
    </div>
  </div>
  <nav id="toc" aria-label="章節目錄">@@TOC@@</nav>
</aside>
<div id="page">
<main id="content">
@@BODY@@
</main>
<footer class="page-foot"><small>@@NOTICE@@產生時間：@@TIME@@</small></footer>
</div>
<script>
@@JS@@
</script>
</body>
</html>
"""

CSS = r"""
:root {
  --bg: #ffffff; --fg: #1f2328; --muted: #59636e; --border: #d1d9e0;
  --side-bg: #f6f8fa; --accent: #0969da; --code-bg: #eff2f5; --th-bg: #f3f5f7;
  --mark-bg: #ffe27a; --mark-fg: #1f2328; --active-bg: #ddf0ff; --quote: #9aa4ae;
  --sidebar-w: 320px; --anchor-offset: 16px;
  --font: "Microsoft JhengHei", "PingFang TC", "Noto Sans CJK TC", system-ui, -apple-system, "Segoe UI", sans-serif;
  --mono: ui-monospace, SFMono-Regular, Consolas, Menlo, "Liberation Mono", "Courier New", monospace;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f141a; --fg: #e3e8ee; --muted: #9aa6b2; --border: #2e3742;
    --side-bg: #151b22; --accent: #5aa9ff; --code-bg: #1b232c; --th-bg: #1a222b;
    --mark-bg: #8a6a00; --mark-fg: #ffffff; --active-bg: #173a5c; --quote: #566371;
  }
}
* { box-sizing: border-box; }
html { scroll-behavior: auto; -webkit-text-size-adjust: 100%; }
body { margin: 0; background: var(--bg); color: var(--fg); font-family: var(--font);
       font-size: 16px; line-height: 1.75; }
a { color: var(--accent); }
button { font: inherit; color: inherit; }

/* 側欄 */
#sidebar { position: fixed; top: 0; bottom: 0; left: 0; width: var(--sidebar-w); display: flex;
           flex-direction: column; background: var(--side-bg); border-right: 1px solid var(--border); z-index: 30; }
.side-head { padding: 14px 14px 10px; border-bottom: 1px solid var(--border); }
.side-title { font-weight: 700; font-size: 1rem; line-height: 1.4; margin-bottom: 10px; overflow-wrap: break-word; }
.search-row { display: flex; gap: 6px; }
#q { flex: 1; min-width: 0; padding: 7px 10px; font: inherit; font-size: .95rem; color: var(--fg);
     background: var(--bg); border: 1px solid var(--border); border-radius: 6px; }
#q:focus { outline: 2px solid var(--accent); outline-offset: -1px; }
.search-row button, .tools button { padding: 5px 10px; font-size: .85rem; cursor: pointer; background: var(--bg);
     border: 1px solid var(--border); border-radius: 6px; }
.search-row button:hover, .tools button:hover { border-color: var(--accent); color: var(--accent); }
#search-status { min-height: 1.5em; margin-top: 6px; font-size: .82rem; color: var(--muted); }
.tools { display: flex; gap: 6px; margin-top: 4px; }
#toc { flex: 1; overflow-y: auto; padding: 8px 8px 24px; font-size: .9rem; line-height: 1.45; }
#toc ul { list-style: none; margin: 0; padding: 0 0 0 14px; }
#toc > .toc-group > ul { padding-left: 4px; }
.toc-group { margin-bottom: 6px; }
.row { display: flex; align-items: flex-start; border-radius: 5px; }
.tw, .tw-spacer { flex: 0 0 22px; width: 22px; height: 26px; }
.tw { background: none; border: 0; padding: 0; cursor: pointer; color: var(--muted); position: relative; }
.tw::before { content: ""; position: absolute; left: 7px; top: 9px; border-style: solid;
              border-width: 4px 0 4px 6px; border-color: transparent transparent transparent currentColor;
              transition: transform .12s; transform: rotate(90deg); }
.collapsed > .row > .tw::before { transform: none; }
.collapsed > ul { display: none; }
.searching .collapsed > ul { display: block; }
.toc-link { display: block; flex: 1; min-width: 0; padding: 3px 6px; color: var(--fg); text-decoration: none;
            border-radius: 5px; overflow-wrap: anywhere; }
.toc-link:hover { background: var(--active-bg); }
.toc-doc { font-weight: 700; }
.lvl1 > .row > .toc-link { font-weight: 600; }
.lvl3 > .row > .toc-link { color: var(--muted); }
.toc-item.active > .row > .toc-link { background: var(--active-bg); color: var(--accent); font-weight: 600; }
.toc-group.cur > .group-row > .toc-link { color: var(--accent); }
.searching .ctx > .row > .toc-link { opacity: .6; }
.searching .hit > .row > .toc-link, .searching .hit > .group-row > .toc-link { font-weight: 700; }
#toc .hidden { display: none; }

/* 頂部列（手機） */
#topbar { display: none; }
#backdrop { display: none; }

/* 內容 */
#page { margin-left: var(--sidebar-w); min-width: 0; }
#content { max-width: 880px; margin: 0 auto; padding: 28px 36px 40px; min-width: 0; }
.doc { padding-bottom: 8px; }
.doc + .doc { margin-top: 56px; padding-top: 28px; border-top: 2px solid var(--border); }
.doc::before { content: "來源：" attr(data-file); display: block; font-size: .78rem; color: var(--muted); letter-spacing: .02em; }
h1, h2, h3, h4, h5, h6 { line-height: 1.4; margin: 1.4em 0 .6em; scroll-margin-top: var(--anchor-offset); overflow-wrap: break-word; }
h1 { font-size: 1.9rem; margin-top: .4em; padding-bottom: .3em; border-bottom: 1px solid var(--border); }
h2 { font-size: 1.45rem; margin-top: .8em; padding-bottom: .25em; border-bottom: 1px solid var(--border); }
h3 { font-size: 1.2rem; margin-top: .8em; }
h4 { font-size: 1.05rem; } h5, h6 { font-size: 1rem; color: var(--muted); }
p, li, blockquote, dd { overflow-wrap: break-word; }
img { max-width: 100%; height: auto; }
hr { border: 0; border-top: 1px solid var(--border); margin: 1.6em 0; }
code { font-family: var(--mono); font-size: .88em; background: var(--code-bg); padding: .12em .4em; border-radius: 4px;
       overflow-wrap: anywhere; }
pre { font-family: var(--mono); font-size: .87rem; line-height: 1.55; background: var(--code-bg); border: 1px solid var(--border);
      border-radius: 8px; padding: 12px 14px; overflow-x: auto; max-width: 100%; }
pre code { background: none; padding: 0; font-size: inherit; overflow-wrap: normal; }
blockquote { margin: 1em 0; padding: .1em 1em; color: var(--muted); border-left: 4px solid var(--quote); background: var(--code-bg); border-radius: 0 6px 6px 0; }
blockquote > :first-child { margin-top: .6em; } blockquote > :last-child { margin-bottom: .6em; }
ul, ol { padding-left: 1.7em; }
li > ul, li > ol { margin: .2em 0; }
.table-wrap { overflow-x: auto; max-width: 100%; margin: 1em 0; }
table { border-collapse: collapse; font-size: .93rem; line-height: 1.55; }
th, td { border: 1px solid var(--border); padding: 6px 12px; text-align: left; vertical-align: top; overflow-wrap: break-word; }
th { background: var(--th-bg); }
mark.hit { background: var(--mark-bg); color: var(--mark-fg); border-radius: 2px; padding: 0 1px; }

/* 可收合區段 */
details.sec { margin: 0; }
details.sec > summary { display: block; list-style: none; cursor: pointer; }
details.sec > summary::-webkit-details-marker { display: none; }
details.sec > summary > h2, details.sec > summary > h3 { display: flex; align-items: baseline; }
details.sec > summary > h2::before, details.sec > summary > h3::before {
  content: ""; flex: 0 0 auto; margin-right: .55em; border-style: solid; border-width: 5px 0 5px 8px;
  border-color: transparent transparent transparent var(--muted); transition: transform .12s; position: relative; top: -.05em; }
details.sec[open] > summary > h2::before, details.sec[open] > summary > h3::before { transform: rotate(90deg); }
details.sec > summary:hover > h2::before, details.sec > summary:hover > h3::before { border-left-color: var(--accent); }
.sec-body { margin-left: 5px; padding-left: 18px; border-left: 1px solid var(--border); }
.page-foot { max-width: 880px; margin: 0 auto; padding: 16px 36px 32px; color: var(--muted); border-top: 1px solid var(--border); }

/* 手機 */
@media (max-width: 900px) {
  :root { --anchor-offset: 64px; }
  #topbar { display: flex; align-items: center; gap: 10px; position: sticky; top: 0; z-index: 20; height: 48px;
            padding: 0 12px; background: var(--side-bg); border-bottom: 1px solid var(--border); }
  #menu-btn { width: 36px; height: 36px; font-size: 1.2rem; line-height: 1; cursor: pointer; background: var(--bg);
              border: 1px solid var(--border); border-radius: 6px; }
  .topbar-title { font-weight: 700; font-size: .95rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #sidebar { width: min(86vw, 340px); transform: translateX(-100%); visibility: hidden;
             transition: transform .2s, visibility .2s; z-index: 40; }
  .nav-open #sidebar { transform: none; visibility: visible; }
  .nav-open #backdrop { display: block; position: fixed; inset: 0; z-index: 35; background: rgba(0, 0, 0, .45); }
  #page { margin-left: 0; }
  #content { padding: 16px; }
  .page-foot { padding: 14px 16px 28px; }
  h1 { font-size: 1.55rem; } h2 { font-size: 1.3rem; } h3 { font-size: 1.12rem; }
  .sec-body { padding-left: 12px; }
}

/* 列印：全部展開，隱藏側欄與搜尋 */
@media print {
  #sidebar, #topbar, #backdrop { display: none !important; }
  #page { margin-left: 0; }
  body { background: #fff; color: #000; font-size: 11pt; }
  #content, .page-foot { max-width: none; padding-left: 0; padding-right: 0; }
  details.sec > .sec-body { display: block !important; }
  details.sec > summary > h2::before, details.sec > summary > h3::before { display: none; }
  .sec-body { margin-left: 0; padding-left: 0; border-left: 0; }
  .doc + .doc { break-before: page; margin-top: 0; border-top: 0; }
  h1, h2, h3, h4 { break-after: avoid; }
  pre { white-space: pre-wrap; overflow: visible; }
  .table-wrap { overflow: visible; }
  tr, pre, blockquote { break-inside: avoid; }
  mark.hit { background: none; color: inherit; }
  a { color: inherit; }
}
@media print {
  details::details-content { content-visibility: visible !important; display: block !important; }
}
"""

JS = r"""
(function () {
  'use strict';

  // 所有函式都包一層：萬一出錯，在 Console 留下明確訊息而不是靜默失效
  function guard(name, fn) {
    return function () {
      try { return fn.apply(this, arguments); }
      catch (e) { console.error('[manual] ' + name + ' 發生錯誤:', e); }
    };
  }
  function $(id) { return document.getElementById(id); }
  function each(list, fn) { Array.prototype.forEach.call(list, fn); }

  var body = document.body;
  var content = $('content'), toc = $('toc'), input = $('q'), clearBtn = $('q-clear');
  var statusEl = $('search-status'), menuBtn = $('menu-btn');
  var allDetails = Array.prototype.slice.call(content.querySelectorAll('details.sec'));

  function decodeId(h) {
    if (!h) return '';
    if (h.charAt(0) === '#') h = h.slice(1);
    try { return decodeURIComponent(h); } catch (e) { return h; }
  }

  function openAncestors(el) {
    var d = el && el.closest ? el.closest('details') : null;
    while (d) {
      d.open = true;
      d = d.parentElement ? d.parentElement.closest('details') : null;
    }
  }

  function setNav(open) {
    body.classList.toggle('nav-open', open);
    if (menuBtn) menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  var goTo = guard('goTo', function (el) {
    openAncestors(el);
    el.scrollIntoView({ block: 'start' });
  });

  // ---------------------------------------------------------- 目錄與搜尋單元
  // 每個「章節單元」＝ 標題 + 直屬內容（不含子章節），搜尋以單元為單位計命中
  var tocItems = Array.prototype.slice.call(toc.querySelectorAll('li[data-target]'));
  var groups = Array.prototype.slice.call(toc.querySelectorAll('.toc-group'));
  var units = [];

  function ownNodesOf(h) {
    var nodes = [h], s, i;
    if (h.tagName === 'H1') {
      s = h.nextElementSibling;
      while (s && s.tagName !== 'H1' && s.tagName !== 'DETAILS') { nodes.push(s); s = s.nextElementSibling; }
    } else if (h.parentElement && h.parentElement.tagName === 'SUMMARY') {
      var bodyEl = h.parentElement.parentElement.querySelector('.sec-body');
      if (bodyEl) {
        for (i = 0; i < bodyEl.children.length; i++) {
          if (bodyEl.children[i].tagName !== 'DETAILS') nodes.push(bodyEl.children[i]);
        }
      }
    }
    return nodes;
  }

  guard('buildUnits', function () {
    groups.forEach(function (g) {
      var article = $(g.getAttribute('data-doc'));
      if (!article) return;
      var pre = [], i, c;
      for (i = 0; i < article.children.length; i++) {
        c = article.children[i];
        if (c.tagName === 'H1' || c.tagName === 'DETAILS') break;
        pre.push(c);
      }
      units.push({ li: null, group: g, nodes: pre, anchor: article });
    });
    tocItems.forEach(function (li) {
      var h = $(li.getAttribute('data-target'));
      if (!h) { console.error('[manual] 目錄項目找不到對應標題:', li.getAttribute('data-target')); return; }
      units.push({ li: li, group: li.closest('.toc-group'), nodes: ownNodesOf(h), anchor: h });
    });
  })();

  // ------------------------------------------------------------------ 搜尋
  var savedOpen = null;
  var searching = false;

  function textNodesOf(root) {
    var out = [];
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (n) {
        var p = n.parentNode;
        if (!n.nodeValue || !n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        if (p && /^(SCRIPT|STYLE|MARK)$/.test(p.nodeName)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    while (walker.nextNode()) out.push(walker.currentNode);
    return out;
  }

  // 字串比對用 indexOf（不分大小寫），不把輸入當正規表示式；以 DOM API 加上 <mark>
  function markTextNode(node, q, lq) {
    var text = node.nodeValue;
    var low = text.toLowerCase();
    var sameLen = low.length === text.length;   // 少數字元轉小寫會改變長度，此時退回區分大小寫
    var hay = sameLen ? low : text;
    var needle = sameLen ? lq : q;
    var idx = hay.indexOf(needle);
    if (idx < 0) return 0;
    var frag = document.createDocumentFragment();
    var pos = 0, count = 0;
    while (idx >= 0) {
      if (idx > pos) frag.appendChild(document.createTextNode(text.slice(pos, idx)));
      var m = document.createElement('mark');
      m.className = 'hit';
      m.textContent = text.slice(idx, idx + needle.length);
      frag.appendChild(m);
      pos = idx + needle.length;
      count++;
      idx = hay.indexOf(needle, pos);
    }
    if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
    node.parentNode.replaceChild(frag, node);
    return count;
  }

  function clearMarks() {
    var parents = [];
    each(content.querySelectorAll('mark.hit'), function (m) {
      var p = m.parentNode;
      p.replaceChild(document.createTextNode(m.textContent), m);
      if (parents.indexOf(p) < 0) parents.push(p);
    });
    parents.forEach(function (p) { p.normalize(); });
  }

  function resetToc() {
    toc.classList.remove('searching');
    each(toc.querySelectorAll('.hidden, .hit, .ctx'), function (el) {
      el.classList.remove('hidden', 'hit', 'ctx');
    });
  }

  function showStatus(text, hits, sections) {
    statusEl.textContent = text;
    statusEl.setAttribute('data-hits', String(hits));
    statusEl.setAttribute('data-sections', String(sections));
  }

  var clearSearch = guard('clearSearch', function (keepInput) {
    clearMarks();
    resetToc();
    if (savedOpen) {
      allDetails.forEach(function (d, i) { d.open = savedOpen[i]; });
      savedOpen = null;
    }
    searching = false;
    if (!keepInput) input.value = '';
    showStatus('', 0, 0);
  });

  var runSearch = guard('runSearch', function () {
    var q = input.value.trim();
    if (!q) { if (searching) clearSearch(true); return; }
    var lq = q.toLowerCase();

    if (!searching) {
      savedOpen = allDetails.map(function (d) { return d.open; });
      searching = true;
    }
    clearMarks();
    resetToc();
    toc.classList.add('searching');
    each(toc.querySelectorAll('.toc-group, li.toc-item'), function (el) { el.classList.add('hidden'); });

    var total = 0, sections = 0;
    units.forEach(function (u) {
      var hits = 0;
      u.nodes.forEach(function (n) {
        textNodesOf(n).forEach(function (tn) { hits += markTextNode(tn, q, lq); });
      });
      if (!hits) return;
      total += hits;
      sections++;
      openAncestors(u.anchor);
      u.group.classList.remove('hidden');
      if (u.li) {
        u.li.classList.remove('hidden');
        u.li.classList.add('hit');
        var p = u.li.parentElement ? u.li.parentElement.closest('li.toc-item') : null;
        while (p) { p.classList.remove('hidden'); if (!p.classList.contains('hit')) p.classList.add('ctx'); p = p.parentElement.closest('li.toc-item'); }
      } else {
        u.group.classList.add('hit');
      }
    });
    if (total) showStatus('共 ' + total + ' 處符合，位於 ' + sections + ' 個章節', total, sections);
    else showStatus('找不到符合的內容', 0, 0);
  });

  var timer = null;
  input.addEventListener('input', function () {
    clearTimeout(timer);
    timer = setTimeout(runSearch, 80);
  });
  input.addEventListener('keydown', guard('searchKey', function (e) {
    if (e.key === 'Escape') { clearTimeout(timer); clearSearch(); }
    else if (e.key === 'Enter') {
      clearTimeout(timer); runSearch();
      var first = content.querySelector('mark.hit');
      if (first) { openAncestors(first); first.scrollIntoView({ block: 'center' }); setNav(false); }
    }
  }));
  clearBtn.addEventListener('click', function () { clearTimeout(timer); clearSearch(); input.focus(); });

  // ------------------------------------------------------ 全部展開 / 全部收合
  $('expand-all').addEventListener('click', function () { allDetails.forEach(function (d) { d.open = true; }); });
  $('collapse-all').addEventListener('click', function () { allDetails.forEach(function (d) { d.open = false; }); });

  // 列印：暫時全部展開，結束後還原
  var printOpen = null;
  window.addEventListener('beforeprint', function () {
    printOpen = allDetails.map(function (d) { return d.open; });
    allDetails.forEach(function (d) { d.open = true; });
  });
  window.addEventListener('afterprint', function () {
    if (printOpen) allDetails.forEach(function (d, i) { d.open = printOpen[i]; });
    printOpen = null;
  });

  // -------------------------------------------------- 點擊：目錄摺疊 / 錨點跳轉
  function syncAria(el) {
    var b = el.querySelector(':scope > .row > .tw');
    if (b) b.setAttribute('aria-expanded', el.classList.contains('collapsed') ? 'false' : 'true');
  }

  document.addEventListener('click', guard('click', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var tw = t.closest('.tw');
    if (tw && toc.contains(tw)) {
      var host = tw.closest('li.toc-item, .toc-group');
      if (host) { host.classList.toggle('collapsed'); syncAria(host); }
      return;
    }
    if (t.closest('#backdrop')) { setNav(false); return; }
    var a = t.closest('a[href^="#"]');
    if (!a || e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey) return;
    var id = decodeId(a.getAttribute('href'));
    var el = id ? $(id) : null;
    if (!el) return;
    e.preventDefault();
    goTo(el);
    try { history.replaceState(null, '', '#' + encodeURIComponent(id)); } catch (err) { /* file:// 下可能不允許 */ }
    if (toc.contains(a)) setNav(false);
  }));

  if (menuBtn) menuBtn.addEventListener('click', function () { setNav(!body.classList.contains('nav-open')); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && body.classList.contains('nav-open')) setNav(false); });

  window.addEventListener('hashchange', guard('hashchange', function () {
    var el = $(decodeId(location.hash));
    if (el) goTo(el);
  }));

  // ---------------------------------------------------- 捲動時高亮目前章節
  var spy = tocItems.map(function (li) { return { li: li, h: $(li.getAttribute('data-target')) }; })
                    .filter(function (s) { return s.h; });
  var activeLi = null, activeGroup = null, ticking = false;

  function ensureVisibleInToc(li) {
    var link = li.querySelector('.toc-link');
    if (!link || !link.getClientRects().length) return;
    var r = link.getBoundingClientRect(), b = toc.getBoundingClientRect();
    if (r.top < b.top + 8) toc.scrollTop -= (b.top + 8 - r.top);
    else if (r.bottom > b.bottom - 8) toc.scrollTop += (r.bottom - b.bottom + 8);
  }

  function setActive(li) {
    if (li === activeLi) return;
    if (activeLi) activeLi.classList.remove('active');
    if (activeGroup) activeGroup.classList.remove('cur');
    activeLi = li;
    activeGroup = li ? li.closest('.toc-group') : null;
    if (!li) return;
    li.classList.add('active');
    if (activeGroup) activeGroup.classList.add('cur');
    for (var p = li.parentElement; p && p !== toc; p = p.parentElement) {
      if (p.classList && p.classList.contains('collapsed')) { p.classList.remove('collapsed'); syncAria(p); }
    }
    ensureVisibleInToc(li);
  }

  var updateSpy = guard('updateSpy', function () {
    ticking = false;
    var offset = (parseInt(getComputedStyle(document.documentElement).getPropertyValue('--anchor-offset'), 10) || 16) + 8;
    var cur = null, i, s;
    for (i = 0; i < spy.length; i++) {
      s = spy[i];
      if (!s.h.getClientRects().length) continue;      // 位於已收合區段內
      if (s.h.getBoundingClientRect().top <= offset) cur = s.li; else break;
    }
    if (window.innerHeight + window.pageYOffset >= document.documentElement.scrollHeight - 2) {
      for (i = spy.length - 1; i >= 0; i--) { if (spy[i].h.getClientRects().length) { cur = spy[i].li; break; } }
    }
    setActive(cur);
  });

  window.addEventListener('scroll', function () {
    if (!ticking) { ticking = true; window.requestAnimationFrame(updateSpy); }
  }, { passive: true });
  window.addEventListener('resize', updateSpy);
  content.addEventListener('toggle', updateSpy, true);

  // 開啟頁面時若帶有 #錨點，跳到該章節（必要時先展開）
  var initial = $(decodeId(location.hash));
  if (initial) goTo(initial);
  updateSpy();
})();
"""


if __name__ == "__main__":
    sys.exit(main())
