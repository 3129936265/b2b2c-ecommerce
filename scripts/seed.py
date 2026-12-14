# -*- coding: utf-8 -*-
"""种子数据：3 个商家（含 1 个平台自营）+ 5 个 SKU。

幂等：重复执行不会重置已有库存（避免把演示数据刷回初始值）。
需要彻底重置时：python scripts/seed.py --reset

用法：
    python -m scripts.seed
    python -m scripts.seed --reset
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

from sqlalchemy import text

from app.core.config import settings
from app.core.security import hash_password
from app.repository.mysql import build_engine

MERCHANTS = [
    # (id, no, name, is_self, rate, cycle)
    (101, "M001", "自营旗舰店", 1, 0.0300, 7),
    (102, "M002", "陶瓷良品", 0, 0.0500, 7),
    (103, "M003", "数码优选", 0, 0.0800, 15),
]

CATEGORY = (1, 0, "服饰配件", 1, 1)

# 类目树：(id, parent_id, name, level, sort)
# 一级 1/2/3，二级 101/102/201/301。二级 ID 用三位数是为了和 SPU ID（11/12/21…）
# 在日志里一眼能分开——两者撞号时排查问题非常难受。
CATEGORIES = [
    (1, 0, "服饰配件", 1, 1),
    (2, 0, "家居日用", 1, 2),
    (3, 0, "数码电器", 1, 3),
    (101, 1, "T恤", 2, 1),
    (102, 1, "袜子", 2, 2),
    (201, 2, "杯具", 2, 1),
    (202, 2, "香薰蜡烛", 2, 2),
    (301, 3, "耳机", 2, 1),
    (302, 3, "键鼠外设", 2, 2),
]

# 平台运营账号：(id, user_no, username, password, nickname)
# 和商家账号共用 users 表，靠 user_type=3 区分；
# uk_username_type(username, user_type) 让两边可以同名而不冲突
PLATFORM_USERS = [
    (9001, "U9001", "admin", "admin123", "平台运营"),
]

# 买家账号：(id, user_no, 手机号, password, nickname)
# user_type=1，merchant_id=0（买家不属于任何商户）。用户名就是手机号，
# 与商家/平台的账号共用 users 表，靠 (username, user_type) 唯一键分域。
BUYER_USERS = [
    (8001, "B8001", "13800000001", "buyer2026!", "演示买家"),
]

# 商家后台账号：(id, user_no, merchant_id, username, password, nickname)
# 密码只在首次创建时写入，重跑 seed 不会覆盖
MERCHANT_USERS = [
    (1001, "U1001", 101, "m001", "m001123", "自营店长"),
    (1002, "U1002", 102, "m002", "m002123", "陶瓷掌柜"),
    (1003, "U1003", 103, "m003", "m003123", "数码店长"),
]

# 商品图放在 web/img/products/ 下，由 StaticFiles 挂在 /ui/img/ 上。
# 用站内相对路径而不是外链：外链一挂（图床防盗链、CDN 换域名）整个商城就只剩灰块，
# 而且外链商品图是有版权的商业素材，不能直接搬。
def product_image(spu_id: int) -> str:
    return f"/ui/img/products/p{spu_id}.jpg"


# (spu_id, spu_no, merchant_id, category_id, title, subtitle, detail)
# 标题/副标题/详情按真实商品的写法来：先说材质工艺，再说参数，最后给使用建议。
# 只写"纯棉T恤"这种两个字的标题，详情页空得像占位数据。
SPUS = [
    (11, "SPU11", 101, 101, "重磅纯棉圆领短袖T恤 男款 260g",
     "新疆长绒棉 · 不透不塌 · 三色可选",
     "面料 100% 新疆长绒棉，260g 重磅克重，双针车缝领口，水洗不易变形。\n"
     "版型宽松直筒，不挑身材；身高 175cm / 70kg 建议选 L。\n"
     "洗涤：30℃ 以下机洗，不可漂白，低温熨烫。"),
    (12, "SPU12", 101, 102, "精梳棉中筒运动袜 三双装",
     "抗菌防臭 · 加厚毛圈底 · 吸汗速干",
     "三双装，精梳棉混纺，袜底加厚毛圈，脚背留透气网眼区。\n"
     "袜口罗纹收紧不掉筒，适合日常通勤与中低强度运动。\n"
     "尺码：均码，适合 39–44 码。"),
    (21, "SPU21", 102, 201, "日式釉下彩陶瓷马克杯 400ml",
     "手工上釉 · 可微波可洗碗机",
     "高白泥胚体，手工浸釉，釉面有细微色差与针孔属正常工艺痕迹。\n"
     "容量 400ml，口径 8.2cm，高 9.5cm，重约 320g。\n"
     "可微波加热，可入洗碗机。"),
    (22, "SPU22", 102, 201, "高硼硅耐热玻璃水杯 300ml",
     "耐 -20℃~150℃ · 竖纹杯身防滑",
     "高硼硅玻璃，耐温 -20℃ ~ 150℃，杯壁厚 2.5mm。\n"
     "竖纹杯身握感防滑，杯口打磨圆润不割嘴。\n"
     "建议手洗，避免骤冷骤热。"),
    (23, "SPU23", 102, 201, "双层玻璃保温杯 500ml 木盖",
     "双层隔热 · 装热水不烫手",
     "双层高硼硅玻璃内胆，装热水不烫手，杯壁不挂水珠。\n"
     "500ml 容量，配天然木盖与食品级硅胶密封圈。\n"
     "不可微波、不可洗碗机，建议手洗晾干。"),
    (41, "SPU41", 102, 202, "雪松木质香氛蜡烛 200g",
     "天然大豆蜡 · 燃烧约 40 小时",
     "天然大豆蜡配木质烛芯，雪松与佛手柑前调，尾调带一点烟熏木质。\n"
     "净含量 200g，单次燃烧时长约 40 小时。\n"
     "首次点燃请烧至表面完全融化，避免出现隧道效应。"),
    (31, "SPU31", 103, 301, "主动降噪真无线蓝牙耳机",
     "42dB 深度降噪 · 单耳续航 8 小时",
     "双馈麦克风主动降噪，深度 42dB，通透模式一键切换。\n"
     "单耳续航 8 小时，配合充电盒共 32 小时；蓝牙 5.3，支持双设备连接。\n"
     "IPX4 防汗，附 3 种尺寸耳塞。"),
    (32, "SPU32", 103, 301, "头戴式有线监听耳机",
     "40mm 动圈 · 封闭式隔音",
     "40mm 动圈单元，封闭式腔体，监听风格中性少音染。\n"
     "可折叠头梁、蛋白皮耳垫，3.5mm 可拆线材，附 6.35mm 转接头。\n"
     "线长 3 米，适合录音、返听与练习。"),
    (42, "SPU42", 103, 302, "87 键机械键盘 热插拔",
     "Gasket 结构 · 三模连接",
     "87 键紧凑布局，Gasket 结构加五层消音棉，热插拔轴座。\n"
     "三模连接（有线 / 2.4G / 蓝牙），支持 Windows 与 macOS 键位切换。\n"
     "键帽为 PBT 二色注塑，字符耐磨不打油。"),
    (43, "SPU43", 103, 302, "轻量化无线鼠标 2.4G",
     "58g 轻量 · 静音微动",
     "58g 轻量化机身，静音微动，按键寿命约 500 万次。\n"
     "2.4G 无线 + 蓝牙双模，一节 5 号电池可用约 12 个月。\n"
     "适合办公与轻度游戏。"),
]

# (sku_id, sku_no, spu_id, merchant_id, spec_text, price, stock)
# 同一 SPU 下的 SKU 共用一张主图（图就是那个款的实物），
# 靠 spec_text 区分尺码/容量——颜色不同才会单独出图。
SKUS = [
    (1, "SKU1", 11, 101, "黑色 / L", 9900, 50),
    (6, "SKU6", 11, 101, "黑色 / M", 9900, 40),
    (7, "SKU7", 11, 101, "黑色 / XL", 9900, 25),
    (2, "SKU2", 12, 101, "白色 / 均码（三双）", 1900, 200),
    (8, "SKU8", 12, 101, "黑色 / 均码（三双）", 1900, 120),
    (3, "SKU3", 21, 102, "米白 / 400ml", 3900, 30),
    (9, "SKU9", 21, 102, "雾蓝 / 400ml", 3900, 18),
    (4, "SKU4", 22, 102, "透明 / 300ml", 2500, 2),   # 故意少量，方便演示库存不足
    (10, "SKU10", 22, 102, "透明 / 450ml", 2900, 60),
    (11, "SKU11", 23, 102, "500ml / 木盖", 8900, 45),
    (12, "SKU12", 41, 102, "雪松 / 200g", 6900, 30),
    (5, "SKU5", 31, 103, "白色", 29900, 8),
    (13, "SKU13", 31, 103, "白色 / 含充电盒", 34900, 20),
    (14, "SKU14", 32, 103, "黑色", 15900, 15),
    (15, "SKU15", 42, 103, "黑色 / 红轴", 39900, 12),
    (16, "SKU16", 43, 103, "白色", 12900, 40),
]


def seed(reset: bool = False) -> None:
    engine = build_engine(settings.dsn, pool_size=2, max_overflow=2)
    now = datetime.now()

    if not engine.connect().execute(text("SELECT 1")):
        raise SystemExit("数据库连不上")

    with engine.begin() as conn:
        if reset:
            # 售后/退款/结算也必须一起清：它们引用 sub_order 和 sku，
            # 只清订单和商品会留下"工单指向不存在的订单/SKU"的孤儿数据，
            # 对账会报一堆查不出原因的错（实测踩过）
            # 这张清单必须覆盖**所有引用订单号的表**，漏一张就会留下孤儿数据：
            #   order_receiver 漏了 → 号段重置后新单号撞上老快照的 uk_parent_order，
            #   下单直接 1062 报错（实测）
            #   after_sale/refund/settlement 漏了 → 工单指向不存在的订单和 SKU，
            #   对账报一堆查不出原因的错
            for t in ("stock_log", "order_item", "order_receiver", "sub_order",
                      "parent_order", "outbox", "sub_order_shipment", "operation_log",
                      "sku_stock", "sku", "spu",
                      "after_sale_item", "refund", "after_sale",
                      "settlement_detail", "settlement_bill", "seq"):
                conn.execute(text(f"DELETE FROM {t}"))
            # 重置自增，否则演示库里新商品 ID 会从几万开始，看着像出过事故
            conn.execute(text("ALTER TABLE spu AUTO_INCREMENT = 1"))
            conn.execute(text("ALTER TABLE sku AUTO_INCREMENT = 1"))
            print("已清空订单/库存/商品/发货/审计数据")

        for mid, no, name, is_self, rate, cycle in MERCHANTS:
            conn.execute(
                text(
                    """
                    INSERT INTO merchant
                        (id, merchant_no, name, contact_name, contact_phone, status,
                         is_self, commission_rate, settlement_cycle, created_at, updated_at)
                    VALUES (:id, :no, :name, '张经理', '13800000000', 1,
                            :is_self, :rate, :cycle, :now, :now)
                    ON DUPLICATE KEY UPDATE name = VALUES(name),
                        is_self = VALUES(is_self), commission_rate = VALUES(commission_rate),
                        settlement_cycle = VALUES(settlement_cycle)
                    """
                ),
                {"id": mid, "no": no, "name": name, "is_self": is_self,
                 "rate": rate, "cycle": cycle, "now": now},
            )

        for cid, pid, cname, level, sort in CATEGORIES:
            conn.execute(
                text(
                    "INSERT INTO category (id, parent_id, name, level, sort, commission_rate,"
                    " status, created_at) VALUES (:id, :pid, :name, :lv, :sort, NULL, 1, :now)"
                    " ON DUPLICATE KEY UPDATE name = VALUES(name),"
                    " parent_id = VALUES(parent_id), level = VALUES(level)"
                ),
                {"id": cid, "pid": pid, "name": cname, "lv": level, "sort": sort,
                 "now": now},
            )

        for spu_id, spu_no, mid, cid, title, subtitle, detail in SPUS:
            conn.execute(
                text(
                    """
                    INSERT INTO spu
                        (id, spu_no, merchant_id, category_id, brand_id, title,
                         subtitle, main_image, detail, status, created_at, updated_at)
                    VALUES (:id, :no, :mid, :cid, 0, :title, :sub, :img, :detail,
                            2, :now, :now)
                    ON DUPLICATE KEY UPDATE title = VALUES(title),
                        subtitle = VALUES(subtitle),
                        main_image = VALUES(main_image),
                        detail = VALUES(detail),
                        category_id = VALUES(category_id),
                        status = 2, updated_at = :now
                    """
                ),
                {"id": spu_id, "no": spu_no, "mid": mid, "cid": cid,
                 "title": title, "sub": subtitle, "detail": detail,
                 "img": product_image(spu_id), "now": now},
            )

        for sku_id, sku_no, spu_id, mid, spec, price, stock in SKUS:
            conn.execute(
                text(
                    """
                    INSERT INTO sku
                        (id, sku_no, spu_id, merchant_id, spec, spec_text, price,
                         market_price, image, status, created_at, updated_at)
                    VALUES (:id, :no, :spu, :mid, JSON_OBJECT(), :spec, :price,
                            :mprice, :img, 1, :now, :now)
                    ON DUPLICATE KEY UPDATE price = VALUES(price),
                        spec_text = VALUES(spec_text),
                        market_price = VALUES(market_price),
                        image = VALUES(image), status = 1, updated_at = :now
                    """
                ),
                {"id": sku_id, "no": sku_no, "spu": spu_id, "mid": mid, "spec": spec,
                 "price": price, "mprice": int(price * 1.2),
                 "img": product_image(spu_id), "now": now},
            )
            # 库存只在不存在时插入，避免重跑种子把演示中扣掉的库存刷回来
            conn.execute(
                text(
                    """
                    INSERT IGNORE INTO sku_stock
                        (sku_id, merchant_id, total, locked, sold, warning_qty, updated_at)
                    VALUES (:id, :mid, :stock, 0, 0, 5, :now)
                    """
                ),
                {"id": sku_id, "mid": mid, "stock": stock, "now": now},
            )
            # 初始库存必须有流水，否则"流水累计 == total"的对账从建库第一天就是错的
            if stock > 0:
                conn.execute(
                    text(
                        "INSERT IGNORE INTO stock_log (sku_id, merchant_id, biz_type,"
                        " biz_no, delta_total, delta_locked, delta_sold, created_at)"
                        " VALUES (:id, :mid, 'ADJUST', :bn, :q, 0, 0, :now)"
                    ),
                    {"id": sku_id, "mid": mid, "bn": f"INIT-{sku_no}",
                     "q": stock, "now": now},
                )

        # ---- 商家后台账号（user_type=2）----
        # 已存在则跳过，不重置密码：种子重跑不该把用户改过的密码改回去
        created = []
        for uid, uno, mid, username, pwd, nickname in MERCHANT_USERS:
            hit = conn.execute(
                text("SELECT 1 FROM users WHERE username = :u AND user_type = 2"),
                {"u": username},
            ).first()
            if hit is not None:
                continue
            conn.execute(
                text(
                    """
                    INSERT INTO users
                        (id, user_no, user_type, merchant_id, username,
                         password_hash, nickname, phone, status, created_at, updated_at)
                    VALUES (:id, :uno, 2, :mid, :u, :ph, :nick, '', 1, :now, :now)
                    ON DUPLICATE KEY UPDATE updated_at = :now
                    """
                ),
                {"id": uid, "uno": uno, "mid": mid, "u": username,
                 "ph": hash_password(pwd), "nick": nickname, "now": now},
            )
            created.append((username, pwd))

        # ---- 平台运营账号（user_type=3）----
        # merchant_id 填 0：平台账号不属于任何商户。填成某个商户 ID 会让
        # 后续所有"按 merchant_id 判断身份"的地方把它误判成商家。
        platform_created = []
        for uid, uno, username, pwd, nickname in PLATFORM_USERS:
            hit = conn.execute(
                text("SELECT 1 FROM users WHERE username = :u AND user_type = 3"),
                {"u": username},
            ).first()
            if hit is not None:
                continue
            conn.execute(
                text(
                    """
                    INSERT INTO users
                        (id, user_no, user_type, merchant_id, username,
                         password_hash, nickname, phone, status, created_at, updated_at)
                    VALUES (:id, :uno, 3, 0, :u, :ph, :nick, '', 1, :now, :now)
                    ON DUPLICATE KEY UPDATE updated_at = :now
                    """
                ),
                {"id": uid, "uno": uno, "u": username,
                 "ph": hash_password(pwd), "nick": nickname, "now": now},
            )
            platform_created.append((username, pwd))

        buyer_created = []
        for uid, uno, phone, pwd, nickname in BUYER_USERS:
            hit = conn.execute(
                text("SELECT 1 FROM users WHERE username = :u AND user_type = 1"),
                {"u": phone},
            ).first()
            if hit is not None:
                continue
            conn.execute(
                text(
                    """
                    INSERT INTO users
                        (id, user_no, user_type, merchant_id, username,
                         password_hash, nickname, phone, status, created_at, updated_at)
                    VALUES (:id, :uno, 1, 0, :u, :ph, :nick, :u, 1, :now, :now)
                    ON DUPLICATE KEY UPDATE updated_at = :now
                    """
                ),
                {"id": uid, "uno": uno, "u": phone,
                 "ph": hash_password(pwd), "nick": nickname, "now": now},
            )
            buyer_created.append((phone, pwd))

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT k.id, p.title, k.price, s.total, s.locked, s.sold"
                "  FROM sku k JOIN spu p ON p.id = k.spu_id"
                "  JOIN sku_stock s ON s.sku_id = k.id ORDER BY k.id"
            )
        ).all()
    print(f"{'SKU':>4} {'商品':<12} {'价格':>7} {'总':>5} {'锁':>4} {'售':>4}")
    for r in rows:
        print(f"{r[0]:>4} {r[1]:<12} {r[2]:>7} {r[3]:>5} {r[4]:>4} {r[5]:>4}")
    print(f"种子完成：{len(MERCHANTS)} 商家 / {len(CATEGORIES)} 类目 / {len(SKUS)} SKU")
    if created:
        print("新建商家账号（仅本次打印，请自行保存）：")
        for u, p in created:
            print(f"  {u} / {p}")
    else:
        print("商家账号已存在，未改动密码")
    if platform_created:
        print("新建平台账号（仅本次打印，请自行保存）：")
        for u, p in platform_created:
            print(f"  {u} / {p}")
    else:
        print("平台账号已存在，未改动密码")
    if buyer_created:
        print("新建买家账号（仅本次打印，请自行保存）：")
        for u, p in buyer_created:
            print(f"  {u} / {p}")
    else:
        print("买家账号已存在，未改动密码")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="先清空所有业务数据")
    args = ap.parse_args()
    try:
        seed(reset=args.reset)
    except Exception as e:      # noqa: BLE001
        print("失败:", e)
        sys.exit(1)
