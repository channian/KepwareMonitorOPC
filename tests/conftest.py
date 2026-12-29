"""測試共用設定。

需要 PostgreSQL 的測試（標記 ``@pytest.mark.db``）讀環境變數 TEST_DATABASE_URL，
沒設定就整批跳過，所以沒有資料庫的機器也能跑其餘測試。

TEST_DATABASE_URL 請指向「專供測試的資料庫」，並用能建表的帳號（例如超級使用者）：
測試會**刪除並重建** kepware_monitor Schema，絕對不要指向正式或共用資料庫。
"""
import os
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
# 版本紀錄表保留；不可變紀錄表有「禁止 TRUNCATE」的觸發器，清理時用 replica 模式（只有超級使用者能）暫時繞過
_KEEP = {"schema_migrations"}


def pytest_configure(config):
    config.addinivalue_line("markers", "db: 需要 PostgreSQL（環境變數 TEST_DATABASE_URL），沒設定就跳過")


@pytest.fixture(scope="session")
def pg_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("未設定 TEST_DATABASE_URL，略過需要 PostgreSQL 的測試")
    import psycopg
    import db_migrate
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS kepware_monitor CASCADE")
        conn.execute("CREATE SCHEMA kepware_monitor")      # 正式環境由 DBA 建立（docs/db/02）
    with psycopg.connect(url) as conn:
        db_migrate.apply_pending(conn, db_migrate.find_migrations(MIGRATIONS), log=lambda *_: None)
    return url


@pytest.fixture
def db(pg_url):
    """每個測試一份乾淨的資料（保留表結構、排程設定與不可變紀錄表）。"""
    import psycopg
    from db_service import DatabaseService
    with psycopg.connect(pg_url, autocommit=True) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'kepware_monitor'") if r[0] not in _KEEP]
        conn.execute("SET session_replication_role = replica")
        conn.execute("TRUNCATE " + ", ".join(f"kepware_monitor.{t}" for t in tables) + " RESTART IDENTITY CASCADE")
        conn.execute("SET session_replication_role = DEFAULT")
        conn.execute("INSERT INTO kepware_monitor.backup_schedule (id) VALUES (1) ON CONFLICT DO NOTHING")
    return DatabaseService(pg_url)
