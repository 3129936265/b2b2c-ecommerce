# 多商户电商平台（B2B2C）技术方案与难点攻坚

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v1.0（评审稿） |
| 日期 | 2026-12-12 |
| 业务形态 | 多商户平台 B2B2C（商家入驻、平台抽佣、拆单分账） |
| 技术栈 | Python 3.12 + FastAPI + SQLAlchemy 2.0 + MySQL 8.0 + Redis 7 + RabbitMQ + Elasticsearch |
| 文档状态 | **待评审**，评审通过后进入编码阶段 |
| 覆盖难点 | 库存超卖、秒杀高并发、支付与订单状态机、分布式事务、多商户拆单分账结算 |

---

## 0. 先看结论（TL;DR）

这份文档不是架构科普，是**给你判断"能不能落地"的施工图**。先给结论：

**能落地，但必须砍掉三样东西。**

1. **不要一上来做微服务。** B2B2C 的业务复杂度在「拆单、分账、结算、优惠叠加」，不在「服务拆分」。初期用**模块化单体 + 独立异步 Worker**，代码层面按域分包、包间只走接口不直接跨包查表。等真正出现容量瓶颈（订单 QPS > 2000 或团队 > 15 人）再按域拆。一上来拆 20 个服务，光是链路排查和分布式事务就能把进度吃掉。
2. **不要用 Python 实现强一致分布式事务。** Python 生态没有生产可用的 Seata/TCC 框架。所有跨服务写操作统一走**本地消息表（Outbox）+ 消费幂等 + 定时补偿**，接受秒级最终一致。这是硬约束，不是偏好。
3. **不要做"全品类全功能"的第一版。** 第一版只做：商品→下单→支付→发货→收货→退款，加上**拆单**和**分账记账**（只记账不真打款）。优惠券只做「平台券 + 店铺券」两种，秒杀先做单 SKU 场景。营销玩法（拼团、砍价、分销、预售）放到第二版，它们的复杂度是独立的，不解决交易主链路。

**四个难点的真实难度排序**（按踩坑概率，不按面试热度）：

| 难点 | 难度 | 主要风险 | 本方案核心手段 |
| --- | --- | --- | --- |
| 多商户拆单 + 优惠分摊 + 分账 | ★★★★★ | 金额算错、尾差、退款冲正对不平 | 拆单规则表驱动、最大余额法分摊、复式记账 |
| 支付与订单状态机 | ★★★★☆ | 重复回调、乱序、漏单、超时关单竞态 | 状态 CAS + 幂等表 + 主动查单 + 双保险关单 |
| 分布式事务与最终一致 | ★★★★☆ | 扣了库存建单失败、消息丢、重复消费 | Outbox + 幂等消费 + 对账巡检 |
| 秒杀/大促高并发 | ★★★★☆ | 超卖、少卖、Redis 热点、DB 被打穿 | 分层限流 + Lua 原子扣减 + MQ 削峰 + 分桶 |
| 库存超卖与并发控制 | ★★★☆☆ | 扣减与回滚不对称、库存对不上 | Redis 预扣 + DB 条件更新 + 三态库存 + 流水核对 |

> 说明：库存超卖单独看并不算最难（方案很成熟），**但它和秒杀、分布式事务、退款耦合后才是真正的麻烦**——所以文档里把它和「库存回滚不对称」放在一起讲。

**工作量预估**：单后端 + 单前端，第一版（P0+P1）约 8–10 周。纯后端接口 + 管理后台，约 6 周。如果只有你一个人做，建议先做 P0 的「单商家闭环」，跑通了再扩多商家。

---

## 1. 业务范围与角色

### 1.1 角色与权限边界

| 角色 | 端 | 核心权限 | 数据可见范围 |
| --- | --- | --- | --- |
| 买家 | C 端 H5/小程序/App | 浏览、下单、支付、退款申请、评价 | 仅自己的数据 |
| 商家主账号 | 商家后台 | 商品、库存、订单发货、售后、结算查看 | **仅本商家数据** |
| 商家子账号 | 商家后台 | 按角色分配（客服/运营/财务） | 本商家 + 角色约束 |
| 平台运营 | 平台后台 | 类目、审核、活动、纠纷仲裁、强制下架 | 全平台 |
| 平台财务 | 平台后台 | 佣金规则、结算打款、对账、发票 | 全平台资金数据 |
| 系统 | 内部 | 定时任务、MQ 消费、补偿 | 不受租户限制（需显式标记） |

**这里有个最容易被忽视的安全设计**：商家后台接口如果漏加 `merchant_id` 过滤条件，商家 A 就能看到商家 B 的订单和营业额。这不是"可能"，是**一定会发生**——只要团队超过 2 个人、接口超过 50 个。第 4 章专门给强制隔离方案。

### 1.2 业务域划分

按「变更频率」和「一致性要求」切域，不按表数量切：

| 层 | 组件 | 职责 | 部署形态 |
| --- | --- | --- | --- |
| 接入层 | Nginx / APISIX | TLS 终止、限流、灰度分流、静态资源 | 2 副本 + VIP |
| 应用层 | FastAPI 模块化单体（12 个域，单进程多 Router） | identity / merchant / catalog / pricing / inventory / cart / trade / payment / promotion / settlement / search / admin | 多副本、无状态、可水平扩 |
| 异步层 | worker-api | 订单超时关单、库存回滚、Outbox 投递、失败重投 | 独立进程池，并发 8，可多实例 |
| 异步层 | worker-heavy | 结算批量、报表、ES 全量重建、对账 | 独立进程池，并发 2，大内存独占 |
| 调度 | Celery Beat | 定时触发（对账、扫描、结算） | 单实例 + Redis 分布式锁防重复 |
| 数据层 | MySQL / Redis / RabbitMQ / ES / OSS | 见 2.1 选型表 | 主从 / 集群 / 托管服务 |

**为什么 `worker-heavy` 要单独一个进程池**：结算是 CPU + 大内存操作（一次算一个月几百万条流水），如果和订单回滚任务挤在一个池子里，一个大促夜的结算任务会把库存回滚任务饿死，直接导致少卖。视频/图片处理同理。

### 1.3 明确不做的事（第一版）

- 不做真实资金托管与代付（只做记账 + 线下/银联代付对接预留）
- 不做跨境（清关、汇率、税）
- 不做直播带货、分销裂变、拼团
- 不做多仓调拨与智能分仓（只按"商家默认仓"扣减，但表结构预留 `warehouse_id`）
- 不做自研搜索引擎（用 ES）

---

## 2. 架构与技术选型

### 2.1 选型表与理由

| 层 | 选型 | 为什么是它 | 放弃的方案及原因 |
| --- | --- | --- | --- |
| Web 框架 | **FastAPI** | 异步原生、Pydantic 校验强、OpenAPI 自动生成（前后端联调省一半沟通） | Django：同步 ORM 撑不住秒杀场景；Flask：缺类型校验体系 |
| ORM | **SQLAlchemy 2.0 (async)** | 2.0 的 `select()` 风格类型友好，async 支持成熟 | Tortoise ORM：生态弱、复杂 join 与锁支持不全 |
| 驱动 | **asyncmy**（MySQL）/ asyncpg（PG） | asyncmy 比 aiomysql 快约 2 倍 | aiomysql：维护不活跃 |
| 数据校验 | **Pydantic v2** | Rust 核心，比 v1 快 5–50 倍，电商下单请求体校验量大时差别明显 | — |
| 迁移 | Alembic | 与 SQLAlchemy 同源 | — |
| 数据库 | **MySQL 8.0** | 国内电商运维/人才储备最厚；8.0 的 CTE、窗口函数够用 | PostgreSQL：技术更优（`numeric`、更强的约束），但团队运维成本与云厂商 DBA 支持是现实因素。**如果团队有 PG 经验，我建议用 PG** |
| 缓存 | **Redis 7**（Cluster 视规模） | 库存预扣、分布式锁、限流、会话、热点缓存 | — |
| 消息队列 | **RabbitMQ** | 路由灵活、延迟队列（`x-delayed-message` 或 TTL+DLX）适合订单超时、量级足够（数万 QPS） | Kafka：吞吐更强但延迟队列要自己实现，订单类场景不划算；RocketMQ：Python 客户端质量不如 Java 侧，**这是选 RabbitMQ 的决定性理由** |
| 任务队列 | **Celery 5 + Redis Broker** | 定时任务（Beat）、重试、延迟、Flower 监控齐全 | ARQ/Taskiq：async 原生更优雅，但缺成熟定时调度与管理界面；**关键判断：Worker 用同步 Session，与 API 的 async Session 完全隔离，反而避开了 async 混用的所有坑** |
| 搜索 | **Elasticsearch 8** | 商品多维度筛选、分词、聚合（价格区间/品牌/属性）MySQL 做不了 | MySQL LIKE / 全文索引：多商户百万 SKU + 20 个筛选项直接崩 |
| 对象存储 | OSS / S3 兼容 | 商品图、资质证件 | 本地磁盘：不可扩展，且多实例不一致 |
| 可观测 | OpenTelemetry + Prometheus + Grafana + Loki | trace_id 贯穿 HTTP→MQ→Worker | 只打日志：跨进程链路查不到 |

### 2.2 FastAPI 必须提前定死的 6 个工程约定

这些不是"最佳实践"，是不定死就一定会出事故的地方：

**① 路由函数：异步路由只做 IO，同步路由只做纯计算**

