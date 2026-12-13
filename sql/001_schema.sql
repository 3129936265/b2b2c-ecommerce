-- ============================================================================
-- 多商户电商平台 B2B2C —— 数据库 Schema
-- MySQL 8.0.16+ (需要 CHECK 约束支持)
-- 约定：
--   1. 所有金额字段单位 = 分，类型 BIGINT，字段名以 _amount / _price 结尾
--   2. 所有状态字段 = TINYINT，枚举值在应用层定义，不用 MySQL ENUM（改枚举要 DDL）
--   3. 所有时间字段 = DATETIME(3)，由应用层写入，不用数据库默认值（避免主从时间不一致）
--   4. 逻辑删除只用 status / deleted_at，不给购物车之类的表加审计字段
--   5. 资金/库存类流水表必须有业务唯一键，作为幂等最后一道保险
-- ============================================================================

CREATE DATABASE IF NOT EXISTS `ecommerce`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_0900_ai_ci;

USE `ecommerce`;

-- ---------------------------------------------------------------------------
-- 1. 商户域
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `merchant` (
  `id`               BIGINT       NOT NULL AUTO_INCREMENT,
  `merchant_no`      VARCHAR(32)  NOT NULL COMMENT '商户编号',
  `name`             VARCHAR(128) NOT NULL COMMENT '店铺名',
  `contact_name`     VARCHAR(64)  NOT NULL DEFAULT '',
  `contact_phone`    VARCHAR(32)  NOT NULL DEFAULT '',
  `status`           TINYINT      NOT NULL DEFAULT 0 COMMENT '0待审核 1正常 2冻结 3清退',
  `is_self`          TINYINT      NOT NULL DEFAULT 0 COMMENT '1=平台自营（平台自身也是一个商户，简化混合模式）',
  `commission_rate`  DECIMAL(6,4) NOT NULL DEFAULT 0.0500 COMMENT '平台默认佣金率',
  `settlement_cycle` TINYINT      NOT NULL DEFAULT 7 COMMENT 'T+N 结算周期（天）',
  `created_at`       DATETIME(3)  NOT NULL,
  `updated_at`       DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_merchant_no` (`merchant_no`),
  KEY `idx_status` (`status`)
) ENGINE=InnoDB COMMENT='商户';

CREATE TABLE IF NOT EXISTS `merchant_settlement_account` (
  `merchant_id`    BIGINT      NOT NULL,
  `account_name`   VARCHAR(64) NOT NULL DEFAULT '',
  `bank_name`      VARCHAR(64) NOT NULL DEFAULT '',
  `bank_account`   VARCHAR(64) NOT NULL DEFAULT '' COMMENT '加密存储',
  `settle_type`    TINYINT     NOT NULL DEFAULT 1 COMMENT '1银行卡 2微信 3支付宝',
  `created_at`     DATETIME(3) NOT NULL,
  `updated_at`     DATETIME(3) NOT NULL,
  PRIMARY KEY (`merchant_id`)
) ENGINE=InnoDB COMMENT='商户结算账户';

-- 资金账户余额（快照）。真相来源是 account_flow，本表只做加速与校验
CREATE TABLE IF NOT EXISTS `account_balance` (
  `account_type` TINYINT     NOT NULL COMMENT '1买家 2商家 3平台佣金 4平台手续费',
  `account_id`   BIGINT      NOT NULL COMMENT '商家ID；平台账户填 0',
  `available`    BIGINT      NOT NULL DEFAULT 0 COMMENT '可结算金额(分)',
  `frozen`       BIGINT      NOT NULL DEFAULT 0 COMMENT '冻结金额(分)，退款中/纠纷中',
  `total_in`     BIGINT      NOT NULL DEFAULT 0,
  `total_out`    BIGINT      NOT NULL DEFAULT 0,
  `version`      BIGINT      NOT NULL DEFAULT 0,
  `updated_at`   DATETIME(3) NOT NULL,
  PRIMARY KEY (`account_type`, `account_id`),
  CONSTRAINT `ck_balance_nonneg` CHECK (`available` >= 0 AND `frozen` >= 0)
) ENGINE=InnoDB COMMENT='资金账户余额快照';

-- ---------------------------------------------------------------------------
-- 2. 账号与权限（买家/商家/平台三套主体，共用一张表 + user_type 区分）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `users` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `user_no`       VARCHAR(32)  NOT NULL,
  `user_type`     TINYINT      NOT NULL COMMENT '1买家 2商家 3平台',
  `merchant_id`   BIGINT       NOT NULL DEFAULT 0 COMMENT 'user_type=2 时必填，租户隔离依据',
  `username`      VARCHAR(64)  NOT NULL,
  `password_hash` VARCHAR(255) NOT NULL COMMENT 'pbkdf2_sha256$iterations$salt$hash',
  `nickname`      VARCHAR(64)  NOT NULL DEFAULT '',
  `phone`         VARCHAR(32)  NOT NULL DEFAULT '',
  `status`        TINYINT      NOT NULL DEFAULT 1 COMMENT '0禁用 1正常',
  `created_at`    DATETIME(3)  NOT NULL,
  `updated_at`    DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_user_no` (`user_no`),
  UNIQUE KEY `uk_username_type` (`username`, `user_type`),
  KEY `idx_merchant` (`merchant_id`)
) ENGINE=InnoDB COMMENT='账号（买家/商家/平台）';

