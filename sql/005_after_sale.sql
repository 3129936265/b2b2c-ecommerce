-- ===========================================================================
-- 005 售后退款：售后工单 + 退款单
--
-- 为什么工单和退款单必须分开：
--   工单记录「买家想要什么、商家怎么判的」（可驳回、可撤销，是流程）；
--   退款单记录「钱真的退出去了」（不可逆，是资金凭证）。
--   合成一张表就会出现"被驳回的申请里躺着一条成功退款"这种自相矛盾的数据。
--
-- 为什么一张子单只能有一个进行中的工单：
--   同一子单可以被重复申请退款，不挡住就会出现两次退款把钱退超。
--   MySQL 没有部分唯一索引，所以用 active_key 这个技巧：
--     进行中     active_key = 'ACTIVE'      → 唯一键 uk_sub_active 只允许一条
--     已关闭/拒绝/撤销/完成  active_key = 'CLOSED#<工单号>'  → 互不冲突，允许下次申请
--   注意 active_key 必须在「关闭工单」的同一个事务里改写，否则并发下会漏挡。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS `after_sale` (
  `id`             BIGINT       NOT NULL AUTO_INCREMENT,
  `after_sale_no`  VARCHAR(32)  NOT NULL,
  `sub_order_no`   VARCHAR(32)  NOT NULL,
  `parent_order_no` VARCHAR(32) NOT NULL,
  `buyer_id`       BIGINT       NOT NULL,
  `merchant_id`    BIGINT       NOT NULL,
  `type`           TINYINT      NOT NULL COMMENT '1仅退款 2退货退款',
  `reason_code`    VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '质量问题/少件/未收到/不想要…',
  `reason_text`    VARCHAR(500) NOT NULL DEFAULT '',
  `description`    VARCHAR(1000) NOT NULL DEFAULT '',
  `apply_amount`   BIGINT       NOT NULL COMMENT '申请退款金额(分)，仅退款可部分',
  `refund_amount`  BIGINT       NOT NULL DEFAULT 0 COMMENT '实际退款金额(分)，以退款单为准',
  `status`         TINYINT      NOT NULL DEFAULT 10
                   COMMENT '10待商家审核 20待买家退货 30待商家收货 40退款处理中 50已完成 60已拒绝 70已撤销',
  `active_key`     VARCHAR(48)  NOT NULL DEFAULT 'ACTIVE'
                   COMMENT '进行中=ACTIVE；关闭后改为 CLOSED#<工单号>，让唯一键放行下一次申请',
  `reject_reason`  VARCHAR(500) NOT NULL DEFAULT '',
  `return_company` VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '买家退货物流公司',
  `return_no`      VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '买家退货物流单号',
  `refund_no`      VARCHAR(32)  DEFAULT NULL COMMENT '退款单号，执行退款后回填',
  `sub_status_before` TINYINT   NOT NULL COMMENT '申请前的子单状态，驳回/撤销要按它回退',
  `applied_at`     DATETIME(3)  NOT NULL,
  `audited_at`     DATETIME(3)  DEFAULT NULL,
  `returned_at`    DATETIME(3)  DEFAULT NULL,
  `received_at`    DATETIME(3)  DEFAULT NULL COMMENT '商家确认收到退货',
  `finished_at`    DATETIME(3)  DEFAULT NULL,
  `created_at`     DATETIME(3)  NOT NULL,
  `updated_at`     DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_after_sale_no` (`after_sale_no`),
  UNIQUE KEY `uk_sub_active` (`sub_order_no`, `active_key`),
  KEY `idx_buyer_time` (`buyer_id`, `created_at` DESC),
  KEY `idx_merchant_status` (`merchant_id`, `status`, `created_at`),
  KEY `idx_status_time` (`status`, `created_at`),
  CONSTRAINT `ck_as_amount` CHECK (`apply_amount` > 0),
  CONSTRAINT `ck_as_type` CHECK (`type` IN (1, 2))
) ENGINE=InnoDB COMMENT='售后工单（买家申请，商家审核）';

CREATE TABLE IF NOT EXISTS `refund` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT,
  `refund_no`     VARCHAR(32)  NOT NULL,
  `after_sale_no` VARCHAR(32)  NOT NULL,
  `sub_order_no`  VARCHAR(32)  NOT NULL,
  `parent_order_no` VARCHAR(32) NOT NULL,
  `merchant_id`   BIGINT       NOT NULL,
  `buyer_id`      BIGINT       NOT NULL,
  `amount`        BIGINT       NOT NULL COMMENT '退款金额(分)',
  `channel`       TINYINT      NOT NULL DEFAULT 1 COMMENT '1原路退回 2余额 3线下',
  `status`        TINYINT      NOT NULL DEFAULT 0 COMMENT '0处理中 1成功 2失败',
  `fail_reason`   VARCHAR(500) NOT NULL DEFAULT '',
  `requested_at`  DATETIME(3)  NOT NULL,
  `finished_at`   DATETIME(3)  DEFAULT NULL,
  `created_at`    DATETIME(3)  NOT NULL,
  `updated_at`    DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_refund_no` (`refund_no`),
  -- 一个工单只能对应一张退款单：重复执行退款在 DB 层就被挡住
  UNIQUE KEY `uk_after_sale` (`after_sale_no`),
  KEY `idx_sub_order` (`sub_order_no`),
  KEY `idx_merchant_time` (`merchant_id`, `created_at`),
  CONSTRAINT `ck_refund_amount` CHECK (`amount` > 0)
) ENGINE=InnoDB COMMENT='退款单（资金凭证，不可逆）';
