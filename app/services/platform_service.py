# -*- coding: utf-8 -*-
"""平台运营后台业务规则。

这里集中回答一个只有平台侧才有的问题：**商家状态能不能这么改**。
状态机写在一处，HTTP 层只负责把请求翻译成 (from, to) 两个状态：

    0 待审核 ──通过──► 1 正常
       │                  │  ▲
       └──驳回──► 4 审核驳回│  │解冻
           （可重新提交）    │  │
                          ▼  │
                          2 冻结 ──► 3 清退（不可逆）
                          1 正常 ──► 3 清退

四条必须写死的规则：
  1. **清退不可逆**。`3 → 任何状态` 一律拒绝。可逆的清退等于没有清退。
  2. **驳回、冻结、清退必须填理由**。不填理由，商家来问时运营只能猜。
  3. **状态变更是 CAS**。两个客服同时点，只有一个成功，另一个拿到 409。
  4. **冻结/清退同步禁用商家账号**（users.status=0）。只改 merchant.status
     虽然也能挡住接口（current_merchant 每次请求都校验），但后台账号列表
     看起来还是"正常"，出问题时排查方向会被带偏。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.core.errors import Conflict, Forbidden, NotFound, ParamError, Unauthorized
from app.core.security import issue_token, verify_password

__all__ = ["login", "get_me", "audit_merchant", "change_merchant_status",
           "update_merchant_rate", "create_category", "update_category"]

PLATFORM_USER_TYPE = 3
MERCHANT_USER_TYPE = 2

ST_PENDING, ST_NORMAL, ST_FROZEN, ST_CLOSED, ST_REJECTED = 0, 1, 2, 3, 4

# 目标状态 -> (允许的来源状态, 动作名)
_TRANSITIONS = {
    "approve": ((ST_PENDING, ST_REJECTED), ST_NORMAL, "MERCHANT_APPROVE"),
    "reject": ((ST_PENDING,), ST_REJECTED, "MERCHANT_REJECT"),
    "freeze": ((ST_NORMAL,), ST_FROZEN, "MERCHANT_FREEZE"),
    "unfreeze": ((ST_FROZEN,), ST_NORMAL, "MERCHANT_UNFREEZE"),
    "close": ((ST_NORMAL, ST_FROZEN), ST_CLOSED, "MERCHANT_CLOSE"),
}


def _require(repo):
    if repo is None:
        raise Conflict(msg="平台接口需要 MySQL 仓储；当前运行在内存模式")
    return repo


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------
def login(repo, *, username: str, password: str) -> dict:
    repo = _require(repo)
    user = repo.find_user(username, PLATFORM_USER_TYPE)
    # 账号不存在与密码错误必须给同一个响应：分开提示等于提供一个
    # "哪些用户名存在"的探测接口，配合撞库就是白送
    if user is None or not verify_password(password, user["password_hash"]):
        raise Forbidden(msg="账号或密码错误")
    if int(user["status"]) != 1:
        raise Forbidden(msg="账号已禁用")

    token = issue_token(user_id=int(user["id"]), user_type=PLATFORM_USER_TYPE,
                        merchant_id=0)
    return {
        "token": token,
        "expires_in": 12 * 3600,
        "user": {"user_id": int(user["id"]), "username": user["username"],
                 "nickname": user["nickname"], "user_type": PLATFORM_USER_TYPE},
    }


def get_me(repo, *, user_id: int) -> dict:
    user = _require(repo).get_user(user_id)
    if user is None or int(user["user_type"]) != PLATFORM_USER_TYPE:
        raise NotFound(msg="账号不存在")
    return {"user_id": int(user["id"]), "username": user["username"],
            "nickname": user["nickname"], "phone": user["phone"],
            "user_type": int(user["user_type"])}


# ---------------------------------------------------------------------------
# 商家审核 / 状态
# ---------------------------------------------------------------------------
def audit_merchant(repo, *, merchant_id: int, approve: bool, remark: str,
                   operator_id: int, ip: str = "") -> dict:
    repo = _require(repo)
    merchant = repo.get_merchant(merchant_id)
    if merchant is None:
        raise NotFound(msg="商家不存在")
    if int(merchant["status"]) not in (ST_PENDING, ST_REJECTED):
        raise Conflict(msg=f"商家当前状态为「{merchant['status_name']}」，"
                           f"只有待审核/审核驳回的商家可以审核")
    if not approve and not remark.strip():
        raise ParamError(msg="驳回必须填写理由")

    action = "approve" if approve else "reject"
    return _apply(repo, merchant, action=action, remark=remark,
                  operator_id=operator_id, ip=ip)


def change_merchant_status(repo, *, merchant_id: int, action: str, remark: str,
                           operator_id: int, ip: str = "") -> dict:
    if action not in _TRANSITIONS:
        raise ParamError(msg=f"不支持的操作：{action}")
    repo = _require(repo)
    merchant = repo.get_merchant(merchant_id)
    if merchant is None:
        raise NotFound(msg="商家不存在")

    to_status = _TRANSITIONS[action][1]
    if int(merchant["status"]) == ST_CLOSED:
        # 清退是终态。单独拦一次，报错文案才说得清"不是权限问题，是规则问题"
        raise Conflict(msg="该商家已清退，状态不可再变更")
    if not remark.strip() and to_status in (ST_FROZEN, ST_CLOSED):
        raise ParamError(msg="冻结/清退必须填写理由")

    return _apply(repo, merchant, action=action, remark=remark,
                  operator_id=operator_id, ip=ip)


def _apply(repo, merchant: dict, *, action: str, remark: str,
           operator_id: int, ip: str) -> dict:
    allowed, to_status, log_action = _TRANSITIONS[action]
    merchant_id = merchant["merchant_id"]
    if int(merchant["status"]) not in allowed:
        raise Conflict(msg=f"商家当前状态为「{merchant['status_name']}」，不能执行该操作")

    ok = repo.cas_merchant_status(
        merchant_id, from_statuses=list(allowed), to_status=to_status,
        remark=remark.strip(), operator_id=operator_id,
    )
    if not ok:
        # CAS 失败 = 这一瞬间被别人改掉了。重查一次给前端看真实状态
        raise Conflict(msg="商家状态已被其他操作变更，请刷新后重试")

    staff_disabled = 0
    if to_status in (ST_FROZEN, ST_CLOSED):
        staff_disabled = repo.set_merchant_staff_status(merchant_id, 0)
    elif to_status == ST_NORMAL:
        repo.set_merchant_staff_status(merchant_id, 1)

    repo.add_operation_log(
        operator_id=operator_id, merchant_id=merchant_id, action=log_action,
        target=f"merchant:{merchant_id}", reason=remark.strip(), ip=ip,
        before={"status": int(merchant["status"])},
        after={"status": to_status, "staff_disabled": staff_disabled},
    )
    return {"merchant_id": merchant_id, "from_status": int(merchant["status"]),
            "status": to_status, "staff_disabled": staff_disabled,
            "remark": remark.strip()}


def update_merchant_rate(repo, *, merchant_id: int, commission_rate: str,
                         settlement_cycle: int, operator_id: int,
                         ip: str = "") -> dict:
    repo = _require(repo)
    merchant = repo.get_merchant(merchant_id)
    if merchant is None:
        raise NotFound(msg="商家不存在")
    try:
        rate = Decimal(str(commission_rate))
    except (InvalidOperation, TypeError) as e:
        raise ParamError(msg="佣金率格式不正确") from e
    # 上限 50%：手滑把 0.05 输成 5（=500%）会让商家一分钱都拿不到，
    # 而这种错误在账单出来之前没有任何提示
    if rate < 0 or rate > Decimal("0.5"):
        raise ParamError(msg="佣金率必须在 0 ~ 0.5 之间（0.05 表示 5%）")
    if not 1 <= settlement_cycle <= 90:
        raise ParamError(msg="结算周期必须在 1 ~ 90 天之间")

    new_rate = f"{rate:.4f}"
    repo.update_merchant_rate(merchant_id, commission_rate=new_rate,
                              settlement_cycle=settlement_cycle,
                              operator_id=operator_id)
    repo.add_operation_log(
        operator_id=operator_id, merchant_id=merchant_id, action="MERCHANT_RATE",
        target=f"merchant:{merchant_id}", ip=ip,
        before={"commission_rate": merchant["commission_rate"],
                "settlement_cycle": merchant["settlement_cycle"]},
        after={"commission_rate": new_rate, "settlement_cycle": settlement_cycle},
    )
    return {"merchant_id": merchant_id, "commission_rate": new_rate,
            "settlement_cycle": settlement_cycle}


# ---------------------------------------------------------------------------
# 类目
# ---------------------------------------------------------------------------
def create_category(repo, *, parent_id: int, name: str, sort: int,
                    commission_rate: str | None, operator_id: int) -> dict:
    repo = _require(repo)
    name = name.strip()
    if not name:
        raise ParamError(msg="类目名不能为空")
    if len(name) > 64:
        raise ParamError(msg="类目名不能超过 64 字")
    if commission_rate is not None:
        try:
            rate = Decimal(str(commission_rate))
        except (InvalidOperation, TypeError) as e:
            raise ParamError(msg="类目佣金率格式不正确") from e
        if rate < 0 or rate > Decimal("0.5"):
            raise ParamError(msg="类目佣金率必须在 0 ~ 0.5 之间")
        commission_rate = f"{rate:.4f}"

    r = repo.create_category(parent_id=parent_id, name=name, sort=sort,
                             commission_rate=commission_rate)
    if not r["ok"]:
        # 区分"父类目不存在"和"规则不允许"：前者是参数错（4xx 且可修正），
        # 后者是状态冲突（要运营去处理已有数据），前端提示完全不同
        if "不存在" in r["reason"]:
            raise NotFound(msg=r["reason"])
        raise Conflict(msg=r["reason"])
    repo.add_operation_log(
        operator_id=operator_id, merchant_id=0, action="CATEGORY_CREATE",
        target=f"category:{r['category_id']}", ip="",
        after={"name": name, "parent_id": parent_id, "level": r["level"]},
    )
    return {"category_id": r["category_id"], "name": name, "level": r["level"],
            "parent_id": parent_id}


def update_category(repo, *, category_id: int, name: str | None, sort: int | None,
                    status: int | None, commission_rate: str | None,
                    operator_id: int) -> dict:
    repo = _require(repo)
    cat = repo.get_category(category_id)
    if cat is None:
        raise NotFound(msg="类目不存在")

    fields: dict = {}
    if name is not None:
        name = name.strip()
        if not name:
            raise ParamError(msg="类目名不能为空")
        fields["name"] = name
    if sort is not None:
        fields["sort"] = sort
    if status is not None:
        if status not in (0, 1):
            raise ParamError(msg="状态只能是 0停用 / 1启用")
        if status == 0:
            # 停用前必须确认没有挂商品/子类目：直接停用会让一批在售商品
            # 变成"类目不存在"，前端按类目筛选时它们凭空消失
            if cat["spu_count"] > 0:
                raise Conflict(msg=f"该类目下还有 {cat['spu_count']} 个商品，"
                                   f"请先移走商品再停用")
            if repo.count_children(category_id) > 0:
                raise Conflict(msg="该类目下还有子类目，请先处理子类目")
        fields["status"] = status
    if commission_rate is not None:
        if commission_rate == "":
            fields["commission_rate"] = None      # 空串 = 继承商家佣金率
        else:
            try:
                rate = Decimal(str(commission_rate))
            except (InvalidOperation, TypeError) as e:
                raise ParamError(msg="类目佣金率格式不正确") from e
            if rate < 0 or rate > Decimal("0.5"):
                raise ParamError(msg="类目佣金率必须在 0 ~ 0.5 之间")
            fields["commission_rate"] = f"{rate:.4f}"

    if not fields:
        raise ParamError(msg="没有需要修改的字段")
    if not repo.update_category(category_id, fields=fields):
        raise NotFound(msg="类目不存在")

    repo.add_operation_log(
        operator_id=operator_id, merchant_id=0, action="CATEGORY_UPDATE",
        target=f"category:{category_id}", ip="",
        before={k: cat.get(k) for k in fields}, after=fields,
    )
    return {"category_id": category_id, "updated": list(fields)}


# ---------------------------------------------------------------------------
# 鉴权辅助
# ---------------------------------------------------------------------------
def require_platform_user(repo, payload: dict) -> dict:
    """token 校验通过之后，再确认"这确实是平台账号"。

    只验签名不验身份是不够的：商家 token 的签名同样合法，
    如果这里不查 `ut`，任何商家都能调平台接口改自己的状态。
    """
    if int(payload.get("ut") or 0) != PLATFORM_USER_TYPE:
        raise Unauthorized(msg="该令牌不是平台账号令牌")
    user_id = int(payload.get("sub") or 0)
    user = repo.get_user(user_id)
    if user is None or int(user["user_type"]) != PLATFORM_USER_TYPE:
        raise Unauthorized(msg="平台账号不存在")
    if int(user["status"]) != 1:
        raise Forbidden(msg="平台账号已禁用")
    return user