```python
# ✅ 异步路由里只允许 await 异步 IO
@router.post("/orders")
async def create_order(payload: CreateOrderIn, svc: TradeService = Depends()):
    return await svc.create(payload)

# ❌ 绝对禁止：在 async def 里调用同步阻塞函数（如 requests、time.sleep、同步 DB）
#    这会把整个 event loop 卡住，单进程所有请求一起卡死，且日志上完全看不出来
```

FastAPI 里 `def`（非 async）路由会被丢进 threadpool（默认 40 线程），**这是很多人不知道的逃生通道**：某个老代码块改不动，先写成 `def`，至少不堵事件循环。

**② Session 生命周期：一个请求一个 Session，事务边界在 Service 层显式控制**

```python
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        try:
            yield session          # 不在这里 commit
        except Exception:
            await session.rollback()
            raise
```

**不允许**在 Service 内部随手 `commit()` 多次——一个下单请求里多次 commit 会产生"扣了库存但订单没建"的中间态，这是分布式一致性的第一道裂缝。跨表写操作必须在一个事务内完成，跨服务靠 Outbox。

**③ 金额只用 `BIGINT` 存"分"，Python 侧只用 `int`**

```python
# ✅ 12900 表示 129.00 元
price_cents: int = Field(gt=0)

# ❌ 禁止 float / Decimal 混用：Decimal 与 float 相加会静默丢精度，
#    而且 JSON 序列化后前端 JS 的 Number 只有 53 位，金额超过 9007199254740991 分即失真
```

**④ 所有对外接口必须带 `X-Request-Id`，写入日志上下文**

用 `contextvars` 贯通，避免每次传参。MQ 生产时把 `request_id` 塞进消息头，Worker 消费时恢复上下文——否则线上出现"用户说下单失败但订单存在"这类问题，你查不到跨进程的链路。

**⑤ 统一异常 → 统一响应，业务异常不抛裸 `HTTPException`**

业务错误用自定义 `BizError(code, msg)`，全局 handler 转成 `{"code": 40001, "msg": "...", "request_id": "..."}`。前端按 `code` 分支，不解析文案。

**⑥ 部署形态：`gunicorn -k uvicorn.workers.UvicornWorker -w N`**

`N = CPU 核数 × 2 + 1` 起步，但**电商是 IO 密集**，实际压测调优；单 worker 内存约 150–250MB，注意容器内存限制。**关键：不要用 `--preload` + 多 worker 做状态缓存**，每个 worker 有独立内存，本地缓存会不一致。

### 2.3 目录结构（按域分包的模块化单体）

```
app/
├── main.py                    # 组装：挂 Router、中间件、异常 handler、启动钩子
├── core/                      # 配置、日志、DB、Redis、MQ、安全、异常、context
├── domains/
│   ├── identity/
│   │   ├── api.py             # 路由（薄，只做参数→Service）
│   │   ├── service.py         # 业务逻辑（事务边界在这里）
│   │   ├── repository.py      # 数据访问（唯一允许写 SQL 的地方）
│   │   ├── models.py          # SQLAlchemy 模型
│   │   ├── schemas.py         # Pydantic
│   │   └── events.py          # 本域对外发布的领域事件定义
│   ├── catalog/  inventory/  trade/  payment/  promotion/  settlement/  merchant/
├── workers/                   # Celery 任务（同步 Session，独立 engine）
├── infra/                     # 第三方适配：支付渠道、OSS、短信、ES、物流
└── tests/
```

**跨域调用规则（写进 CI 检查）**：`domains/A` 只能 import `domains/B` 的 `service.py` 和 `events.py`，**禁止**直接 import `B/models.py` 或 `B/repository.py`。这一条让"以后能不能拆服务"从"要重写"变成"改个 HTTP 客户端"。

---

## 3. 多租户与数据隔离（多商户平台的头号安全难点）

### 3.1 方案对比

| 方案 | 隔离强度 | 成本 | 适用 |
| --- | --- | --- | --- |
| 独立库 per 商家 | 最强 | 极高（几千商家 = 几千库，迁移/统计灾难） | 大客户定制 |
| 共享库 + 独立 Schema | 强 | 高（连接池爆炸，DDL 要跑 N 次） | 中量级、强合规 |
| **共享库 + 共享表 + `merchant_id` 列** | 中（靠代码保证） | **低** | **本方案** |

选第三种，但用**四道防线**把"靠代码保证"变成"靠机制保证"：

### 3.2 四道防线

**防线一：租户上下文由中间件注入，不允许从请求参数取**

```python
# 从 JWT 解析 merchant_id，写入 contextvar。绝不接受 query/body 里传的 merchant_id
@asynccontextmanager
async def tenant_ctx(merchant_id: int | None):
    token = _current_tenant.set(merchant_id)
    try:
        yield
    finally:
        _current_tenant.reset(token)
```

**防线二：SQLAlchemy 自动注入过滤条件（`with_loader_criteria` + `do_orm_execute`）**

```python
@event.listens_for(Session, "do_orm_execute")
def _add_tenant_filter(execute_state):
    if not execute_state.is_select or execute_state.execution_options.get("skip_tenant"):
        return
    tenant = _current_tenant.get()
    if tenant is None:
        return
    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(
            TenantMixin,                      # 所有含 merchant_id 的模型继承它
            lambda cls: cls.merchant_id == tenant,
            include_aliases=True,
        )
    )
```

这样即使开发者忘了写 `where merchant_id = ?`，ORM 层也会补上。**但原生 SQL（`text()`）绕不过去**——所以：

**防线三：原生 SQL 必须走 `repository` 层统一入口**，CI 里用 AST 扫描 `app/domains/**` 下除 `repository.py` 外是否出现 `text(` / `execute(`，出现就 fail。

**防线四：越权专项测试**。每个商家端接口配一条自动化用例：用商家 A 的 Token 访问商家 B 的资源 ID，断言返回 403/404。这条用例应该在 CI 里强制跑，新接口没写就 fail（覆盖率检查）。

### 3.3 权限模型

- **RBAC**：`user` → `role` → `permission`，权限点用 `resource:action` 命名（`order:ship`、`settlement:view`）。
- **数据权限独立于功能权限**：有 `order:view` 不代表能看所有订单，还要过租户过滤。这两个必须分开建模，混在一起是典型的设计错误。
- **平台侧超管操作必须留痕**：`operation_log` 表记录操作人、IP、前后值 diff、原因。涉及资金的操作（调佣金率、手动结算）要求二次确认 + 双人复核（maker-checker）。

---

## 4. 核心数据模型

### 4.1 建模的三个硬约束

1. **金额全 `BIGINT`（分）**，字段名统一 `*_amount` / `*_price`，禁止 `float`。
2. **订单表存"下单时的快照"，不存外键引用**：商品标题、图片、单价、优惠明细全部冗余到 `order_item`。商品改价改名后，历史订单必须保持原样——这不是冗余，是法律凭证要求。
3. **状态字段用 `TINYINT` + 代码枚举**，不用 MySQL `ENUM`（改枚举要 DDL，线上锁表）。

### 4.2 核心表（节选关键字段）

**商户域**

```sql
CREATE TABLE merchant (
  id              BIGINT PRIMARY KEY AUTO_INCREMENT,
  merchant_no     VARCHAR(32)  NOT NULL UNIQUE,
  name            VARCHAR(128) NOT NULL,
  status          TINYINT      NOT NULL DEFAULT 0,  -- 0待审 1正常 2冻结 3清退
  commission_rate DECIMAL(6,4) NOT NULL DEFAULT 0.0500, -- 平台默认佣金率，可在类目/活动层覆盖
  settlement_cycle TINYINT     NOT NULL DEFAULT 7,  -- T+N 结算周期
  created_at      DATETIME(3)  NOT NULL,
  KEY idx_status (status)
);
```

**库存域——三态库存是核心**

```sql
CREATE TABLE sku_stock (
  sku_id     BIGINT PRIMARY KEY,
  merchant_id BIGINT NOT NULL,
  total      INT NOT NULL DEFAULT 0,          -- 总库存（商家设置的可售总量）
  locked     INT NOT NULL DEFAULT 0,          -- 已锁定（下单未支付）
  sold       INT NOT NULL DEFAULT 0,          -- 已售出（支付成功）
  version    BIGINT NOT NULL DEFAULT 0,
  updated_at DATETIME(3) NOT NULL,
  CONSTRAINT ck_stock_nonneg CHECK (locked >= 0 AND sold >= 0 AND total >= locked + sold)
);

-- 库存流水：任何一次变动都必须有记录，用于对账与回滚溯源
CREATE TABLE stock_log (
  id         BIGINT PRIMARY KEY AUTO_INCREMENT,
  sku_id     BIGINT NOT NULL,
  biz_type   VARCHAR(24) NOT NULL,   -- ORDER_LOCK/ORDER_PAY/ORDER_CANCEL/REFUND/ADJUST
  biz_no     VARCHAR(64) NOT NULL,   -- 订单号/操作单号
  delta_total INT NOT NULL DEFAULT 0,
  delta_locked INT NOT NULL DEFAULT 0,
  delta_sold  INT NOT NULL DEFAULT 0,
  created_at DATETIME(3) NOT NULL,
  UNIQUE KEY uk_biz (biz_type, biz_no, sku_id)   -- 幂等：同一业务单号同一 SKU 只记一次
);
```

