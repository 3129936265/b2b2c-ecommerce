-- ===========================================================================
-- 007 售后审核来源：区分「商家人工审核」与「系统超时自动同意」
--
-- 为什么必须记这一列，而不是只在日志里打一行：
--   超时自动同意是**平台代替商家做决定**，并且仅退款场景下钱会立刻出账。
--   事后商家来问"这单我没同意过怎么就退了"，光有日志说不清；
--   这一列直接把归属写在业务数据上，结算和责任划分都以它为准。
--
-- 说明：ALTER 不是幂等语句，重复执行会报 1060（Duplicate column name）。
--   scripts/db_init.py 对 1060 做了忽略处理，所以这个文件可以反复执行。
-- ===========================================================================

ALTER TABLE `after_sale`
  ADD COLUMN `audit_source` TINYINT NOT NULL DEFAULT 1
  COMMENT '审核来源：1商家人工 2系统超时自动同意'
  AFTER `audited_at`;

-- 超时审核扫描的专用索引。已有的 idx_status_time 是 (status, created_at)，
-- 而扫描条件是「待审核 + applied_at 早于截止」，按 applied_at 建索引才能直接
-- 定位到候选集，不必回表过滤。
ALTER TABLE `after_sale`
  ADD INDEX `idx_status_applied` (`status`, `applied_at`);
