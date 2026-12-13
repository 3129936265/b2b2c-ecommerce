-- 秒杀（P2）：活动、活动商品、限购台账
--
-- 设计取舍：
-- 1) 活动配额 quota 与 SKU 的总库存两回事：quota 是"这次活动最多卖几件"，
--    必须 <= sku_stock.total。库存三态仍由 sku_stock 记账，活动表不重复维护"已卖"计数器
--    —— 那种冗余计数迟早和 stock_log 对不上，而且对不上的时候没人知道该信谁。
-- 2) 限购必须落库（flash_sale_quota），不能只放 Redis：Redis 是缓存，会被 flush、
--    会过期、会重建，靠它守限购规则等于没有规则。Redis 那层只是"挡流量"。
-- 3) 所有"开始/结束"都用时间戳判定，不依赖定时任务改 status。
--    定时任务漏跑一次，活动就永远"进行中"——这是线上事故的常见来源。

CREATE TABLE IF NOT EXISTS `flash_sale` (
  `id`             BIGINT       NOT NULL AUTO_INCREMENT,
  `activity_no`    VARCHAR(32)  NOT NULL COMMENT '业务单号，对外暴露',
  `name`           VARCHAR(64)  NOT NULL,
  `merchant_id`    BIGINT       NOT NULL DEFAULT 0 COMMENT '0=平台级活动',
  `start_at`       DATETIME(3)  NOT NULL,
  `end_at`         DATETIME(3)  NOT NULL,
  `status`         TINYINT      NOT NULL DEFAULT 1 COMMENT '0草稿 1待开始 2进行中 3已结束 4已取消',
  `per_user_limit` INT          NOT NULL DEFAULT 1 COMMENT '每人限购件数（活动级默认值）',
  `rate_per_sec`   INT          NOT NULL DEFAULT 5 COMMENT '每人每秒允许请求数（令牌桶速率）',
  `burst`          INT          NOT NULL DEFAULT 5 COMMENT '令牌桶容量（允许的瞬时突发）',
  `created_at`     DATETIME(3)  NOT NULL,
  `updated_at`     DATETIME(3)  NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_activity_no` (`activity_no`),
  KEY `idx_window` (`status`, `start_at`, `end_at`),
  CONSTRAINT `ck_flash_window` CHECK (`end_at` > `start_at`),
  CONSTRAINT `ck_flash_limit`  CHECK (`per_user_limit` >= 1)
) ENGINE=InnoDB COMMENT='秒杀活动';

CREATE TABLE IF NOT EXISTS `flash_sale_sku` (
  `id`             BIGINT      NOT NULL AUTO_INCREMENT,
  `activity_id`    BIGINT      NOT NULL,
  `sku_id`         BIGINT      NOT NULL,
  `flash_price`    BIGINT      NOT NULL COMMENT '秒杀价(分)，必须 <= sku.price',
  `quota`          INT         NOT NULL COMMENT '活动配额（<= sku_stock.total）',
  `consumed`       INT         NOT NULL DEFAULT 0 COMMENT '已占用件数（含未支付；取消/超时回退）',
  `per_user_limit` INT         NOT NULL DEFAULT 0 COMMENT '0=继承活动默认值',
  `sort_no`        INT         NOT NULL DEFAULT 0,
  `created_at`     DATETIME(3) NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_activity_sku` (`activity_id`, `sku_id`),
  KEY `idx_sku` (`sku_id`),
  CONSTRAINT `ck_flash_sku_price` CHECK (`flash_price` >= 0),
  CONSTRAINT `ck_flash_sku_quota` CHECK (`quota` >= 0 AND `consumed` >= 0)
) ENGINE=InnoDB COMMENT='秒杀活动商品';

-- 限购台账：(活动, SKU, 买家) 一行，qty 累加。
-- 用"条件更新 + 行锁"保证并发下不会突破限购，不依赖 Redis 计数。
CREATE TABLE IF NOT EXISTS `flash_sale_quota` (
  `activity_id` BIGINT      NOT NULL,
  `sku_id`      BIGINT      NOT NULL,
  `buyer_id`    BIGINT      NOT NULL,
  `qty`         INT         NOT NULL DEFAULT 0 COMMENT '该买家已占用件数（含未支付）',
  `updated_at`  DATETIME(3) NOT NULL,
  PRIMARY KEY (`activity_id`, `sku_id`, `buyer_id`),
  CONSTRAINT `ck_flash_quota_qty` CHECK (`qty` >= 0)
) ENGINE=InnoDB COMMENT='秒杀限购台账';

-- 秒杀成交归属：订单被取消/超时关单时，要能把 Redis 预扣的名额按 (活动, SKU) 还回去。
-- 靠 sku_id 反查活动是不可靠的（同一个 SKU 可能同时出现在多个活动里）。
CREATE TABLE IF NOT EXISTS `flash_sale_order` (
  `order_no`    VARCHAR(32) NOT NULL,
  `activity_id` BIGINT      NOT NULL,
  `sku_id`      BIGINT      NOT NULL,
  `buyer_id`    BIGINT      NOT NULL,
  `qty`         INT         NOT NULL,
  `created_at`  DATETIME(3) NOT NULL,
  PRIMARY KEY (`order_no`),
  KEY `idx_activity` (`activity_id`, `sku_id`)
) ENGINE=InnoDB COMMENT='秒杀订单归属（用于取消回补名额）';