> `uk_biz` 这个唯一键是**幂等的最后一道保险**：重复消费导致重复扣减时，流水插入失败 → 整个事务回滚 → 库存不会被多扣。强烈建议所有资金/库存类流水表都加业务唯一键。

**交易域——父子订单模型（B2B2C 的核心）**

```sql
CREATE TABLE parent_order (            -- 用户视角：一次结算 = 一个父单
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  order_no      VARCHAR(32) NOT NULL UNIQUE,
  buyer_id      BIGINT NOT NULL,
  total_amount  BIGINT NOT NULL,       -- 商品总额
  discount_amount BIGINT NOT NULL,     -- 总优惠（含平台券+店铺券）
  freight_amount BIGINT NOT NULL,
  pay_amount    BIGINT NOT NULL,       -- 实付
  status        TINYINT NOT NULL,      -- 见状态机
  created_at    DATETIME(3) NOT NULL,
  KEY idx_buyer_time (buyer_id, created_at DESC)
);

CREATE TABLE sub_order (               -- 商家视角：按商家拆
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  sub_order_no  VARCHAR(32) NOT NULL UNIQUE,
  parent_order_no VARCHAR(32) NOT NULL,
  merchant_id   BIGINT NOT NULL,
  goods_amount  BIGINT NOT NULL,       -- 拆分后商品金额
  discount_amount BIGINT NOT NULL,     -- 分摊到的优惠
  freight_amount BIGINT NOT NULL,
  pay_amount    BIGINT NOT NULL,
  commission_amount BIGINT NOT NULL,   -- 平台佣金（下单时按规则快照，不实时算）
  merchant_receivable BIGINT NOT NULL, -- 商家应收 = pay - commission - 其他扣项
  status        TINYINT NOT NULL,
  KEY idx_merchant_time (merchant_id, created_at DESC),  -- 商家后台列表必用
  KEY idx_parent (parent_order_no),
  KEY idx_status_time (status, created_at)               -- 超时关单扫描必用
);
```

> 关键点：**`commission_amount` 在下单时就算好并落库**。不要在结算时再算——佣金规则会变，结算时重算会让历史订单金额漂移，对账永远对不平。

**支付域与结算域**

```sql
CREATE TABLE payment (
  id           BIGINT PRIMARY KEY AUTO_INCREMENT,
  payment_no   VARCHAR(32) NOT NULL UNIQUE,   -- 平台支付单号
  parent_order_no VARCHAR(32) NOT NULL,       -- 一个父单一个支付单（合并支付）
  buyer_id     BIGINT NOT NULL,
  amount       BIGINT NOT NULL,
  channel      VARCHAR(16) NOT NULL,          -- WECHAT/ALIPAY/BALANCE
  channel_txn_id VARCHAR(64),                 -- 渠道流水号，回调写入
  status       TINYINT NOT NULL,               -- 0待支付 1支付中 2成功 3失败 4已关闭 5部分退款 6全额退款
  paid_at      DATETIME(3),
  version      BIGINT NOT NULL DEFAULT 0,
  UNIQUE KEY uk_channel_txn (channel, channel_txn_id)  -- 防止同渠道流水重复入账
);

CREATE TABLE account_flow (                    -- 复式记账流水，资金真相唯一来源
  id          BIGINT PRIMARY KEY AUTO_INCREMENT,
  account_type TINYINT NOT NULL,     -- 1买家 2商家 3平台佣金 4平台手续费 5渠道
  account_id  BIGINT NOT NULL,       -- 商家ID / 0表示平台
  direction   TINYINT NOT NULL,      -- 1收入 -1支出
  amount      BIGINT NOT NULL,
  biz_type    VARCHAR(24) NOT NULL,  -- PAY/COMMISSION/SETTLE/REFUND/ADJUST
  biz_no      VARCHAR(64) NOT NULL,
  balance_after BIGINT NOT NULL,     -- 快照，便于审计（余额以此为准需校验）
  created_at  DATETIME(3) NOT NULL,
  UNIQUE KEY uk_idem (biz_type, biz_no, account_type, account_id)  -- 幂等
);
```

### 4.3 ER 关系（文字版）

```
merchant 1─n sku ──1 sku_stock
buyer    1─n cart_item ──n sku
parent_order 1─n sub_order 1─n order_item ──1 sku(快照)
parent_order 1─1 payment 1─n refund
sub_order 1─n settlement_detail ──n settlement_bill ──1 merchant
account_flow 关联 biz_no 到 payment/refund/settlement_bill
```

---

## 5. 难点一：库存超卖与并发控制

### 5.1 问题本质

超卖不是因为"没加锁"，而是因为**扣减动作不是原子的**：

```
T1: 读 available = 1
T2: 读 available = 1        ← 并发读到同一个值
T1: 写 available = 0
T2: 写 available = 0        ← 两单都成功，卖出 2 件，超卖 1 件
```

DB 层面用行锁能解决，但**秒杀场景下 `SELECT ... FOR UPDATE` 会把热点行变成单点瓶颈**：5000 QPS 抢 1 个 SKU，全部串行等锁，DB 连接池瞬间打满，然后整个数据库不可用（不只是这个 SKU）。这是"解决超卖反而搞崩系统"的经典路径。

### 5.2 三种方案对比

| 方案 | 原理 | 优点 | 致命缺点 |
| --- | --- | --- | --- |
| DB 行锁 `FOR UPDATE` | 串行化 | 绝对准确 | 热点行串行，吞吐 ≈ 单行 TPS（几百） |
| DB 条件更新（乐观） | `UPDATE ... WHERE available >= n` | 无锁、准确、简单 | 高冲突时大量失败重试，DB CPU 打满 |
| **Redis 预扣 + DB 异步落库** | 内存原子扣减，MQ 异步同步 | 吞吐 10w+ | 需处理 Redis/DB 不一致、Redis 宕机 |

**推荐：分级使用，不是一刀切。**

- **普通商品**（并发 < 50/s）：直接 DB 条件更新，够用，简单可靠，**不要为了"高并发"提前上 Redis**。
- **秒杀/大促商品**（并发 > 500/s）：Redis 预扣 + MQ 异步落库。
- **超热点单品**（如 1 台 iPhone 抢 10000 人）：再加**库存分桶**。

### 5.3 推荐方案：Redis Lua 原子预扣

**核心：把「判断够不够」和「扣减」合成一个原子操作。**

```lua
-- KEYS[1] = stock:{sku_id}  (Hash: total / locked / sold)
-- ARGV[1] = 扣减数量
-- 返回： >=0 表示剩余可售；-1 未预热；-2 库存不足
local key  = KEYS[1]
local qty  = tonumber(ARGV[1])
local total  = tonumber(redis.call('HGET', key, 'total'))
local locked = tonumber(redis.call('HGET', key, 'locked'))
local sold   = tonumber(redis.call('HGET', key, 'sold'))

if total == nil then return -1 end
local available = total - locked - sold
if available < qty then return -2 end

redis.call('HINCRBY', key, 'locked', qty)
return available - qty
```

**Python 侧调用（注意三个坑）**：

```python
import hashlib
from redis.asyncio import Redis

_STOCK_LUA = open("app/domains/inventory/lua/stock_lock.lua", "rb").read()
_STOCK_LUA_SHA = hashlib.sha1(_STOCK_LUA).hexdigest()

async def try_lock_stock(redis: Redis, sku_id: int, qty: int) -> int:
    key = f"stock:{{{sku_id}}}"          # 坑1：hash tag 保证 Cluster 同 slot
    try:
        return await redis.evalsha(_STOCK_LUA_SHA, 1, key, qty)
    except Exception as e:
        if "NOSCRIPT" in str(e):         # 坑2：Redis 重启后脚本缓存丢失
            return await redis.eval(_STOCK_LUA, 1, key, qty)
        raise
    # 坑3：decode_responses=True 时返回值是 str，必须 int() 转换比较
```

**为什么用 Hash 存三态而不是单个计数器**：单个 `DECR` 计数器只能表达"剩余"，无法区分"已锁定待支付"和"已售出"。退款时要区分该退到哪个池子，单计数器做不到，会导致 `total` 与 `sold` 永久性失衡。

**DB 落库（异步 + 幂等）**：

```sql
-- 条件更新，天然原子；影响行数 0 = 失败，不需要 version 字段
UPDATE sku_stock
   SET locked = locked + :qty, updated_at = NOW(3)
 WHERE sku_id = :sku_id
   AND total - locked - sold >= :qty;
```

> 这里**故意不用 `WHERE version = ?`**。乐观锁版本号在高冲突场景会大量无谓失败（A 改完 B 的版本就过期了，即使库存充足也失败）。条件更新只在"库存真不够"时失败，冲突成本最低。这是实战优化点，不是教科书写法。

### 5.4 库存流转全景（三态与回滚对称性）

| 事件 | locked | sold | total | 说明 |
| --- | --- | --- | --- | --- |
| 下单成功（预扣） | +n | — | — | Redis Lua 原子扣减，DB 异步落库 |
| 支付成功 | -n | +n | — | 锁定转已售，**不再判断库存** |
| 超时 / 主动取消 | -n | — | — | 回到可售池 |
| 退款（未发货） | — | -n | +n | 库存回补 |
| 商家调整库存 | — | — | ±n | 后台操作，写 stock_log(ADJUST) |

恒等式：`available = total - locked - sold`。任何时刻都必须满足 `total >= locked + sold` 且三项非负。

**回滚不对称是这类系统最常出事的地方**，必须遵守三条：