CREATE TABLE IF NOT EXISTS `role` (
  `id`          BIGINT      NOT NULL AUTO_INCREMENT,
  `code`        VARCHAR(64) NOT NULL,
  `name`        VARCHAR(64) NOT NULL,
  `scope`       TINYINT     NOT NULL COMMENT '1买家 2商家 3平台',
  `created_at`  DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_code_scope` (`code`, `scope`)
) ENGINE=InnoDB COMMENT='角色';

CREATE TABLE IF NOT EXISTS `permission` (
  `id`    BIGINT      NOT NULL AUTO_INCREMENT,
  `code`  VARCHAR(64) NOT NULL COMMENT 'resource:action，如 order:ship',
  `name`  VARCHAR(64) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_code` (`code`)
) ENGINE=InnoDB COMMENT='权限点';

CREATE TABLE IF NOT EXISTS `user_role` (
  `user_id` BIGINT NOT NULL,
  `role_id` BIGINT NOT NULL,
  PRIMARY KEY (`user_id`, `role_id`)
) ENGINE=InnoDB COMMENT='用户角色';

CREATE TABLE IF NOT EXISTS `role_permission` (
  `role_id`       BIGINT NOT NULL,
  `permission_id` BIGINT NOT NULL,
  PRIMARY KEY (`role_id`, `permission_id`)
) ENGINE=InnoDB COMMENT='角色权限';

-- ---------------------------------------------------------------------------
-- 3. 商品域
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `category` (
  `id`         BIGINT      NOT NULL AUTO_INCREMENT,
  `parent_id`  BIGINT      NOT NULL DEFAULT 0,
  `name`       VARCHAR(64) NOT NULL,
  `level`      TINYINT     NOT NULL DEFAULT 1,
  `sort`       INT         NOT NULL DEFAULT 0,
  `commission_rate` DECIMAL(6,4) DEFAULT NULL COMMENT '类目佣金率，NULL 表示继承商家',
  `status`     TINYINT     NOT NULL DEFAULT 1,
  `created_at` DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_parent` (`parent_id`)
) ENGINE=InnoDB COMMENT='类目';

CREATE TABLE IF NOT EXISTS `brand` (
  `id`         BIGINT      NOT NULL AUTO_INCREMENT,
  `name`       VARCHAR(64) NOT NULL,
  `logo`       VARCHAR(255) NOT NULL DEFAULT '',
  `created_at` DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB COMMENT='品牌';

CREATE TABLE IF NOT EXISTS `spu` (
  `id`          BIGINT       NOT NULL AUTO_INCREMENT,
  `spu_no`      VARCHAR(32)  NOT NULL,
  `merchant_id` BIGINT       NOT NULL COMMENT '租户列',
  `category_id` BIGINT       NOT NULL,
  `brand_id`    BIGINT       NOT NULL DEFAULT 0,
  `title`       VARCHAR(255) NOT NULL,
  `subtitle`    VARCHAR(255) NOT NULL DEFAULT '',
  `main_image`  VARCHAR(255) NOT NULL DEFAULT '',
  `detail`      MEDIUMTEXT   COMMENT '富文本，入库前做 XSS 白名单过滤',
  `status`      TINYINT      NOT NULL DEFAULT 0 COMMENT '0草稿 1待审 2上架 3下架 4审核驳回',
  `created_at`  DATETIME(3)  NOT NULL,
  `updated_at`  DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_spu_no` (`spu_no`),
  KEY `idx_merchant_status` (`merchant_id`, `status`),
  KEY `idx_category` (`category_id`)
) ENGINE=InnoDB COMMENT='商品SPU';

