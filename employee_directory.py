"""公司員工資料表（base.kh_ad_employees）的唯讀查詢：選人、核對工號。

依部門的 platform-people-access 規則，並改為直接使用 psycopg：
  * 只有 SELECT。這張表是全公司共用的，任何寫入都違反規範。
  * 表名、欄位名只接受識別字並由 psycopg 加引號；查詢值一律用參數；LIKE 的 % _ \\ 視為一般字元。
  * 讀不到（沒授權、欄位對錯）時丟 EmployeeError，訊息說明要請 DBA 做什麼；呼叫端回 502，不要回 500。
  * 每次查詢用獨立的連線，讀取失敗不會弄壞呼叫端的交易。

欄位名稱不寫死，由設定對應（settings.ini 的 [Employees]，預設值見 DEFAULT_COLUMNS）。
"""
import re
from dataclasses import asdict, dataclass

import psycopg
from psycopg import sql

IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
COLUMNS = ("account", "name", "email", "department", "title")
REQUIRED = ("account", "name", "email")
SEARCHABLE = ("account", "name", "email", "department", "title")
SEARCH_LIMIT = 20
MAX_WORDS = 3

# 欄位名稱已由使用者提供實際欄位清單確認（empno、empname、email、department_name、title）；
# 表內另有 manager_empno、updated_at、department_code，本系統不使用
DEFAULT_COLUMNS = {"account": "empno", "name": "empname", "email": "email",
                   "department": "department_name", "title": "title"}


class EmployeeError(RuntimeError):
    """員工資料表有設定但讀不到（權限、欄位名稱錯誤），或設定本身不正確。"""


@dataclass
class Employee:
    account: str
    name: str
    email: str = ""
    department: str = ""
    title: str = ""

    def as_dict(self):
        return asdict(self)


def _like(word):
    """把使用者輸入轉成 LIKE 的字面比對（% _ \\ 都當一般字元）。"""
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").lower() + "%"


