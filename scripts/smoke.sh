#!/usr/bin/env bash
# 端到端冒烟测试：真实 HTTP + 真实 MySQL。用法：bash scripts/smoke.sh
# 注意：临时文件放在当前目录下的 _smoke/，不要用 /tmp——
#       Git Bash 的 /tmp 和 Windows 版 Python 看到的不是同一个路径。
set -u
B=${B:-http://127.0.0.1:8000/api/v1}
D=_smoke
mkdir -p "$D"

# 读取响应信封里的 data 字段并打印 python 表达式
show() { python -c "import sys,json;d=json.load(sys.stdin)['data'];print($1)"; }

echo "=== 1) 下单：2 个商家 + 平台券 500 + 店铺券 300 ==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" -H "X-Buyer-Id: 1001" \
  -d '{"address":{"receiver_name":"冒烟张三","phone":"13800138000","province":"广东省","city":"深圳市","district":"南山区","detail":"科技园路 1 号"},"items":[{"sku_id":1,"qty":2},{"sku_id":3,"qty":1}],"platform_discount":500,"shop_discounts":{"102":300},"client_token":"db-001"}' \
  -o "$D/order.json"
python - <<'PY'
import json
r = json.load(open('_smoke/order.json')); d = r['data']
print('  code', r['code'], '单号', d['order_no'], '状态', d['status_name'])
print('  商品', d['goods_amount'], '优惠', d['discount_amount'], '运费', d['freight_amount'], '应付', d['pay_amount'])
print('  幂等命中', d['idempotent_hit'])
for s in d['sub_orders']:
    print('   子单', s['sub_order_no'], '商家', s['merchant_id'], '商品', s['goods_amount'],
          '优惠', s['discount_amount'], '应付', s['pay_amount'],
          '佣金', s['commission_amount'], '商家应收', s['merchant_receivable'])
    for it in s['items']:
        print('     ', it['title'], it['qty'], 'x', it['unit_price'], '减', it['discount'], '=', it['amount'])
PY
NO=$(python -c "import json;print(json.load(open('_smoke/order.json'))['data']['order_no'])")
echo "  订单号=$NO"

echo "=== 2) 下单后库存已锁定 ==="
curl -s "$B/skus/1/stock" | show "'  sku1 total',d['total'],'locked',d['locked'],'avail',d['available']"

echo "=== 3) 同 client_token 重放（应命中幂等，不重复扣库存）==="
curl -s -o "$D/replay.json" -w "  HTTP %{http_code}\n" -X POST "$B/orders" \
  -H "Content-Type: application/json" -H "X-Buyer-Id: 1001" \
  -d '{"address":{"receiver_name":"冒烟张三","phone":"13800138000","province":"广东省","city":"深圳市","district":"南山区","detail":"科技园路 1 号"},"items":[{"sku_id":1,"qty":2},{"sku_id":3,"qty":1}],"platform_discount":500,"shop_discounts":{"102":300},"client_token":"db-001"}'
python -c "import json;d=json.load(open('_smoke/replay.json'))['data'];print('  单号',d['order_no'],'幂等命中',d['idempotent_hit'])"
curl -s "$B/skus/1/stock" | show "'  重放后 locked',d['locked'],'avail',d['available']"

echo "=== 4) 库存不足（sku4 只有 2 件，买 5 件）==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" -H "X-Buyer-Id: 1001" \
  -d '{"address":{"receiver_name":"冒烟张三","phone":"13800138000","province":"广东省","city":"深圳市","district":"南山区","detail":"科技园路 1 号"},"items":[{"sku_id":4,"qty":5}],"client_token":"db-short"}'; echo

echo "=== 5) 取消订单 ==="
curl -s -X POST "$B/orders/$NO/cancel" -H "X-Buyer-Id: 1001" \
  | python -c "import sys,json;r=json.load(sys.stdin);d=r['data'];print('  code',r['code'],'状态',d['status_name'] if d else r['msg'])"
curl -s "$B/skus/1/stock" | show "'  取消后 locked',d['locked'],'avail',d['available']"

echo "=== 6) 重复取消（应 409）==="
curl -s -o /dev/null -w "  HTTP %{http_code}\n" -X POST "$B/orders/$NO/cancel" -H "X-Buyer-Id: 1001"

echo "=== 7) 越权查看他人订单（应 404）==="
curl -s -o /dev/null -w "  HTTP %{http_code}\n" "$B/orders/$NO" -H "X-Buyer-Id: 9999"

echo "=== 8) 本人查订单（应 200 且状态 CANCELLED）==="
curl -s "$B/orders/$NO" -H "X-Buyer-Id: 1001" | show "'  状态',d['status_name'],'应付',d['pay_amount']"

echo "=== 9) 缺少 X-Buyer-Id ==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" \
  -d '{"items":[{"sku_id":1,"qty":1}]}' | head -c 200; echo

echo "=== 10) 非法数量 qty=0 ==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" -H "X-Buyer-Id: 1001" \
  -d '{"items":[{"sku_id":1,"qty":0}]}' | head -c 300; echo

echo "=== 11) 不存在的 SKU ==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" -H "X-Buyer-Id: 1001" \
  -d '{"address":{"receiver_name":"冒烟张三","phone":"13800138000","province":"广东省","city":"深圳市","detail":"科技园路 1 号"},"items":[{"sku_id":999,"qty":1}],"client_token":"db-nosku"}'; echo

echo "=== 12) Outbox 待投递事件 ==="
curl -s "$B/outbox" | show "chr(10).join('   %s %s'%(e['event_type'],e['aggregate_id']) for e in d)"

echo "=== 13) 收货地址簿：新建两条（第一条自动默认）==="
# 用一个全新的买家：地址簿按买家聚合，复用老买家会让"第一条自动默认"不成立
export AB=9$((RANDOM % 900 + 100))
A1=$(curl -s -X POST "$B/addresses" -H "Content-Type: application/json" -H "X-Buyer-Id: $AB" \
  -d '{"receiver_name":"地址甲","phone":"13800138000","province":"广东省","city":"深圳市","district":"南山区","detail":"科技园路 1 号"}')
echo "$A1" | show "'  地址1 id=%s 默认=%s 全地址=%s'%(d['address_id'],d['is_default'],d['full_address'])"
A1ID=$(echo "$A1" | python -c "import sys,json;print(json.load(sys.stdin)['data']['address_id'])")

curl -s -X POST "$B/addresses" -H "Content-Type: application/json" -H "X-Buyer-Id: $AB" \
  -d '{"receiver_name":"地址乙","phone":"13900139000","province":"北京市","city":"北京市","district":"朝阳区","detail":"建国路 88 号","is_default":true}' \
  | show "'  地址2 id=%s 默认=%s'%(d['address_id'],d['is_default'])"
curl -s "$B/addresses" -H "X-Buyer-Id: $AB" \
  | show "'  共 %d 条，默认地址=%s'%(len(d),[x['receiver_name'] for x in d if x['is_default']])"

echo "=== 14) 用地址簿下单 → 订单里带收件人快照 ==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" -H "X-Buyer-Id: $AB" \
  -d "{\"items\":[{\"sku_id\":1,\"qty\":1}],\"address_id\":$A1ID,\"client_token\":\"db-addr-\$(date +%s)\"}" \
  -o "$D/addr_order.json"
python -c "import json;d=json.load(open('_smoke/addr_order.json'))['data'];print('  收件人',d['receiver']['receiver_name'],d['receiver']['phone'],d['receiver']['full_address'])"

echo "=== 15) 删除地址簿后，历史订单收件人不变（快照而非外键）==="
curl -s -o /dev/null -w "  删除 HTTP %{http_code}\n" -X DELETE "$B/addresses/$A1ID" -H "X-Buyer-Id: $AB"
python - <<'PY'
import json, os, subprocess
no = json.load(open('_smoke/addr_order.json'))['data']['order_no']
out = subprocess.run(["curl", "-s", f"http://127.0.0.1:8000/api/v1/orders/{no}",
                      "-H", "X-Buyer-Id: " + os.environ["AB"]], capture_output=True, text=True).stdout
d = json.loads(out)['data']['receiver']
print('  删地址后订单收件人', d['receiver_name'], d['full_address'])
PY

echo "=== 16) 不带地址下单（应 400）==="
curl -s -X POST "$B/orders" -H "Content-Type: application/json" -H "X-Buyer-Id: $AB" \
  -d '{"items":[{"sku_id":1,"qty":1}],"client_token":"db-noaddr1"}' | head -c 200; echo
