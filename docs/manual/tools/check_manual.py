#!/usr/bin/env python3
"""手冊自檢：每次更新手冊後執行。

    python docs/manual/tools/check_manual.py [--root <專案根目錄>]

檢查項目（只用標準函式庫）：
  1. 必要的檔案與章節都在。
  2. 全文沒有密碼、token、連線字串、私鑰的實際值（只允許名稱與佔位字樣）。
  3. 待確認事項一致：內文所有「【待確認 #N】」都彙整在「待確認事項.md」，反過來也成立
     （狀態以「已」開頭的已解決項目除外）；表中「出現在」欄列的檔案，內文真的有該標記；
     沒有編號的裸「待確認」不允許；已解決的項目，內文不可再留著過期的標記。
  4. Markdown 內的相對連結指向的檔案存在；反引號內的專案檔案路徑存在。
  5. 03 維運手冊提到的環境變數名稱，要在程式或 .env.example 找得到
     （同一行標示「規劃中」「待補」「預留」者除外）。

無法自動檢查的：手冊內容是否與程式實際行為一致（例如路徑、欄位名稱、行為描述）。
這需要人工對照，並以實際執行結果為準。

結束碼：0＝全部通過；1＝有項目未通過。
"""
import argparse
import re
import sys
from pathlib import Path

# 必要檔案；章節以「標題包含關鍵字」判定（每個關鍵字組代表一個必要章節，組內任一命中即可）
REQUIRED_FILES = [
    "README.md", "01-系統概述.md", "02-使用者手冊.md", "03-維運手冊.md",
    "04-設計決策與假設.md", "05-版本與變更.md", "待確認事項.md",
]
REQUIRED_SECTIONS = {
    "01-系統概述.md": [("用途",), ("類型",), ("互動",), ("架構",)],
    "03-維運手冊.md": [("啟停",), ("日誌",), ("設定項",), ("資料庫",), ("心跳",), ("排錯",)],
    "04-設計決策與假設.md": [("決策",), ("假設",)],
}
TODO_FILE = "待確認事項.md"
TAG_RE = re.compile(r"【待確認 #(\d+)】")

# 機密：只抓「有值」的賦值或內嵌帳密，單純提到名稱不算
PLACEHOLDER_RE = re.compile(
    r"^(<[^>]*>|\*+|x{3,}|\.{3,}|…+|\$\{.*\}|%\w+%|你的.*|由.*設定|待補|無|空|none|null|changeme)$", re.I)
SECRET_PATTERNS = [
    ("連線字串內含帳密", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s/@:]+:([^\s/@]+)@", re.I), 1),
    ("私鑰", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), 0),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), 0),
    ("密碼／token／金鑰的賦值",
     re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)\b"
                r"[`\"']?\s*[:=]\s*[\"'`]?([^\s\"'`,;，；)）]{4,})"), 2),
]

CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)\s]+)\)")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
REPO_PATH_RE = re.compile(r"^[\w.\-/一-鿿]+\.(md|sql|py|json|example)$")
LENIENT_MARKS = ("規劃中", "待補", "預留", "待確認")


class Report:
    def __init__(self):
        self.failures = []
        self.passed = []

    def ok(self, msg):
        self.passed.append(msg)

    def fail(self, msg):
        self.failures.append(msg)


def read(path):
    return path.read_text(encoding="utf-8-sig")


def headings(text):
    return [m.group(2).strip() for m in re.finditer(r"^(#{1,6})\s+(.+?)\s*$", text, re.M)]


def strip_code_blocks(text):
    """去掉 ``` 圍欄區塊（架構圖、SQL 範例等不納入機密與標記掃描以外的檢查）。"""
    return re.sub(r"```.*?```", "", text, flags=re.S)


