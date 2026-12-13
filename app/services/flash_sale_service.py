# -*- coding: utf-8 -*-
"""秒杀下单编排：闸门 → 名额 → 下单 → 补偿。

这是本项目里"分布式事务最终一致"最真实的一处，因为它同时碰三个存储：
Redis（名额闸门）、MySQL（活动名额 + 限购台账 + 库存三态 + 订单）、outbox（事件）。

顺序是刻意这样设计的：

    ① 查幂等        —— 必须在扣任何名额之前。否则"网络超时重试"会重复吃名额，
                       用户点两次按钮就把自己的限购额度用完了。
    ② 闸门预扣      —— Redis 里先扣，把 99.99% 的流量挡在数据库外面。
    ③ 占名额        —— 数据库条件更新（consumed + qty <= quota），这是权威判定。
    ④ 个人限购      —— 与③同一事务，避免"限购被拒却吃掉全局名额"的窗口。
    ⑤ 建订单        —— 复用 create_order：拆单、分摊、库存条件更新、outbox。
    ⑥ 补偿          —— ⑤失败就把③②原路退回。

任何一步失败都要退已经占到的资源，且补偿必须"每步独立容错"：
补偿阶段抛异常只会让账目更乱，所以逐个 try/except，剩下的交给对账脚本。
"""
from __future__ import annotations

import logging
from datetime import datetime

from app.core.errors import (
    BizError, Conflict, NotFound, ParamError, RateLimited, StockShortage,
)
from app.core.flash_gate import Reserve, StockGate
from app.domain.flash_sale import (
    FlashActivity, FlashCancelled, FlashEnded, FlashError, FlashLimitExceeded,
    FlashNotStarted, FlashPriceInvalid, FlashSku, activity_to_vo, ensure_open,
    ensure_price_guard, ensure_qty_allowed, flash_sku_to_vo, remaining_purchase,
)
from app.repository.base import OrderRecord, Receiver
from app.repository.flash_repo import QuotaReason
from app.services.order_service import OrderLineInput, create_order

__all__ = [
    "create_flash_order", "release_flash_reservation", "preheat_activity",
    "activity_detail", "remaining_view", "buyer_remaining",
]

log = logging.getLogger("ecommerce.flash")


# ---------------------------------------------------------------------------
# 领域异常 → 业务错误码（HTTP 层只认 BizError）
# ---------------------------------------------------------------------------
def _map_flash_error(e: FlashError) -> BizError:
    if isinstance(e, FlashLimitExceeded):
        return Conflict(code=40903, msg=str(e))
    if isinstance(e, FlashPriceInvalid):
        # 运营配置错误：不是用户的错，但也不能 500
        return Conflict(code=40904, msg=f"活动配置异常：{e}")
    if isinstance(e, (FlashNotStarted, FlashEnded, FlashCancelled)):
        return Conflict(code=40902, msg=str(e))
    return Conflict(msg=str(e))