1. **回滚按 `biz_no` 幂等**：`stock_log` 的 `uk_biz` 唯一键保证"同一个订单号同一个 SKU 只能锁一次、只能释放一次"。
2. **支付成功与关单互斥**：两者都会尝试动库存，靠订单状态 CAS 保证只有一个成功（见 6.3 节）。
3. **每次变动后校验约束**：`total >= locked + sold` 且各项非负。DB 的 `CHECK` 约束 + Redis 侧的 Lua 返回值校验，双保险。任何一次违反都说明有 bug，立即告警而不是"修数据"。

### 5.5 Redis 与 DB 不一致怎么办

三种不一致来源与处理：

| 场景 | 表现 | 处理 |
| --- | --- | --- |
| 预扣成功、MQ 落库失败 | Redis 扣了，DB 没扣 → 少卖 | Outbox 保证消息不丢（第 7 章）；对账 Job 用 `stock_log` 重放补齐 |
| Redis 宕机丢数据 | DB 有库存，Redis 显示 0 → 全站缺货 | 启动时从 DB 全量重建热 SKU；冷 SKU 懒加载（miss 时从 DB 读并 `SETNX` 回填） |
| 回滚多扣/多还 | 库存虚高 → 超卖 | `stock_log` 与 `sku_stock` 定时对账，`SUM(delta_locked)` 必须等于 `locked` |

**对账 Job（每 5 分钟，只跑异常 SKU）**：

```sql
-- 找出库存与流水不一致的 SKU
SELECT s.sku_id,
       s.locked,
       COALESCE(SUM(l.delta_locked), 0) AS log_locked
  FROM sku_stock s
  LEFT JOIN stock_log l ON l.sku_id = s.sku_id
 GROUP BY s.sku_id, s.locked
HAVING s.locked <> COALESCE(SUM(l.delta_locked), 0)
 LIMIT 200;
```

发现差异 → 告警 + 落 `stock_repair_task`，由人工确认后修，**不要自动改库存**。自动修会把一次 bug 变成一次事故。

### 5.6 超热点 SKU：库存分桶

单 key 在 Redis Cluster 里也是单分片单线程，10w QPS 打一个 key 依然会顶到上限（单分片约 10–15w ops/s，但延迟会飙升）。

**分桶方案**：把 1000 库存拆成 10 个桶（每桶 100），请求按 `hash(用户ID) % 10` 打散到 `stock:{sku}:0..9`，任一桶扣减成功即可。

- 优点：吞吐 ×10
- 代价：**会出现"少卖"**——某个桶空了但其他桶还有货，用户看到"已售罄"。
- 缓解：桶空时轮询其他桶（最多 3 次），把少卖率压到 0.1% 以下；活动结束后把剩余库存回流。

**明确的取舍：宁可少卖，不可超卖。** 超卖要赔付、要客诉、要改数据；少卖只是损失几单 GMV。这是电商行业的默认选择，不要在评审时纠结。

### 5.7 验收标准

- 5000 并发抢 100 库存：`sku_stock.locked + sold` 精确等于 100（允许少卖，不允许超卖 1 件）
- `stock_log` 条数 = 成功下单数，`SUM(delta_locked)` = `locked`
- Redis 与 DB 库存差异 = 0（MQ 落库延迟 < 1s 内）
- 全程无 DB 死锁日志、无连接池超时

---

## 6. 难点二：秒杀与大促高并发

### 6.1 设计前提：秒杀不是"优化下单接口"

秒杀的本质是**把 100 万次请求收敛成 100 次有效操作**。如果思路是"让下单接口更快"，那么无论怎么优化，DB 都会被打穿。正确的思路是**在请求到达 DB 之前就丢掉 99.99% 的请求**。

### 6.2 六层漏斗

```
1,000,000 请求
   │  ① CDN / 静态化：商品详情、活动页静态 HTML，命中率 > 95%
   ▼
  50,000 到网关
   │  ② 网关限流：按 IP / 用户 / SKU 三维令牌桶，超出直接 429（或排队）
   ▼
  20,000 到应用
   │  ③ 前置校验：活动时间、用户资格、黑名单、重复提交（Redis SETNX 用户级锁）
   ▼
  20,000 到 Redis
   │  ④ Lua 原子扣减库存（热点分桶）→ 失败即刻返回"已抢光"
   ▼
    100 扣减成功
   │  ⑤ 写 MQ 削峰（立即返回"排队中"，不阻塞）
   ▼
    100 异步建单（Worker 限速消费，保护 DB）
   │  ⑥ 订单创建 → 通知用户 → 15 分钟未支付释放库存
   ▼
    完成
```

**每一层都要有明确的"丢弃"语义和返回文案**，否则用户只会看到转圈然后超时——这是最差的体验，比直接告诉他"卖完了"差得多。

### 6.3 关键实现

**① 网关层限流：Redis 滑动窗口（比固定窗口准确，避免临界突刺）**

```lua
-- KEYS[1] = 限流 key，ARGV[1] = 窗口毫秒, ARGV[2] = 阈值, ARGV[3] = 当前时间戳ms
local key, window, limit, now = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local count = redis.call('ZCARD', key)
if count >= limit then return 0 end
redis.call('ZADD', key, now, now .. '-' .. math.random())
redis.call('PEXPIRE', key, window)
return 1
```

> 坑：`ZADD` 的 member 必须唯一，否则同一毫秒的并发请求会被合并成一条，导致限流偏松。用 `时间戳-随机数`。

**② 用户级防重：下单幂等，从入口堵住**

```python
# 同一用户对同一活动同一 SKU，5 秒内只允许一次请求
ok = await redis.set(f"seckill:dup:{activity_id}:{user_id}", 1, nx=True, ex=5)
if not ok:
    raise BizError(40009, "请勿重复提交")
```

**③ 令牌预发放（可选，用于"整点开抢"）**

大促整点，所有请求在同一秒涌入。可以在开抢前 10 秒，按库存的 1.2 倍向等待队列用户发放"入场令牌"，无令牌的请求在网关层直接返回"本轮已满"。这把"瞬时并发"摊平成"5 秒内均匀到达"。

**④ MQ 削峰：消费者并发必须受控**

```python
@app.task(bind=True, max_retries=3, acks_late=True)
def create_seckill_order(self, payload: dict):
    # 消费并发由 worker 的 concurrency 控制（如 8），DB 连接池 = concurrency + 冗余
    # 绝不能让消费者 concurrency 大于 DB 连接池，否则连接等待会把整个 worker 拖死
    ...
```

**⑤ 前端体验：三段式状态**

`排队中 → 下单成功 / 已售罄`。用长轮询（每 500ms 查一次，最多 5 次）或 WebSocket 推送。**不要用同步阻塞等待**，网关连接数会爆。

### 6.4 秒杀与库存的耦合陷阱

秒杀库存必须**独立于普通库存的预扣通道**，否则大促夜秒杀会把普通商品的 Redis 连接和 Lua 执行时间占满：

- 秒杀用**独立 Redis 实例**（或至少独立 DB index，但实例隔离更彻底）
- 秒杀商品在活动开始前 `total` 从 DB 同步到 Redis，活动结束后把 `locked/sold` 差异回写 DB 并做一次强对账
- 秒杀的 `sku_id` 与普通商品共享 `sku_stock` 表，但**不共享 Redis key 命名空间**，避免预热踩踏

### 6.5 少卖的回流机制

秒杀最常见的结局是"库存有剩余但用户都显示售罄"（桶空、请求失败、支付超时未释放）。必须有**库存回流 Job**：

```
活动结束后：
1. 统计 DB 中该 SKU 的 sold（真实售出）
2. 剩余 = total - sold
3. 若剩余 > 0，触发"返场"（重新上架或开放购买）
4. 若 Redis locked > DB locked，说明有预扣未落库 → 强制以 DB 为准重建
```

### 6.6 压测方案（不是"跑个 JMeter"）

| 项 | 要求 |
| --- | --- |
| 工具 | k6 或 Locust（Python 团队用 Locust 改脚本更快） |
| 场景 | 阶梯加压 100→1000→5000→10000，每档 3 分钟 |
| 观测 | P99 延迟、错误率、DB QPS/TPS、Redis ops、连接池等待数、GC |
| 通过标准 | 目标 QPS 下 P99 < 300ms、错误率 < 0.1%、无连接池耗尽 |
| 必须做 | **故障注入**：手动 kill 一个 Worker、断开 Redis 30 秒、MySQL 主从延迟 5 秒，看系统是否降级而非雪崩 |

---

## 7. 难点三：支付与订单状态机

### 7.1 三套状态机，必须分清

这是最容易混乱的地方——很多人把订单状态和支付状态合成一个字段，结果退款、部分退款、拆单场景全乱。

| 状态机 | 状态流转 | 说明 |
| --- | --- | --- |
| 父订单（用户视角） | `PENDING_PAY → PAID → (部分发货) → SHIPPED → COMPLETED`，另有 `CANCELLED / REFUNDING → REFUNDED / PARTIAL_REFUNDED` | 只管"这笔钱付了没、货到没"，是子单的**聚合结果** |
| 子订单（商家视角） | `PENDING_PAY → PAID → MERCHANT_CONFIRMED → SHIPPED → RECEIVED → COMPLETED`，另有 `CANCELLED / REFUNDING → REFUNDED / PARTIAL_REFUNDED` | 每个商家独立履约、独立退款 |
| 支付单（资金视角） | `INIT → PAYING → SUCCESS → (PARTIAL_REFUND) → REFUNDED`，另有 `FAILED / CLOSED` | 与订单解耦，一个支付单对应一个父单 |

