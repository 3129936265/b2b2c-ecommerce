# 多商户电商平台（B2B2C）后端

[![CI](https://github.com/3129936265/b2b2c-ecommerce/actions/workflows/ci.yml/badge.svg)](https://github.com/3129936265/b2b2c-ecommerce/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

FastAPI + MySQL + Redis，多商户拆单、优惠分摊、佣金快照、Outbox 可靠事件、商家后台。

**设计文档**：[`docs/b2b2c-ecommerce-tech-design.html`](docs/b2b2c-ecommerce-tech-design.html)（同目录另有 `.md` 源文）

---

## 界面一览

| C 端商城 | 商品详情 |
| --- | --- |
| ![商城首页](docs/screenshots/shop-home.png) | ![商品详情](docs/screenshots/shop-product.png) |
| **购物车（按商家分组）** | **订单详情（5 段进度）** |
| ![购物车](docs/screenshots/shop-cart.png) | ![订单详情](docs/screenshots/shop-order-detail.png) |
| **平台运营后台** | **售后运营台** |
| ![平台后台](docs/screenshots/admin-dashboard.png) | ![售后运营台](docs/screenshots/ops-console.png) |

> 截图由 Playwright 驱动本机 Edge 无头模式真实访问 `/ui/shop/`、`/ui/admin/`、`/ui/` 生成，不是设计稿。

---

## 当前状态

| 模块 | 状态 | 验证方式 |
| --- | --- | --- |
| 数据库 DDL（40 张表） | ✅ 已建库 | 真实执行 `sql/*.sql`，40 表 + 22 个 CHECK 约束 |
| 领域核心层（金额/拆单/状态机/库存/佣金） | ✅ 完成 | 68 个单测，随机 2000 组金额分摊零误差 |
| 仓储抽象 + 内存实现 | ✅ 完成 | 端到端 + 并发测试 |
| MySQL 仓储实现（买家侧） | ✅ 完成 | 13 个集成测试 + 真实库压测 |
| FastAPI 入口 + OpenAPI 文档 | ✅ 完成 | `/docs` 可访问，14 个契约测试 |
| 下单服务（校验/拆单/预扣/落单/Outbox） | ✅ 完成 | HTTP 全链路 + 并发 |
| **库存转已售（支付后）** | ✅ 完成 | 流水 `ORDER_PAY` 与三态账平 |
| **商家后台（登录/商品/库存/订单/结算）** | ✅ 完成 | **17 个接口 + 21 个集成测试 + 64 项端到端断言** |
| 支付通道 | ⛔ 按要求不做 | 订单止于「待支付」，另留 mock 入口给商家端验证 |
| **收货地址（地址簿 + 下单快照）** | ✅ 完成 | 20 个测试；改/删地址簿后历史订单收件人不变 |
| **超时关单 + Outbox Worker** | ✅ 完成 | 22 个测试；并发双 Worker 各关一次、库存只释放一次 |
| **秒杀（Redis 预扣 + 限流 + 限购）** | ✅ 完成 | 31 个测试；500 并发 / 20 名额，恰好成交 20，零超卖 |
| **买家确认收货 + 售后期自动完成** | ✅ 完成 | 9 个内存测试 + 2 个并发用例；未发货/越权/已取消一律拒收 |
| **结算单自动生成（T+N 批次 + 跨期退款冲正）** | ✅ 完成 | 9 个真库测试；重跑三次金额不变，退款后账单归零 |
| **售后退款（申请→审核→退货→退款→库存回补）** | ✅ 完成 | 56 个测试；退款单唯一键防重退，库存回补只动 sold |
| **按件退货（多件单只退其中几件）** | ✅ 完成 | 前缀和分摊不留分差；退 1 件只补 1 件库存 |
| **商家审核超时自动同意** | ✅ 完成 | 退货退款/换货无条件超时同意；仅退款超 1000 元转人工，不自动出账 |
| **换货（旧件回仓 + 新件出库）** | ✅ 完成 | 同价才能换；全程零退款单，出库流水 `EXCHANGE_OUT` 独立可查 |
| **账单确认 + 财务打款（凭证回填）** | ✅ 完成 | 账单状态 CAS 0→1→2，重复打款被挡 |
| **售后运营台（买家 + 商家单页）** | ✅ 完成 | 零构建、原生 JS，覆盖下单→支付→发货→收货→售后→换货全链路 |
| **C 端商城（商品/购物车/结算/我的订单）** | ✅ 完成 | 16 个测试；购物车不存价格、失效商品不静默隐藏、结算清车尽力而为 |
| **平台运营后台（商家审核/类目/全局监控）** | ✅ 完成 | 21 个测试；商家 token 调平台接口 401、清退不可逆、冻结连带禁用账号 |
| **库存账目一致性（禁止支付后取消）** | ✅ 已修 | 5 个新增用例；把修复逐条回退，用例立刻变红 |
| **Outbox 租约回收（崩溃后可重投）** | ✅ 已修 | 实测 704 条卡死事件全部回收并投递，过期租约归零 |

**360 个自动化测试全绿**（75 领域 + 28 内存端到端 + 14 HTTP 契约 + 13 MySQL 集成 + 13 配置闸门 + 10 买家账号 + 21 商家接口 + 20 地址 + 27 超时/Outbox + 31 秒杀 + 25 履约/结算 + 66 售后/按件退/超时审核/换货 + 16 商城 + 21 平台）。

---

## 快速开始

```bash
cd ecommerce
pip install -r requirements.txt

python -m scripts.db_init        # 建库 + 40 表（幂等）
python -m scripts.seed           # 3 商家 + 9 类目 + 10 SPU / 16 SKU + 账号（幂等）

python -m uvicorn app.main:app --reload --port 8000
# 接口文档： http://127.0.0.1:8000/docs
```

没有 MySQL 时也能跑买家链路（内存仓储，数据不落库；**商家接口不可用**）：

```bash
APP_REPO=memory python -m uvicorn app.main:app --port 8001
```

### 一步看全流程

```bash
python -m scripts.demo          # 逛店 → 购物车 → 拆单 → 支付 → 履约 → 售后(退款/换货) → 平台后台 → 结算打款
python -m scripts.demo --skip-shop   # 跳过逛店，只跑交易与售后链路
```

只打真实 HTTP，每一步都打印接口返回。每次用新的 `X-Buyer-Id`，可以反复跑。
末尾的结算跑批会先跑一轮 `worker --after-sale-days 0`，把售后期"压缩成 0 天"
来模拟时间流逝——真实环境是等 T+N 自然到期。

### 验证

```bash
python -m unittest discover -s tests -t .        # 332 个测试
bash scripts/smoke.sh                            # 买家端到端（真实 HTTP）
python -m scripts.merchant_smoke                 # 商家端到端（65 项断言）
python -m scripts.after_sale_smoke               # 售后退款 + 按件退 + 超时同意 + 换货（93 项断言）
python -m scripts.payout --list                  # 待打款账单清单
python -m scripts.serve                          # 开发期服务（监督进程，重启不丢请求）
# 浏览器打开 http://127.0.0.1:8000/ui/           # 售后运营台（买家/商家两栏）
#           http://127.0.0.1:8000/ui/shop/       # C 端商城（商品/购物车/结算/订单/售后）
#           http://127.0.0.1:8000/ui/admin/      # 平台运营后台（admin / admin123）
python -m scripts.restart --wait                 # 改完代码优雅重启，等新实例就绪
python -m scripts.worker --once                 # Outbox 投递 + 超时关单 + 售后超时同意各跑一轮
python -m scripts.flash_preheat --demo           # 造演示秒杀活动并预热闸门
python -m scripts.flash_loadtest --activity 1 --sku 1 --buyers 500   # 秒杀并发压测
python -m scripts.worker --interval 5           # 常驻 Worker（Ctrl-C 优雅退出）
python -m scripts.reconcile                      # 库内对账（金额/库存/流水）
python -m scripts.loadtest --sku 1 --concurrency 200   # 并发压测
```

`merchant_smoke` 与 `smoke.sh` 可以重复运行，不会因为唯一键或幂等逻辑冲突而失败。

---

## 商家后台

### 登录账号（`scripts.seed` 首次创建时打印）

| 账号 | 密码 | 商户 | 说明 |
| --- | --- | --- | --- |
| `m001` | `m001123` | 101 自营旗舰店 | 平台自营，佣金 3% |
| `m002` | `m002123` | 102 陶瓷良品 | 佣金 5% |
| `m003` | `m003123` | 103 数码优选 | 佣金 8%，T+15 |
| `admin` | `admin123` | — | **平台运营账号**（`user_type=3`，见 `/ui/admin/`） |

密码用 `pbkdf2_sha256`（210000 次迭代，标准库 `hashlib`），种子重跑**不会**覆盖已改过的密码。

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/merchant/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"m001","password":"m001123"}' | python -c "import sys,json;print(json.load(sys.stdin)['data']['token'])")

curl -s http://127.0.0.1:8000/api/v1/merchant/products -H "Authorization: Bearer $TOKEN"
```

### 接口清单（23 个，全部走 `/api/v1/merchant`）

| 分组 | 方法 路径 | 说明 |
| --- | --- | --- |
| 认证 | `POST /auth/login` | 账号密码换 JWT（12 小时） |
| | `GET /auth/me` | 当前商户信息 |
| 商品 | `GET /products` | 分页 + 关键字 + 状态筛选，带 SKU 数与库存汇总 |
| | `POST /products` | 建 SPU + N 个 SKU（**单事务**，失败不留半个商品） |
| | `GET /products/{spu_id}` | 详情（含全部 SKU 三态库存） |
| | `PUT /products/{spu_id}` | 改标题/副标题/主图/详情/类目 |
| | `PATCH /products/{spu_id}/status` | 上下架（**级联 SKU 状态**） |
| | `PUT /skus/{sku_id}` | 改价/划线价/规格/图 |
| | `PATCH /skus/{sku_id}/status` | SKU 启用/停用 |
| 库存 | `GET /skus` | SKU 列表，`low_stock=true` 只看低于预警线的 |
| | `PUT /skus/{sku_id}/stock` | 设置总库存（**不能低于已占用**） |
| | `PUT /skus/{sku_id}/warning` | 设置预警线 |
| | `GET /skus/{sku_id}/stock-logs` | 库存流水（ADJUST / ORDER_LOCK / ORDER_PAY） |
| 订单 | `GET /orders` | 子单列表，状态名或数字筛选 + 时间范围 |
| | `GET /orders/{sub_order_no}` | 子单详情（明细 + **收件人快照** + 发货单 + 父单状态） |
| | `POST /orders/{sub_order_no}/confirm` | 接单 `PAID → MERCHANT_CONFIRMED` |
| | `POST /orders/{sub_order_no}/ship` | 发货 `PAID/MERCHANT_CONFIRMED → SHIPPED` |
| 结算 | `GET /settlement/summary` | 待结算/冻结（售后中）/已退款/已打款口径 |
| | `GET /settlement/bills` | 结算单列表 |
| | `POST /settlement/bills/{bill_no}/confirm` | 确认账单 `0 → 1`（确认后才能打款） |
| | `POST /settlement/bills/{bill_no}/reject` | 驳回账单 `0 → 3`（必须填理由） |
| 售后 | `GET /after-sales` | 售后工单列表（只含自己店，租户来自 token） |
| | `GET /after-sales/{no}` | 工单详情（跨租户 404） |
| | `POST /after-sales/{no}/approve` | 同意：仅退款当场退钱，退货退款等买家寄回 |
| | `POST /after-sales/{no}/reject` | 驳回（必填理由，子单回退到申请前状态） |
| | `POST /after-sales/{no}/confirm-return` | 确认收到退货 → 退款 + 库存回补；可拒收 |
| | `POST /after-sales/{no}/ship-exchange` | 换货：发出新件（扣新 SKU 库存，缺货 409 可重试） |

### 六条硬规则（不是建议，是代码强制的）

1. **`merchant_id` 只来自 token**，永不接受请求体或查询参数传入。允许客户端传租户 ID，后面所有 `WHERE` 都是摆设。
2. **越权返回 404 而不是 403**，不区分"不存在"和"不属于你"，否则等于提供存在性探测接口。
3. **登录失败统一提示**「账号或密码错误」，账号不存在与密码错误不能给出不同响应。
4. **每次请求校验证商户状态**，平台冻结商家后立刻失效，不等 token 过期（那期间还能继续操作）。
5. **上下架必须级联 SKU**。下单只校验 SKU 状态，SPU 下架而 SKU 仍启用 = 下架形同虚设（已用测试锁死这条）。
6. **库存调整是"设置总量"而不是"增量"，且必须 `total >= locked + sold`**。直接 `UPDATE total = n` 会把已锁定/已售的库存吃掉，账立刻不平。

---

## 买家账号（注册 / 登录）

C 端身份有两种来源，优先级明确：

| 来源 | 用途 | 生产环境 |
| --- | --- | --- |
| `Authorization: Bearer <token>`（`/shop/auth/login` 签发） | 正式通道，身份只取自 token 的 `sub` | ✅ 唯一可用 |
| `X-Buyer-Id: <int>` 请求头 | 本地演示、脚本、老页面兼容 | ❌ 必须 `ALLOW_HEADER_BUYER_ID=false`（配置闸门强制） |

| 方法 路径 | 说明 |
| --- | --- |
| `POST /api/v1/shop/auth/register` | 手机号 + 密码注册，成功直接返回 token |
| `POST /api/v1/shop/auth/login` | 手机号 + 密码登录；失败统一「手机号或密码错误」 |
| `GET /api/v1/shop/auth/me` | 当前买家 |

演示账号 `13800000001 / buyer2026!`（`scripts.seed` 创建，重跑不会覆盖已有密码）。

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/shop/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"13800000001","password":"buyer2026!"}' \
  | python -c "import json,sys;print(json.load(sys.stdin)['data']['token'])")
curl -s http://127.0.0.1:8000/api/v1/cart -H "Authorization: Bearer $TOKEN"
```

三条硬规则：

1. **token 与头同时出现时以 token 为准**，否则多带一个头就能顶掉登录身份。
2. **商家/平台 token 不能当买家凭证**（`ut` 必须为 1），跨角色一律 403。
3. **无效 token 不降级成匿名**：公开的活动列表接口允许不带身份，但带了就必须合法。

---

## 收货地址（地址簿 + 下单快照）

### 买家侧接口（4 个，身份见上一节）

| 方法 路径 | 说明 |
| --- | --- |
| `GET /api/v1/addresses` | 我的地址列表，默认地址排最前 |
| `POST /api/v1/addresses` | 新增地址；**第一条自动设为默认**，设默认时其余自动降级 |
| `PUT /api/v1/addresses/{id}` | 整条覆盖；`is_default` 三态：不传=保持原值，true/false=显式设置 |
| `DELETE /api/v1/addresses/{id}` | 软删（`deleted=1`），第二次删返回 404 |

### 下单必须带地址（二选一）

```jsonc
// 用地址簿（推荐）
{"items":[{"sku_id":1,"qty":1}], "address_id": 14}

// 或者一次性临时地址（前端不落地址簿的场景）
{"items":[{"sku_id":1,"qty":1}],
 "address":{"receiver_name":"张三","phone":"13800138000",
            "province":"广东省","city":"深圳市","district":"南山区","detail":"科技园路 1 号"}}
```

两者都不给 → `40001 请选择收货地址`；`address_id` 属于别人 → `404`（不暴露存在性）。

### 为什么是快照表而不是外键

订单读的是 `order_receiver`（下单瞬间冻结），**永不 join 地址簿**：

```sql
buyer_address     -- 可改可删的地址簿
order_receiver    -- 父单级快照，UNIQUE(parent_order_no)，与地址簿彻底解耦
```

如果做成"订单存 address_id、展示时 join"，用户改一次地址簿，他三个月前的订单收件人也会跟着变——退货寄错人、财务对不上账。测试 `test_order_uses_snapshot_not_address_book` 就是锁这条：下单后改库、再删地址，订单里的收件人一个字都不能变。

省市区存文本不存行政编码：编码会变（撤县设区），历史订单要能原样打单。

### 支付缺口的处理

项目按要求不接支付通道，但商家端的接单/发货必须有"已支付"这个前置状态，否则商家后台是死路。所以留了一个显式 mock：

```bash
curl -X POST http://127.0.0.1:8000/api/v1/orders/{order_no}/pay-mock \
  -H "X-Buyer-Id: 1001"
```

- 走的是**和真实回调同一条路径**（CAS + 级联子单 + 库存 locked→sold + outbox），不是后门 SQL
- 开关 `ALLOW_MOCK_PAY`，生产必须 `false`
- 以后接真渠道，只需把验签后的回调喂给同一套逻辑，**商家端代码一行不用改**

---

## 超时关单 + Outbox Worker

```bash
python -m scripts.worker --once                  # 各跑一轮就退出（CI / 手动补跑）
python -m scripts.worker --interval 5            # 常驻，5 秒一轮，Ctrl-C 优雅退出
python -m scripts.worker --once --dry-run        # 只统计不执行
python -m scripts.worker --once --sink log       # 不推 Redis，只打日志
```

### 为什么必须有超时关单

下单即锁库存，支付是异步的。没有超时关单，一个"下完单再也没回来"的用户会把他锁的库存**永久占住**，热销 SKU 被幽灵订单拖死。这是库存正确性问题，不是体验问题。

扫描条件只有一条：`status=PENDING_PAY AND expire_at <= now`，走 `idx_status_expire`。

### 这里踩到过一个真坑：已支付订单会被误关

`PAID → CANCELLED` 在状态机里是**合法流转**（用户付款后要退款也走这条路）。所以"已支付"这个状态本身**挡不住**取消动作。如果扫描器拿着"3 秒前还是待支付"的旧快照去关单，中间用户付款成功，订单就会被关掉并释放已售库存。

修法不是改流转规则，而是让取消带前提条件：

```python
cancel_order(repo, order_no=no, expect_status=int(ParentStatus.PENDING_PAY))
# 实际状态已经不是待支付 → 抛 Conflict → 扫描器跳过，不算错误
```

测试 `test_stale_scan_result_is_skipped_by_cas` / `test_timeout_cancel_requires_still_pending` 锁死这条。

### Outbox 投递语义：至少一次

```
认领 claim（status 0/2 → 3，租约 60s）→ 投递 → 标记已投（status=1）
```

- 多实例靠 `SELECT ... FOR UPDATE SKIP LOCKED` 互斥，同一事件只会被一个 Worker 认领
- 进程在"投递后、标记前"崩溃 → 租约到期后重新认领 → **再投一次**（所以消费端必须幂等）
- 失败指数退避 1s→2s→…→600s；超过 `--max-retry` 进死信（`next_retry_at` 推到十年后）
- 消费幂等用 `consumed_message(message_id, consumer)` 主键，`message_id = outbox:{id}`

**投递状态必须按事件 id 记，不能按 aggregate_id**：同一订单会产生 `order.created` / `order.paid` / `order.cancelled` 多条事件，按聚合根标记会把整组一起标成已投递——静默漏投，且事后很难发现。这是原实现的一个真 bug，已修并被测试锁住。

### 实测（真实运行输出）

```text
[16:35:18] outbox 认领 6 投递 6 重试 0 死信 0 重复 0 | 超时扫描 1 关闭 1 跳过 0
④ 订单状态: CANCELLED        关单后库存 locked = 2 avail = 48（原 locked=5）
   子单状态: [70]（跟着父单一起取消，商家后台不留幽灵单）

# 两个 Worker 同时扫同一批 3 笔超时订单
worker A: 超时扫描 3 关闭 2 跳过 1
worker B: 超时扫描 1 关闭 1 跳过 0
→ 合计关闭 3 笔（每笔恰好一次），ORDER_CANCEL 流水每单恰好 1 条，sku1 三态 (50, 2, 0) 账平
```

---

## 秒杀（Redis 预扣 + 令牌桶 + 限购台账）

```bash
python -m scripts.flash_preheat --demo                 # 造演示活动 + 预热闸门
python -m scripts.flash_loadtest --activity 1 --sku 1 --buyers 500 --concurrency 100
python -m scripts.flash_preheat --activity 1 --show    # 看闸门与库里的数字是否一致
python -m scripts.flash_preheat --activity 1 --rebuild # 对账：从台账重算 consumed 再预热
```

### 接口（4 个）

| 方法 路径 | 说明 |
| --- | --- |
| `GET /api/v1/flash-sales` | 进行中 + 待开始的活动列表 |
| `GET /api/v1/flash-sales/{id}` | 活动详情（含每个 SKU 的剩余名额、我的已购/可购） |
| `GET /api/v1/flash-sales/{id}/skus/{sku_id}/remaining` | 剩余量轮询，**只读 Redis 一个 GET** |
| `POST /api/v1/flash-sales/{id}/orders` | 抢购，`client_token` 必填（幂等键） |

下单接口**不接收价格**：价格只能来自活动配置。接口一旦能传价，等于把"999 元写成 999 分"的开关交给客户端。

### 分工：Redis 是闸门，数据库是账本

```
请求 → 令牌桶(限速) → Redis 原子预扣 → MySQL 活动名额条件更新 → 个人限购条件更新
                    → create_order(拆单/分摊/库存条件更新/outbox) → 失败则逐级补偿
```

- 数据库那条 `UPDATE ... WHERE total-locked-sold >= qty` 已经保证**不超卖**。
  它保证不了的是**不被打死**：1000 件库存、10 万 QPS 全部打到同一行行锁上，
  连接池先耗尽，然后所有人一起失败。Redis 这一层负责在进库之前挡掉 99.99%。
- 所以 Redis **多放进来的人，会被数据库条件更新挡回去**。代价最多是"多几个人白跑一趟"，
  永远不多卖一件。也正因为如此，Redis 丢数据 / 重启 / 重建**都是安全的**。

### 三个必须做对的地方

1. **回补只能在 key 存在时 `INCRBY`**。key 不存在时 `INCRBY` 会凭空创建一个正数计数，
   等于把已售罄的活动重新开闸。这种 bug 只在"活动结束后有人取消订单"时才暴露。
   Lua 里先 `EXISTS` 再 `INCRBY`，并额外用 `cap` 封顶，防止重复回补把剩余量顶破配额。
2. **幂等检查必须放在扣名额之前**。否则客户端超时重试一次，用户自己的限购额度就被吃掉一份——
   表现是"我明明只买了一单，系统说我买满了"。
3. **时间驱动状态，不用定时任务改 status**。禁止买的条件由 `now` 与 `start_at/end_at` 实时判定；
   靠定时任务把 `待开始` 改成 `进行中`，任务挂一次活动就永远不开始（或永远不结束）。

### 补偿：失败要退三样东西

活动名额（`flash_sale_sku.consumed`）、个人额度（`flash_sale_quota`）、Redis 名额。
少退一样，结果就是"活动显示还剩 5 件，但永远抢不到"——静默少卖，比超卖更难发现。
测试 `test_compensation_when_stock_runs_out` 锁的就是这条：活动有 5 个名额、真实库存只有 1 件，
下单必然失败，之后三样必须全部回到原值。

若回退本身也失败（进程崩溃/DNS 抖动），由 `--rebuild` 从限购台账重算 `consumed`，
再重新灌 Redis。顺序不能反：先修库，再刷缓存，否则等于把错的数又缓存一遍。

### 实测（真实运行输出）

```text
# 500 个并发买家抢 20 个名额（100 线程）
耗时 1.79s，QPS 279  P50 322ms  P95 345ms  Max 416ms
成功 20  失败 480  失败码 {'40009': 480}        # 40009 = 秒杀名额已抢完
活动名额：consumed 0 → 20（+20）  剩余 0
限购台账合计 20（应等于 consumed 20）
库存三态：total=50 locked 0 → 20（+20） sold +0  可售=30
Redis 闸门剩余 0  库剩余 0
✓ 全部校验通过：不超卖、不漏卖、台账与闸门一致

# 20 笔秒杀待支付订单超时后，名额自动回到池子
[16:48:12] 超时扫描 20 关闭 20 跳过 0（含秒杀名额回补）
sku=1 quota=20 consumed=0 库剩余=20 闸门剩余=20
```

限购与幂等的现场验证（限购 2 件）：

```text
第1单 201 第2单 201
第3单 409 40903 超过限购：每人限 2 件，已占用 2 件，本次 1 件
买3件 409 40903 超过限购：每人限 2 件，已占用 0 件，本次 3 件
幂等重放 200 命中=True 同单号=True 剩余未变=True
取消后剩余（闸门/库）→ 名额同步 +1，可以重新购买
```

---

## 履约后半程 + 结算跑批

前面几块都在解决"钱进来之前"的问题。这一块解决"钱怎么出去"：
**买家确认收货 → 售后期届满自动完成 → T+N 出结算单 → 跨期退款只做冲正**。

### 接口（1 个新增）

| 方法 路径 | 说明 |
| --- | --- |
| `POST /api/v1/orders/{order_no}/receive` | 买家确认收货。对"已发货(40)"的子单逐条 CAS 到"已收货(50)"；父单状态由子单聚合。**幂等**：重复请求不报错，返回 `idempotent=true` + `already_received` |

```jsonc
// 首次
{"order_no":"PO20261212022702","received_sub_orders":["PO20261212022702-1"],
 "already_received":[],"parent_status":40,"idempotent":false}
// 再点一次
{"order_no":"PO20261212022702","received_sub_orders":[],
 "already_received":["PO20261212022702-1"],"parent_status":null,"idempotent":true}
```

### 为什么"确认收货"和"完成"必须分成两步

- 确认收货是**买家行为**，子单粒度（不同商家各自发货，各自确认）。
- 完成是**时间行为**：售后期（默认 7 天）内还能发起退款。提前置成已完成 = 砍掉退款窗口，
  售后工单会全线打到人工。
- 结算只认 `COMPLETED(60)` + `completed_at`，所以"完成"这一步直接决定商家什么时候拿到钱。

Worker 每轮顺带扫一次售后期（`--after-sale-days 7`，设 0 仅用于演示/测试）：

```bash
$ python -m scripts.worker --once --sink log
[17:01:50] outbox 认领 9 投递 9 重试 0 死信 0 重复 0 | 超时扫描 0 关闭 0 跳过 0（含秒杀名额回补） | 售后期完成 1/1（0 天）
```

### 结算跑的是一条批处理，不是常驻任务

```bash
$ python -m scripts.settle --dry-run --merchant 101 --period 2026-12-12:2026-12-12
结算预览（不写库）：1 张账单，合计应结 ¥94.05，金额校验 通过
  (待生成)SB20261212101  自营旗舰店(#101)  2026-12-12~2026-12-12  单 1 冲正 0  GMV ¥99.00  佣金 ¥4.95  退款 ¥0.00  应结 ¥94.05

$ python -m scripts.settle --merchant 101 --period 2026-12-12:2026-12-12
结算完成：生成 1 张，跳过 0 张（已确认/已打款），合计应结 ¥94.05
  SB20261212101  自营旗舰店(#101)  2026-12-12~2026-12-12  单 1 冲正 0  GMV ¥99.00  佣金 ¥4.95  退款 ¥0.00  应结 ¥94.05

$ python -m scripts.settle --merchant 101 --period 2026-12-12:2026-12-12   # 重跑
结算完成：生成 0 张，跳过 0 张（已确认/已打款），合计应结 ¥0.00
```

商家侧立刻能查到（`GET /merchant/settlement/bills`）：

```json
{"bill_no":"SB20261212101","gmv":9900,"commission":495,"refund_amount":0,
 "settle_amount":9405,"status":0,"status_name":"待确认"}
```

### 四条金额纪律

1. **佣金不重算**：`sub_order.commission_amount` 是下单快照，结算只搬运。重算会让历史订单金额随费率漂移。
2. **账单合计只由明细求和**：`SUM(settlement_detail)` 写回账单，不用 Python 累加 —— 否则迟早出现"总额与明细差 1 分"。
3. **恒等式 `settle = gmv - commission - refund - fee` 在明细和账单两层都成立**：
   - 正常单 `type1`：`gmv=实付, commission=佣金, refund=0, settle=应收`
   - 冲正单 `type2`：`gmv=0, commission=0, refund=应收, settle=-应收`
   于是"成交 - 佣金 - 退款"恰好等于应结，`refund_amount` 还顺带保留了"本期退了多少钱"。
4. **已打款账单不接受新明细**：改已打款的账等于篡改历史凭证，只报 `locked` 并等下一期。

### 幂等靠两道唯一键，不靠"跑一次就好"

| 唯一键 | 挡住的东西 |
| --- | --- |
| `uk_merchant_period(merchant_id, period_start, period_end)` | 同一商家同一周期出现两张账单 |
| `uk_bill_order(bill_no, sub_order_no, item_type)` | 同一子单重复入账 / 重复冲正 |

外加 `SELECT ... FOR UPDATE` 锁账单行，两个批次并发跑也只会有一张账单。
所以批次可以放心重跑（补数、修数据、双跑都不会多算钱）——用例里连跑三次金额一分不差。

---

## 售后退款（申请 → 审核 → 退货 → 退款 → 库存回补）

钱进来到出账这段已经闭环了，但"买家要退钱"这条最常走的路还没通。这一块补上。

### 接口（买家 5 个 + 商家 5 个）

| 侧 | 方法 路径 | 说明 |
| --- | --- | --- |
| 买家 | `POST /api/v1/after-sales` | 发起售后（`type=1` 仅退款 / `type=2` 退货退款；不传 `amount`/`items` = 全额退；传 `items` = 按件退） |
| | `GET /api/v1/after-sales` | 我的工单列表（可按状态筛） |
| | `GET /api/v1/after-sales/{no}` | 工单详情（越权一律 404） |
| | `POST /api/v1/after-sales/{no}/return` | 填写退货物流（同意退货后才需要） |
| | `POST /api/v1/after-sales/{no}/cancel` | 撤销申请（钱动之前才能撤） |
| 商家 | `GET /merchant/after-sales` | 本店工单列表 |
| | `GET /merchant/after-sales/{no}` | 工单详情 |
| | `POST /merchant/after-sales/{no}/approve` | 同意 |
| | `POST /merchant/after-sales/{no}/reject` | 驳回（必填理由） |
| | `POST /merchant/after-sales/{no}/confirm-return` | 确认收到退货（或拒收） |

```jsonc
// GET /api/v1/after-sales/AS20261212002801 （真实返回）
{"after_sale_no":"AS20261212002801","sub_order_no":"PO20261212039101-1",
 "merchant_id":101,"type":2,"type_name":"RETURN_GOODS",
 "apply_amount":5000,"refund_amount":5000,
 "status":50,"status_name":"FINISHED",
 "reason_code":"质量问题","reason_text":"面料有破损",
 "return_company":"顺丰","return_no":"SFRETURN123",
 "refund_no":"RF20261212002101",
 "audit_source":1,"auto_audited":false,"cancellable":false}
```

### 工单状态机

```
10 待审核 ──同意(仅退款)──────────────────► 40 退款中 ──► 50 已完成
   │  │                                            ▲
   │  └──同意(退货退款)──► 20 待买家退货 ──寄回──► 30 待商家收货
   │                                                      │
   └──驳回──► 60 已拒绝                                   └──拒收──► 60 已拒绝
   撤销 ──► 70 已撤销
```

`10/20/30` 可撤销；进了 `40` 就不能撤了（钱已经在动，撤回等于骗退款）。

### 商家不审核怎么办：超时分级，不是一刀切自动同意

工单停在 `10 待商家审核`，买家的钱就一分拿不到。商家不登录、客服没人看、店铺倒闭
——这三种在真实平台上都是常态，靠人工催催不动。所以由 Worker 兜底（`--audit-hours`，默认 48 小时）。

但"超时就自动同意"里藏着资金风险，所以分级：

| 类型 | 超时后 | 理由 |
| --- | --- | --- |
| 退货退款 `type=2` | **无条件自动同意** → 待买家退货 | 同意**不动钱**，后面还卡着"商家确认收货"这道人工闸。同意错了最多多收一个包裹 |
| 仅退款 `type=1`（≤1000 元） | 自动同意并**真的执行退款** | 小额、无货可退，卡着没有任何意义 |
| 仅退款 `type=1`（>1000 元） | **转人工**，不自动出账 | 大额且不可逆，不能交给定时任务 |

两条实现约束：

- 自动同意**直接复用 `audit_after_sale`**（只多传 `audit_source=2`），不另写一套 UPDATE。
  否则自动同意的工单会缺退款单、缺库存回补、缺 outbox，事后查不出来。
- 归属写进数据：`after_sale.audit_source`（1 商家人工 / 2 系统自动）+ `after_sale.auto_approved`
  事件。商家来问"这单我没审过怎么就退了"，不用翻日志。

### 换货：旧件回仓 + 新件出库，钱一分不动

换货不复用"退货退款再下一单"：那条路会先把钱退给买家、再要求他重新付款，
中间任何一步失败就变成"货退了、钱到手了、新货没买到"。换货是**一次履约**，
旧件回仓和新件出库必须挂在同一张工单上，否则两边都对不上账。

复用 `after_sale` 表（`type=3`）而不是新建表：流程骨架完全一样
（申请→审核→寄回→收货→终结），只是终结那一步不同——退款落 `refund`，
换货扣新 SKU 库存。新建表就要把审核/驳回/撤销/超时全抄一遍。

```
10 待审核 ──同意──► 20 待买家退货 ──寄回──► 30 待商家收货
                                              │
                              确认收到旧件 ──► 45 待商家发新件 ──发出──► 50 完成
                              （旧件回仓 sold-1）        （新件出库 sold+1）
```

三个关键点：

1. **旧件回仓在"确认收货"这一步做，不是等到发新件**。中间可能隔几天等新货，
   这几天库存少这几件是**对的**——货确实在商家手上而不是货架上。
2. **新件出库走独立流水 `EXCHANGE_OUT`**（`delta_sold` 为正）。和退款回补
   `AFTER_SALE_RETURN`（为负）混在同一个 `biz_type` 里，对账时分不清"退回"还是"发出"。
   出库同样带 `total - locked - sold >= qty` 条件，换货不能成为绕过库存校验的后门。
3. **必须同价**。价差意味着要动钱（补差价/退差价），而本项目没有支付通道，
   凭空记"应收差价"就是造第二套账。有价差就走退货退款 + 重新下单。

`_execute_refund` 里有一道显式防御：遇到 `type=3` 直接报错。真走到那一步说明
调用方搞错了路径，退了钱又发了新货等于白送一件——这种错误宁可 5xx 也不能静默放过。

### 五个必须写对的地方

**1. 申请就把子单推到 `REFUNDING(80)`，不是等商家审核。**
否则这段窗口里买家能确认收货、Worker 能把子单转已完成、结算批次会把这笔正在退的钱
算进商家账单。事后再冲正要多绕一大圈，而且中间商家可能已经把账单确认了。

**2. 驳回/撤销必须把子单退回申请前的状态。**
`REFUNDING` 是死胡同：不回退，这笔订单既不能再收货也不能完成，永远卡在那儿。
所以 `after_sale.sub_status_before` 存了申请前状态，关闭工单时连同子单一并回退。

**3. 一个子单只能有一个进行中的工单。**
MySQL 没有部分唯一索引，用 `active_key` 做占位：
进行中 `active_key='ACTIVE'`，关闭后改成 `CLOSED#<工单号>`，唯一键 `uk_sub_active` 随即放行下一次申请。
**这个改写必须和"关闭工单"在同一条 UPDATE 里**，单独再发一条的话，中间挂掉
就会出现"工单已关闭但占位没释放"，买家永远申请不了第二次。

**4. 退款金额按「实付 - 已退」校验，不是按商品金额。**
部分退款场景（先退 30 再退 80）只有累计口径能挡住超额退款；退多了要不回来。

**5. 库存回补看货在哪：**

| 场景 | 回补 | 原因 |
| --- | --- | --- |
| 退货退款（type=2） | ✅ | 货退回仓库 |
| 仅退款 + 未发货（20/30） | ✅ | 货没出去 |
| 仅退款 + 已发货/已签收 | ❌ | 货在买家手上，回补 = 虚增库存，下次真卖掉就超卖 |

回补只减 `sold`，**不动 `total`**。`total` 是"这个 SKU 一共进了多少货"，
退货不是进货；两个字段同时动等于可售量一次加两份，下一次真实下单必然超卖
（内存实现在这一条上原来写错了，本轮顺手修掉：`StockState.release_sold` 不再加 `total`）。

### 按件退货：多件订单只退其中一件

只按金额退有个致命缺陷：工单记得"退 89 元"，却记不住"退的是哪个 SKU、退了几件"。
后果是**库存按整单件数回补**——退 1 件补 3 件，凭空多出 2 件，下次真卖出去就是超卖。
所以加了 `after_sale_item` 明细表（行键 `sku_id`，购物车有 `uk_buyer_sku` 保证一单内唯一）。

```bash
# 买 3 件，只退 1 件（金额由系统算，不要自己填）
curl -X POST $B/after-sales -H "X-Buyer-Id: 810001" -H "Content-Type: application/json" \
  -d '{"sub_order_no":"PO...-1","type":2,"items":[{"sku_id":990754,"qty":1}]}'
# → apply_amount=5000（全额 15000 的 1/3），item_qty=1，明细带 refund_amount/restock_qty
```

**金额怎么摊（最容易写错的地方）**：不能"行金额 ÷ 件数 × 件数"，100 元买 3 件会留下
±1 分尾巴。用前缀和：`T(n) = line_amount * n // line_qty`，本次退 = `T(已退+n) - T(已退)`。
性质 `T(0)=0`、`T(件数)=行金额`、单调不减 —— 保证"无论分几次退、每次退几件，
累计恰好等于行金额"，退完不多不少一分钱。100 元 3 件退三次数：3333 + 3333 + 3334 = 10000。

**件数占用**：`item_occupied_qty` 只统计**未关闭**的工单（不含 60 驳回 / 70 撤销），
否则驳回一次就永久吃掉一件的额度。部分退款后子单是 `PARTIAL_REFUNDED(100)`，
还能继续退剩下的件数。

**回补件数在申请时定死**（存 `restock_qty`），执行阶段不再重算：
判两次就可能判出两个结果，而库存已经动了。

**判断"货有没有出库"看发货时间，不看状态**：`PARTIAL_REFUNDED` 既可能是"没发货退了部分钱"
也可能是"发过货退了一件"。只看状态会把未发货的单判成货已出库，剩下的件数再也不补库存；
反过来会把已发货的单判成未发货，凭空造库存。所以 `should_restore_stock` 和
`check_type_allowed` 都接受 `shipped_at`，有发货时间就以它为准。

按金额退（不传 `items`）时，**只有退满全额才整单回补**：部分金额退不知道退了哪几件，
整单补进去等于造库存。

对账新增两条校验：`after_sale_item` 金额之和必须等于工单 `refund_amount`；
部分退款子单的 `sold` 期望值要减掉已回补件数（否则每次按件退都被误判成"已售数不符"）。

```bash
$ python -m scripts.after_sale_smoke
== 10. 按件退货：买 3 件只退 1 件 ==
  ✓ 退 1 件金额 = 全额 1/3（5000）
  ✓ 退件数超过下单件数 → 400
  ✓ 库存只补 1 件（不是整单 3 件）
  ✓ 明细记录回补 1 件、行快照（3 件 / 全额）
  ✓ 子单 = PARTIAL_REFUNDED(100)，已退金额只记 1 件的钱
  ✓ 部分退款后还能退剩下的 2 件（金额 = 总额 - 已退）
  ✓ 按件退款后对账仍然通过
```

### 退款幂等：靠 `uk_after_sale`，不靠"点一次就好"

`refund` 表上 `UNIQUE KEY uk_after_sale(after_sale_no)` —— 一个工单只能有一张退款单。
重复执行退款在 DB 层撞唯一键，服务层返回 `duplicate=true` 视为成功（而不是报错）。
连"商家点两次确认收货"这种手抖都不会退两笔钱。

```bash
$ python -m scripts.after_sale_smoke
== 7. 退款落库 + 库存回补 ==
  ✓ 退款单落库且状态=成功
  ✓ 子单状态=REFUNDED(90)
  ✓ 库存流水记了退款回补 -1
  ✓ 申请/退款事件都落 outbox
  ✓ 已售量回到退款前（货回仓）
  ✓ 库存总量未被凭空放大
  ✓ 已完成工单不能再走退货流程
```

### 部分退款的结算冲正要按比例

原来冲正一律抵 `merchant_receivable`（全额）。部分退款时这么抵是错的：

> 买家退 ¥100，佣金 5%。这 ¥100 里 ¥5 的佣金额度是**平台让利**，
> 从商家账上扣 ¥95 才对；抵 ¥95 以外还抵佣金部分，等于让商家替平台承担佣金。

现在的口径：`商家承担 = 退款额 - round(退款额 × 佣金率)`。
全额退款时结果恰好等于下单快照的 `merchant_receivable`，两种算法自洽。

```bash
# 退 ¥30（实付 ¥100、佣金 5%）
冲正明细：refund_amount = 2850, settle_amount = -2850     # 不是 9500
```

---

## 账单确认 → 财务打款

出账之后还有两步才真正把钱给到商家：

```bash
# 1) 商家确认金额（确认后不能再改，也不能驳回）
POST /api/v1/merchant/settlement/bills/SB20261212101/confirm   → status 0 → 1

# 2) 财务批量打款并回填凭证（脚本，不是商家接口）
python -m scripts.payout --list                                  # 待打款清单
python -m scripts.payout --all --voucher-batch T20261212 --dry-run
python -m scripts.payout --bill SB20261212101 --voucher T20261212001
```

为什么打款是脚本：打款是**平台对商家**的动作。让商家自己点"已打款"，
等于让收款方确认自己收了钱。所以商家只能确认金额，打款只由财务批量执行。

为什么必须回填凭证号：`settlement_bill.paid_voucher` 是这笔钱唯一的线下凭据。
打了款没凭证，商家说没收到时财务没有任何东西可查——这类纠纷最后都变成"再打一次"。

状态只能 `0 → 1 → 2`（或 `0 → 3`），全部走 CAS：重复打款不会覆盖凭证，
已打款的账单也不会被驳回。

### 一个副作用值得提前说清

本期账单一旦确认/打款，**本期后续完成的订单就不再进入这张账单**（改已打款的账等于造假）。
它们不会丢：`unbilled_completed_subs` 的条件是 `DATE(completed_at) <= 期末` 且无 `type1` 明细，
所以下一期批次会把它们补上。实测：

```bash
$ python -m scripts.settle --dry-run --merchant 101 --period 2026-12-13:2026-12-13
结算预览：1 张账单，合计应结 ¥490.20
  (待生成)SB20261213101  单 2  GMV ¥516.00  佣金 ¥25.80  应结 ¥490.20
```

---

## 实测结果（真实运行输出，非推断）

### 商家端全链路（`scripts/merchant_smoke`，64 项断言全通过）

```
登录 m001 → 建商品（2 SKU，草稿）→ 上架（SKU 自动启用）
买家下单 2 件 → mock 支付 → 商家列表筛出 PAID
接单 → 发货（SF 运单）→ 子单 SHIPPED，父单聚合 SHIPPED
库存：sold=2, locked=0, total=10（支付不动 total）
调库存到 20 → 增量 +10，流水累计 delta_total == 20，账平
m002 读/改 m001 的商品、SKU、库存 → 全部 404
```

库内核对（真实 SQL 查出来的）：

```
子单 PO20261212000001-1  应付 25800  佣金 1290  应收 24510  状态 40
父单 status=40           发货单 SF/SF0001 包裹 1  操作人 1001
审计日志 5 条：CREATE_PRODUCT / CHANGE_PRODUCT_STATUS / CONFIRM_ORDER / SHIP_ORDER / ADJUST_STOCK
库存流水：ADJUST(+10) → ORDER_LOCK(+2) → ORDER_PAY(-2/+2) → ADJUST(+10)
```

### 下单闭环

```
下单：sku1×2 + sku3×1，平台券 500，店铺券(102) 300
  商品 23700  优惠 800  应付 22900
  子单 -1 商家101：商品 19800 优惠 423 应付 19377 佣金 969 商家应收 18408
  子单 -2 商家102：商品  3900 优惠 377 应付  3523 佣金 176 商家应收 3347
  校验：423 + 377 = 800 ✓   Σ子单应付 = 22900 ✓   行金额 = 单价×数量 - 分摊 ✓
```

### 并发压测（真实 MySQL）

| 场景 | 并发 | 结果 | 结论 |
| --- | --- | --- | --- |
| 2 件库存 | 100 请求 | 成功 **2**，失败 98（40009） | 零超卖 |
| 50 件库存 | 200 请求 | 成功 **50**，失败 150 | 零超卖 |
| 200 件、每次买 3 件 | 150 请求 | 成功 **66**（=200÷3），锁定 198，余 2 | 数量级也精确 |

压测后全库对账：父子金额、行级分摊、商家应收、`total >= locked + sold`、流水累计 == 三态 —— **全部通过**。

### 错误处理

| 场景 | 返回 |
| --- | --- |
| 同 `client_token` 重放 | HTTP 200，返回同一订单，`idempotent_hit=true`，**库存不重复扣** |
| 库存不足 | 400 / `40009`，已锁库存全部回滚 |
| 重复取消 / 重复接单 / 重复发货 | HTTP 409 / `40901`（不是 500） |
| 越权查他人订单或商品 | HTTP 404（不暴露存在性） |
| 无 token / 伪造 token / 过期 token | HTTP 401 / `40101` |
| 账号密码错误 | HTTP 403，文案与"账号不存在"完全一致 |
| 商家自行设置审核状态 | HTTP 400 |
| 商品下架后下单 | HTTP 409（SKU 已随之停用） |
| 无买家身份（无 token 且无 `X-Buyer-Id`） | HTTP 401 / `40101` |
| `qty=0` | HTTP 400 / `40001` |

---

## 目录结构

```
ecommerce/
├── app/
│   ├── domain/              # ★ 零依赖领域层（不 import 任何框架）
│   │   ├── money.py         # 金额：分、ROUND_HALF_UP、最大余额法分摊
│   │   ├── split.py         # 拆单 + 店铺券/平台券分摊 + 佣金快照
│   │   ├── state_machine.py # 父单/子单/支付单三套状态机 + 聚合
│   │   ├── inventory.py     # 库存三态 + 不变量
│   │   ├── commission.py    # 佣金率优先级、应收
│   │   ├── flash_sale.py    # 秒杀规则：时间窗、价格守卫、限购计算
│   │   └── after_sale.py    # 售后规则：可申请状态、金额上限、库存回补口径
│   ├── repository/
│   │   ├── base.py              # Protocol 契约（服务层只依赖它）
│   │   ├── memory.py            # 内存实现（测试/演示，仅买家链路）
│   │   ├── mysql.py             # MySQL 实现：买家侧（下单/库存）
│   │   ├── merchant_mysql.py    # MySQL 实现：商家侧（多租户查询/发货/结算）
│   │   ├── shop_mysql.py        # MySQL 实现：C 端（商品浏览/购物车/我的订单）
│   │   ├── platform_mysql.py    # MySQL 实现：平台侧（跨租户/审核/类目/看板）
│   │   └── flash_repo.py        # 秒杀仓储：名额条件更新 / 限购台账 / 对账（含内存实现）
│   ├── services/
│   │   ├── order_service.py     # 下单/取消/模拟支付（事务边界、补偿回滚）
│   │   ├── merchant_service.py  # 商家业务规则（越权、级联、上下架、发货）
│   │   ├── shop_service.py      # 商城编排（购物车规则、结算预览、清车）
│   │   ├── platform_service.py  # 平台规则（商家状态机、审核留痕、费率边界）
│   │   ├── address_service.py   # 地址簿 + 下单快照
│   │   ├── outbox_service.py    # Outbox 投递（认领/退避/死信）
│   │   ├── timeout_service.py   # 超时关单扫描
│   │   ├── lifecycle_service.py # 确认收货 / 售后期届满自动完成
│   │   ├── settlement_service.py # 结算单生成（T+N 批次 + 跨期退款冲正）
│   │   ├── after_sale_service.py # 售后退款编排（申请/审核/退货/退款/补偿）
│   │   └── flash_sale_service.py # 秒杀编排（闸门→名额→下单→补偿）
│   ├── api/
│   │   ├── routes.py            # 买家/公共接口
│   │   ├── flash_routes.py      # 秒杀接口（下单 / 详情 / 剩余量轮询）
│   │   ├── shop_routes.py       # C 端商城接口（商品/购物车/结算/我的订单）
│   │   ├── platform_routes.py   # 平台运营后台接口（JWT + user_type=3）
│   │   ├── merchant_routes.py   # 商家后台接口（JWT 鉴权）
│   │   ├── schemas.py           # 买家请求/响应模型
│   │   ├── shop_schemas.py      # 商城请求模型
│   │   ├── platform_schemas.py  # 平台请求模型
│   │   ├── merchant_schemas.py  # 商家请求模型
│   │   └── response.py          # 统一 {code,msg,data,request_id}
│   ├── core/                    # 配置、业务异常、密码哈希与 JWT
│   │   └── flash_gate.py        # 秒杀闸门：Lua 原子预扣/回补 + 令牌桶（含内存实现）
│   ├── main.py                  # FastAPI 入口（异常映射、双仓储注入）
│   └── standalone.py            # 零依赖 HTTP 服务（应急/演示用）
├── sql/
│   ├── 001_schema.sql           # 32 张表（订单/商品/库存/结算/审计）
│   ├── 002_merchant_ops.sql     # 发货单 + 审计索引
│   ├── 003_order_receiver.sql   # 地址簿 + 订单收件人快照
│   ├── 004_flash_sale.sql       # 秒杀活动 / 活动商品 / 限购台账 / 成交归属
│   ├── 005_after_sale.sql       # 售后工单 + 退款单（占位唯一键防重复申请）
│   ├── 006_after_sale_item.sql  # 按件退货明细（行金额前缀和分摊）
│   ├── 007_after_sale_audit.sql # 审核来源 + 超时扫描索引
│   ├── 008_exchange.sql         # 换货字段 + 放开 type 约束到 3
│   └── 009_platform.sql         # 平台审核字段 + status 增加 4=审核驳回
├── scripts/
│   ├── db_init.py               # 执行 sql/*.sql（幂等，支持 --drop/--check）
│   ├── seed.py                  # 种子数据 + 商家后台账号（幂等）
│   ├── smoke.sh                 # 买家端到端冒烟
│   ├── merchant_smoke.py        # 商家端到端冒烟（65 项断言，含收货/结算）
│   ├── after_sale_smoke.py      # 售后全链路 + 按件退 + 超时同意 + 换货（93 项断言）
│   ├── payout.py                # 结算打款（财务批处理，回填凭证）
│   ├── reconcile.py             # 库内对账
│   ├── loadtest.py              # 下单并发压测（不超卖验证）
│   ├── serve.py                 # 开发期监督进程（换进程式重启，代码真生效）
│   ├── _serve_child.py          # uvicorn 子进程（重启时被换掉）
│   ├── restart.py               # 优雅重启：放标记 + 等新实例就绪
│   ├── worker.py                # Outbox 投递 + 超时关单 + 售后期完成 + 售后超时同意
│   ├── settle.py                # 结算单跑批（--dry-run / --period / --merchant）
│   ├── flash_preheat.py         # 秒杀预热 / 对账重建
│   └── flash_loadtest.py        # 秒杀并发压测（名额/台账/闸门三方校验）
├── web/
│   ├── index.html               # 售后运营台（零构建，挂载在 /ui）
│   ├── shop/index.html          # C 端商城（挂载在 /ui/shop/）
│   ├── admin/index.html         # 平台运营后台（挂载在 /ui/admin/）
│   └── img/products/            # 商品主图 p{spu_id}.jpg，挂 /ui/img/products/
└── tests/                       # 332 个测试
    ├── test_money.py / test_split.py / test_state_machine.py / test_inventory.py
    ├── test_order_flow.py        # 端到端 + 并发（内存仓储）
    ├── test_api_contract.py      # HTTP 契约（TestClient，内存仓储）
    ├── test_mysql_repo.py        # MySQL 集成（无库自动 skip）
    ├── test_lifecycle.py         # 确认收货 / 售后期 / 结算跑批（含真库端到端）
    ├── test_after_sale.py        # 售后退款规则 + 按件退货 + 退款落库 + 账单打款
    ├── test_shop_api.py          # C 端商城（商品/购物车/结算/我的订单）
    ├── test_platform_api.py      # 平台后台（登录/审核/状态机/类目/全局列表）
    └── test_merchant_api.py      # 商家接口（TestClient + 真实 MySQL）
```

---

## 关键设计决策

1. **金额只用 int（分）**，禁 float；舍入显式 `ROUND_HALF_UP`（Python 内置 `round` 是银行家舍入，金额场景会算错）。
2. **库存三态** `total / locked / sold`，不用单计数器——退款时要区分退到哪个池子。
3. **库存扣减用条件更新**，不用 version 乐观锁：
   ```sql
   UPDATE sku_stock SET locked = locked + n
    WHERE sku_id = ? AND total - locked - sold >= n
   ```
   影响行数 = 0 即库存不足。单条语句原子判定，无 ABA 问题。
4. **幂等最后一道闸在数据库**：`stock_log` 的业务唯一键 `uk_biz(biz_type, biz_no, sku_id)`，重复请求由 DB 挡住，不依赖调用方是否重试。
5. **释放库存以流水为准**，不信任入参数量——补偿阶段传错参数也不能让账不平。
6. **支付转已售不判断库存够不够**：锁定量在下单时已经扣出来了，支付阶段再判断只会引入一个假失败点（钱付了、系统说库存不够，怎么退？）。
7. **佣金下单时快照**，结算不重算——规则会变，重算会让历史金额漂移。
8. **价格以服务端为准**，客户端传的价格一律忽略。
9. **优惠分摊先店铺券后平台券**，权重取扣减后金额，保证不出现负价。
10. **状态更新一律 CAS**（`WHERE status = 原状态`），并发只有一个成功。
11. **父单取消级联关闭子单**，父单状态由子单聚合（`aggregate_parent_status`），发货后重算。
12. **领域异常必须映射成业务异常**，否则会变成 500 系统错误（已踩过并修复）。
13. **号段批量领取**（`seq` 表 + 进程内 block），避免每单 UPDATE 同一行成为热点。
14. **同步 DB + `def` 路由**：FastAPI 自动放进线程池，不在事件循环里跑阻塞 IO；P2 秒杀的热点接口再单独改 async。
15. **发货 = 状态 CAS + 写发货单在同一事务**。分开做会出现"状态已发货但物流单没写进去"，这种半成品在对账和客诉时最难解释。
16. **一个子单可拆多个包裹**（`sub_order_shipment`，`uk_tracking` 全局唯一），不在 `sub_order` 上加一列 `tracking_no`——拆包放不下，换货补发会把历史覆盖掉。
17. **Redis 在秒杀里只做闸门，不做账本**：它只扣"活动名额"，不参与金额与库存三态记账。库存唯一真相永远是数据库的条件更新。
18. **活动名额、个人限购、Redis 名额三者同生共死**：任何一步失败都要逐级补偿，补偿每步独立容错（补偿抛异常只会让账更乱，交给对账脚本）。
19. **商家侧仓储单独一个文件**，把所有 `merchant_id` 过滤集中到一处，审计"有没有漏掉租户条件"时只看一个文件。
20. **平台侧仓储反过来单独一个文件**：它故意不带租户条件，看的就是全平台。和商家侧混在一起，早晚有人复制粘贴时把该带的条件漏掉、或把不该带的带上。
21. **购物车不存价格、不存库存**，每次读实时取。存了就必然出现"购物车里 99 元、下单变 129 元"。
22. **失效商品带着原因返回，不静默隐藏**。过滤掉的话用户看到"购物车 3 件、结算 2 件"，会以为系统吃了他一件。
23. **清退是终态**。可逆的清退等于没有清退；`3 → 任何状态` 一律 409。
24. **看板 GMV 排除待支付和已取消**，且近 7 日补零。数字口径和财务对不上，看板就是装饰品。

---

## 踩过的坑（都写进代码注释了）

| 坑 | 后果 | 修法 |
| --- | --- | --- |
| `to_cents` 少乘 100 | 元转分算错，全站金额小 100 倍 | 单测覆盖边界 |
| `allocate` 抛 `ValueError` 未捕获 | 优惠超额返回 500 而不是 400 | 服务层捕获并转 `ParamError` |
| `InvalidTransition` 未映射 | 重复取消返回 500 | 领域异常统一转 `Conflict` |
| `BizError("文字")` 位置参数传错 | `code` 变字符串，异常处理器崩成 500 | `__init__` 里字符串自动当 `msg` |
| `before` / `after` 当普通列名 | MySQL 1064 语法错误（保留字） | 加反引号 |
| `before` / `after` 写空字符串 | JSON 列报 3140 Invalid JSON text | 空值写 `NULL`，非空 `json.dumps` |
| 种子直接写 `sku_stock` 不写流水 | 新库第一天"流水累计 == total"就不成立 | seed 补 `INIT-*` 流水 |
| `@unittest.skipUnless` 参数在类定义时求值 | 13 个集成测试永远被 skip，看起来像通过 | 探测放模块导入期 |
| `test_api_contract` 模块级设 `APP_REPO=memory` | 同进程内商家测试也变成内存模式 | 商家测试进 lifespan 前显式改回 mysql |
| 压测脚本 token 跨轮复用 | 命中幂等返回旧订单，成功数虚高 | 加 `run_id` |
| 压测重置库存但没关旧子单 | 对账永久报不平 | reset 时级联关闭子单 |
| Git Bash 的 `/tmp` ≠ Windows Python 的 `/tmp` | 冒烟脚本断言连锁失败 | 临时文件放工作目录 |
| 冒烟脚本硬编码运单号 | 第二次运行撞 `uk_tracking` 唯一键 | 运单号加随机后缀 |
| `PAID → CANCELLED` 被当成合法流转 | 支付后库存已转 `sold`，取消减的是 `locked`：UPDATE 命中 0 行，货回不来，流水却照记一条 `-locked`，账面永久不平（实测 SKU 流水 `locked=-1`、库存 `0`） | 状态机删掉这条边；`cancel_order` 硬前置"必须待支付"，已支付引导走售后 |
| `release_stock` 不判 `rowcount` 就写流水 | 迟到的补偿会在 `stock_log` 里造一条假的"已释放"，库存表却纹丝不动 | UPDATE 命中 0 行直接回滚退出，宁可少记一笔也不记假账 |
| `claim_outbox` 只认领 `status IN (0,2)` | 进程在"认领"和"标记已投"之间死掉，事件停在 3 再也不会被选中——"至少一次"退化成"零次"，消息静默消失（实测积压 704 条） | 认领条件加 `status=3 AND next_retry_at <= now`，租约到期即可重投 |
| `record_consumed` 写在 `try` 之外 | 消费幂等记账一抛异常，整批已认领事件全部停在 3，连失败都没记 | 挪进 `try`，异常走正常退避 |
| 超时扫描拿旧快照关单 | 这几秒里用户刚好付款成功，已付款订单被关掉 | 取消必须带 `expect_status=PENDING_PAY`，状态已变记 skipped |
| 测试用 `pending_outbox(limit)` 里筛自己那条 | 共享库积压几百条待投递事件时随机失败（假红） | 改成直接查库断言状态，否定断言用 `assertNotIn` |
| `mark_outbox_delivered(aggregate_id)` 按聚合根标记 | 同订单的多条事件被一起标成已投递（静默漏投） | 改成按 `event_id`，`message_id=outbox:{id}` |
| Redis 回补用 `INCRBY` 不判 key 存在 | key 被清后凭空创建正数计数，已售罄活动被重新开闸 | Lua 先 `EXISTS` 再 `INCRBY`，并用 `cap` 封顶 |
| 幂等检查放在扣名额之后 | 客户端重试一次就吃掉一份限购额度 | 幂等检查提到最前面，重放直接返回原单 |
| 测试断言"全局只关了 1 单" | 库里残留其它超时订单时随机失败 | 改成断言"本单在 `cancelled_orders` 里" |
| 内存库存退款 `sold -= qty` 同时 `total += qty` | 可售量一次加两份，退款后再卖就超卖（真库实现只减 `sold`，两边口径不一致） | 统一成只减 `sold`，`total` 是入库量不是可售量 |
| 售后申请先校验状态再查进行中工单 | 子单已在 `REFUNDING`，用户收到"当前状态不支持售后"这种看不懂的提示 | 先查进行中工单并回"已有进行中的申请" |
| 驳回售后不回退子单状态 | 子单停在 `REFUNDING` 死胡同，既不能收货也不能完成 | 工单存 `sub_status_before`，关闭时连同子单一起回退 |
| SQLAlchemy 2.0 `connect()` 隐式开事务 | `DELETE` 不 commit 就回滚，接口返回 200 但数据没变 | 写操作显式 `begin()/commit()` |
| 结算接口先查"购物车是否为空"再查幂等键 | 第一次下单已清车，客户端超时重试得到「购物车里没有可结算的商品」——订单其实早就下成功了 | 幂等键判断提到最前面，命中直接返回原单 |
| 前端把类目名直接拼进 `onclick="f(1,'名字')"` | 名字里带单引号就把 JS 字符串截断（甚至注入），按钮点了没反应 | 数据挂 `window.__cats`，onclick 只传 id |
| 商品列表 join 出 SKU 再用 `DISTINCT` | 一个 SPU 有 N 个 SKU 就有 N 行，去重后 `min(price)` 变成随机某个 SKU 的价，价格排序乱飘 | 价格/可售量走聚合子查询，一个 SPU 一行 |
| 平台接口只验 JWT 签名不验 `user_type` | 商家 token 签名同样合法，任何商家都能把自己解冻 | `require_platform_user` 二次校验身份 |
| 冻结商家只改 `merchant.status` | 接口挡住了，但后台账号列表看起来"正常"，排查时先怀疑代码 | 同步 `users.status=0`，解冻时恢复 |

---

## C 端商城（`/ui/shop/`）

`web/shop/index.html` 单文件、零构建、原生 JS + hash 路由，直接调 `/api/v1`。
买家身份走 `X-Buyer-Id`（页面右上角可切换，购物车/地址/订单按买家隔离）；正式通道是手机号登录拿 JWT，页面上也支持填 token。

```
首页（类目树 + 关键字 + 5 种排序 + 分页）
  → 商品详情（选规格、实时可售量、数量步进）
    → 购物车（勾选 / 改量 / 删除 / 失效原因）
      → 结算（地址簿 + 按商家拆单的金额明细）
        → 订单（模拟支付 / 取消 / 确认收货）
          → 售后（仅退款 / 退货退款 / 换货，按件选）
```

### 补了哪些接口（12 个）

| 分组 | 方法 路径 | 说明 |
| --- | --- | --- |
| 浏览 | `GET /api/v1/categories` | 类目平铺 + 商品数（前端自己组树） |
| | `GET /api/v1/products` | 列表：关键字 / 类目 / 排序 / 分页 |
| | `GET /api/v1/products/{spu_id}` | 详情：SPU + 全部 SKU 三态库存 |
| 购物车 | `GET /api/v1/cart` | 明细 + 勾选合计 + 失效计数 |
| | `POST /api/v1/cart` | 加入（同 SKU **累加**） |
| | `PUT /api/v1/cart/{id}` | 改数量（**覆盖**） |
| | `PUT /api/v1/cart/{id}/checked` | 勾选/取消 |
| | `DELETE /api/v1/cart/{id}` | 删除 |
| | `POST /api/v1/cart/clear` | 按 SKU 批量清 |
| 结算 | `GET /api/v1/cart/preview` | 按商家分组 + 合计 |
| | `POST /api/v1/cart/checkout` | 勾选项一次性下单 + 清车 |
| 订单 | `GET /api/v1/my/orders` | 我的订单列表（带商品摘要） |
| | `GET /api/v1/my/orders/{no}` | 订单详情（子单 + 收件人快照） |

### 五条写死的规则

**1. 列表价格必须来自聚合子查询，不能 join 完再 DISTINCT。**
一个 SPU 有 N 个 SKU，直接 join 得到 N 行同款商品；用 `DISTINCT` 去重后
`min(price)` 变成"任意一个 SKU 的价格"，价格排序结果随机漂移。

**2. 排序字段走白名单。** `ORDER BY {客户端传的字符串}` 是标准注入入口，
参数绑定救不了列名。传 `price; DROP TABLE spu` 直接 400。

**3. 购物车不存价格，也不存库存。** 存了就必然出现"购物车里 99 元、下单变 129 元"，
或者更糟——按旧价收钱。价格与可售量每次读的时候实时取。

**4. 失效商品不静默隐藏。** SKU 停用 / SPU 下架 / 店铺冻结 / 售罄 / 数量超库存，
都要带着 `invalid_reason` 返回。过滤掉的话用户看到"购物车 3 件、结算 2 件"，
会以为系统吃了他一件。

**5. 结算只认"购物车里勾选的"，接口不接收 items。**
客户端再传一份商品列表，就会出现"结算页显示 3 件、实际下单 5 件"这种对不上账的订单。
所以"立即购买"也是先加购再跳购物车——两条路走同一套逻辑，不会算出两个金额。

清车是**尽力而为**，不是下单事务的一部分：订单落库时库存已经锁了，
这时清车失败就把整笔订单回滚，用户会看到"支付成功但订单没了"。

### 商品图（`web/img/products/`）

10 张白底棚拍主图，文件名 = SPU ID（`p11.jpg` / `p21.jpg` …），由 `StaticFiles` 挂在 `/ui/img/products/` 上，
`spu.main_image` 与 `sku.image` 都写这个站内路径。

三条约定：

1. **不用外链。** 图床防盗链、CDN 换域名、Referer 校验，任何一个都会让商城变成一片灰块；
   外链商品图还涉及商业素材版权。图必须跟着仓库走。
2. **背景统一纯白。** 生成的原图里有一半是浅灰底（240 / 222），在白卡片上会显出一块灰方块。
   入库前统一做一次 per-channel 白平衡（按外框像素估背景色、缩放到 255、再把 ≥244 压成纯白），
   商品暗部和投影几乎不受影响。
3. **`object-fit: contain`，不是 `cover`。** 商品是居中白底方图，`cover` 会把杯柄、耳机头梁裁掉。

替换成自己的图：把文件扔进 `web/img/products/`（命名 `p{spu_id}.jpg`），
或改 `sku.image` 指向任意站内路径——`scripts/seed.py` 里的 `product_image(spu_id)` 是唯一入口。
原始 1024px 生成图保留在 `web/img/products/_raw/`，需要更大尺寸时从那里重新导出。

> 关于"爬淘宝"：淘宝搜索页强制登录态 + 滑块验证，爬虫拿到的是验证码页；robots 也明确禁止抓取，
> 商品主图属于商家版权素材。所以这里用生成图代替，数据结构（`main_image` / `sku.image` / 订单行图片快照）完全按真实电商来，
> 换成真实素材只需替换文件，代码一行不用改。

---

## 平台运营后台（`/ui/admin/`）

`web/admin/index.html` 单文件、零构建。登录 `admin` / `admin123`（`scripts.seed` 创建）。

```
数据看板（今日 GMV/佣金、近 7 日曲线、待办计数）
商家管理（列表 → 审核 / 冻结 / 解冻 / 清退 / 改费率 / 详情抽屉）
类目管理（树形 + 新建 + 改名 + 费率 + 启停）
全平台订单 / 售后工单 / 结算单
```

### 接口（14 个，全部走 `/api/v1/platform`）

| 分组 | 方法 路径 | 说明 |
| --- | --- | --- |
| 认证 | `POST /auth/login` | 平台账号换 JWT（`user_type=3`） |
| | `GET /auth/me` | 当前平台账号 |
| 看板 | `GET /dashboard` | 今日/本月 GMV、佣金、近 7 日、待办 |
| 商家 | `GET /merchants` | 列表（关键字/状态/分页，待审核排最前） |
| | `GET /merchants/{id}` | 详情（结算账户脱敏 + 后台账号 + 经营数据） |
| | `POST /merchants/{id}/audit` | 入驻审核：通过 / 驳回（必填理由） |
| | `POST /merchants/{id}/status` | 冻结 / 解冻 / 清退（清退不可逆） |
| | `PUT /merchants/{id}/rate` | 改佣金率 / 结算周期（只影响之后的单） |
| 类目 | `GET /categories` | 列表（含父类目名、商品数） |
| | `POST /categories` | 新建（层级由父类目推导） |
| | `PUT /categories/{id}` | 改名 / 排序 / 佣金率 / 启停 |
| 全局 | `GET /orders` | 全平台子单（可按商家/状态/日期筛） |
| | `GET /after-sales` | 全平台售后（可按类型筛） |
| | `GET /bills` | 全平台结算单 |

### 商家状态机

```
0 待审核 ──通过──► 1 正常 ──冻结──► 2 冻结
   │                │  ▲              │
   └──驳回──► 4 审核驳回│  └──解冻──────┘
              （可重新提交）           │
                       1 / 2 ──清退──► 3 清退（终态，不可逆）
```

### 四条写死的规则

**1. 平台账号与商家账号共用 `users` 表，靠 `user_type` 区分。**
`uk_username_type(username, user_type)` 让"平台 admin"和"商家 admin"可以同名。
代价是每个平台请求都必须**同时验签名和验身份**——只验签名的话，商家 token
签名同样合法，任何商家都能调 `/platform/merchants/{自己的 id}/status` 把自己解冻。
测试 `test_merchant_token_cannot_call_platform_api` 锁的就是这条。

**2. 清退不可逆，驳回/冻结/清退必须填理由。**
可逆的清退等于没有清退。不填理由，商家来问"我这店怎么突然不能卖了"，
运营只能猜。

**3. 冻结/清退必须连带禁用商家后台账号。**
只改 `merchant.status` 也能挡住接口（`current_merchant` 每次请求都校验），
但 `users.status` 还是 1 的话，后台账号列表看起来一切正常，
排查问题的人会先怀疑代码而不是配置。

**4. 状态变更一律 CAS。**
运营后台最常见的并发事故是两个客服同时点"冻结"和"解冻"，
后点的那个把前一个覆盖掉，商家状态变成谁最后点谁说了算。
CAS 失败的那个拿到 409，而不是静默成功。

### 一个口径要说清

看板的 GMV **排除「待支付」和「已取消」的子单**。把待支付算进 GMV，
看板上的数字会随着"有人下了单没付钱"上下跳，运营拿它做日报时和财务口径对不上。
近 7 日曲线会**补零**——没有成交的那天也出现在横轴上，否则曲线看起来像天天有单。

---

## 售后运营台（`/ui`）

`web/index.html` 单文件、零构建、原生 JS，直接调 `/api/v1`。左侧买家、右侧商家，切换标签即可。

- **买家**：拉商品列表 → 一键下单 → 模拟支付 → 确认收货 → 申请售后（仅退款 / 退货退款 / 换货）
- **商家**：登录（种子账号 `m001` / `m001123`）→ 接单 / 发货 → 售后审核（同意 / 驳回 / 确认收货 / 发换货）
- 底部**请求日志**把每一次真实 HTTP 调用（方法、路径、状态码、耗时）打出来，便于对着接口排错

挂载在 `/ui` 而不是 `/`：根路径留给后续的网关或前端工程，也避免和 `/api/v1` 抢路由。

> 说明：这是**演示/联调台**，不是生产前端。没有路由、没有状态管理、token 只存内存、
> 下单用内置示例地址——目标是"点得通、看得见"，不是替代 C 端。

## 还没做的部分（按优先级）

| 项 | 为什么没做 | 补齐成本 |
| --- | --- | --- |
| 支付通道 | 按你的要求跳过 | 接微信 JSAPI 约 1 天（含回调验签、幂等、查单） |
| 售后退款的资金流水 | 未接支付通道，买家侧 account_flow 从来没有入账，伪造退款流水会打两套账 | 随支付通道一起做 |
| 买家账号 | ✅ 已完成：手机号 + 密码注册登录、JWT（`ut=1`）、越权与跨角色用测试锁死。`X-Buyer-Id` 降级为开发开关，生产由配置闸门强制关闭 | — |
| 短信验证码 / 第三方登录 | 账号体系已就位，缺的只是短信通道与 OAuth 对接 | 按渠道 |
| 搜索（ES）/ 评价 / 收藏 / 推荐 | P4 体验层，不影响交易正确性 | 按需 |

---

## 配置

复制 `.env.example` 为 `.env` 后修改：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MYSQL_HOST` / `PORT` / `USER` / `PASSWORD` / `DB` | 127.0.0.1 / 3306 / root / 123456 / ecommerce | 本地开发直接可用 |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | 20 / 10 | 连接池，压测时按 CPU 调 |
| `REDIS_HOST` / `PORT` | 127.0.0.1 / 6379 | 缺失不影响 P0/P1，`/health` 显示 `redis:false` |
| `JWT_SECRET` | dev-only-change-me | **生产必须换**，泄漏 = 商家后台可被任意伪造登录 |
| `JWT_EXPIRE_MINUTES` | 720 | 商家登录有效期 |
| `ALLOW_MOCK_PAY` | true | **生产必须 false**，否则可白拿商品 |
| `ALLOW_HEADER_BUYER_ID` | true | **生产必须 false**：明文 `X-Buyer-Id` 改个数字就是别人 |
| `APP_REPO` | mysql | 设为 `memory` 用内存仓储（仅买家链路，商家接口不可用） |
| `ORDER_EXPIRE_MINUTES` | 15 | 待支付超时（由 `scripts/worker` 扫描关单） |
| `--audit-hours`（worker 参数） | 48 | 商家审核时限，超时由系统代审 |
| `--audit-max-amount`（worker 参数） | 100000 | 仅退款自动同意的金额上限（分），超过转人工 |

---

## 许可证

[MIT](LICENSE)。可自由使用、修改、分发，保留版权与许可声明即可。

第三方依赖（FastAPI、SQLAlchemy、PyMySQL、Redis 客户端等）遵循各自协议。
商品图为 AI 生成示意图，仅用于演示，不涉及真实品牌；`web/img/products/_raw/` 源图不入库。
