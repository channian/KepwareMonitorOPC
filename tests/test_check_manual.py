"""
手冊自檢工具（docs/manual/tools/check_manual.py）的測試。

另有一項整合測試：對「真實的手冊」執行自檢，確保之後任何人修改手冊時
弄壞待確認編號、連結、環境變數名稱，或不小心放進機密，pytest 就會失敗。
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_manual", ROOT / "docs" / "manual" / "tools" / "check_manual.py")
check_manual = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_manual)

BASE = {
    "README.md": "# README\n\n目錄\n",
    "01-系統概述.md": ("# 01\n\n## 系統用途\n\n用途\n\n## 系統類型\n\n類型\n\n"
                    "## 與哪些系統互動\n\n互動\n\n## 架構簡圖\n\n圖\n\n"
                    "某事不確定【待確認 #1】\n"),
    "02-使用者手冊.md": "# 02\n\n待補\n",
    "03-維運手冊.md": ("# 03\n\n## 服務與網站的啟停\n\n待補\n\n## 日誌位置\n\n待補\n\n"
                    "## 設定項\n\n待補\n\n## 資料庫\n\n待補\n\n## 心跳 API\n\n待補\n\n"
                    "## 排錯表\n\n待補\n"),
    "04-設計決策與假設.md": "# 04\n\n## 決策紀錄\n\n內容\n\n## 我自己做的假設\n\n內容\n",
    "05-版本與變更.md": "# 05\n\n待補\n",
    "待確認事項.md": ("# 待確認事項\n\n| # | 事項 | 為什麼重要 | 需要誰回覆 | 出現在 | 狀態 |\n"
                  "|---|---|---|---|---|---|\n"
                  "| 1 | 某事 | 重要 | 使用者 | [01](01-系統概述.md) | 待回覆 |\n"),
}


def make(tmp_path, **overrides):
    """建立最小的合格手冊；overrides 以檔名覆蓋內容（值為 None 表示刪除該檔）。"""
    manual = tmp_path / "docs" / "manual"
    manual.mkdir(parents=True)
    files = dict(BASE)
    files.update(overrides)
    for name, text in files.items():
        if text is not None:
            (manual / name).write_text(text, encoding="utf-8")
    return tmp_path


def failures(tmp_path, **overrides):
    return check_manual.run(make(tmp_path, **overrides)).failures


def test_最小合格手冊全部通過(tmp_path):
    assert failures(tmp_path) == []


# ------------------------------------------------------------------ 檔案與章節

def test_缺少檔案會失敗(tmp_path):
    assert any("缺少檔案" in f and "03-維運手冊.md" in f
               for f in failures(tmp_path, **{"03-維運手冊.md": None}))


def test_檔案是空的也算失敗(tmp_path):
    assert any("02-使用者手冊.md" in f for f in failures(tmp_path, **{"02-使用者手冊.md": "  \n"}))


def test_缺少必要章節會失敗(tmp_path):
    text = BASE["03-維運手冊.md"].replace("## 排錯表", "## 其他")
    assert any("缺少章節" in f and "排錯" in f for f in failures(tmp_path, **{"03-維運手冊.md": text}))


# ------------------------------------------------------------------ 機密掃描

@pytest.mark.parametrize("secret_line", [
    "連線：postgresql://app:Pa55w0rd@db.example.com/mydb",
    "Password = hunter2secret",
    "token: abcd1234efgh5678ijkl",
    "api_key=sk-live-1234567890",
    "-----BEGIN RSA PRIVATE KEY-----",
    "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4",
])
def test_機密實際值會被抓到(tmp_path, secret_line):
    text = BASE["03-維運手冊.md"] + f"\n{secret_line}\n"
    assert any("疑似機密" in f for f in failures(tmp_path, **{"03-維運手冊.md": text}))


def test_程式碼區塊內的機密也會被抓到(tmp_path):
    text = BASE["03-維運手冊.md"] + "\n```ini\nPassword = hunter2secret\n```\n"
    assert any("疑似機密" in f for f in failures(tmp_path, **{"03-維運手冊.md": text}))


@pytest.mark.parametrize("safe_line", [
    "Password = <由DBA設定>",
    "token: ***",
    "設定項 `DATABASE_URL` 與 `Token` 只寫名稱",
    "不要把密碼寫進 log，密碼由 DBA 設定",
    "password: 你的密碼",
    "連線字串格式 postgresql://<帳號>:<密碼>@<主機>/<資料庫>",
])
def test_名稱與佔位字樣不誤判(tmp_path, safe_line):
    text = BASE["03-維運手冊.md"] + f"\n{safe_line}\n"
    assert not any("疑似機密" in f for f in failures(tmp_path, **{"03-維運手冊.md": text}))


# ------------------------------------------------------------------ 待確認一致性

def test_內文有標記但彙整表沒有會失敗(tmp_path):
    text = BASE["01-系統概述.md"] + "另一件事【待確認 #2】\n"
    assert any("沒有這個編號" in f and "#2" in f for f in failures(tmp_path, **{"01-系統概述.md": text}))


def test_彙整表有但內文沒有標記會失敗(tmp_path):
    todo = BASE["待確認事項.md"] + "| 2 | 沒人提的事 | x | y | [01](01-系統概述.md) | 待回覆 |\n"
    assert any("內文沒有任何【待確認 #2】" in f for f in failures(tmp_path, **{"待確認事項.md": todo}))


def test_彙整表宣稱出現的檔案實際沒有該標記會失敗(tmp_path):
    todo = BASE["待確認事項.md"].replace("[01](01-系統概述.md)", "[03](03-維運手冊.md)")
    assert any("出現在 03-維運手冊.md" in f for f in failures(tmp_path, **{"待確認事項.md": todo}))


def test_已解決的項目不需要內文標記(tmp_path):
    todo = BASE["待確認事項.md"] + "| 2 | 已處理的事 | x | y | — | 已解決：使用者回覆 |\n"
    assert failures(tmp_path, **{"待確認事項.md": todo}) == []


def test_已解決的項目內文還留著標記會失敗(tmp_path):
    todo = BASE["待確認事項.md"].replace("待回覆", "已解決：使用者回覆")
    result = failures(tmp_path, **{"待確認事項.md": todo})
    assert any("已標示為已解決，但內文還留著【待確認 #1】" in f for f in result)


def test_沒有編號的待確認不允許(tmp_path):
    text = BASE["04-設計決策與假設.md"] + "\n這件事待確認之後再改\n"
    assert any("沒有編號" in f for f in failures(tmp_path, **{"04-設計決策與假設.md": text}))


def test_說明約定用的文字不算裸待確認(tmp_path):
    text = BASE["04-設計決策與假設.md"] + "\n寫成「【待確認 #N】」，所有「待確認」彙整在 [待確認事項](待確認事項.md)\n"
    assert failures(tmp_path, **{"04-設計決策與假設.md": text}) == []


def test_編號重複會失敗(tmp_path):
    todo = BASE["待確認事項.md"] + "| 1 | 重複 | x | y | [01](01-系統概述.md) | 待回覆 |\n"
    assert any("編號重複" in f for f in failures(tmp_path, **{"待確認事項.md": todo}))


# ------------------------------------------------------------------ 連結與路徑

def test_壞掉的相對連結會失敗(tmp_path):
    text = BASE["04-設計決策與假設.md"] + "\n見 [不存在](../db/nope.md)\n"
    assert any("連結的檔案不存在" in f for f in failures(tmp_path, **{"04-設計決策與假設.md": text}))


def test_提到的專案檔案不存在會失敗_存在則通過(tmp_path):
    root = make(tmp_path)
    (root / "docs" / "manual" / "04-設計決策與假設.md").write_text(
        BASE["04-設計決策與假設.md"] + "\n腳本在 `docs/db/missing.sql`\n", encoding="utf-8")
    assert any("提到的專案檔案不存在" in f for f in check_manual.run(root).failures)
    (root / "docs" / "db").mkdir()
    (root / "docs" / "db" / "missing.sql").write_text("-- x", encoding="utf-8")
    assert check_manual.run(root).failures == []


def test_標示規劃中的路徑不檢查存在(tmp_path):
    text = BASE["04-設計決策與假設.md"] + "\n規劃中：`migrations/0002_next.sql`\n"
    assert failures(tmp_path, **{"04-設計決策與假設.md": text}) == []


# ------------------------------------------------------------------ 環境變數名稱

def test_維運手冊提到程式裡找不到的環境變數會失敗(tmp_path):
    text = BASE["03-維運手冊.md"] + "\n設定 `NO_SUCH_VARIABLE_XYZ` 指定位置\n"
    assert any("NO_SUCH_VARIABLE_XYZ" in f for f in failures(tmp_path, **{"03-維運手冊.md": text}))


def test_標示規劃中的環境變數不檢查(tmp_path):
    text = BASE["03-維運手冊.md"] + "\n規劃中：`NO_SUCH_VARIABLE_XYZ`\n"
    assert failures(tmp_path, **{"03-維運手冊.md": text}) == []


def test_程式裡有出現的環境變數通過(tmp_path):
    root = make(tmp_path)
    (root / "app.py").write_text('import os\nos.environ.get("MY_REAL_SETTING")\n', encoding="utf-8")
    (root / "docs" / "manual" / "03-維運手冊.md").write_text(
        BASE["03-維運手冊.md"] + "\n設定 `MY_REAL_SETTING`\n", encoding="utf-8")
    assert check_manual.run(root).failures == []


# ------------------------------------------------------------------ 命令列與整合

def test_命令列結束碼(tmp_path, capsys):
    good = make(tmp_path / "good")
    assert check_manual.main(["--root", str(good)]) == 0
    bad = make(tmp_path / "bad", **{"05-版本與變更.md": None})
    assert check_manual.main(["--root", str(bad)]) == 1
    assert "未通過" in capsys.readouterr().out


def test_找不到手冊資料夾會失敗(tmp_path):
    assert any("找不到手冊資料夾" in f for f in check_manual.run(tmp_path).failures)


def test_真實手冊通過自檢():
    """整合測試：專案目前的手冊必須通過自檢，之後有人改壞就會在這裡失敗。"""
    report = check_manual.run(ROOT)
    assert report.failures == [], "\n".join(report.failures)
