-- ---------------------------------------------------------------------------
-- 009 平台运营后台
--
-- 平台账号直接复用 `users`（user_type=3）：
--   uk_username_type(username, user_type) 让"平台 admin"和"商家 admin"可以同名，
--   不必再开一张 platform_user 表——多一张表就多一套登录、改密、禁用逻辑。
--
-- merchant.status 增加 4=审核驳回：
--   0 待审核 → 1 正常（审核通过）
--            → 4 审核驳回（资料不合规，商家可补资料后重新提交，状态回到 0）
--   1 正常   ⇄ 2 冻结（违规下架，可解冻）
--   1/2      → 3 清退（终止合作，不可逆：清退后商家不能登录、商品从 C 端消失）
--
-- 为什么要区分 0 和 4：都记成"待审核"的话，被驳回的商家和从没审过的商家
-- 在后台长得一模一样，运营无法回答"这家到底审过没有"。
--
-- 审核留痕（audit_remark / audited_at / audited_by）落在 merchant 上而不是只写
-- operation_log：商家列表要显示"上次审核意见"，每次都去 join 日志表查最新一条，
-- 是给列表页埋一个 N+1。
-- ---------------------------------------------------------------------------

ALTER TABLE `merchant` MODIFY COLUMN `status` TINYINT NOT NULL DEFAULT 0
  COMMENT '0待审核 1正常 2冻结 3清退 4审核驳回';

ALTER TABLE `merchant` ADD COLUMN `audit_remark` VARCHAR(255) NOT NULL DEFAULT ''
  COMMENT '最近一次审核/状态变更意见';

ALTER TABLE `merchant` ADD COLUMN `audited_at` DATETIME(3) DEFAULT NULL
  COMMENT '最近一次审核时间';

ALTER TABLE `merchant` ADD COLUMN `audited_by` BIGINT NOT NULL DEFAULT 0
  COMMENT '最近一次审核人 users.id（user_type=3）';

-- 平台侧列表按状态 + 创建时间翻页；idx_status 已经存在，这里补一个覆盖排序的
ALTER TABLE `merchant` ADD INDEX `idx_status_created` (`status`, `created_at`);
