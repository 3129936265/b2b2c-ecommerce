# -*- coding: utf-8 -*-
"""零依赖 HTTP 服务（标准库 http.server）。

用途：
  - 在没装 FastAPI 的环境里也能真实跑起来，验证全链路
  - API 契约与 app/main.py（FastAPI 版）完全一致，切换时前端不用改

启动：python -m app.standalone
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from app.core.errors import BizError, NotFound, ParamError
from app.domain.state_machine import ParentStatus
from app.repository.base import OrderRecord, SkuSnapshot
from app.repository.memory import MemoryRepository
from app.services.order_service import (
    OrderLineInput, cancel_order, create_order, get_order_for_buyer,
)

HOST = "127.0.0.1"
PORT = 8000

# ---------------------------------------------------------------------------
# 演示数据
# ---------------------------------------------------------------------------
def build_demo_repo() -> MemoryRepository:
    repo = MemoryRepository()
    demo = [
        (1, 11, 101, "SKU1", "纯棉T恤", "黑色/L", 9900, 50),
        (2, 12, 101, "SKU2", "运动袜", "白色/均码", 1900, 200),
        (3, 21, 102, "SKU3", "陶瓷马克杯", "400ml", 3900, 30),
        (4, 22, 102, "SKU4", "玻璃杯", "300ml", 2500, 2),      # 故意留少量库存，
        (5, 31, 103, "SKU5", "蓝牙耳机", "白色", 29900, 8),     # 方便演示库存不足
    ]
    for sku_id, spu_id, mid, no, title, spec, price, stock in demo:
        repo.add_sku(SkuSnapshot(
            sku_id=sku_id, spu_id=spu_id, merchant_id=mid, sku_no=no,
            title=title, spec_text=spec, image="", price=price, status=1,
            stock_total=stock,
        ))
    return repo


REPO = build_demo_repo()
WORKER_BOOT_ID = datetime.now().isoformat()


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------
def _order_to_dict(o: OrderRecord) -> dict[str, Any]:
    return {
        "order_no": o.order_no,
        "buyer_id": o.buyer_id,
        "status": int(o.status),
        "status_name": ParentStatus(o.status).name,
        "goods_amount": o.goods_amount,
        "discount_amount": o.discount_amount,
        "freight_amount": o.freight_amount,
        "pay_amount": o.pay_amount,
        "expire_at": o.expire_at.isoformat(timespec="seconds"),
        "created_at": o.created_at.isoformat(timespec="seconds"),
        "receiver": (
            {
                "receiver_name": o.receiver.receiver_name,
                "phone": o.receiver.phone,
                "province": o.receiver.province,
                "city": o.receiver.city,
                "district": o.receiver.district,
                "detail": o.receiver.detail,
                "full_address": o.receiver.full_address(),
            }
            if o.receiver is not None else None
        ),
        "sub_orders": [
            {
                "sub_order_no": s.sub_order_no,
                "merchant_id": s.merchant_id,
                "goods_amount": s.goods_amount,
                "discount_amount": s.discount_amount,
                "freight_amount": s.freight_amount,
                "pay_amount": s.pay_amount,
                "commission_rate": str(s.commission_rate),
                "commission_amount": s.commission_amount,
                "merchant_receivable": s.merchant_receivable,
                "items": [
                    {
                        "sku_id": ln.sku_id,
                        "title": ln.title,
                        "spec": ln.spec_text,
                        "unit_price": ln.unit_price,
                        "qty": ln.qty,
                        "discount": ln.share_discount,
                        "amount": ln.amount,
                    }
                    for ln in s.lines
                ],
            }
            for s in o.subs
        ],
    }


def _stock_to_dict(sku_id: int) -> dict[str, Any]:
    sku = REPO.get_sku(sku_id)
    if sku is None:
        raise NotFound(msg=f"SKU {sku_id} 不存在")
    total, locked, sold = REPO.get_stock(sku_id)
    return {
        "sku_id": sku_id,
        "title": sku.title,
        "price": sku.price,
        "total": total,
        "locked": locked,
        "sold": sold,
        "available": total - locked - sold,
    }


# ---------------------------------------------------------------------------
# 业务处理
# ---------------------------------------------------------------------------
def handle_create_order(body: dict, headers) -> dict:
    buyer_id = int(headers.get("X-Buyer-Id", "0") or 0)
    if buyer_id <= 0:
        raise ParamError(msg="缺少 X-Buyer-Id")
    items = body.get("items") or []
    if not items:
        raise ParamError(msg="items 不能为空")
    lines = [OrderLineInput(sku_id=int(it["sku_id"]), qty=int(it["qty"])) for it in items]
    client_token = body.get("client_token") or uuid.uuid4().hex

    # 收货地址：与 FastAPI 版同一套规则（地址簿 ID 优先，其次临时地址）
    from app.services.address_service import receiver_from_payload, resolve_receiver

    if body.get("address_id"):
        receiver = resolve_receiver(REPO, buyer_id=buyer_id,
                                    address_id=int(body["address_id"]))
    elif body.get("address"):
        receiver = receiver_from_payload(body["address"])
    else:
        raise ParamError(msg="请选择收货地址（address_id 或 address 必填）")

    # 记录调用前是否已存在，用于标识"命中幂等"（重放同一个 token 不会重复扣库存）
    existed = REPO.find_by_client_token(buyer_id, client_token) is not None

    order = create_order(
        REPO,
        buyer_id=buyer_id,
        lines=lines,
        client_token=client_token,
        platform_discount=int(body.get("platform_discount", 0) or 0),
        shop_discounts={int(k): int(v) for k, v in (body.get("shop_discounts") or {}).items()},
        receiver=receiver,
    )
    data = _order_to_dict(order)
    data["idempotent_hit"] = existed
    return data


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------
class ApiHandler(BaseHTTPRequestHandler):
    server_version = "EcommerceDemo/0.1"

    # ---- 路由表：method, 正则, 处理函数 ----
    def _dispatch(self, method: str):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if method == "GET" and path == "/health":
                return self._ok({
                    "status": "up",
                    "boot_at": WORKER_BOOT_ID,
                    "skus": len(REPO._skus),
                    "orders": len(REPO._orders),
                })

            if method == "GET" and path == "/api/v1/skus":
                return self._ok([_stock_to_dict(s) for s in sorted(REPO._skus)])

            if method == "GET" and path.startswith("/api/v1/skus/") and path.endswith("/stock"):
                sku_id = int(path.split("/")[4])
                return self._ok(_stock_to_dict(sku_id))

            if method == "POST" and path == "/api/v1/orders":
                body = self._read_json()
                return self._ok(handle_create_order(body, self.headers), status=201)

            if method == "GET" and path.startswith("/api/v1/orders/"):
                order_no = path.split("/")[-1]
                buyer_id = int(self.headers.get("X-Buyer-Id", "0") or 0)
                return self._ok(_order_to_dict(
                    get_order_for_buyer(REPO, order_no=order_no, buyer_id=buyer_id)))

            if method == "POST" and path.endswith("/cancel"):
                order_no = path.split("/")[-2]
                buyer_id = int(self.headers.get("X-Buyer-Id", "0") or 0)
                order = cancel_order(REPO, order_no=order_no, buyer_id=buyer_id)
                return self._ok(_order_to_dict(order))

            if method == "GET" and path == "/api/v1/outbox":
                return self._ok([
                    {"event_type": e.event_type, "aggregate_id": e.aggregate_id}
                    for e in REPO.pending_outbox(50)
                ])

            raise NotFound(msg=f"路由不存在：{method} {path}")
        except BizError as e:
            self._fail(e.code, e.msg, self._http_status(e.code))
        except Exception as e:                      # noqa: BLE001
            self._fail(50000, f"服务端错误：{type(e).__name__}: {e}", 500)

    def do_GET(self) -> None:                       # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:                      # noqa: N802
        self._dispatch("POST")

    # ---- 工具 ----
    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ParamError(msg=f"请求体不是合法 JSON：{e}") from e

    @staticmethod
    def _http_status(code: int) -> int:
        if code == 40401:
            return 404
        if code == 40301:
            return 403
        if code == 40901:
            return 409
        if 40000 <= code < 50000:
            return 400
        return 500

    def _ok(self, data: Any, status: int = 200) -> None:
        self._send(status, {"code": 0, "msg": "ok", "data": data,
                            "request_id": self._req_id()})

    def _fail(self, code: int, msg: str, status: int) -> None:
        self._send(status, {"code": code, "msg": msg, "data": None,
                            "request_id": self._req_id()})

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", self._req_id())
        self.end_headers()
        self.wfile.write(body)

    def _req_id(self) -> str:
        return self.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:16]}"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)


def serve(port: int = PORT) -> None:
    httpd = ThreadingHTTPServer((HOST, port), ApiHandler)
    print(f"API 已启动： http://{HOST}:{port}", flush=True)
    print("  GET  /health", flush=True)
    print("  GET  /api/v1/skus", flush=True)
    print("  GET  /api/v1/skus/1/stock", flush=True)
    print("  POST /api/v1/orders        (Header: X-Buyer-Id)", flush=True)
    print("  GET  /api/v1/orders/{no}", flush=True)
    print("  POST /api/v1/orders/{no}/cancel", flush=True)
    print("  GET  /api/v1/outbox", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    serve()
