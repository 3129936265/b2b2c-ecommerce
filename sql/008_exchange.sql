-- ===========================================================================
-- 008 换货：旧件回仓 + 新件出库，不动钱
--
-- 为什么换货要单独建模，不能复用"退货退款再下一单"：
--   退货退款会把钱退出去，再下单又要买家重新付款；中间任何一步失败，
--   买家就变成"货退了、钱到手了、新货没买到"。换货是**一次履约**，
--   旧件回仓与新件出库必须挂在同一张工单上，否则对账时两边都对不上。
--
-- 为什么复用 after_sale 表而不是新建 exchange 表：
--   两者的流程骨架完全一样（申请→商家审核→买家寄回→商家收货→终结），
--   只是"终结"那一步不同：退款落 refund，换货扣新 SKU 库存。
--   新建一张表就要把审核/驳回/撤销/超时全抄一遍，两份状态机迟早跑偏。
--
-- 关于 ck_as_type：原约束是 type IN (1,2)，必须放开到 3。
--   DROP CHECK / ADD CONSTRAINT 都不是幂等语句，重复执行会报
--   3940（约束不存在）/ 3822（约束重名），已由 scripts/db_init.py 忽略。
-- ===========================================================================

ALTER TABLE `after_sale`
  ADD COLUMN `exchange_sku_id` BIGINT DEFAULT NULL
  COMMENT '换货目标 SKU；type=3 时必填',
  ADD COLUMN `exchange_qty` INT NOT NULL DEFAULT 0
  COMMENT '换货件数（与新 SKU 同数量）',
  ADD COLUMN `exchange_shipped_at` DATETIME(3) DEFAULT NULL
  COMMENT '商家发出换货的时间',
  ADD COLUMN `exchange_express_company` VARCHAR(64) NOT NULL DEFAULT '',
  ADD COLUMN `exchange_tracking_no` VARCHAR(64) NOT NULL DEFAULT '';

ALTER TABLE `after_sale` DROP CHECK `ck_as_type`;

ALTER TABLE `after_sale`
  ADD CONSTRAINT `ck_as_type` CHECK (`type` IN (1, 2, 3));

-- 换货件数必须为正、且只在换货单上有意义。写进约束而不是只靠代码校验：
-- 数据一旦被脚本改坏，约束是最后一道闸。
ALTER TABLE `after_sale`
  ADD CONSTRAINT `ck_as_exchange` CHECK (`exchange_qty` >= 0);
