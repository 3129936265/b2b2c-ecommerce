-- ===========================================================================
-- 006 售后明细：把"退多少钱"细化到"退哪几件"
--
-- 为什么需要这张表：
--   005 的工单只有一个 apply_amount（总额）。多件订单里买家只退其中一件时，
--   工单能记住"退 89 元"，却记不住"退的是哪个 SKU、退了几件"。后果有两个：
--     1) 库存回补只能按整单全部件数补，退一件却补三件，库存虚增 → 下次真卖就超卖；
--     2) 第二次申请同一单的其余商品时，无法判断哪一行还剩几件可退。
--
-- 为什么行键是 sku_id 而不是 order_item.id：
--   购物车有 uk_buyer_sku(buyer_id, sku_id)，同一买家同一 SKU 只有一行，
--   所以一个子单内 sku_id 天然唯一；且库存回补、对账口径都是 SKU 粒度。
--
-- 金额分摊口径（与 domain/after_sale.py 的 line_refund_prefix 一致）：
--   行金额未必能被件数整除（99.99 元买 3 件）。用前缀和分摊：
--       T(n) = line_amount * n // line_qty        （整除，向下取整）
--       本次退 qty 件的金额 = T(已退+qty) - T(已退)
--   这样任意次累计退款的总额恰好等于 line_amount，不会出现退完还差 1 分钱，
--   也不会出现最后一次多退 1 分。
--
-- restock_qty 在申请时就定好（按"货有没有出库"判定），退款执行时照着补，
-- 避免执行阶段再判断一次、判出不同结果。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS `after_sale_item` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `after_sale_no` VARCHAR(32)  NOT NULL,
  `sub_order_no`  VARCHAR(32)  NOT NULL,
  `sku_id`        BIGINT       NOT NULL,
  `sku_no`        VARCHAR(32)  NOT NULL DEFAULT '',
  `title`         VARCHAR(255) NOT NULL DEFAULT '' COMMENT '下单时快照',
  `spec_text`     VARCHAR(255) NOT NULL DEFAULT '',
  `line_qty`      INT          NOT NULL COMMENT '该行下单件数快照',
  `line_amount`   BIGINT       NOT NULL COMMENT '该行小计快照(分)，含优惠分摊',
  `qty`           INT          NOT NULL COMMENT '本次退件数',
  `refund_amount` BIGINT       NOT NULL COMMENT '本次退给这一行的金额(分)',
  `restock_qty`   INT          NOT NULL DEFAULT 0 COMMENT '退款成功后回补的库存件数',
  `created_at`    DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  -- 一张工单里同一个 SKU 只允许一行：重复行会让"已退件数"算两遍
  UNIQUE KEY `uk_as_sku` (`after_sale_no`, `sku_id`),
  KEY `idx_as` (`after_sale_no`),
  KEY `idx_sub_sku` (`sub_order_no`, `sku_id`),
  CONSTRAINT `ck_asi_qty` CHECK (`qty` > 0),
  CONSTRAINT `ck_asi_amount` CHECK (`refund_amount` >= 0)
) ENGINE=InnoDB COMMENT='售后明细（按件退货）';
