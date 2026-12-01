"""EmployeeDirectory：員工資料表唯讀查詢（需要 PostgreSQL；測試資料庫裡建一張模擬的 base.kh_ad_employees）。"""
import configparser

import psycopg
import pytest

from employee_directory import EmployeeDirectory, EmployeeError


@pytest.fixture
def employees(pg_url):
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS base CASCADE")
        c.execute("CREATE SCHEMA base")
        c.execute("""CREATE TABLE base.kh_ad_employees(empno varchar(20) primary key, empname text, email text,
                     department_name text, title text, manager_empno varchar(20), status text)""")
        c.execute("""INSERT INTO base.kh_ad_employees VALUES
            ('A1001','王小明','a1001@example.com','資訊部','工程師',NULL,'在職'),
            ('A1002','李大華','a1002@example.com','資訊部','經理','A1001','在職'),
            ('B2001','陳美麗',NULL,'人資部','專員',NULL,'在職'),
            ('X_1','底線測試','x@example.com','測試部','',NULL,'在職'),
            ('XA1','不是底線','xa@example.com','測試部','',NULL,'在職'),
            ('C3001','離職者','c@example.com','資訊部','工程師',NULL,'離職')""")
    yield pg_url
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS base CASCADE")


def directory(url, **kw):
    return EmployeeDirectory(url, kw.pop("table", "base.kh_ad_employees"), **kw)


def test_未設定表名不是錯誤_只是不可用(pg_url):
    d = EmployeeDirectory(pg_url, "")
    assert d.configured is False
    assert d.search("王") == [] and d.find(["A1"]) == {} and d.describe(["A1"]) == {}


def test_搜尋_工號姓名部門職稱Email_不分大小寫(employees):
    d = directory(employees)
    assert [e.account for e in d.search("王")] == ["A1001"]                 # 一個字就能查
    assert [e.account for e in d.search("a1002")] == ["A1002"]
    assert [e.account for e in d.search("A1002@EXAMPLE")] == ["A1002"]
    assert [e.account for e in d.search("人資")] == ["B2001"]
    assert [e.account for e in d.search("經理")] == ["A1002"]


def test_多個字詞要全部符合(employees):
    d = directory(employees)
    assert [e.account for e in d.search("資訊部 工程師")] == ["A1001", "C3001"]
    assert [e.account for e in d.search("資訊部 經理")] == ["A1002"]
    assert d.search("資訊部 人資") == []


def test_百分比與底線當一般字元(employees):
    d = directory(employees)
    assert [e.account for e in d.search("x_1")] == ["X_1"]                  # 不會變成萬用字元而連 XA1 都查到
    assert d.search("%") == []


def test_空查詢回空清單(employees):
    assert directory(employees).search("") == [] and directory(employees).search("   ") == []


def test_空的Email轉成空字串(employees):
    e = directory(employees).search("陳美麗")[0]
    assert (e.email, e.department, e.title) == ("", "人資部", "專員")


def test_SQL注入字串只是普通查詢字詞(employees):
    d = directory(employees)
    assert d.search("'; DROP TABLE base.kh_ad_employees; --") == []
    assert len(d.search("王")) == 1                                          # 表還在


def test_最多回20筆(pg_url, employees):
    with psycopg.connect(pg_url, autocommit=True) as c:
        for i in range(30):
            c.execute("INSERT INTO base.kh_ad_employees(empno, empname, email) VALUES (%s, %s, %s)", (f"M{i:03d}", f"批量{i}", ""))
    assert len(directory(employees).search("批量")) == 20


def test_find_不分大小寫_回傳傳入的寫法(employees):
    found = directory(employees).find(["a1001", "B2001", "NOPE"])
    assert set(found) == {"a1001", "B2001"} and found["a1001"].name == "王小明"


def test_describe_標示查無此工號(employees):
    info = directory(employees).describe(["A1001", "ZZZ"])
    assert info["A1001"]["found"] is True and info["A1001"]["name"] == "王小明"
    assert info["ZZZ"] == {"found": False}


def test_只列在職者(employees):
    d = directory(employees, active={"column": "status", "values": ["在職"]})
    assert [e.account for e in d.search("工程師")] == ["A1001"]             # 離職者 C3001 不列
    assert d.find(["C3001"]) == {}


def test_從settings_ini讀欄位對應(employees):
    cfg = configparser.ConfigParser()
    cfg.read_string("[Employees]\nAccount = empno\nName = empname\nEmail = email\nDepartment = department_name\n"
                    "ActiveColumn = status\nActiveValues = 在職, 試用\n")
    d = EmployeeDirectory.from_config(employees, "base.kh_ad_employees", cfg)
    assert d.columns["account"] == "empno" and d.active == {"column": "status", "values": ["在職", "試用"]}
    assert [e.account for e in d.search("王")] == ["A1001"]


@pytest.mark.parametrize("table", ["base.kh;drop", "a.b.c", "base.", "1abc", "base.kh ad"])
def test_表名不合法就拒絕(pg_url, table):
    with pytest.raises(EmployeeError, match="EMPLOYEE_TABLE"):
        EmployeeDirectory(pg_url, table)


def test_欄位名稱不合法就拒絕(pg_url):
    with pytest.raises(EmployeeError, match="不合法"):
        EmployeeDirectory(pg_url, "base.kh_ad_employees", {"name": 'x"; DROP'})


def test_欄位對應不在表裡_給清楚訊息(employees):
    d = directory(employees, columns={"department": "no_such_column"})
    with pytest.raises(EmployeeError, match="欄位對應不在表裡"):
        d.search("王")


def test_找不到表(employees):
    with pytest.raises(EmployeeError, match="找不到員工資料表"):
        directory(employees, table="base.not_exists").search("王")


def test_沒有授權時訊息說明要請DBA做什麼(pg_url, employees):
    denied_url = pg_url.replace("postgres@", "emp_denied@")
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("DROP ROLE IF EXISTS emp_denied")
        c.execute("CREATE ROLE emp_denied LOGIN")
    try:
        with pytest.raises(EmployeeError) as exc:
            directory(denied_url).search("王")
        message = str(exc.value)
        assert "GRANT USAGE ON SCHEMA base" in message and "GRANT SELECT ON base.kh_ad_employees" in message
        assert "kepware_monitor_rw" in message
    finally:
        with psycopg.connect(pg_url, autocommit=True) as c:
            c.execute("DROP ROLE emp_denied")


def test_只讀不寫_程式碼沒有寫入員工表的SQL():
    import re
    from pathlib import Path
    text = Path(__file__).resolve().parent.parent.joinpath("employee_directory.py").read_text(encoding="utf-8")
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE)\b\s", re.sub(r'""".*?"""', "", text, flags=re.S))
