-- ===========================================================================
-- 003 收货地址：买家地址簿 + 订单收件人快照
--
-- 设计要点：
--   1. 地址簿（buyer_address）可改可删，但**订单绝不能读它**。
--      order_receiver 是下单瞬间的快照（收到商品时的收件人信息属于交易凭证，
--      买家事后改地址簿不能改变历史订单的收件人），与 order_item 的商品快照同理。
--   2. 快照挂在父单上，不挂在子单：一个父单只对应一次配送决策；
--      子单（商家视角）通过 parent_order_no 关联读取，避免同父单多商家各存一份不一致。
--   3. 省市区存文本而非行政编码：编码版本会变（撤县设区），历史订单要能原样打单。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS `buyer_address` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `buyer_id`      BIGINT       NOT NULL,
  `receiver_name` VARCHAR(64)  NOT NULL COMMENT '收件人',
  `phone`         VARCHAR(32)  NOT NULL COMMENT '手机号，明文存储，展示时脱敏',
  `province`      VARCHAR(32)  NOT NULL,
  `city`          VARCHAR(32)  NOT NULL,
  `district`      VARCHAR(32)  NOT NULL DEFAULT '',
  `detail`        VARCHAR(255) NOT NULL COMMENT '详细地址（街道门牌）',
  `is_default`    TINYINT      NOT NULL DEFAULT 0 COMMENT '1默认地址，同一买家最多一条',
  `deleted`       TINYINT      NOT NULL DEFAULT 0 COMMENT '软删，保留历史可追溯',
  `created_at`    DATETIME(3)  NOT NULL,
  `updated_at`    DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_buyer` (`buyer_id`, `deleted`, `is_default` DESC),
  CONSTRAINT `ck_addr_default` CHECK (`is_default` IN (0, 1)),
  CONSTRAINT `ck_addr_deleted` CHECK (`deleted` IN (0, 1))
) ENGINE=InnoDB COMMENT='买家收货地址簿';

CREATE TABLE IF NOT EXISTS `order_receiver` (
  `id`               BIGINT       NOT NULL AUTO_INCREMENT,
  `parent_order_no`  VARCHAR(32)  NOT NULL,
  `buyer_id`         BIGINT       NOT NULL,
  `receiver_name`    VARCHAR(64)  NOT NULL,
  `phone`            VARCHAR(32)  NOT NULL,
  `province`         VARCHAR(32)  NOT NULL,
  `city`             VARCHAR(32)  NOT NULL,
  `district`         VARCHAR(32)  NOT NULL DEFAULT '',
  `detail`           VARCHAR(255) NOT NULL,
  `source_address_id` BIGINT      DEFAULT NULL COMMENT '来源地址簿ID，仅作溯源，地址簿删除后不置空',
  `created_at`       DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_parent_order` (`parent_order_no`),
  KEY `idx_buyer` (`buyer_id`),
  CONSTRAINT `ck_rcv_phone` CHECK (CHAR_LENGTH(`phone`) >= 6)
) ENGINE=InnoDB COMMENT='订单收件人快照（下单时冻结，永不回查地址簿）';
