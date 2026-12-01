"""人員與權限的儲存規則（platform-people-access 的 save_person）。全部在後端驗證，違反時丟 PeopleError。

  1. 必須填修改理由。
  2. 角色只能是 viewer、admin；啟用中的人至少要有一個角色。
  3. 身分以員工資料表為準（有設定時）：新工號查無就拒絕；姓名、Email 由伺服器查表帶入，表單送來的不採用；
     新人員的工號採用員工表的大小寫寫法。已在名單、但員工表已查無的人（離職、調動）：權限保留、
     姓名與 Email 維持上次快照，不自動停用或刪除。
  4. 自我保護：不能停用自己、不能移除自己的系統管理員；停用或降級最後一位啟用中的系統管理員時拒絕
     （有設定 AUTH_ADMIN_ACCOUNTS 時可放行，因為那些帳號永遠能登入）。
  5. 沒設定員工表時才接受表單的姓名，頁面會警告「無法核對是誰」。
"""
import app_config
from employee_directory import EmployeeError
from web.auth import ADMIN, ALL_ROLES, valid_account


class PeopleError(Exception):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.message = message
        self.status = status


def save_person(db, directory, actor, account, roles, active, reason, display_name="", email=""):
    """新增或修改人員；回傳儲存後的人員。actor 是操作者的工號。"""
    account = (account or "").strip()
    reason = (reason or "").strip()
    if not valid_account(account):
        raise PeopleError("工號格式不正確")
    if not reason:
        raise PeopleError("請填寫修改理由")
    roles = list(dict.fromkeys(roles or []))
    bad = [r for r in roles if r not in ALL_ROLES]
    if bad:
        raise PeopleError(f"不支援的角色：{'、'.join(map(str, bad))}")
    if active and not roles:
        raise PeopleError("啟用中的人員至少要選一個角色（或將此人員停用）")

    existing = db.get_person(account)
    name, mail = (existing["display_name"], existing["email"]) if existing else ((display_name or "").strip(), (email or "").strip())
    stored_account = existing["account"] if existing else account

    if directory is not None and directory.configured:
        try:
            found = directory.find([account]).get(account)
        except EmployeeError as ex:
            if existing is None:
                raise PeopleError(f"員工資料表無法讀取，不能新增人員：{ex}", 502)
            found = None                                  # 名單裡已有的人：讀不到員工表時維持快照
        if found:
            stored_account = existing["account"] if existing else found.account
            name, mail = found.name, found.email
        elif existing is None:
            raise PeopleError(f"員工資料表查無工號 {account}，請從員工清單選取")
    elif existing is None and not name:
        raise PeopleError("未設定員工資料表：請填寫姓名")

    _check_self_protection(db, actor, stored_account, roles, active)
    return db.save_person(stored_account, name, mail, roles, active, reason, actor)


def _check_self_protection(db, actor, target, roles, active):
    is_self = (actor or "").lower() == target.lower()
    if is_self and not active:
        raise PeopleError("不能停用自己的帳號")
    if is_self and ADMIN not in roles:
        raise PeopleError("不能移除自己的系統管理員角色")
    current = db.get_person(target)
    was_admin = bool(current and current["active"] and ADMIN in current["roles"])
    will_be_admin = bool(active and ADMIN in roles)
    if was_admin and not will_be_admin and not app_config.AUTH_ADMIN_ACCOUNTS:
        if db.count_active_admins(exclude_account=target) == 0:
            raise PeopleError("這是最後一位啟用中的系統管理員，不能停用或降級；請先指定另一位管理員")