CREATE TABLE IF NOT EXISTS `sku` (
  `id`          BIGINT       NOT NULL AUTO_INCREMENT,
  `sku_no`      VARCHAR(32)  NOT NULL,
  `spu_id`      BIGINT       NOT NULL,
  `merchant_id` BIGINT       NOT NULL COMMENT '冗余租户列，避免列表查询 join',
  `spec`        JSON         COMMENT '规格快照 {"颜色":"黑","容量":"256G"}',
  `spec_text`   VARCHAR(255) NOT NULL DEFAULT '',
  `price`       BIGINT       NOT NULL COMMENT '售价(分)',
  `market_price` BIGINT      NOT NULL DEFAULT 0 COMMENT '划线价(分)',
  `image`       VARCHAR(255) NOT NULL DEFAULT '',
  `status`      TINYINT      NOT NULL DEFAULT 1 COMMENT '0停用 1启用',
  `created_at`  DATETIME(3)  NOT NULL,
  `updated_at`  DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_sku_no` (`sku_no`),
  KEY `idx_spu` (`spu_id`),
  KEY `idx_merchant` (`merchant_id`),
  CONSTRAINT `ck_sku_price` CHECK (`price` >= 0)
) ENGINE=InnoDB COMMENT='商品SKU';

-- 三态库存：available = total - locked - sold
CREATE TABLE IF NOT EXISTS `sku_stock` (
  `sku_id`     BIGINT      NOT NULL,
  `merchant_id` BIGINT     NOT NULL,
  `total`      INT         NOT NULL DEFAULT 0 COMMENT '总库存',
  `locked`     INT         NOT NULL DEFAULT 0 COMMENT '已锁定（下单未支付）',
  `sold`       INT         NOT NULL DEFAULT 0 COMMENT '已售出（支付成功）',
  `warning_qty` INT        NOT NULL DEFAULT 0 COMMENT '库存预警线',
  `updated_at` DATETIME(3) NOT NULL,
  PRIMARY KEY (`sku_id`),
  KEY `idx_merchant` (`merchant_id`),
  CONSTRAINT `ck_stock_nonneg` CHECK (`total` >= 0 AND `locked` >= 0 AND `sold` >= 0),
  CONSTRAINT `ck_stock_sum` CHECK (`total` >= `locked` + `sold`)
) ENGINE=InnoDB COMMENT='SKU库存三态';

-- 库存流水：每次变动必须有记录，uk_biz 作为幂等最后一道保险
CREATE TABLE IF NOT EXISTS `stock_log` (
  `id`           BIGINT      NOT NULL AUTO_INCREMENT,
  `sku_id`       BIGINT      NOT NULL,
  `merchant_id`  BIGINT      NOT NULL,
  `biz_type`     VARCHAR(24) NOT NULL COMMENT 'ORDER_LOCK/ORDER_PAY/ORDER_CANCEL/REFUND/ADJUST',
  `biz_no`       VARCHAR(64) NOT NULL COMMENT '订单号/操作单号',
  `delta_total`  INT         NOT NULL DEFAULT 0,
  `delta_locked` INT         NOT NULL DEFAULT 0,
  `delta_sold`   INT         NOT NULL DEFAULT 0,
  `created_at`   DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_biz` (`biz_type`, `biz_no`, `sku_id`),
  KEY `idx_sku_time` (`sku_id`, `created_at`)
) ENGINE=InnoDB COMMENT='库存流水';

