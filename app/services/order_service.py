# -*- coding: utf-8 -*-
"""下单服务：校验 → 拆单 → 预扣库存 → 落单 → 发事件。

事务边界（真实环境）：
  单库本地事务内完成 —— 写父单/子单/明细 + 锁券 + 写 outbox
  Redis 预扣在事务前，失败则回滚已锁部分
  DB 落库存交给异步 Worker（Redis 已扣成功，DB 晚 1 秒不影响正确性）

本文件与框架无关：不 import fastapi / sqlalchemy，便于用内存仓储直接跑通。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.errors import Conflict, NotFound, ParamError, StockShortage
from app.domain.split import CartLine, SplitError, build_sub_orders, validate_allocation
from app.domain.state_machine import InvalidTransition, ParentStatus, require_transit
from app.repository.base import DuplicateOrder, OrderRecord, OutboxEvent, Receiver

__all__ = [
    "OrderLineInput", "ORDER_EXPIRE_MINUTES",
    "create_order", "cancel_order", "get_order_for_buyer", "pay_order_mock",
]

ORDER_EXPIRE_MINUTES = 15
MAX_LINES = 50


@dataclass(frozen=True)
class OrderLineInput:
    sku_id: int
    qty: int


def create_order(
    repo,
    *,
    buyer_id: int,
    lines: list[OrderLineInput],
    client_token: str,
    platform_discount: int = 0,
    shop_discounts: dict[int, int] | None = None,
    freight_resolver=None,
    receiver: Receiver | None = None,
    price_overrides: dict[int, int] | None = None,
    now: datetime | None = None,
) -> OrderRecord:
    if buyer_id <= 0:
        raise ParamError(msg="买家ID非法")
    if not client_token or len(client_token) > 64:
        raise ParamError(msg="client_token 必填且不超过 64 字符")
    if not lines:
        raise ParamError(msg="结算行为空")
    if len(lines) > MAX_LINES:
        raise ParamError(msg=f"单次下单行数不能超过 {MAX_LINES}")
    if platform_discount < 0:
        raise ParamError(msg="优惠金额不能为负")

    now = now or datetime.now()

    # ---- 1. 幂等：同一 client_token 直接返回已有订单 ----
    existing = repo.find_by_client_token(buyer_id, client_token)
    if existing is not None:
        return existing

    # ---- 2. 校验 SKU（同一 SKU 不允许重复行，避免库存重复扣）----
    sku_ids = [ln.sku_id for ln in lines]
    if len(set(sku_ids)) != len(sku_ids):
        raise ParamError(msg="同一 SKU 不能出现在多行，请合并数量")

    cart_lines: list[CartLine] = []
    for ln in lines:
        if ln.qty <= 0:
            raise ParamError(msg=f"数量必须为正：sku={ln.sku_id}")
        sku = repo.get_sku(ln.sku_id)
        if sku is None:
            raise NotFound(msg=f"商品不存在：sku={ln.sku_id}")
        if sku.status != 1:
            raise Conflict(msg=f"商品已下架：sku={ln.sku_id}")

        # 秒杀价由服务端在 price_overrides 里给，同样不信任客户端。
        # 覆盖价必须落在 [0, 原价] 内——否则就是"把 999 元写成 999 分"这类事故的入口。
        unit_price = sku.price
        if price_overrides and ln.sku_id in price_overrides:
            override = int(price_overrides[ln.sku_id])
            if override < 0 or override > sku.price:
                raise ParamError(
                    msg=f"价格覆盖非法：sku={ln.sku_id} 覆盖价={override} 原价={sku.price}")
            unit_price = override

        cart_lines.append(
            CartLine(
                sku_id=sku.sku_id,
                spu_id=sku.spu_id,
                merchant_id=sku.merchant_id,
                # ★ 价格以服务端为准，绝不信任客户端传入的价格
                unit_price=unit_price,
                qty=ln.qty,
                sku_no=sku.sku_no,
                title=sku.title,
                spec_text=sku.spec_text,
                image=sku.image,
            )
        )

    # ---- 3. 拆单 + 分摊 + 算佣金 ----
    try:
        subs = build_sub_orders(
            cart_lines,
            platform_discount=platform_discount,
            shop_discounts=shop_discounts,
            freight_resolver=freight_resolver,
        )
        validate_allocation(subs, cart_lines)
    except (SplitError, ValueError) as e:
        raise ParamError(msg=f"金额校验失败：{e}") from e

    order_no = repo.next_order_no()
    for i, s in enumerate(subs):
        s.sub_order_no = f"{order_no}-{i + 1}"

    # ---- 4. 预扣库存（按 sku_id 排序，避免循环等待造成死锁）----
    locked: list[tuple[int, int, str]] = []
    try:
        for s in subs:
            for ln in s.lines:
                ok = repo.try_lock_stock(ln.sku_id, ln.qty, s.sub_order_no)
                if not ok:
                    raise StockShortage(msg=f"库存不足：{ln.title or ln.sku_id}")
                locked.append((ln.sku_id, ln.qty, s.sub_order_no))
    except Exception:
        _rollback(repo, locked)
        raise

    # ---- 5. 落单（唯一键冲突说明并发生成了重复订单，回滚库存）----
    goods = sum(s.goods_amount for s in subs)
    discount = sum(s.discount_amount for s in subs)
    freight = sum(s.freight_amount for s in subs)
    order = OrderRecord(
        order_no=order_no,
        buyer_id=buyer_id,
        client_token=client_token,
        goods_amount=goods,
        discount_amount=discount,
        freight_amount=freight,
        pay_amount=goods - discount + freight,
        status=int(ParentStatus.PENDING_PAY),
        subs=subs,
        expire_at=now + timedelta(minutes=ORDER_EXPIRE_MINUTES),
        created_at=now,
        receiver=receiver,      # 快照：之后与地址簿再无关系
    )

    try:
        repo.save_order(order)
    except DuplicateOrder as e:
        _rollback(repo, locked)
        dup = repo.get_order(e.order_no)
        if dup is None:
            raise Conflict(msg="重复下单") from e
        return dup
    except Exception:
        _rollback(repo, locked)
        raise

    repo.add_outbox(
        OutboxEvent(
            event_type="order.created",
            aggregate_id=order_no,
            payload={
                "order_no": order_no,
                "buyer_id": buyer_id,
                "pay_amount": order.pay_amount,
                "subs": [
                    {
                        "sub_order_no": s.sub_order_no,
                        "merchant_id": s.merchant_id,
                        "pay_amount": s.pay_amount,
                        "items": [
                            {"sku_id": ln.sku_id, "qty": ln.qty} for ln in s.lines
                        ],
                    }
                    for s in subs
                ],
            },
            created_at=now,
        )
    )
    return order


def cancel_order(repo, *, order_no: str, buyer_id: int | None = None, reason: str = "用户取消",
                 expect_status: int | None = None) -> OrderRecord:
    """取消订单。**只有「待支付」可以取消**，已付款一律走售后。

    为什么不是"状态机允许就行"：状态机管的是"业务上这一步合不合理"，
    而这里要管的是"库存账会不会被打坏"。支付后库存已从 locked 转成 sold，
    取消动作减的是 locked——两者错配会留下一条永远对不上的流水（详见
    `state_machine.PARENT_TRANSITIONS` 上方的注释）。所以这里做硬前置，
    并且给买家一句能照着做的提示，而不是干巴巴的"状态不允许"。

    expect_status：乐观并发的前提条件。超时关单传 PENDING_PAY——
      扫描器可能拿着"3 秒前还是待支付"的旧快照去关单，而这几秒里用户刚好
      付款成功。虽然状态机现在已经挡住 PAID→CANCELLED，这层校验仍然保留：
      它把"状态已变"和"状态本来就不许取消"区分成两种 Conflict，扫描器据此
      记为 skipped 而不是错误。
    """
    order = repo.get_order(order_no)
    if order is None:
        raise NotFound(msg="订单不存在")
    if buyer_id is not None and order.buyer_id != buyer_id:
        raise NotFound(msg="订单不存在")      # 越权时不暴露存在性

    if int(order.status) != int(ParentStatus.PENDING_PAY):
        if int(order.status) >= int(ParentStatus.PAID):
            raise Conflict(msg="订单已支付，不能直接取消；如需退款请提交售后申请")
        raise Conflict(msg=f"订单当前状态不允许取消（status={int(order.status)}）")

    if expect_status is not None and int(order.status) != int(expect_status):
        raise Conflict(msg=f"订单状态已变更为 {int(order.status)}，跳过取消")

    # 领域层异常必须映射成业务异常，否则会被当成 500 系统错误
    try:
        require_transit("parent", order.status, int(ParentStatus.CANCELLED))
    except InvalidTransition as e:
        raise Conflict(msg=f"订单当前状态不允许取消：{e}") from e

    # CAS：并发下只有一方成功；失败说明状态已变（可能刚好支付成功）
    if not repo.cas_status(order_no, int(order.status), int(ParentStatus.CANCELLED)):
        raise Conflict(msg="订单状态已变更，请刷新")

    _rollback(repo, [(ln.sku_id, ln.qty, s.sub_order_no) for s in order.subs for ln in s.lines])

    repo.add_outbox(
        OutboxEvent(
            event_type="order.cancelled",
            aggregate_id=order_no,
            payload={"order_no": order_no, "reason": reason},
        )
    )
    return repo.get_order(order_no) or order


def pay_order_mock(repo, *, order_no: str, buyer_id: int | None = None) -> OrderRecord:
    """模拟支付成功（开发/演示用，真实渠道接入后删掉本函数）。

    存在的唯一理由：项目按要求不接支付通道，但商家端的接单/发货必须依赖
    "已支付"这个前置状态，没有它商家后台就是死路。所以留一个显式的 mock 入口，
    并且只允许在 dev 环境开关打开时调用（路由层控制）。

    严谨性说明：
      - 状态流转走和真实回调完全相同的路径（CAS + 级联子单 + 库存转已售 + outbox），
        不写后门 SQL。以后接真渠道，只需把"验签后的回调"喂给同一套逻辑。
      - 库存转已售失败不回滚支付状态：钱已经付了，回滚只会制造更严重的不一致。
        失败写入 outbox 由对账兜底。
    """
    order = repo.get_order(order_no)
    if order is None or (buyer_id is not None and order.buyer_id != buyer_id):
        raise NotFound(msg="订单不存在")

    try:
        require_transit("parent", order.status, int(ParentStatus.PAID))
    except InvalidTransition as e:
        raise Conflict(msg=f"订单当前状态不能支付：{e}") from e

    now = datetime.now()
    if not repo.mark_paid(order_no, int(order.status), now):
        raise Conflict(msg="订单状态已变更，请刷新")

    failed: list[str] = []
    for s in order.subs:
        for ln in s.lines:
            try:
                repo.settle_stock(ln.sku_id, ln.qty, s.sub_order_no)
            except Exception as e:      # noqa: BLE001
                failed.append(f"{s.sub_order_no}/{ln.sku_id}: {e}")

    repo.add_outbox(
        OutboxEvent(
            event_type="order.paid",
            aggregate_id=order_no,
            payload={
                "order_no": order_no,
                "buyer_id": order.buyer_id,
                "pay_amount": order.pay_amount,
                "paid_at": now.isoformat(timespec="seconds"),
                "channel": "MOCK",
            },
            created_at=now,
        )
    )
    if failed:
        repo.add_outbox(
            OutboxEvent(
                event_type="stock.settle.failed",
                aggregate_id=order_no,
                payload={"order_no": order_no, "errors": failed},
                created_at=now,
            )
        )
    return repo.get_order(order_no) or order


def get_order_for_buyer(repo, *, order_no: str, buyer_id: int) -> OrderRecord:
    order = repo.get_order(order_no)
    if order is None or order.buyer_id != buyer_id:
        raise NotFound(msg="订单不存在")
    return order


def _rollback(repo, locked: list[tuple[int, int, str]]) -> None:
    """释放已预扣的库存。逆序释放，且每步独立容错（补偿不能因为一步失败就中断）。"""
    for sku_id, qty, biz_no in reversed(locked):
        try:
            repo.release_stock(sku_id, qty, biz_no)
        except Exception:      # noqa: BLE001 - 补偿阶段必须吞掉异常，交给对账兜底
            pass
