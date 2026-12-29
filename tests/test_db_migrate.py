"""db_migrate：Migration 執行程式。"""
from pathlib import Path

import psycopg
import pytest

import db_migrate

REAL = Path(__file__).resolve().parent.parent / "migrations"


# ------------------------------------------------------------------ 不需要資料庫
def test_找檔案只認編號開頭的sql且依版本排序(tmp_path):
    for name in ["0002_b.sql", "0001_initial.sql", "notes.txt", "README.md", "x_0003.sql", "0010_z.sql"]:
        (tmp_path / name).write_text("select 1;", encoding="utf-8")
    assert [v for v, _ in db_migrate.find_migrations(tmp_path)] == ["0001_initial", "0002_b", "0010_z"]


def test_真正的migrations資料夾至少有0001():
    versions = [v for v, _ in db_migrate.find_migrations(REAL)]
    assert versions and versions[0] == "0001_initial"


def test_沒有連線字串結束碼非0(monkeypatch, capsys):
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert db_migrate.main([]) == 1
    assert "MIGRATION_DATABASE_URL" in capsys.readouterr().err


def test_擁有者角色名稱含特殊字元會拒絕(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://x@127.0.0.1:1/x")
    monkeypatch.setenv("DATABASE_OWNER_ROLE", 'evil"; DROP TABLE x; --')
    assert db_migrate.main([]) == 1
    assert "DATABASE_OWNER_ROLE" in capsys.readouterr().err


def test_help不連資料庫(capsys):
    with pytest.raises(SystemExit) as exc:
        db_migrate.main(["--help"])
    assert exc.value.code == 0


def test_連線失敗不洩漏密碼(monkeypatch, capsys):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://u:SuperSecret99@127.0.0.1:1/x?connect_timeout=1")
    assert db_migrate.main([]) == 1
    err = capsys.readouterr().err
    assert "SuperSecret99" not in err and "Migration 失敗" in err


# ------------------------------------------------------------------ 需要資料庫
@pytest.fixture
def fresh(pg_url):
    """空的 kepware_monitor Schema；測完把真正的表結構還原，不影響其他測試。"""
    def reset():
        with psycopg.connect(pg_url, autocommit=True) as c:
            c.execute("DROP SCHEMA IF EXISTS kepware_monitor CASCADE")
            c.execute("CREATE SCHEMA kepware_monitor")
    reset()
    yield pg_url
    reset()
    with psycopg.connect(pg_url) as c:
        db_migrate.apply_pending(c, db_migrate.find_migrations(REAL), log=lambda *_: None)


def tables(url):
    with psycopg.connect(url) as c:
        return {r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='kepware_monitor'")}


@pytest.mark.db
def test_第一次套用建出全部資料表並記錄版本_第二次不重做(fresh):
    migrations = db_migrate.find_migrations(REAL)
    with psycopg.connect(fresh) as c:
        assert db_migrate.apply_pending(c, migrations, log=lambda *_: None) == [v for v, _ in migrations]
    assert len(tables(fresh)) == 15            # 0001 的 14 張 + 0002 的憑證表（0003 只加欄位）
    with psycopg.connect(fresh) as c:
        assert db_migrate.apply_pending(c, migrations, log=lambda *_: None) == []
        assert "0001_initial" in db_migrate.applied_versions(c)


@pytest.mark.db
def test_失敗的Migration整支回復且不記版本(fresh, tmp_path):
    (tmp_path / "0001_ok.sql").write_text(
        "CREATE TABLE kepware_monitor.schema_migrations(version varchar(100) primary key, applied_at timestamptz default now());"
        "CREATE TABLE kepware_monitor.a(i int);", encoding="utf-8")
    (tmp_path / "0002_bad.sql").write_text(
        "CREATE TABLE kepware_monitor.b(i int); SELECT 1/0;", encoding="utf-8")
    with psycopg.connect(fresh) as c:
        with pytest.raises(psycopg.errors.DivisionByZero):
            db_migrate.apply_pending(c, db_migrate.find_migrations(tmp_path), log=lambda *_: None)
    assert tables(fresh) == {"schema_migrations", "a"}          # 0002 的 b 沒有留下
    with psycopg.connect(fresh) as c:
        assert db_migrate.applied_versions(c) == {"0001_ok"}


@pytest.mark.db
def test_dry_run只列出不執行(fresh, monkeypatch, capsys):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", fresh)
    assert db_migrate.main(["--dry-run"]) == 0
    assert "0001_initial" in capsys.readouterr().out
    assert tables(fresh) == set()


@pytest.mark.db
def test_main套用並指定擁有者角色(fresh, monkeypatch, capsys):
    with psycopg.connect(fresh, autocommit=True) as c:
        c.execute("DROP ROLE IF EXISTS mig_test_owner")
        c.execute("CREATE ROLE mig_test_owner NOLOGIN")
        c.execute("GRANT ALL ON SCHEMA kepware_monitor TO mig_test_owner")
    try:
        monkeypatch.setenv("MIGRATION_DATABASE_URL", fresh)
        monkeypatch.setenv("DATABASE_OWNER_ROLE", "mig_test_owner")
        assert db_migrate.main([]) == 0
        with psycopg.connect(fresh) as c:
            owners = {r[0] for r in c.execute(
                "SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname='kepware_monitor'")}
        assert owners == {"mig_test_owner"}                       # 表屬於 owner，不是連線帳號
        assert db_migrate.main([]) == 0                           # 重複執行不報錯
        assert "沒有新的 Migration" in capsys.readouterr().out
    finally:
        with psycopg.connect(fresh, autocommit=True) as c:
            c.execute("DROP SCHEMA kepware_monitor CASCADE")
            c.execute("CREATE SCHEMA kepware_monitor")
            c.execute("DROP OWNED BY mig_test_owner")
            c.execute("DROP ROLE mig_test_owner")


@pytest.mark.db
def test_NOINHERIT的migrator帳號也能套用_要在讀版本紀錄表之前就先切成owner(fresh):
    """部署標準的 migrator 帳號是 NOINHERIT：本身對本系統 Schema 沒有任何權限，只能 SET ROLE 成 owner。

    先前的實作在切成 owner 之前就去查版本紀錄表，部署時出現
    「InsufficientPrivilege: permission denied for schema kepware_monitor」。
    用 SET SESSION AUTHORIZATION 模擬 migrator 登入（不需要密碼，也不必連線認證設定）。
    """
    owner, migrator = "kmtest_owner", "kmtest_migrator"
    migrations = db_migrate.find_migrations(REAL)
    with psycopg.connect(fresh, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS kepware_monitor CASCADE")
        for role in (migrator, owner):
            c.execute(f"DROP ROLE IF EXISTS {role}")
        c.execute(f"CREATE ROLE {owner} NOLOGIN")
        c.execute(f"CREATE ROLE {migrator} LOGIN NOINHERIT")
        c.execute(f"GRANT {owner} TO {migrator}")                       # 只允許 SET ROLE，不繼承權限
        c.execute(f"CREATE SCHEMA kepware_monitor AUTHORIZATION {owner}")
    try:
        # 1) 前提成立：以 migrator 本人身分連 Schema 都沒有權限（這是舊版程式出錯的地方）
        with psycopg.connect(fresh) as conn:
            conn.execute(f"SET SESSION AUTHORIZATION {migrator}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db_migrate.applied_versions(conn)
        # 2) 指定 owner 時：dry-run 與實際套用都能完成，表歸 owner 所有，重跑不會再做
        with psycopg.connect(fresh) as conn:
            conn.execute(f"SET SESSION AUTHORIZATION {migrator}")
            applied = db_migrate.apply_pending(conn, migrations, owner_role=owner, log=lambda *_: None)
            assert applied == [v for v, _ in migrations]
        with psycopg.connect(fresh) as conn:
            conn.execute(f"SET SESSION AUTHORIZATION {migrator}")
            assert db_migrate.apply_pending(conn, migrations, owner_role=owner, log=lambda *_: None) == []
        with psycopg.connect(fresh, autocommit=True) as c:
            owners = {r[0] for r in c.execute("SELECT tableowner FROM pg_tables WHERE schemaname = 'kepware_monitor'")}
            assert owners == {owner}
    finally:
        with psycopg.connect(fresh, autocommit=True) as c:
            c.execute("DROP SCHEMA IF EXISTS kepware_monitor CASCADE")
            c.execute("CREATE SCHEMA kepware_monitor")
            for role in (migrator, owner):
                c.execute(f"DROP ROLE IF EXISTS {role}")