-- ---------------------------------------------------------------------------
-- 4. 购物车
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `cart_item` (
  `id`          BIGINT      NOT NULL AUTO_INCREMENT,
  `buyer_id`    BIGINT      NOT NULL,
  `merchant_id` BIGINT      NOT NULL,
  `sku_id`      BIGINT      NOT NULL,
  `qty`         INT         NOT NULL,
  `checked`     TINYINT     NOT NULL DEFAULT 1,
  `created_at`  DATETIME(3) NOT NULL,
  `updated_at`  DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_buyer_sku` (`buyer_id`, `sku_id`),
  KEY `idx_buyer` (`buyer_id`)
) ENGINE=InnoDB COMMENT='购物车';

-- ---------------------------------------------------------------------------
-- 5. 交易域：父子订单
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `parent_order` (
  `id`              BIGINT      NOT NULL AUTO_INCREMENT,
  `order_no`        VARCHAR(32) NOT NULL,
  `buyer_id`        BIGINT      NOT NULL,
  `client_token`    VARCHAR(64) NOT NULL COMMENT '幂等键，由客户端生成',
  `goods_amount`    BIGINT      NOT NULL COMMENT '商品总额(分)',
  `discount_amount` BIGINT      NOT NULL DEFAULT 0 COMMENT '总优惠(分)',
  `freight_amount`  BIGINT      NOT NULL DEFAULT 0 COMMENT '总运费(分)',
  `pay_amount`      BIGINT      NOT NULL COMMENT '应付(分) = goods - discount + freight',
  `status`          TINYINT     NOT NULL COMMENT '见 app/domain/state_machine.py',
  `remark`          VARCHAR(255) NOT NULL DEFAULT '',
  `expire_at`       DATETIME(3) NOT NULL COMMENT '支付超时时间',
  `paid_at`         DATETIME(3) DEFAULT NULL,
  `created_at`      DATETIME(3) NOT NULL,
  `updated_at`      DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_order_no` (`order_no`),
  UNIQUE KEY `uk_client_token` (`buyer_id`, `client_token`),
  KEY `idx_buyer_time` (`buyer_id`, `created_at` DESC),
  KEY `idx_status_expire` (`status`, `expire_at`),
  CONSTRAINT `ck_po_amount` CHECK (`pay_amount` = `goods_amount` - `discount_amount` + `freight_amount`)
) ENGINE=InnoDB COMMENT='父订单（用户视角）';

CREATE TABLE IF NOT EXISTS `sub_order` (
  `id`                BIGINT      NOT NULL AUTO_INCREMENT,
  `sub_order_no`      VARCHAR(32) NOT NULL,
  `parent_order_no`   VARCHAR(32) NOT NULL,
  `merchant_id`       BIGINT      NOT NULL,
  `goods_amount`      BIGINT      NOT NULL,
  `discount_amount`   BIGINT      NOT NULL DEFAULT 0 COMMENT '分摊到的优惠',
  `freight_amount`    BIGINT      NOT NULL DEFAULT 0,
  `pay_amount`        BIGINT      NOT NULL,
  `commission_rate`   DECIMAL(6,4) NOT NULL COMMENT '下单时快照的佣金率',
  `commission_amount` BIGINT      NOT NULL DEFAULT 0 COMMENT '平台佣金，下单时算好，结算不再重算',
  `merchant_receivable` BIGINT    NOT NULL DEFAULT 0 COMMENT '商家应收 = pay - commission',
  `status`            TINYINT     NOT NULL,
  `shipped_at`        DATETIME(3) DEFAULT NULL,
  `received_at`       DATETIME(3) DEFAULT NULL,
  `completed_at`      DATETIME(3) DEFAULT NULL COMMENT '售后期起算点，结算依赖它',
  `created_at`        DATETIME(3) NOT NULL,
  `updated_at`        DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_sub_order_no` (`sub_order_no`),
  KEY `idx_merchant_time` (`merchant_id`, `created_at` DESC),
  KEY `idx_parent` (`parent_order_no`),
  KEY `idx_status_time` (`status`, `created_at`),
  CONSTRAINT `ck_so_amount` CHECK (`pay_amount` = `goods_amount` - `discount_amount` + `freight_amount`),
  CONSTRAINT `ck_so_discount` CHECK (`discount_amount` >= 0 AND `discount_amount` <= `goods_amount`)
) ENGINE=InnoDB COMMENT='子订单（商家视角，各自履约）';

CREATE TABLE IF NOT EXISTS `order_item` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `sub_order_no`  VARCHAR(32)  NOT NULL,
  `parent_order_no` VARCHAR(32) NOT NULL,
  `merchant_id`   BIGINT       NOT NULL,
  `sku_id`        BIGINT       NOT NULL,
  `spu_id`        BIGINT       NOT NULL,
  `sku_no`        VARCHAR(32)  NOT NULL,
  `title`         VARCHAR(255) NOT NULL COMMENT '下单时快照',
  `spec_text`     VARCHAR(255) NOT NULL DEFAULT '',
  `image`         VARCHAR(255) NOT NULL DEFAULT '',
  `unit_price`    BIGINT       NOT NULL COMMENT '快照单价(分)',
  `qty`           INT          NOT NULL,
  `share_discount` BIGINT      NOT NULL DEFAULT 0 COMMENT '分摊到本行的优惠(分)',
  `amount`        BIGINT       NOT NULL COMMENT '本行小计 = unit_price*qty - share_discount',
  `created_at`    DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_sub_order` (`sub_order_no`),
  KEY `idx_parent` (`parent_order_no`),
  CONSTRAINT `ck_item_qty` CHECK (`qty` > 0)
) ENGINE=InnoDB COMMENT='订单明细（快照）';

