"""套用資料庫 Migration（migrations/*.sql）。

用法：python db_migrate.py [--dry-run] [--dir 資料夾]

  * 連線字串：MIGRATION_DATABASE_URL（部署時由工具提供 migrator 帳號）；沒有就用 DATABASE_URL。
    MIGRATION_DATABASE_URL 不要寫進 .env。
  * DATABASE_OWNER_ROLE：有設定時，每支 Migration 在同一條連線先 SET ROLE 成這個 owner，
    建出來的表才會屬於 owner 而不是 migrator（開發機用超級使用者連線時可以不設）。
  * 可重複執行：已套用的（記在 kepware_monitor.schema_migrations）不會再做。
  * 每支 Migration 在自己的交易內執行，失敗就整支回復，結束碼非 0。
  * 只做建表與修改本系統 Schema 內的物件；不建立角色、不授權（屬 DBA 作業，見 docs/db/）。
"""
import argparse
import os
import re
import sys
from pathlib import Path

import psycopg
from psycopg import sql

import app_config  # noqa: F401  載入 .env（APP_CONFIG_FILE）

SCHEMA = "kepware_monitor"
DEFAULT_DIR = Path(__file__).resolve().parent / "migrations"
_FILE_PATTERN = re.compile(r"^(\d{4}_[A-Za-z0-9_]+)\.sql$")
_ROLE_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")


def find_migrations(directory):
    """回傳依版本排序的 [(版本, 路徑)]；版本是不含副檔名的檔名。"""
    found = []
    for path in Path(directory).iterdir():
        m = _FILE_PATTERN.match(path.name)
        if m:
            found.append((m.group(1), path))
    return sorted(found)


def applied_versions(conn):
    """已套用的版本；版本紀錄表還不存在（第一次執行）時回傳空集合。"""
    exists = conn.execute("SELECT to_regclass(%s)", (f"{SCHEMA}.schema_migrations",)).fetchone()[0]
    if exists is None:
        return set()
    return {row[0] for row in conn.execute(
        sql.SQL("SELECT version FROM {}.schema_migrations").format(sql.Identifier(SCHEMA)))}


def become_owner(conn, owner_role):
    """在同一條連線切成 owner 角色（沒指定就不切，例如開發機用超級使用者連線）。

    要在「讀版本紀錄表之前」就切：部署用的 migrator 帳號是 NOINHERIT，本身對本系統 Schema 沒有任何權限，
    不先切成 owner 連查版本紀錄表都會 permission denied for schema。
    """
    if owner_role:
        conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(owner_role)))


def apply_pending(conn, migrations, owner_role=None, log=print):
    """依序套用尚未套用的 Migration，回傳這次套用的版本清單。"""
    become_owner(conn, owner_role)
    done = applied_versions(conn)
    conn.commit()                       # SET ROLE 是連線層級的設定，commit 後仍然有效
    applied = []
    for version, path in migrations:
        if version in done:
            continue
        log(f"套用 {version} …")
        script = path.read_text(encoding="utf-8")
        try:
            become_owner(conn, owner_role)         # 前一支失敗 rollback 時 SET ROLE 也會被還原，所以每支都再切一次
            conn.execute(script)
            conn.execute(
                sql.SQL("INSERT INTO {}.schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING")
                .format(sql.Identifier(SCHEMA)), (version,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        applied.append(version)
    return applied


def main(argv=None):
    parser = argparse.ArgumentParser(description="套用資料庫 Migration（可重複執行）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="Migration 檔案資料夾（預設為專案的 migrations）")
    parser.add_argument("--dry-run", action="store_true", help="只列出尚未套用的 Migration，不執行")
    args = parser.parse_args(argv)

    url = os.environ.get("MIGRATION_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        print("找不到連線字串：請設定 MIGRATION_DATABASE_URL 或 DATABASE_URL", file=sys.stderr)
        return 1
    owner = (os.environ.get("DATABASE_OWNER_ROLE") or "").strip() or None
    if owner and not _ROLE_PATTERN.match(owner):
        print("DATABASE_OWNER_ROLE 只能包含英數與底線", file=sys.stderr)
        return 1

    migrations = find_migrations(args.dir)
    if not migrations:
        print(f"{args.dir} 裡沒有 Migration 檔", file=sys.stderr)
        return 1

    try:
        with psycopg.connect(url, autocommit=False, connect_timeout=15) as conn:
            if args.dry_run:
                become_owner(conn, owner)
                done = applied_versions(conn)
                pending = [v for v, _ in migrations if v not in done]
                print("尚未套用：" + ("、".join(pending) if pending else "（無）"))
                return 0
            applied = apply_pending(conn, migrations, owner_role=owner)
    except Exception as ex:
        # 連線字串含密碼，錯誤訊息只印例外類型與簡短說明，不印連線字串
        print(f"Migration 失敗：{type(ex).__name__}: {str(ex).splitlines()[0] if str(ex) else ''}", file=sys.stderr)
        return 1
    print(f"完成，本次套用 {len(applied)} 支：" + ("、".join(applied) if applied else "（沒有新的 Migration）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
