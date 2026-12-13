# -*- coding: utf-8 -*-
"""秒杀闸门：Redis 原子预扣 + 令牌桶限流。

为什么需要这一层：
  数据库的 `UPDATE ... WHERE total-locked-sold >= qty` 已经能保证**不超卖**，
  但它保证不了**不被打死**。1000 件库存、10 万 QPS 涌进来，10 万次 UPDATE 全部
  打到同一行的行锁上，InnoDB 排队超时、连接池耗尽，先把数据库拖死，
  然后所有人一起失败。Redis 这一层的职责是"在进数据库之前挡掉 99.99%"。

职责边界（很重要）：
  - Redis 是**闸门**，不是**账本**。它只会扣减"活动名额"，从不参与金额/库存三态记账。
  - 数据库是唯一真相。Redis 多放进来的人，会被 `try_lock_stock` 的条件更新挡回去，
    所以最多"多放几个进来白跑一趟"，绝不会多卖一件。
  - 因此 Redis 重建（flush / 挂掉重启 / 对账重刷）永远安全，代价只是短时间略宽松。

三个决定性细节：
  1. `DECRBY` 前必须 `GET` 判断 —— Lua 脚本在 Redis 里是单线程执行，
     "判断 + 扣减"天然原子，不需要 WATCH/MULTI。
  2. 回补（release）必须"key 存在才 INCRBY"。key 不存在时 INCRBY 会**凭空创建**
     一个计数为正的 key，等于把已售罄的活动重新开闸——这类 bug 只在活动结束后
     有人取消订单时才暴露，很难发现。见 `_LUA_RELEASE`。
  3. Redis 任何异常都必须降级成"未预热"，让请求走纯数据库路径。
     Redis 挂了应该"慢但正确"，绝不能"直接不可用"。
"""
from __future__ import annotations

import logging
import threading
import time
from enum import IntEnum
from typing import Protocol

__all__ = [
    "Reserve", "StockGate", "RedisGate", "MemoryGate", "NullGate", "build_gate",
]

log = logging.getLogger("ecommerce.flash")


class Reserve(IntEnum):
    OK = 0
    SOLD_OUT = 1        # 活动名额已抢完 —— 直接拒，不用查库
    UNAVAILABLE = 2     # 未预热 / Redis 不可用 —— 降级到数据库条件更新


class StockGate(Protocol):
    @property
    def enabled(self) -> bool: ...

    def seed(self, activity_id: int, sku_id: int, qty: int) -> bool:
        """预热：把活动剩余名额写进闸门。返回是否写成功。"""
        ...

    def remaining(self, activity_id: int, sku_id: int) -> int | None:
        """剩余名额。None = 未预热/不可用（调用方应回退查库）。"""
        ...

    def reserve(self, activity_id: int, sku_id: int, qty: int) -> Reserve: ...

    def release(self, activity_id: int, sku_id: int, qty: int, *, cap: int | None = None) -> bool:
        """回补名额。返回 False 表示闸门里没有这个 key（不该凭空开闸）。"""
        ...

    def allow(self, activity_id: int, buyer_id: int, *, rate_per_sec: int,
              burst: int) -> bool:
        """令牌桶限流：单买家每秒请求数。"""
        ...


# ---------------------------------------------------------------------------
# Lua：库存预扣 / 回补 / 令牌桶
# ---------------------------------------------------------------------------
_LUA_RESERVE = """
local v = redis.call('GET', KEYS[1])
if not v then return -2 end
local cur = tonumber(v)
local q = tonumber(ARGV[1])
if cur < q then return -1 end
redis.call('DECRBY', KEYS[1], q)
return cur - q
"""

# 返回 -1 表示 key 不存在：此时绝不能 INCRBY，否则凭空造出一个"有货"的活动
_LUA_RELEASE = """
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
local nv = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
local cap = tonumber(ARGV[2])
if cap and cap >= 0 and nv > cap then
  redis.call('SET', KEYS[1], cap)
  return cap
end
return nv
"""

_LUA_TOKEN_BUCKET = """
local cap  = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])          -- 每秒补充的令牌数
local now  = tonumber(ARGV[3])          -- 毫秒时间戳
local cost = tonumber(ARGV[4])
if cost == nil then cost = 1 end

local t = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(t[1])
local ts     = tonumber(t[2])
if tokens == nil then tokens = cap; ts = now end

local elapsed = now - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(cap, tokens + elapsed * rate / 1000)

local allowed = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], 120000)
return allowed
"""


def _stock_key(activity_id: int, sku_id: int) -> str:
    return f"fs:stock:{activity_id}:{sku_id}"


def _bucket_key(activity_id: int, buyer_id: int) -> str:
    return f"fs:rate:{activity_id}:{buyer_id}"