**父子订单状态不能互相推导，只能各自流转 + 汇总**：
- 父单 `PAID` 的前提是 `payment.status = SUCCESS`，而不是"所有子单都 PAID"（子单可能因为拆单失败被单独取消）
- 父单 `COMPLETED` = 所有子单 `COMPLETED`，这是**聚合**，由事件驱动更新，不是查询时实时算
- 退款只作用于子单（按商家退），父单状态由子单聚合

### 7.2 状态机必须表驱动 + 强制校验

```python
ORDER_TRANSITIONS: dict[int, set[int]] = {
    PENDING_PAY: {PAID, CANCELLED},
    PAID:        {MERCHANT_CONFIRMED, REFUNDING, CANCELLED},   # 未发货可取消
    MERCHANT_CONFIRMED: {SHIPPED, REFUNDING},
    SHIPPED:     {RECEIVED, REFUNDING},
    RECEIVED:    {COMPLETED, REFUNDING},
    COMPLETED:   {REFUNDING},
    REFUNDING:   {REFUNDED, PARTIAL_REFUNDED, PAID},           # 退款失败可回退
    CANCELLED:   set(),
    REFUNDED:    set(),
}

async def transit(order_no: str, from_status: int, to_status: int, ctx: dict):
    if to_status not in ORDER_TRANSITIONS.get(from_status, set()):
        raise BizError(40901, f"非法状态流转 {from_status} -> {to_status}")
    # 核心：CAS 更新，把"校验"和"更新"合成原子操作，防并发双写
    rows = await db.execute(
        update(SubOrder)
        .where(SubOrder.sub_order_no == order_no, SubOrder.status == from_status)
        .values(status=to_status, updated_at=func.now(3))
    )
    if rows.rowcount != 1:
        raise BizError(40902, "订单状态已变更，请刷新")   # 并发冲突，让前端重试
```

**为什么 `WHERE status = from_status` 是必须的**：两个请求同时把订单从 `PAID` 改成 `REFUNDING` 和 `SHIPPED`，只靠先查后改会双写成功，产生"已发货又退款"的脏数据。CAS 让第二个请求失败。

### 7.3 支付回调：四个必须解决的问题

| 问题 | 后果 | 方案 |
| --- | --- | --- |
| 重复通知 | 重复发货、重复加积分 | 幂等表 + 状态 CAS |
| 乱序通知（先收到"成功"再收到"处理中"） | 状态被回退 | 只允许向前流转 + 渠道流水号唯一 |
| 漏通知 | 用户付了钱，订单还是待支付 | 主动查单（定时 + 用户点击"我已支付"） |
| 伪造通知 | 资金损失 | 验签 + 金额校验 + 商户号校验 |

**回调处理五步（顺序不能换）**：

```python
async def handle_notify(channel: str, raw: bytes, headers: dict):
    # 1. 验签（最先做，验签失败直接 400，不写任何库）
    payload = ChannelFactory.get(channel).verify_and_parse(raw, headers)

    # 2. 幂等表：同一条渠道通知只处理一次
    #    INSERT IGNORE INTO pay_notify_log(channel, notify_id) VALUES (?, ?)
    #    重复插入失败 → 直接返回 success（必须返回成功，否则渠道一直重试）
    if not await save_notify_once(channel, payload.notify_id):
        return {"code": "SUCCESS"}

    # 3. 金额与商户校验（防篡改/防串单）
    payment = await get_payment(payload.out_trade_no)
    if payment.amount != payload.amount:
        alert("AMOUNT_MISMATCH", payment.payment_no)
        return {"code": "FAIL"}          # 不回 success，让人工介入

    # 4. CAS 更新支付单：只有 INIT/PAYING 才允许变 SUCCESS
    affected = await db.execute(
        update(Payment)
        .where(Payment.payment_no == payment.payment_no,
               Payment.status.in_([INIT, PAYING]))
        .values(status=SUCCESS, channel_txn_id=payload.txn_id, paid_at=payload.paid_at)
    )

    # 5. 同事务写 Outbox（订单置为 PAID、加销量、通知商家都是下游异步做）
    if affected.rowcount == 1:
        await write_outbox("payment.succeeded", {...})

    return {"code": "SUCCESS"}    # 无论是否首次处理，都返回成功
```

> **最容易踩的坑**：幂等表插入用普通 `INSERT`，遇到重复键抛异常，异常被全局 handler 转成 500 → 渠道认为失败 → 每 30 秒重试一次，持续 24 小时。必须用 `INSERT IGNORE` / `ON DUPLICATE KEY UPDATE`，且**永远返回 200 + success**。

### 7.4 超时关单：双保险

**单一方案的失效场景**：
- 只用延迟队列：MQ 消息丢了 / 消费者故障 → 订单永久挂起，库存永久锁定
- 只用定时扫描：扫全表慢，10 万待支付订单每 5 分钟扫一次，DB 压力大

**双保险**：

```python
# 主：延迟消息（RabbitMQ TTL + DLX），15 分钟精确触发
publish_delay("order.timeout", {"parent_order_no": no}, delay_ms=15 * 60 * 1000)

# 备：每 5 分钟扫描"超时但未关闭"的订单（走覆盖索引 idx_status_time，只扫一小段）
SELECT sub_order_no FROM sub_order
 WHERE status = PENDING_PAY
   AND created_at < NOW(3) - INTERVAL 16 MINUTE
 ORDER BY created_at LIMIT 500;
```

两者都调用**同一个** `close_order(order_no, reason)`，内部靠状态 CAS 保证只成功一次：

```python
async def close_order(no: str, reason: str):
    affected = update(SubOrder).where(no=no, status=PENDING_PAY).values(status=CANCELLED)
    if affected.rowcount == 0:
        return            # 已支付或已关闭，直接退出（不能报错，否则延迟消息会无限重试）
    await write_outbox("order.closed", {"sub_order_no": no, "reason": reason})
```

**竞态**：用户在第 15 分钟整支付成功，关单任务同时执行。CAS 保证只有一方成功；若关单先成功，支付回调发现订单已取消 → 触发**自动退款**（这是必须有的兜底逻辑，`payment.succeeded` 消费者里要检查订单状态）。

### 7.5 退款

- **退款单独立建模**：`refund(refund_no, payment_no, sub_order_no, amount, reason, status)`，一个支付单可多次部分退款，累计退款额不得超过支付额（DB 层用 `SUM` 校验 + 应用层校验）
- **退款也走原路**：微信/支付宝退款接口 + 异步退款结果通知，同样需要幂等
- **退款成功后要做的**：子单状态 → `REFUNDED`、库存回补（若未发货）、分账冲正（第 8 章）、优惠券是否退还（策略：整单退才退券）
- **退款失败不是异常，是常态**（渠道余额不足、卡已注销）→ 转人工处理队列，**不要自动重试 10 次**，会触发渠道风控

### 7.6 对账（T+1）

```
1. 下载渠道账单（微信/支付宝对账单文件，或调用账单 API）
2. 解析为 (渠道流水号, 金额, 状态, 手续费)
3. 与本地 payment / refund 按 channel_txn_id 匹配
4. 差异分类：
   本地有渠道无 → 长款/掉单，查是否漏通知
   渠道有本地无 → 严重！可能被刷，立即告警
   金额不一致   → 最高优先级人工介入
   状态不一致   → 以渠道为准，修正本地
5. 生成对账报告，差异 > 0 时阻断当日结算打款
```

> 对账文件可能是 GBK 编码、可能带 BOM、金额单位可能是元而不是分。这三个坑每个电商项目都会踩，提前写好解析器并加单测。

### 7.7 验收标准

- 同一笔回调重放 100 次：`payment` 记录 1 条、`account_flow` 1 条、订单状态不变
- 制造"关单与支付同时发生"1000 次：不出现"已取消但已扣款"的孤儿状态（或出现后 100% 自动退款）
- 人为删除延迟消息：定时扫描在 20 分钟内补齐关单
- 对账：连续 7 天差异率为 0

---

## 8. 难点四：分布式事务与最终一致性

### 8.1 先说死结论

**Python 生态没有生产级 TCC/Seata。** 不要去找，找不到。所有跨进程写操作只能用这三个：

1. **本地消息表（Outbox）** —— 事务性发件箱，保证"业务写了，消息一定发"
2. **消费幂等** —— 消息重复不产生副作用
3. **定时补偿/对账** —— 兜底，处理"消息发了但消费失败"

### 8.2 下单链路的事务边界

一次下单涉及：扣库存（Redis+DB）、锁优惠券、建父子订单、写支付单。**这些必须在尽量少的本地事务里完成**。

```
事务 T1（单库，本地事务，必须原子）：
  ├─ INSERT parent_order / sub_order / order_item
  ├─ UPDATE coupon SET status=USED WHERE id=? AND status=UNUSED  (CAS)
  └─ INSERT outbox(event='order.created', payload={子单, SKU, 数量})

事务外（异步）：
  └─ Worker 消费 order.created
       ├─ DB 扣减 sku_stock（条件更新）
       ├─ 写 stock_log
       └─ 失败则重试 3 次 → 进死信 → 告警 + 自动取消订单并回滚优惠券
```