def create_flash_order(
    repo,
    flash_repo,
    gate: StockGate,
    *,
    activity_id: int,
    sku_id: int,
    buyer_id: int,
    qty: int,
    client_token: str,
    receiver: Receiver | None,
    now: datetime | None = None,
) -> OrderRecord:
    now = now or datetime.now()
    if buyer_id <= 0:
        raise ParamError(msg="买家ID非法")
    if qty <= 0 or qty > 99:
        raise ParamError(msg="购买数量非法（1~99）")
    if not client_token or len(client_token) > 64:
        raise ParamError(msg="client_token 必填且不超过 64 字符")

    activity = flash_repo.get_activity(activity_id)
    if activity is None:
        raise NotFound(msg="秒杀活动不存在")
    fs = flash_repo.get_activity_sku(activity_id, sku_id)
    if fs is None:
        raise NotFound(msg="该商品不在此次秒杀活动中")

    # ---- ① 幂等优先：重试不能重复吃名额 ----
    existing = repo.find_by_client_token(buyer_id, client_token)
    if existing is not None:
        return existing

    # ---- ② 活动窗口 + 价格守卫（配置错误在入口就炸，不要等到出单）----
    try:
        ensure_open(activity, now)
        sku_price = flash_repo.get_sku_price(sku_id)
        if sku_price is None:
            raise NotFound(msg=f"商品不存在：sku={sku_id}")
        ensure_price_guard(fs.flash_price, sku_price)
        limit = fs.limit(activity)
        already = flash_repo.get_buyer_quota(
            activity_id=activity_id, sku_id=sku_id, buyer_id=buyer_id)
        ensure_qty_allowed(qty, limit, already)
    except FlashError as e:
        raise _map_flash_error(e) from e

    # ---- ③ 令牌桶：单买家限速。放在扣名额之前，避免被脚本刷掉额度 ----
    if not gate.allow(activity_id, buyer_id,
                      rate_per_sec=activity.rate_per_sec, burst=activity.burst):
        raise RateLimited(msg=f"操作过于频繁（{activity.rate_per_sec} 次/秒），请稍后再试")

    # ---- ④ 闸门预扣 ----
    reserved = False
    gate_result = gate.reserve(activity_id, sku_id, qty)
    if gate_result is Reserve.SOLD_OUT:
        raise StockShortage(msg="秒杀名额已抢完")
    if gate_result is Reserve.OK:
        reserved = True
    # UNAVAILABLE（未预热 / Redis 挂）→ 直接走数据库条件更新，慢但正确

    # ---- ⑤ 数据库权威判定：活动名额 + 个人限购 ----
    ok, reason = flash_repo.claim_quota(
        activity_id=activity_id, sku_id=sku_id, buyer_id=buyer_id,
        qty=qty, per_user_limit=limit,
    )
    if not ok:
        if reserved:
            _safe_release(gate, activity_id, sku_id, qty, fs.quota)
        if reason == QuotaReason.ACTIVITY:
            raise StockShortage(msg="秒杀名额已抢完")
        raise Conflict(code=40903, msg=f"超过限购：每人限 {limit} 件，已占用 {already} 件")

    # ---- ⑥ 建订单（复用主链路，不另写一套库存/拆单逻辑）----
    try:
        order = create_order(
            repo,
            buyer_id=buyer_id,
            lines=[OrderLineInput(sku_id=sku_id, qty=qty)],
            client_token=client_token,
            receiver=receiver,
            price_overrides={sku_id: fs.flash_price},
            now=now,
        )
    except Exception:
        _safe_release(gate, activity_id, sku_id, qty, fs.quota)
        _safe_release_quota(flash_repo, activity_id, sku_id, buyer_id, qty)
        raise

    # ---- ⑦ 记录归属（取消/超时才能把名额按活动还回去）----
    try:
        flash_repo.record_flash_order(
            order_no=order.order_no, activity_id=activity_id, sku_id=sku_id,
            buyer_id=buyer_id, qty=qty,
        )
    except Exception as e:      # noqa: BLE001
        # 记不上不影响这单成立；只是取消时回补要靠对账脚本兜底
        log.warning("秒杀订单归属写入失败 order=%s：%s", order.order_no, e)

    log.info("秒杀成交 activity=%s sku=%s buyer=%s qty=%s order=%s gate=%s",
             activity_id, sku_id, buyer_id, qty, order.order_no,
             "redis" if reserved else "db-fallback")
    return order


def release_flash_reservation(flash_repo, gate: StockGate, order_no: str,
                              *, reason: str = "cancel") -> bool:
    """订单被取消/超时关单后，把秒杀名额还回去。

    按 (活动, SKU) 还，而不是按 sku_id 反查活动：同一个 SKU 可能同时挂在多个活动里，
    反查会还错池子，而还错的代价是"另一个活动的名额平白多出来"。

    整个函数吞掉所有异常：它是补偿动作，跑在取消成功之后，
    这里抛异常会把"取消已成功"的结果变成 500，用户会重复点。
    """
    try:
        info = flash_repo.get_flash_order(order_no)
        if not info:
            return False
        activity_id = int(info["activity_id"])
        sku_id = int(info["sku_id"])
        qty = int(info["qty"])
        buyer_id = int(info["buyer_id"])

        fs = flash_repo.get_activity_sku(activity_id, sku_id)
        cap = fs.quota if fs else None
        _safe_release(gate, activity_id, sku_id, qty, cap)
        flash_repo.release_quota(activity_id=activity_id, sku_id=sku_id,
                                 buyer_id=buyer_id, qty=qty)
        log.info("秒杀名额回补 order=%s activity=%s sku=%s qty=%s reason=%s",
                 order_no, activity_id, sku_id, qty, reason)
        return True
    except Exception as e:      # noqa: BLE001
        log.warning("秒杀名额回补失败 order=%s：%s（等对账脚本修复）", order_no, e)
        return False