class RedisGate:
    """生产实现。所有 Redis 异常一律降级，绝不向上抛。"""

    def __init__(self, client) -> None:
        self._client = client
        self._reserve = client.register_script(_LUA_RESERVE)
        self._release = client.register_script(_LUA_RELEASE)
        self._bucket = client.register_script(_LUA_TOKEN_BUCKET)

    @property
    def enabled(self) -> bool:
        return True

    def seed(self, activity_id: int, sku_id: int, qty: int) -> bool:
        try:
            self._client.set(_stock_key(activity_id, sku_id), max(0, int(qty)))
            return True
        except Exception as e:      # noqa: BLE001
            log.warning("闸门预热失败 activity=%s sku=%s：%s", activity_id, sku_id, e)
            return False

    def remaining(self, activity_id: int, sku_id: int) -> int | None:
        try:
            v = self._client.get(_stock_key(activity_id, sku_id))
            return None if v is None else int(v)
        except Exception as e:      # noqa: BLE001
            log.warning("闸门读取失败：%s", e)
            return None

    def reserve(self, activity_id: int, sku_id: int, qty: int) -> Reserve:
        if qty <= 0:
            return Reserve.SOLD_OUT
        try:
            r = self._reserve(keys=[_stock_key(activity_id, sku_id)], args=[qty])
        except Exception as e:      # noqa: BLE001
            log.warning("闸门预扣异常，降级到数据库：%s", e)
            return Reserve.UNAVAILABLE
        r = int(r)
        if r == -2:
            return Reserve.UNAVAILABLE
        if r < 0:
            return Reserve.SOLD_OUT
        return Reserve.OK

    def release(self, activity_id: int, sku_id: int, qty: int, *,
                cap: int | None = None) -> bool:
        if qty <= 0:
            return False
        try:
            r = self._release(keys=[_stock_key(activity_id, sku_id)],
                              args=[qty, -1 if cap is None else cap])
            return int(r) >= 0
        except Exception as e:      # noqa: BLE001
            log.warning("闸门回补异常（不影响正确性，等对账重建）：%s", e)
            return False

    def allow(self, activity_id: int, buyer_id: int, *, rate_per_sec: int,
              burst: int) -> bool:
        try:
            r = self._bucket(keys=[_bucket_key(activity_id, buyer_id)],
                             args=[burst, rate_per_sec, int(time.time() * 1000), 1])
            return int(r) == 1
        except Exception as e:      # noqa: BLE001
            # 限流器挂了就放行：宁可被刷，也不要因为限流组件故障让所有人抢不到
            log.warning("令牌桶异常，放行：%s", e)
            return True

    def ping(self) -> bool:
        try:
            self._client.ping()
            return True
        except Exception:      # noqa: BLE001
            return False


class MemoryGate:
    """内存实现：单测与演示用（也用于无 Redis 环境跑同一套业务规则）。"""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._stock: dict[tuple[int, int], int] = {}
        self._buckets: dict[tuple[int, int], tuple[float, float]] = {}

    @property
    def enabled(self) -> bool:
        return True

    def seed(self, activity_id: int, sku_id: int, qty: int) -> bool:
        with self._mutex:
            self._stock[(activity_id, sku_id)] = max(0, int(qty))
        return True

    def remaining(self, activity_id: int, sku_id: int) -> int | None:
        with self._mutex:
            return self._stock.get((activity_id, sku_id))

    def reserve(self, activity_id: int, sku_id: int, qty: int) -> Reserve:
        with self._mutex:
            if (activity_id, sku_id) not in self._stock:
                return Reserve.UNAVAILABLE
            cur = self._stock[(activity_id, sku_id)]
            if cur < qty:
                return Reserve.SOLD_OUT
            self._stock[(activity_id, sku_id)] = cur - qty
            return Reserve.OK

    def release(self, activity_id: int, sku_id: int, qty: int, *,
                cap: int | None = None) -> bool:
        with self._mutex:
            if (activity_id, sku_id) not in self._stock:
                return False        # 与 Lua 语义一致：不凭空开闸
            nv = self._stock[(activity_id, sku_id)] + qty
            if cap is not None and nv > cap:
                nv = cap
            self._stock[(activity_id, sku_id)] = nv
            return True

    def allow(self, activity_id: int, buyer_id: int, *, rate_per_sec: int,
              burst: int) -> bool:
        now = time.monotonic()
        with self._mutex:
            tokens, ts = self._buckets.get((activity_id, buyer_id), (float(burst), now))
            tokens = min(float(burst), tokens + (now - ts) * rate_per_sec)
            if tokens < 1.0:
                self._buckets[(activity_id, buyer_id)] = (tokens, now)
                return False
            self._buckets[(activity_id, buyer_id)] = (tokens - 1.0, now)
            return True


class NullGate:
    """无 Redis 时的空实现：全部降级到数据库条件更新，业务照跑。"""

    @property
    def enabled(self) -> bool:
        return False

    def seed(self, activity_id: int, sku_id: int, qty: int) -> bool:
        return False

    def remaining(self, activity_id: int, sku_id: int) -> int | None:
        return None

    def reserve(self, activity_id: int, sku_id: int, qty: int) -> Reserve:
        return Reserve.UNAVAILABLE

    def release(self, activity_id: int, sku_id: int, qty: int, *,
                cap: int | None = None) -> bool:
        return False

    def allow(self, activity_id: int, buyer_id: int, *, rate_per_sec: int,
              burst: int) -> bool:
        return True


def build_gate(client) -> StockGate:
    """有 Redis 就用 Redis，没有就空实现。启动期 Redis 抖动不应该让服务起不来。"""
    if client is None:
        return NullGate()
    try:
        client.ping()
    except Exception as e:      # noqa: BLE001
        log.warning("Redis 不可用，秒杀闸门降级为数据库模式：%s", e)
        return NullGate()
    return RedisGate(client)