**为什么把 DB 扣库存放到异步？** 因为 Redis 已经预扣成功，DB 只是持久化，晚 1 秒不影响正确性（用户看到的可售数来自 Redis）。把它放进主事务会让下单 RT 从 20ms 涨到 80ms，且 DB 成为瓶颈。

**反过来，优惠券必须在主事务里锁**——券是"用了就没了"的资源，异步锁会导致同一张券被两个订单同时使用。

### 8.3 Outbox 的完整实现（Python）

**表结构**

```sql
CREATE TABLE outbox (
  id          BIGINT PRIMARY KEY AUTO_INCREMENT,
  event_type  VARCHAR(48) NOT NULL,
  aggregate_id VARCHAR(64) NOT NULL,
  payload     JSON NOT NULL,
  status      TINYINT NOT NULL DEFAULT 0,   -- 0待投递 1已投递 2失败
  retry_count INT NOT NULL DEFAULT 0,
  next_retry_at DATETIME(3) NOT NULL,
  created_at  DATETIME(3) NOT NULL,
  KEY idx_pending (status, next_retry_at)    -- 扫描索引，必须有
);
```

**生产者：与业务同事务写入**

```python
async def create_order(db: AsyncSession, cmd: CreateOrderCmd):
    async with db.begin():                      # 单事务
        order = build_order(cmd)
        db.add(order)
        await db.flush()                        # 拿到 ID，尚未提交
        db.add(Outbox(
            event_type="order.created",
            aggregate_id=order.sub_order_no,
            payload=json.dumps(serialize(order)),
            next_retry_at=now(),
        ))
    # 提交成功 = 订单和消息同时存在；提交失败 = 两者都不存在。没有第三种可能。
```

**投递者：独立进程，扫描 + 发送 + 标记**

```python
@app.task
def relay_outbox():
    with sync_session() as db:                       # Worker 用同步 Session
        rows = db.execute(
            select(Outbox).where(Outbox.status == 0,
                                 Outbox.next_retry_at <= now())
            .order_by(Outbox.id).limit(200).with_for_update(skip_locked=True)
        ).scalars().all()
        for row in rows:
            try:
                mq.publish(row.event_type, row.payload, message_id=str(row.id))
                row.status = 1
            except Exception:
                row.retry_count += 1
                row.next_retry_at = now() + timedelta(seconds=2 ** min(row.retry_count, 8))
                if row.retry_count > 15:
                    row.status = 2
                    alert("OUTBOX_DEAD", row.id)
        db.commit()
```

> `with_for_update(skip_locked=True)` 是这段的灵魂：多个 relay 实例并行跑时，互相跳过对方正在处理的行，天然实现"分片消费"，不会重复投递、不会互相阻塞。**这一步很多人忘了加，导致多实例部署后消息重复发送。**

**消费者：幂等表**

```sql
CREATE TABLE consumed_message (
  message_id VARCHAR(64) NOT NULL,
  consumer   VARCHAR(64) NOT NULL,
  created_at DATETIME(3) NOT NULL,
  PRIMARY KEY (message_id, consumer)        -- 主键即幂等
);
```

```python
async def consume(event: dict, consumer: str):
    try:
        await db.execute(insert(ConsumedMessage).values(
            message_id=event["message_id"], consumer=consumer, created_at=now()))
        await db.commit()
    except IntegrityError:
        return              # 已消费，直接返回（必须静默，不能抛异常触发重试）
    await do_business(event)   # 注意：幂等表提交后再执行业务，中间崩溃会导致丢消息
```

> 上面这个写法有一个窗口：幂等表提交了但业务没执行 → 消息永久丢失。**正确做法是把「幂等表写入」和「业务写」放在同一个事务里**：

```python
async with db.begin():
    await db.execute(insert(ConsumedMessage).values(...))   # 冲突则整个事务回滚
    await do_business_in_tx(db, event)                      # 业务也在同一事务
# 提交：两者要么都成功，要么都回滚后重试
```

这个细节是 Outbox 模式正确性的关键，很多实现漏掉。

### 8.4 长流程用 Saga（编排式），不要用状态机硬扛

退款涉及：支付渠道退款 → 订单状态 → 库存回补 → 分账冲正 → 优惠券处理。任一环节失败都要能**反向补偿**。

```python
SAGA_REFUND = [
    ("channel_refund",   do_channel_refund,   compensate=None),          # 渠道退款不可逆，放第一步且前置校验
    ("order_status",     do_order_refund,     compensate=revert_order),
    ("stock_restore",    do_stock_restore,    compensate=relock_stock),
    ("settlement_reverse", do_settle_reverse, compensate=revert_settle),
]
```

- 若 `stock_restore` 失败：回滚 `order_status`（置回 PAID），退款本身不回滚（钱已退给用户，商品留着是合理结果），转人工
- **补偿必须幂等**：补偿也可能失败重试，不能重复回补库存
- 每一步的执行记录落 `saga_log`，可在管理后台查看与手动重放

### 8.5 一致性巡检（比补偿更重要）

补偿是"事后补救"，巡检是"提前发现"。三个必做巡检：

| 巡检 | 频率 | 逻辑 | 发现即 |
| --- | --- | --- | --- |
| 库存对账 | 5 min | `SUM(stock_log.delta_locked)` vs `sku_stock.locked` | 告警 + 落修复任务 |
| 支付订单对账 | 1 min | `payment.status=SUCCESS` 但父单仍 `PENDING_PAY` 且超过 3 分钟 | 重放 `payment.succeeded` |
| 资金对账 | 日 | `account_flow` 按账户汇总 vs `account_balance` | 阻断结算 |

### 8.6 什么情况下才需要"强一致"

只有一处：**支付成功与订单状态的绑定**。用户付了钱，订单必须是已支付。这里靠"回调 CAS + 主动查单 + 巡检重放"三层保证，实测差异窗口 < 1 秒。其余场景（销量、积分、搜索索引、商家通知）**全部可以最终一致**，延迟几分钟没人感知。

---

## 9. 难点五：拆单、优惠分摊、分账与结算（B2B2C 特有，最难）

这一章是 B2B2C 和单商户商城的**本质区别**，也是 90% 自研电商平台算错钱的地方。

### 9.1 拆单规则

用户一次结算可能含多个商家的商品。拆单维度（按优先级）：

1. **按商家拆**（必须）——不同商家的订单要独立履约、独立退款、独立分账
2. **按仓库拆**（预留）——同一商家多仓，按 `warehouse_id` 拆
3. **按运费模板拆**——不同模板的运费算法不同，混在一起算不清
4. **按商品类型拆**——虚拟商品（券码）、预售商品、普通商品不能同单

**实现方式：拆单规则表驱动，不写 if-else**

```python
SPLIT_DIMENSIONS = ["merchant_id", "warehouse_id", "freight_template_id", "goods_type"]

def split_order(items: list[CartItem]) -> list[list[CartItem]]:
    groups: dict[tuple, list[CartItem]] = defaultdict(list)
    for it in items:
        key = tuple(getattr(it, dim) for dim in SPLIT_DIMENSIONS)
        groups[key].append(it)
    return list(groups.values())      # 每个 group 生成一个 sub_order
```

后续要加维度，改配置数组即可，不动业务代码。

### 9.2 优惠分摊（金额算错的头号来源）

**规则**：

| 券类型 | 作用范围 | 分摊方式 |
| --- | --- | --- |
| 平台券（满 100 减 20） | 全单 | **按子单商品金额比例**分摊到各子单 |
| 店铺券（满 50 减 5） | 单商家 | **只摊到该商家的子单**，再按商品金额比例摊到 SKU |
| 满减/折扣 | 同券规则 | 同上 |
| 运费 | — | 不参与优惠分摊，单独计入子单 |

**最大余额法（解决尾差）**：

```python
def allocate(total_discount: int, weights: list[int]) -> list[int]:
    """把 total_discount 按 weights 比例分摊，保证 Σ结果 == total_discount，且每项 <= weight"""
    s = sum(weights)
    if s == 0:
        return [0] * len(weights)
    raw = [total_discount * w / s for w in weights]
    floors = [int(x) for x in raw]              # 向下取整
    remainder = total_discount - sum(floors)     # 余数按小数部分从大到小分配
    order = sorted(range(len(raw)), key=lambda i: raw[i] - floors[i], reverse=True)
    for i in order[:remainder]:
        floors[i] += 1
    return floors          # 断言 sum(floors) == total_discount
```

**三条铁律**：

1. **Σ子单优惠必须严格等于父单优惠**，一分钱都不能差（否则财务永远对不上）
2. **任一子单分摊额不得超过其商品金额**（否则出现负价，退款时会算出负数）
3. **分摊结果落库**（`sub_order.discount_amount` + `order_item.share_discount`），退款时按落库值退，**不要重新计算**——券规则可能已改

### 9.3 佣金计算：下单时快照

```python
def calc_commission(sub_order, merchant, category_rule, activity_rule) -> int:
    # 优先级：活动约定 > 类目费率 > 商家费率 > 平台默认
    rate = (activity_rule.commission_rate or category_rule.commission_rate
            or merchant.commission_rate)
    base = sub_order.goods_amount - sub_order.discount_amount   # 计佣基数：不含运费
    return round_half_up(base * rate)     # 四舍五入到分，必须显式指定舍入方式
```

> **`round()` 在 Python 里是银行家舍入**（`round(0.5) == 0`），金额计算必须用 `Decimal(...).quantize(Decimal("1"), ROUND_HALF_UP)`。这个坑每年都有人踩。