CREATE TABLE IF NOT EXISTS `order_status_log` (
  `id`           BIGINT      NOT NULL AUTO_INCREMENT,
  `order_no`     VARCHAR(32) NOT NULL,
  `order_type`   TINYINT     NOT NULL COMMENT '1父单 2子单',
  `from_status`  TINYINT     NOT NULL,
  `to_status`    TINYINT     NOT NULL,
  `operator_id`  BIGINT      NOT NULL DEFAULT 0,
  `operator_type` TINYINT    NOT NULL DEFAULT 0 COMMENT '1买家 2商家 3平台 4系统',
  `remark`       VARCHAR(255) NOT NULL DEFAULT '',
  `created_at`   DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_order` (`order_no`, `created_at`)
) ENGINE=InnoDB COMMENT='订单状态流转日志';

-- ---------------------------------------------------------------------------
-- 6. 支付单（本次只做本地记账，不接渠道；渠道适配器后续接入）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `payment` (
  `id`             BIGINT      NOT NULL AUTO_INCREMENT,
  `payment_no`     VARCHAR(32) NOT NULL,
  `parent_order_no` VARCHAR(32) NOT NULL,
  `buyer_id`       BIGINT      NOT NULL,
  `amount`         BIGINT      NOT NULL,
  `channel`        VARCHAR(16) NOT NULL DEFAULT 'MOCK' COMMENT 'MOCK/WECHAT/ALIPAY，本次只用 MOCK',
  `channel_txn_id` VARCHAR(64) DEFAULT NULL,
  `status`         TINYINT     NOT NULL DEFAULT 0 COMMENT '0待支付 1支付中 2成功 3失败 4已关闭',
  `paid_at`        DATETIME(3) DEFAULT NULL,
  `version`        BIGINT      NOT NULL DEFAULT 0,
  `created_at`     DATETIME(3) NOT NULL,
  `updated_at`     DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_payment_no` (`payment_no`),
  UNIQUE KEY `uk_channel_txn` (`channel`, `channel_txn_id`),
  KEY `idx_parent` (`parent_order_no`)
) ENGINE=InnoDB COMMENT='支付单（本地）';

