-- ============================================================================
-- 商家运营侧补充表（在 001_schema.sql 之后执行，幂等）
-- 只补商家后台必需、而 001 里缺失的结构，不改动已验证的订单核心表。
-- ============================================================================

USE `ecommerce`;

-- ---------------------------------------------------------------------------
-- 发货单：一个子订单可拆多个包裹（分仓、超重、部分缺货都靠它）
-- 为什么不在 sub_order 上直接加 tracking_no：
--   1) 拆包裹后一列放不下多个单号
--   2) 换货补发要留历史，覆盖写会丢证据
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sub_order_shipment` (
  `id`              BIGINT       NOT NULL AUTO_INCREMENT,
  `sub_order_no`    VARCHAR(32)  NOT NULL,
  `merchant_id`     BIGINT       NOT NULL COMMENT '冗余租户列，物流查询不必回表',
  `express_company` VARCHAR(64)  NOT NULL COMMENT '快递公司编码，如 SF/ZTO',
  `tracking_no`     VARCHAR(64)  NOT NULL COMMENT '运单号',
  `package_seq`     INT          NOT NULL DEFAULT 1 COMMENT '同一子单内的包裹序号',
  `shipped_at`      DATETIME(3)  NOT NULL,
  `operator_id`     BIGINT       NOT NULL DEFAULT 0 COMMENT '操作人 users.id',
  `remark`          VARCHAR(255) NOT NULL DEFAULT '',
  `created_at`      DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_tracking` (`express_company`, `tracking_no`),
  UNIQUE KEY `uk_sub_pkg` (`sub_order_no`, `package_seq`),
  KEY `idx_merchant_time` (`merchant_id`, `shipped_at`)
) ENGINE=InnoDB COMMENT='发货单（子单可拆多包裹）';

-- ---------------------------------------------------------------------------
-- 商家操作审计：改价、调库存、发货这些必须留痕，否则纠纷时说不清
-- 001 里的 operation_log 字段够用，这里只补一个按租户+时间的高效索引
-- ---------------------------------------------------------------------------
SET @exist := (SELECT COUNT(*) FROM information_schema.statistics
                WHERE table_schema = 'ecommerce'
                  AND table_name   = 'operation_log'
                  AND index_name   = 'idx_merchant_time');
SET @sql := IF(@exist = 0,
  'ALTER TABLE `operation_log` ADD KEY `idx_merchant_time` (`merchant_id`, `created_at` DESC)',
  'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