def check_required(manual, rep):
    for name in REQUIRED_FILES:
        path = manual / name
        if not path.is_file() or not read(path).strip():
            rep.fail(f"缺少檔案或內容為空：{name}")
            continue
        rep.ok(f"檔案存在：{name}")
        for group in REQUIRED_SECTIONS.get(name, []):
            titles = headings(read(path))
            if not any(any(k in t for k in group) for t in titles):
                rep.fail(f"{name} 缺少章節（標題需含「{'」或「'.join(group)}」）")
            else:
                rep.ok(f"{name} 章節：{'／'.join(group)}")


def check_secrets(manual, rep):
    found = 0
    for path in sorted(manual.glob("*.md")):
        for lineno, line in enumerate(read(path).splitlines(), 1):
            for label, pattern, group in SECRET_PATTERNS:
                for m in pattern.finditer(line):
                    value = m.group(group) if group else m.group(0)
                    if group and PLACEHOLDER_RE.match(value.strip("`'\"")):
                        continue
                    found += 1
                    shown = value if len(value) <= 6 else value[:3] + "…"
                    rep.fail(f"疑似機密（{label}）：{path.name} 第 {lineno} 行，值開頭「{shown}」")
    if not found:
        rep.ok("全文沒有密碼、token、連線字串、私鑰的實際值")


def parse_todo_table(manual, rep):
    """回傳 {編號: 出現檔案集合}；格式錯誤時登記失敗。"""
    path = manual / TODO_FILE
    if not path.is_file():
        return {}
    items = {}
    for line in read(path).splitlines():
        m = re.match(r"^\|\s*(\d+)\s*\|(.*)\|\s*$", line)
        if not m:
            continue
        number = int(m.group(1))
        cells = [c.strip() for c in m.group(2).split("|")]
        if number in items:
            rep.fail(f"{TODO_FILE} 編號重複：#{number}")
        # 「出現在」是倒數第二欄，最後一欄是狀態；從連結取檔名
        where = cells[-2] if len(cells) >= 2 else ""
        status = cells[-1] if cells else ""
        files = set(re.findall(r"\]\(([^)#]+\.md)", where))
        items[number] = {"files": files, "resolved": status.startswith("已")}
    return items


def check_todo(manual, rep):
    table = parse_todo_table(manual, rep)
    in_text = {}      # 編號 -> {檔名}
    bare = []
    for path in sorted(manual.glob("*.md")):
        if path.name == TODO_FILE:
            continue
        text = read(path)
        for m in TAG_RE.finditer(text):
            in_text.setdefault(int(m.group(1)), set()).add(path.name)
        # 沒有編號的裸「待確認」：排除「待確認事項」（檔名與標題）、標記本身，
        # 以及說明約定時的文字（範例標記 【待確認 #N】、引用詞彙本身 「待確認」）
        cleaned = TAG_RE.sub("", text)
        for explanatory in ("【待確認 #N】", "「待確認」", "待確認事項"):
            cleaned = cleaned.replace(explanatory, "")
        for lineno, line in enumerate(cleaned.splitlines(), 1):
            if "待確認" in line:
                bare.append(f"{path.name} 第 {lineno} 行")
    open_items = {n for n, v in table.items() if not v["resolved"]}
    resolved_items = {n for n, v in table.items() if v["resolved"]}
    for number in sorted(set(in_text) - set(table)):
        rep.fail(f"內文有【待確認 #{number}】（{'、'.join(sorted(in_text[number]))}），但 {TODO_FILE} 沒有這個編號")
    for number in sorted(open_items - set(in_text)):
        rep.fail(f"{TODO_FILE} 有未解決的 #{number}，但內文沒有任何【待確認 #{number}】標記")
    for number in sorted(resolved_items & set(in_text)):
        rep.fail(f"#{number} 在 {TODO_FILE} 已標示為已解決，但內文還留著【待確認 #{number}】"
                 f"（{'、'.join(sorted(in_text[number]))}），請改成一般敘述")
    for number in sorted(open_items & set(in_text)):
        for claimed in sorted(table[number]["files"]):
            if claimed != TODO_FILE and claimed not in in_text[number]:
                rep.fail(f"{TODO_FILE} 說 #{number} 出現在 {claimed}，但該檔內文沒有這個標記")
    for where in bare:
        rep.fail(f"有「待確認」但沒有編號，請改成【待確認 #N】並加入 {TODO_FILE}：{where}")
    if table and not [f for f in rep.failures if "待確認" in f or TODO_FILE in f]:
        rep.ok(f"待確認事項一致：共 {len(table)} 項（未解決 {len(open_items)}、已解決 {len(resolved_items)}），"
               f"內文標記與彙整表互相對得上")