-- ---------------------------------------------------------------------------
-- 7. 营销域：优惠券（平台券 / 店铺券）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `coupon_template` (
  `id`            BIGINT      NOT NULL AUTO_INCREMENT,
  `name`          VARCHAR(128) NOT NULL,
  `scope`         TINYINT     NOT NULL COMMENT '1平台券 2店铺券',
  `merchant_id`   BIGINT      NOT NULL DEFAULT 0 COMMENT '店舖券归属商户，平台券填 0',
  `type`          TINYINT     NOT NULL COMMENT '1满减 2折扣',
  `threshold`     BIGINT      NOT NULL DEFAULT 0 COMMENT '满多少可用(分)',
  `discount`      BIGINT      NOT NULL DEFAULT 0 COMMENT '减免金额(分)，type=1 时有效',
  `discount_rate` DECIMAL(5,4) DEFAULT NULL COMMENT '折扣率，type=2 时有效',
  `total_qty`     INT         NOT NULL DEFAULT 0,
  `issued_qty`    INT         NOT NULL DEFAULT 0,
  `start_at`      DATETIME(3) NOT NULL,
  `end_at`        DATETIME(3) NOT NULL,
  `status`        TINYINT     NOT NULL DEFAULT 1,
  `created_at`    DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_scope_merchant` (`scope`, `merchant_id`)
) ENGINE=InnoDB COMMENT='优惠券模板';

CREATE TABLE IF NOT EXISTS `coupon` (
  `id`          BIGINT      NOT NULL AUTO_INCREMENT,
  `coupon_no`   VARCHAR(32) NOT NULL,
  `template_id` BIGINT      NOT NULL,
  `scope`       TINYINT     NOT NULL COMMENT '冗余，1平台券 2店铺券',
  `merchant_id` BIGINT      NOT NULL DEFAULT 0,
  `buyer_id`    BIGINT      NOT NULL,
  `status`      TINYINT     NOT NULL DEFAULT 0 COMMENT '0未使用 1已使用 2已过期 3已锁定',
  `used_order_no` VARCHAR(32) DEFAULT NULL,
  `used_at`     DATETIME(3) DEFAULT NULL,
  `start_at`    DATETIME(3) NOT NULL,
  `end_at`      DATETIME(3) NOT NULL,
  `created_at`  DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_coupon_no` (`coupon_no`),
  KEY `idx_buyer_status` (`buyer_id`, `status`),
  KEY `idx_template` (`template_id`)
) ENGINE=InnoDB COMMENT='优惠券实例';

-- ---------------------------------------------------------------------------
-- 8. 结算域
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `account_flow` (
  `id`            BIGINT      NOT NULL AUTO_INCREMENT,
  `account_type`  TINYINT     NOT NULL COMMENT '1买家 2商家 3平台佣金 4平台手续费',
  `account_id`    BIGINT      NOT NULL,
  `direction`     TINYINT     NOT NULL COMMENT '1收入 -1支出',
  `amount`        BIGINT      NOT NULL,
  `biz_type`      VARCHAR(24) NOT NULL COMMENT 'PAY/COMMISSION/SETTLE/REFUND/ADJUST',
  `biz_no`        VARCHAR(64) NOT NULL,
  `balance_after` BIGINT      NOT NULL COMMENT '变动后余额快照，审计用',
  `created_at`    DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_idem` (`biz_type`, `biz_no`, `account_type`, `account_id`),
  KEY `idx_account_time` (`account_type`, `account_id`, `created_at`)
) ENGINE=InnoDB COMMENT='资金流水（复式记账，唯一真相）';

CREATE TABLE IF NOT EXISTS `settlement_bill` (
  `id`             BIGINT      NOT NULL AUTO_INCREMENT,
  `bill_no`        VARCHAR(32) NOT NULL,
  `merchant_id`    BIGINT      NOT NULL,
  `period_start`   DATE        NOT NULL,
  `period_end`     DATE        NOT NULL,
  `gmv`            BIGINT      NOT NULL DEFAULT 0 COMMENT '本期成交额(分)',
  `commission`     BIGINT      NOT NULL DEFAULT 0,
  `refund_amount`  BIGINT      NOT NULL DEFAULT 0 COMMENT '本期退款，含跨期冲正',
  `platform_fee`   BIGINT      NOT NULL DEFAULT 0,
  `settle_amount`  BIGINT      NOT NULL DEFAULT 0 COMMENT '应结 = gmv - commission - refund - fee',
  `frozen_amount`  BIGINT      NOT NULL DEFAULT 0 COMMENT '冻结不计入本期',
  `status`         TINYINT     NOT NULL DEFAULT 0 COMMENT '0待确认 1商家已确认 2已打款 3已驳回',
  `paid_at`        DATETIME(3) DEFAULT NULL,
  `paid_voucher`   VARCHAR(255) NOT NULL DEFAULT '' COMMENT '打款凭证',
  `created_at`     DATETIME(3) NOT NULL,
  `updated_at`     DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_bill_no` (`bill_no`),
  UNIQUE KEY `uk_merchant_period` (`merchant_id`, `period_start`, `period_end`),
  KEY `idx_merchant_status` (`merchant_id`, `status`)
) ENGINE=InnoDB COMMENT='结算单';