class EmployeeDirectory:
    def __init__(self, database_url, table, columns=None, active=None, connect_timeout=5):
        self.database_url = database_url
        self.table = (table or "").strip()
        merged = dict(DEFAULT_COLUMNS)
        merged.update({k: v for k, v in (columns or {}).items() if v})
        self.columns = {c: merged.get(c) or None for c in COLUMNS}
        self.active = active or None          # {"column": "status", "values": ["在職"]}
        self.connect_timeout = connect_timeout
        if self.configured:
            self._validate()

    @classmethod
    def from_config(cls, database_url, table, config):
        """依 settings.ini 的 [Employees] 建立。沒設定表名（EMPLOYEE_TABLE）就是「未設定」，不是錯誤。"""
        columns, active = {}, None
        if config is not None and config.has_section("Employees"):
            for key, name in (("account", "Account"), ("name", "Name"), ("email", "Email"),
                              ("department", "Department"), ("title", "Title")):
                value = config.get("Employees", name, fallback="").strip()
                if value:
                    columns[key] = value
            column = config.get("Employees", "ActiveColumn", fallback="").strip()
            values = [v.strip() for v in config.get("Employees", "ActiveValues", fallback="").split(",") if v.strip()]
            if column and values:
                active = {"column": column, "values": values}
        return cls(database_url, table, columns, active)

    @property
    def configured(self):
        return bool(self.table)

    # ------------------------------------------------------------ 設定檢查
    def _validate(self):
        parts = self.table.split(".")
        if len(parts) not in (1, 2) or not all(IDENTIFIER.match(p) for p in parts):
            raise EmployeeError(f"EMPLOYEE_TABLE 格式不正確：{self.table}（請寫成 schema.table）")
        for key in REQUIRED:
            if not self.columns.get(key):
                raise EmployeeError(f"員工資料表的欄位對應缺少「{key}」")
        for key, name in self.columns.items():
            if name and not IDENTIFIER.match(name):
                raise EmployeeError(f"員工資料表的欄位名稱不合法：{key} = {name}")
        if self.active:
            if not IDENTIFIER.match(self.active.get("column") or ""):
                raise EmployeeError("員工資料表的在職欄位名稱不合法")

    def _table_ident(self):
        return sql.Identifier(*self.table.split("."))

    def _select(self):
        return sql.SQL(", ").join(
            sql.SQL("{} AS {}").format(sql.Identifier(self.columns[c]), sql.Identifier(c))
            for c in COLUMNS if self.columns.get(c))

    def _active_clause(self):
        if not self.active:
            return sql.SQL(""), []
        return (sql.SQL(" AND {} = ANY(%s)").format(sql.Identifier(self.active["column"])),
                [list(self.active["values"])])

    # ------------------------------------------------------------ 查詢
    def _query(self, where, params, limit=None, order=True):
        active_sql, active_params = self._active_clause()
        query = sql.SQL("SELECT {cols} FROM {table} WHERE TRUE{where}{active}{order}{limit}").format(
            cols=self._select(), table=self._table_ident(), where=where, active=active_sql,
            order=sql.SQL(" ORDER BY {}").format(sql.Identifier("account")) if order else sql.SQL(""),
            limit=sql.SQL(" LIMIT {}").format(sql.Literal(limit)) if limit else sql.SQL(""))
        try:
            with psycopg.connect(self.database_url, connect_timeout=self.connect_timeout) as conn:
                cur = conn.execute(query, params + active_params)
                names = [d.name for d in cur.description]
                return [dict(zip(names, row)) for row in cur.fetchall()]
        except psycopg.errors.InsufficientPrivilege:
            raise EmployeeError(
                f"沒有讀取員工資料表 {self.table} 的權限，請 DBA 授權給本系統的讀寫群組："
                f"GRANT USAGE ON SCHEMA base TO kepware_monitor_rw; "
                f"GRANT SELECT ON {self.table} TO kepware_monitor_rw;") from None
        except psycopg.errors.UndefinedColumn as ex:
            raise EmployeeError(f"員工資料表的欄位對應不在表裡（{ex.diag.message_primary}），請檢查 settings.ini 的 [Employees]") from None
        except psycopg.errors.UndefinedTable:
            raise EmployeeError(f"找不到員工資料表 {self.table}") from None
        except psycopg.Error as ex:
            raise EmployeeError(f"員工資料表查詢失敗：{type(ex).__name__}") from None

    @staticmethod
    def _employee(row):
        return Employee(**{k: ("" if row.get(k) is None else str(row.get(k))) for k in COLUMNS if k in row})

    def search(self, query):
        """工號、姓名、Email、部門、職稱的部分比對（不分大小寫）；多個字詞須全部符合；最多回 20 筆。"""
        words = [w for w in (query or "").split() if w][:MAX_WORDS]
        if not self.configured or not words:
            return []
        where_parts, params = [], []
        for word in words:
            ors = []
            for key in SEARCHABLE:
                if self.columns.get(key):
                    ors.append(sql.SQL("LOWER(CAST({} AS VARCHAR(200))) LIKE %s ESCAPE '\\'")
                               .format(sql.Identifier(self.columns[key])))
                    params.append(_like(word))
            where_parts.append(sql.SQL("(") + sql.SQL(" OR ").join(ors) + sql.SQL(")"))
        where = sql.SQL(" AND ") + sql.SQL(" AND ").join(where_parts)
        return [self._employee(r) for r in self._query(where, params, limit=SEARCH_LIMIT)]

    def find(self, accounts):
        """依工號（不分大小寫）查多筆；回傳 {傳入的工號寫法: Employee}，查無的不在結果裡。"""
        wanted = list(dict.fromkeys(a for a in (accounts or []) if a))
        if not self.configured or not wanted:
            return {}
        where = sql.SQL(" AND LOWER(CAST({} AS VARCHAR(200))) = ANY(%s)").format(sql.Identifier(self.columns["account"]))
        rows = self._query(where, [[a.lower() for a in wanted]], order=False)
        by_lower = {r["account"].lower(): self._employee(r) for r in rows}
        return {a: by_lower[a.lower()] for a in wanted if a.lower() in by_lower}

    def describe(self, accounts):
        """給名單頁用：{工號: {"found": 是否查得到, 姓名…}}；沒設定員工表回傳空 dict。"""
        if not self.configured:
            return {}
        found = self.find(accounts)
        out = {}
        for account in dict.fromkeys(a for a in (accounts or []) if a):
            e = found.get(account)
            out[account] = {"found": True, **e.as_dict()} if e else {"found": False}
        return out
