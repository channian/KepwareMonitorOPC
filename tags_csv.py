"""監控點位清單 tags.csv 的讀寫：背景服務與網站共用，編碼規則只寫在這裡。

讀取：UTF-8（有沒有 BOM 都可以）優先；不是 UTF-8 就當成 Big5（cp950）——繁體中文 Windows 的 Excel
存「CSV（逗號分隔）」就是這個編碼。兩種都解不開才算錯誤，並說明怎麼處理。
寫入：UTF-8 含 BOM，這樣用 Excel 直接打開，中文才不會變成亂碼。
"""
import csv
import io
from pathlib import Path


class TagsCsvError(ValueError):
    """點位清單讀不懂；訊息可以直接給使用者看。"""


def decode(data):
    for encoding in ("utf-8-sig", "cp950"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise TagsCsvError("tags.csv 的編碼不是 UTF-8 或 Big5，無法讀取。"
                       "請用 Excel 另存新檔，類型選「CSV UTF-8（逗號分隔）」")


def read(path):
    """回傳 (欄位名稱清單, 資料列清單)；缺少的欄位補空字串，完全空白的列略過。"""
    reader = csv.DictReader(io.StringIO(decode(Path(path).read_bytes()), newline=""), restval="")
    headers = [(h or "").strip() for h in (reader.fieldnames or [])]
    if not headers:
        return [], []
    if "Name" not in headers or "NodeId" not in headers:
        raise TagsCsvError("tags.csv 第一列找不到 Name 或 NodeId 欄位，請確認第一列是欄位名稱，並以逗號分隔")
    reader.fieldnames = headers
    rows = []
    for row in reader:
        row.pop(None, None)                       # 比欄位名稱多出來的格子
        if any((v or "").strip() for v in row.values()):
            rows.append(row)
    return headers, rows


def write(path, headers, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, "") for h in headers})