**计佣基数是否含运费、含优惠**，必须在合同和代码注释里写死，不能"看情况"。建议：`不含运费、扣除优惠`（对商家最公平，也最好对账）。

### 9.4 分账与结算：复式记账

**错误做法**（90% 的自研平台这么做，然后对不平）：

```python
merchant.balance += receivable      # ❌ 只有余额，没有流水来源
```

**正确做法**：`account_flow` 是唯一真相，`account_balance` 只是快照。

```
支付成功 → 生成分账流水（同事务，Outbox 触发）
  借：平台待结算户  pay_amount
  贷：商家应收户    merchant_receivable
  贷：平台佣金户    commission_amount
  贷：渠道手续费户   channel_fee
```

```sql
-- 结算单：按商家 + 结算周期聚合
CREATE TABLE settlement_bill (
  id BIGINT PRIMARY KEY AUTO_INCREMENT,
  bill_no VARCHAR(32) NOT NULL UNIQUE,
  merchant_id BIGINT NOT NULL,
  period_start DATE NOT NULL,
  period_end   DATE NOT NULL,
  gmv          BIGINT NOT NULL,      -- 本期成交额
  commission   BIGINT NOT NULL,      -- 佣金
  refund_amount BIGINT NOT NULL,     -- 本期退款（含上期订单退款的冲正）
  platform_fee BIGINT NOT NULL,
  settle_amount BIGINT NOT NULL,     -- 应结 = gmv - commission - refund - fee
  status TINYINT NOT NULL,           -- 0待确认 1商家已确认 2已打款 3已驳回
  UNIQUE KEY uk_merchant_period (merchant_id, period_start, period_end)
);
```

**结算流程（T+7）**：

```
D+7 00:10  生成结算单（只算 status=COMPLETED 且过售后期（7天）的子单）
D+7 10:00  商家后台可见，商家确认（可申诉）
D+8        平台财务审核 → 打款（线下/代付）→ 回写打款凭证
D+8        生成打款流水，account_flow 记 SETTLE
```

**四个必须处理的边界**：

1. **跨期退款**：上一期已结算的订单，本期退款 → 必须在**本期结算单里做负数冲正**，不能去改上期结算单（上期已打款、已开票）
2. **售后期**：`COMPLETED` 后 7 天内可退，所以结算必须等售后期结束，否则结完又退，商家账户变负
3. **冻结**：有进行中的退款/纠纷/违规扣罚时，相关金额进 `frozen_amount`，不参与本期结算
4. **负结算**：冲正金额大于本期应结 → 本期 `settle_amount` 为负，顺延到下期抵扣（不允许从商家已打款里扣回）

### 9.5 资金账户模型（简版复式）

```sql
CREATE TABLE account_balance (
  account_type TINYINT NOT NULL,
  account_id   BIGINT NOT NULL,
  available    BIGINT NOT NULL DEFAULT 0,   -- 可结算
  frozen       BIGINT NOT NULL DEFAULT 0,   -- 冻结（退款中/纠纷中）
  total_in     BIGINT NOT NULL DEFAULT 0,   -- 累计收入（审计用）
  total_out    BIGINT NOT NULL DEFAULT 0,
  version      BIGINT NOT NULL DEFAULT 0,
  PRIMARY KEY (account_type, account_id)
);
```

**每次变动必须：流水 + 余额同事务，且流水带 `balance_after` 快照。** 日终校验：`SUM(flow.direction*amount) == balance.available + balance.frozen`。不平就阻断结算。

### 9.6 验收标准（建议做成自动化测试）

- 任意组合的购物车（3 商家 / 5 商品 / 平台券 + 2 张店铺券），Σ子单 `pay_amount` == 父单 `pay_amount`，误差必须为 0
- 100 次随机金额分摊，Σ分摊 == 总优惠，且每项 ≤ 商品金额
- 全退 / 部分退 / 跨期退 三种场景下，`account_flow` 汇总 == `account_balance`
- 跨期退款后，商家账户不出现"已打款却又多给钱"

---

## 10. 关键链路时序

### 10.1 下单

| # | 参与方 | 动作 | 失败 / 异常处理 |
| --- | --- | --- | --- |
| 1 | trade | 校验 SKU 上架状态、价格、限购、活动时间 | 返回 400xx 业务错误 |
| 2 | promotion | 计算优惠（平台券 + 店铺券 + 满减），校验券可用性 | 券不可用则剔除并重算，提示用户 |
| 3 | trade | 按 `merchant_id` / `warehouse_id` 拆单 | 单商家校验失败则整单失败 |
| 4 | trade | 按运费模板算运费；按规则快照佣金 | — |
| 5 | inventory | Redis Lua 原子预扣各 SKU 库存 | 任一 SKU 不足 → 回滚已预扣的，返回"库存不足" |
| 6 | trade | 本地事务：写父单 + 子单 + 明细 + 券置 `USED`(CAS) + 写 outbox | 事务失败 → 回滚 + 释放 Redis 预扣 |
| 7 | — | 返回父订单号 + 支付参数 | — |
| 8 | worker | 消费 `order.created`：DB 扣减库存 + 写 `stock_log` | 重试 3 次 → 死信 → 告警 + 自动取消订单 + 退券 |

### 10.2 支付成功 → 拆单分账

| # | 参与方 | 动作 | 失败 / 异常处理 |
| --- | --- | --- | --- |
| 1 | 渠道 | 回调支付结果 | — |
| 2 | payment | 验签 | 失败 → 返回 400，**不写任何库** |
| 3 | payment | 幂等表 `INSERT IGNORE`（notify_id） | 已存在 → 直接返回 success |
| 4 | payment | 校验金额、商户号 | 不一致 → 告警 + 返回 fail（人工介入） |
| 5 | payment | CAS：支付单 `INIT/PAYING → SUCCESS`，同事务写 outbox | 已是 SUCCESS → 幂等返回 |
| 6 | trade | 父单 + 各子单 → `PAID` | 若订单已被关闭 → 触发**自动全额退款** |
| 7 | inventory | 各子单 SKU：`locked↓ sold↑` | — |
| 8 | settlement | 写 4 条 `account_flow`（待结算 / 商家应收 / 佣金 / 手续费） | 走 outbox 重试 |
| 9 | 通知 | 商家站内信 + 短信 | 允许失败重试，不阻塞主流程 |
| 10 | search | 销量、库存同步 ES | 允许延迟，异步批量 |

> 注意这里已经**没有"扣库存"**了——库存在下单时预扣（locked），支付只是把 locked 转成 sold。这是三态库存的价值：支付成功路径上**不需要判断库存够不够**，避免了"付了钱但没货"的死局。

### 10.3 关单

| # | 参与方 | 动作 | 失败 / 异常处理 |
| --- | --- | --- | --- |
| 1 | 触发 | 延迟消息（15 min）为主，定时扫描（16 min）兜底 | 两者调用同一个 `close_order` |
| 2 | trade | CAS：`PENDING_PAY → CANCELLED` | `rowcount=0` → 已支付/已关闭，**静默退出**（不能报错，否则无限重试） |
| 3 | inventory | 释放库存：`locked↓`（Redis + DB，按 `biz_no` 幂等） | 失败重试 + 对账兜底 |
| 4 | promotion | 退还优惠券（仅整单取消） | — |
| 5 | payment | 支付单置 `CLOSED` | 竞态：若此时收到支付成功回调 → 自动全额退款 |

---

## 11. API 设计规范

### 11.1 统一约定

```
POST   /api/v1/orders                 下单
GET    /api/v1/orders/{order_no}      订单详情
POST   /api/v1/orders/{order_no}/cancel
POST   /api/v1/payments               发起支付
POST   /api/v1/payments/notify/{ch}   渠道回调（无鉴权，靠验签）
POST   /api/v1/refunds                申请退款
GET    /api/v1/merchant/orders        商家订单列表（租户隔离）
POST   /api/v1/admin/merchants/{id}/audit  平台审核
```

**统一响应**：

```json
{ "code": 0, "msg": "ok", "data": {...}, "request_id": "req_8f2a..." }
```

**错误码分段**（前端按段位处理，不解析文案）：

| 段 | 含义 | 前端行为 |
| --- | --- | --- |
| 0 | 成功 | — |
| 400xx | 参数/业务校验 | 提示 msg |
| 401xx | 未登录/Token 失效 | 跳登录 |
| 403xx | 无权限/越权 | 提示无权限 |
| 409xx | 状态冲突（并发） | 提示刷新重试 |
| 429xx | 限流 | 倒计时重试 |
| 500xx | 系统错误 | 提示稍后重试 + 展示 request_id |

### 11.2 幂等：`Idempotency-Key`

所有**创建类**接口（下单、支付、退款）要求客户端传 `Idempotency-Key`（UUID）：

```python
async def idempotent(key: str, ttl: int = 86400):
    # SETNX 占位，值为"处理中"；完成后改为响应体缓存
    ok = await redis.set(f"idem:{key}", "PROCESSING", nx=True, ex=ttl)
    if not ok:
        cached = await redis.get(f"idem:{key}")
        if cached == "PROCESSING":
            raise BizError(40910, "请求处理中，请稍候")
        return json.loads(cached)      # 直接返回上次结果
```

> 光靠 Redis 不够（Redis 挂了就失效），**DB 层也要有业务唯一键**：`parent_order.uk_client_token(client_token)`。双保险。