CREATE TABLE IF NOT EXISTS `settlement_detail` (
  `id`             BIGINT      NOT NULL AUTO_INCREMENT,
  `bill_no`        VARCHAR(32) NOT NULL,
  `sub_order_no`   VARCHAR(32) NOT NULL,
  `merchant_id`    BIGINT      NOT NULL,
  `gmv`            BIGINT      NOT NULL,
  `commission`     BIGINT      NOT NULL,
  `refund_amount`  BIGINT      NOT NULL DEFAULT 0,
  `settle_amount`  BIGINT      NOT NULL,
  `item_type`      TINYINT     NOT NULL DEFAULT 1 COMMENT '1正常结算 2退款冲正',
  `created_at`     DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_bill_order` (`bill_no`, `sub_order_no`, `item_type`),
  KEY `idx_order` (`sub_order_no`)
) ENGINE=InnoDB COMMENT='结算明细';

-- ---------------------------------------------------------------------------
-- 9. 基础设施：Outbox / 幂等 / 号段 / 操作日志
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `outbox` (
  `id`            BIGINT      NOT NULL AUTO_INCREMENT,
  `event_type`    VARCHAR(48) NOT NULL,
  `aggregate_id`  VARCHAR(64) NOT NULL,
  `payload`       JSON        NOT NULL,
  `status`        TINYINT     NOT NULL DEFAULT 0 COMMENT '0待投递 1已投递 2失败',
  `retry_count`   INT         NOT NULL DEFAULT 0,
  `next_retry_at` DATETIME(3) NOT NULL,
  `created_at`    DATETIME(3) NOT NULL,
  `delivered_at`  DATETIME(3) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_pending` (`status`, `next_retry_at`)
) ENGINE=InnoDB COMMENT='本地消息表';

CREATE TABLE IF NOT EXISTS `consumed_message` (
  `message_id` VARCHAR(64) NOT NULL,
  `consumer`   VARCHAR(64) NOT NULL,
  `created_at` DATETIME(3) NOT NULL,
  PRIMARY KEY (`message_id`, `consumer`)
) ENGINE=InnoDB COMMENT='消费幂等表';

CREATE TABLE IF NOT EXISTS `idempotency_key` (
  `idem_key`   VARCHAR(64) NOT NULL,
  `scene`      VARCHAR(32) NOT NULL,
  `user_id`    BIGINT      NOT NULL DEFAULT 0,
  `response`   JSON        DEFAULT NULL COMMENT '完成后的响应体缓存',
  `status`     TINYINT     NOT NULL DEFAULT 0 COMMENT '0处理中 1已完成',
  `created_at` DATETIME(3) NOT NULL,
  PRIMARY KEY (`idem_key`, `scene`)
) ENGINE=InnoDB COMMENT='接口幂等键';

CREATE TABLE IF NOT EXISTS `seq` (
  `name`       VARCHAR(32) NOT NULL,
  `next_val`   BIGINT      NOT NULL DEFAULT 1,
  `step`       INT         NOT NULL DEFAULT 1000,
  `updated_at` DATETIME(3) NOT NULL,
  PRIMARY KEY (`name`)
) ENGINE=InnoDB COMMENT='号段发号器';

CREATE TABLE IF NOT EXISTS `operation_log` (
  `id`          BIGINT      NOT NULL AUTO_INCREMENT,
  `operator_id` BIGINT      NOT NULL,
  `operator_type` TINYINT   NOT NULL,
  `merchant_id` BIGINT      NOT NULL DEFAULT 0,
  `action`      VARCHAR(64) NOT NULL,
  `target`      VARCHAR(128) NOT NULL DEFAULT '',
  `before`      JSON        DEFAULT NULL,
  `after`       JSON        DEFAULT NULL,
  `reason`      VARCHAR(255) NOT NULL DEFAULT '',
  `ip`          VARCHAR(64) NOT NULL DEFAULT '',
  `created_at`  DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_operator_time` (`operator_id`, `created_at`),
  KEY `idx_action` (`action`)
) ENGINE=InnoDB COMMENT='操作审计日志';