def check_links_and_paths(manual, root, rep):
    bad = 0
    for path in sorted(manual.glob("*.md")):
        text = read(path)
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in LINK_RE.finditer(line):
                target = m.group(1)
                if re.match(r"^[a-z]+:", target, re.I) or target.startswith("#"):
                    continue
                file_part = target.split("#", 1)[0]
                if file_part and not (path.parent / file_part).resolve().exists():
                    bad += 1
                    rep.fail(f"連結的檔案不存在：{path.name} 第 {lineno} 行 → {target}")
            if any(mark in line for mark in LENIENT_MARKS):
                continue
            for m in CODE_SPAN_RE.finditer(line):
                token = m.group(1).strip()
                if "/" in token and REPO_PATH_RE.match(token) and not token.startswith(("http", "~")):
                    if not (root / token).exists() and not (path.parent / token).exists():
                        bad += 1
                        rep.fail(f"提到的專案檔案不存在：{path.name} 第 {lineno} 行 → `{token}`")
    if not bad:
        rep.ok("連結與提到的專案檔案路徑都存在")


def repo_text(root):
    chunks = []
    skip = {".git", ".claude", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}
    for p in root.rglob("*"):
        if any(part in skip for part in p.relative_to(root).parts):
            continue
        if p.is_file() and (p.suffix in {".py", ".ini", ".json", ".sql", ".html", ".js"}
                            or p.name.endswith(".example") or p.name == ".env.example"):
            if "docs/manual" in p.as_posix():
                continue
            try:
                chunks.append(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
    return "\n".join(chunks)


def check_env_names(manual, root, rep):
    path = manual / "03-維運手冊.md"
    if not path.is_file():
        return
    corpus = None
    bad = 0
    for lineno, line in enumerate(read(path).splitlines(), 1):
        if any(mark in line for mark in LENIENT_MARKS):
            continue
        for m in CODE_SPAN_RE.finditer(line):
            token = m.group(1).strip()
            if ENV_NAME_RE.match(token):
                corpus = corpus if corpus is not None else repo_text(root)
                if token not in corpus:
                    bad += 1
                    rep.fail(f"03 維運手冊第 {lineno} 行提到 `{token}`，但程式與 .env.example 都找不到；"
                             f"若尚未實作請在該行標示「規劃中」")
    if not bad:
        rep.ok("03 維運手冊提到的環境變數名稱，程式裡都找得到（或已標示規劃中／待補）")


def run(root):
    root = Path(root).resolve()
    manual = root / "docs" / "manual"
    rep = Report()
    if not manual.is_dir():
        rep.fail(f"找不到手冊資料夾：{manual}")
        return rep
    check_required(manual, rep)
    check_secrets(manual, rep)
    check_todo(manual, rep)
    check_links_and_paths(manual, root, rep)
    check_env_names(manual, root, rep)
    return rep


def main(argv=None):
    parser = argparse.ArgumentParser(description="手冊自檢")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[3]),
                        help="專案根目錄（預設由腳本位置推算）")
    args = parser.parse_args(argv)
    rep = run(args.root)
    for msg in rep.passed:
        print(f"  ✓ {msg}")
    for msg in rep.failures:
        print(f"  ✗ {msg}")
    print(f"\n手冊自檢：通過 {len(rep.passed)} 項、未通過 {len(rep.failures)} 項")
    print("提醒：手冊內容是否與程式實際行為一致，無法自動檢查，請人工對照。")
    return 1 if rep.failures else 0


if __name__ == "__main__":
    sys.exit(main())