# ---------------------------------------------------------------------------
# 读接口
# ---------------------------------------------------------------------------
def remaining_view(flash_repo, gate: StockGate, activity: FlashActivity,
                   fs: FlashSku) -> tuple[int | None, int]:
    """(闸门剩余, 数据库剩余)。

    闸门剩余为 None 表示 Redis 未预热/不可用，前端应显示数据库剩余。
    两个值不一致时以数据库为准——Redis 只是缓存，可能是上一次预热前的旧值。
    """
    progress = flash_repo.activity_progress(activity.activity_id)
    db_left = max(0, progress.get(fs.sku_id, {}).get("quota", fs.quota)
                  - progress.get(fs.sku_id, {}).get("consumed", 0))
    return gate.remaining(activity.activity_id, fs.sku_id), db_left


def activity_detail(flash_repo, gate: StockGate, *, activity_id: int,
                    buyer_id: int | None = None,
                    now: datetime | None = None) -> dict:
    now = now or datetime.now()
    activity = flash_repo.get_activity(activity_id)
    if activity is None:
        raise NotFound(msg="秒杀活动不存在")
    skus = flash_repo.list_activity_skus(activity_id)
    items = []
    for fs in skus:
        redis_left, db_left = remaining_view(flash_repo, gate, activity, fs)
        price = flash_repo.get_sku_price(fs.sku_id) or 0
        vo = flash_sku_to_vo(fs, activity, remaining=redis_left, sku_price=price)
        vo["remaining_db"] = db_left
        if buyer_id:
            quota = flash_repo.get_buyer_quota(
                activity_id=activity_id, sku_id=fs.sku_id, buyer_id=buyer_id)
            vo["my_purchased"] = quota
            vo["my_remaining"] = remaining_purchase(fs.limit(activity), quota)
        items.append(vo)
    return activity_to_vo(activity, now=now, stocks=items, redis_ok=gate.enabled)


def buyer_remaining(flash_repo, gate: StockGate, *, activity_id: int, sku_id: int,
                    buyer_id: int) -> dict:
    activity = flash_repo.get_activity(activity_id)
    if activity is None:
        raise NotFound(msg="秒杀活动不存在")
    fs = flash_repo.get_activity_sku(activity_id, sku_id)
    if fs is None:
        raise NotFound(msg="该商品不在此次秒杀活动中")
    redis_left, db_left = remaining_view(flash_repo, gate, activity, fs)
    quota = flash_repo.get_buyer_quota(
        activity_id=activity_id, sku_id=sku_id, buyer_id=buyer_id)
    return {
        "sku_id": sku_id,
        "remaining": redis_left,
        "remaining_db": db_left,
        "my_purchased": quota,
        "my_remaining": remaining_purchase(fs.limit(activity), quota),
    }


# ---------------------------------------------------------------------------
# 预热 / 对账
# ---------------------------------------------------------------------------
def preheat_activity(flash_repo, gate: StockGate, *, activity_id: int,
                     rebuild: bool = False) -> dict:
    """把数据库里的活动剩余名额灌进闸门。

    rebuild=True 时先从限购台账重算 `consumed`（修正历史漏回退造成的偏差），
    再灌 Redis——顺序不能反，否则等于把错的数又缓存了一遍。
    """
    detail: list[dict] = []
    if rebuild:
        detail = flash_repo.repair_consumed(activity_id)

    progress = flash_repo.activity_progress(activity_id)
    seeded = []
    for sku_id, row in sorted(progress.items()):
        left = max(0, row["quota"] - row["consumed"])
        ok = gate.seed(activity_id, sku_id, left)
        seeded.append({"sku_id": sku_id, "quota": row["quota"],
                       "consumed": row["consumed"], "seeded": left, "ok": ok})
    return {"activity_id": activity_id, "gateway": "redis" if gate.enabled else "none",
            "repaired": detail, "seeded": seeded}


# ---------------------------------------------------------------------------
# 补偿小工具：绝对不能因为补偿失败而改变主流程的返回
# ---------------------------------------------------------------------------
def _safe_release(gate: StockGate, activity_id: int, sku_id: int, qty: int,
                  cap: int | None) -> None:
    try:
        gate.release(activity_id, sku_id, qty, cap=cap)
    except Exception as e:      # noqa: BLE001
        log.warning("闸门回补失败 activity=%s sku=%s qty=%s：%s",
                    activity_id, sku_id, qty, e)


def _safe_release_quota(flash_repo, activity_id: int, sku_id: int, buyer_id: int,
                        qty: int) -> None:
    try:
        flash_repo.release_quota(activity_id=activity_id, sku_id=sku_id,
                                 buyer_id=buyer_id, qty=qty)
    except Exception as e:      # noqa: BLE001
        log.warning("名额回退失败 activity=%s sku=%s buyer=%s：%s",
                    activity_id, sku_id, buyer_id, e)
