"""deployment.json 的 include 要涵蓋所有被打包程式 import 的專案內模組。

漏列的話，Release 包少了那個檔案，部署後網站或背景服務一啟動就 ImportError。
"""
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _manifest():
    return json.loads((ROOT / "deployment.json").read_text(encoding="utf-8"))


def _py_files(entry):
    path = ROOT / entry
    if path.is_dir():
        return sorted(p for p in path.rglob("*.py") if "__pycache__" not in p.parts)
    return [path]


def _local_imports(py_file):
    """這個檔案 import 的「專案根目錄裡的模組或套件」名稱。"""
    names = set()
    for node in ast.walk(ast.parse(py_file.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            tops = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            tops = [node.module.split(".")[0]]
        else:
            continue
        for top in tops:
            if (ROOT / f"{top}.py").is_file() or (ROOT / top / "__init__.py").is_file():
                names.add(top)
    return names


def test_include_files_all_exist():
    missing = [e for e in _manifest()["include"] if not (ROOT / e).exists()]
    assert not missing, f"include 列了不存在的檔案：{missing}"


def test_every_imported_project_module_is_included():
    include = set(_manifest()["include"])
    problems = []
    for entry in sorted(include):
        for py in _py_files(entry):
            for name in _local_imports(py):
                if f"{name}.py" not in include and name not in include:
                    problems.append(f"{py.relative_to(ROOT)} 會 import {name}，但 deployment.json 的 include 沒有它")
    assert not problems, "\n".join(problems)


def test_entry_points_are_included():
    manifest = _manifest()
    include = set(manifest["include"])
    for service in manifest["services"]:
        for arg in service.get("args", []):
            if arg.endswith(".py"):
                assert arg in include, f"服務 {service['id']} 的程式 {arg} 沒有列在 include"


def test_requirements_files_are_ascii_only():
    """Windows 的 pip 以系統編碼（例如 cp950）讀 requirements 檔：有中文註解會 UnicodeDecodeError，
    部署助手或 pip-compile 就產不出 requirements.lock。requirements.txt 與 requirements.lock 都要純 ASCII。"""
    for name in ("requirements.txt", "requirements.lock"):
        path = ROOT / name
        if not path.is_file():
            continue
        bad = [i for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
               if any(ord(ch) > 127 for ch in line)]
        assert not bad, f"{name} 第 {bad[:5]} 行有非英文字元，請改成英文註解"
        path.read_bytes().decode("cp950")        # 實際以繁中 Windows 的預設編碼讀一次，不能出錯