### 11.3 鉴权

| 端 | 方式 | 说明 |
| --- | --- | --- |
| C 端 | JWT（access 2h + refresh 30d） | 存 Redis 黑名单支持强制下线 |
| 商家后台 | JWT + `merchant_id` claim + 细粒度权限 | 每次请求校验商家状态（冻结立即生效，不等 Token 过期） |
| 平台后台 | JWT + 独立权限体系 + 敏感操作二次验证 | 资金操作强制双人复核 |
| 内部服务 | mTLS 或内网 + 签名 | 不暴露公网 |

**JWT 吊销问题**：JWT 无状态，冻结商家后 Token 仍有效。方案：Redis 存 `revoked:merchant:{id}` 标记，中间件每次校验（一次 Redis 读，5ms 内）。商家量 < 10 万时用 Redis Set 完全够。

---

## 12. 非功能性要求

### 12.1 性能目标

| 场景 | 目标 |
| --- | --- |
| 商品详情 | P99 < 100ms（Redis + 本地缓存） |
| 下单 | P99 < 300ms |
| 订单列表 | P99 < 200ms（商家后台必须走 `idx_merchant_time`） |
| 秒杀下单 | 前端可见响应 < 500ms（异步建单，不代表订单已创建） |
| 搜索 | P99 < 200ms |

### 12.2 安全清单

- SQL 注入：全参数化（SQLAlchemy 天然防），**禁止字符串拼接 SQL**，CI 扫描
- 越权：第 3 章四道防线 + 每接口越权用例
- XSS：商品描述富文本必须服务端白名单过滤（`bleach`），不能只靠前端
- 支付安全：验签、金额校验、`notify_id` 去重、回调 IP 白名单（辅助，不作唯一依据）
- 敏感信息：手机号/身份证在日志与接口中脱敏（`138****8000`），DB 加密存储（`AES-256-GCM`，密钥走 KMS/环境变量）
- 密钥管理：支付密钥**不进代码库**，走配置中心/环境变量；日志禁止打印请求体中的 `password`/`card_no`
- 文件上传：校验 MIME + 魔数 + 大小 + 图片二次渲染（去 EXIF 与潜在 payload）
- 商家资质：营业执照 OCR + 人工复核，证件图私有读（签名 URL，有效期 5 分钟）

### 12.3 可观测性

| 项 | 内容 |
| --- | --- |
| Trace | OpenTelemetry 自动埋点 FastAPI + SQLAlchemy + Redis + MQ，`trace_id` 贯穿 |
| Metric | 下单 QPS/成功率/RT、支付成功率、库存差异数、Outbox 积压、MQ 堆积 |
| Log | JSON 结构化，必含 `trace_id`、`user_id`、`merchant_id`、`path`、`cost_ms` |
| Alert | 支付成功率 5 分钟 < 95%、库存差异 > 0、Outbox 积压 > 1000、死信 > 0，全部电话告警 |

**必须自定义的业务指标**（光有 CPU/内存没用）：

```
order_create_total{status="success|fail",reason="..."}
payment_notify_total{channel,result}
inventory_diff_count{sku_id}          ← 库存对账差异，>0 立即告警
outbox_pending_count                  ← 积压量
sub_order_stuck_count{status}         ← 卡在中间态超过 1 小时的订单数
```

最后一个指标最有用：**卡单监控**。任何订单在非终态停留超过阈值就告警，比等用户投诉强一百倍。

### 12.4 数据与运维

- MySQL 主从（半同步），读写分离；**下单后的读走主库**（避免主从延迟导致"刚下单查不到"）
- 备份：每日全备 + binlog 增量，恢复演练每季度一次（**没演练过的备份等于没有备份**）
- 大表策略：`order_item`、`account_flow`、`stock_log` 按月分区或归档到历史库；预计 3 年内订单量决定是否分库分表（**第一版不要分库分表**，用归档 + 覆盖索引足够撑到千万级）
- 灰度：新功能按 `merchant_id` 白名单放量，出问题秒级回滚（配置中心开关）

---

## 13. 实施路线

| 阶段 | 内容 | 产出 | 验收 |
| --- | --- | --- | --- |
| **P0 基础闭环**（2–3 周） | 账号权限、商家入驻、类目/商品/SKU、库存三态、购物车、单商家下单支付、订单状态机 | 能完整跑通"下单→支付→发货→收货" | 手工全链路通过；回调重放 100 次无副作用 |
| **P1 多商家**（2–3 周） | 拆单、优惠分摊、平台券/店铺券、退款、佣金快照、分账记账 | 3 商家混合下单金额零误差 | 9.6 节自动化测试全绿 |
| **P2 高并发**（2 周） | Redis 预扣、秒杀活动、限流防刷、MQ 削峰、压测调优 | 5000 并发不超卖 | 压测报告 + 故障注入通过 |
| **P3 结算与运营**（2 周） | 结算单、T+N 打款流程、对账、商家后台报表、平台运营后台 | 财务可对账、商家可查账 | 连续 7 天对账差异 0 |
| **P4 体验与增长**（持续） | 搜索(ES)、评价、收藏、推荐、营销玩法 | — | — |

**每个阶段的准入门槛**：上一阶段的验收项没全绿，不开下一阶段。尤其是 P1 的金额精度——**金额算错是电商项目唯一不可原谅的 bug**，功能少可以补，钱错了就是事故。

---

## 14. 风险清单（我看这个项目最容易翻车的地方）

| 风险 | 概率 | 影响 | 对策 |
| --- | --- | --- | --- |
| 金额分摊尾差导致财务对不平 | **高** | 致命 | 最大余额法 + 自动化断言测试 + 落库快照 |
| 商家越权看到他人数据 | **高** | 致命（合规） | 四道防线 + CI 强制越权用例 |
| 支付回调重复导致重复发货 | 中 | 高 | 幂等表 + CAS + 唯一键三重 |
| 超卖 | 中 | 高（赔付+客诉） | Redis 预扣 + 条件更新 + 对账 |
| 秒杀打穿 DB | 中 | 高（全站不可用） | 六层漏斗 + 独立 Redis + 消费限速 |
| Outbox 积压导致订单状态滞后 | 中 | 中 | 积压告警 + relay 多实例 + skip_locked |
| 跨期退款把结算算成负数 | 中 | 中 | 负结算顺延规则 + 冻结机制 |
| FastAPI 异步里混入同步阻塞 | **高** | 高（性能雪崩） | 代码规范 + 静态扫描 + 压测暴露 |
| 团队低估拆单分账工作量 | **高** | 高（延期） | 把它当成独立子系统排期，不要当"顺手做" |

**我不建议做的事（省下来的时间比优化更有价值）**：

1. 不要自研分布式 ID 生成器（用号段模式 `segment` 或雪花，几十行搞定，别搞 Leaf）
2. 不要自研消息队列 / 网关 / 配置中心
3. 不要在 P0 就上 K8s（Docker Compose + 一台 8C16G 足够跑完 P0-P2）
4. 不要给每个表都加"逻辑删除 + 创建人/修改人"字段（订单表要审计，购物车表不需要）
5. 不要把营销玩法塞进订单表（活动信息存快照 JSON），否则订单表字段会膨胀到 80 列

---

## 15. 需要你拍板的问题

以下几个点会实质影响工作量和架构，需要你定：

1. **数据库最终选 MySQL 还是 PostgreSQL？** 我按 MySQL 8.0 写的（团队/运维更常见）。如果有 PG 经验我建议 PG——`numeric`、`CHECK` 约束、部分索引对金额和库存更友好。
2. **支付渠道接哪些？** 微信 + 支付宝直连，还是走聚合支付（如 Ping++/连连）？聚合省事但有费率且回调模型不同。**第一版建议只接一个渠道（微信 JSAPI）跑通全链路**，其他用适配器预留。
3. **商家结算是"记账"还是"真打款"？** 真打款涉及企业付款到零钱/银行卡代付、发票、税务，工作量和合规成本会翻倍。建议第一版只做到"结算单 + 记账 + 打款凭证回填"，实际转账线下走。
4. **是否需要商家自己的独立店铺页/域名？**（影响路由、SEO、静态化方案）
5. **C 端形态**：H5 / 小程序 / App？小程序有额外的登录（`code2session`）、支付（`requestPayment`）、审核限制。
6. **商品规模**：SKU 数量级？1 万以内可以先不上 ES（用 MySQL + 缓存），10 万以上必须 ES。
7. **是否要支持"平台自营 + 商家入驻"混合模式？** 混合模式下平台自己也是一个 merchant，能大幅简化代码（强烈建议这么做）。

---

## 附：如果评审通过，我下一步会做什么

按 P0 的顺序，先出：

1. `docker-compose.yml`（MySQL + Redis + RabbitMQ + ES + 各服务）——一条命令起环境
2. 数据库 DDL（Alembic 迁移脚本，含全部核心表与索引）
3. 工程骨架（`core/` + 两个域 `identity`、`catalog` 的完整实现做样板）
4. 库存模块（Redis Lua + DB 条件更新 + 流水 + 对账 Job）——**先做最难的，验证方案可行**
5. 下单 + 支付回调链路（含 Outbox、幂等、状态机）
6. 一份可执行的压测脚本 + 验收测试

先做库存和支付回调，因为这两块如果方案有问题，越晚发现返工成本越高。

---

**文档结束。等你确认第 15 节的 7 个问题后，我按 P0 开始搭。**

