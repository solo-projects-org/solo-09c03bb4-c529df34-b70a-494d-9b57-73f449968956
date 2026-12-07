#!/usr/bin/env bash
# =============================================================================
# 演示“更正与撤回交错”的 API 请求（curl 版，可对 Compose 服务直接重放）。
#
# 场景：单据先被人工撤回，随后才发生批次版号更正。正确结果应当是：
#
# * 更正照常更新批次版号并在回执/审计中记明“该单原先已撤回”；
# * 单据保持“已撤回”，撤回时间与原因仍是首次成功撤回的记录；
# * 更正不会把它列进“须撤回”清单；
# * 重复撤回应返回 409 already_withdrawn，且不覆盖首次记录；
# * 已撤回单据再调用 /issue 不会被改回“已下发”。
#
# 用法：
#     bash examples/try_interleave.sh                  # 打 http://127.0.0.1:8000
#     bash examples/try_interleave.sh http://127.0.0.1:8011
#
# 脚本每次使用唯一地块/批次/单号，可对同一常驻服务重复执行。
# =============================================================================
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
RUN="$(date +%m%d%H%M%S)-$$"
WORK="$(mktemp -d /tmp/soil-interleave-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

PLOT="P-INT-${RUN}"
B_S="B-INT-S-${RUN}"
B_R="B-INT-R-${RUN}"
ORDER="RC-INT-${RUN}"

echo "目标服务: $BASE_URL"
echo "本次运行 ID: $RUN  响应目录: $WORK"

for i in $(seq 1 30); do
  if curl -fsS "$BASE_URL/api/health" -o "$WORK/health.json" 2>/dev/null; then
    echo "服务已就绪: $(cat "$WORK/health.json")"
    break
  fi
  echo "等待服务启动... ($i)"
  sleep 1
  [ "$i" -eq 30 ] && { echo "服务不可用：$BASE_URL/api/health" >&2; exit 2; }
done

call() {
  local name="$1" method="$2" path="$3" payload="${4:-}"
  local code
  if [ -n "$payload" ]; then
    code="$(curl -sS -o "$WORK/${name}.body" -w '%{http_code}' \
      -X "$method" -H 'Content-Type: application/json' \
      --data "$payload" "$BASE_URL$path")"
  else
    code="$(curl -sS -o "$WORK/${name}.body" -w '%{http_code}' \
      -X "$method" "$BASE_URL$path")"
  fi
  echo "$code" > "$WORK/${name}.code"
  printf '  -> %s %-6s %-58s HTTP %s\n' "$name" "$method" "$path" "$code"
}

echo
echo "== 1. 导入两批报文（MSG-V1 表层 / MSG-V2 根层，分钟 0，差值 6>阈值 3） =="
call batch_s POST /api/batches "{
  \"batch_id\": \"$B_S\", \"version\": \"MSG-V1\", \"plot\": \"$PLOT\",
  \"readings\": [ {\"minute\": 0, \"moisture_range\": [22, 23], \"ref\": \"S0\"} ]
}"
call batch_r POST /api/batches "{
  \"batch_id\": \"$B_R\", \"version\": \"MSG-V2\", \"plot\": \"$PLOT\",
  \"readings\": [ {\"minute\": 0, \"moisture_range\": [14, 16], \"ref\": \"R0\"} ]
}"

echo "== 2. 登记复测单：条件满足，立即已下发 =="
call order POST /api/recheck-orders "{
  \"order_no\": \"$ORDER\", \"plot\": \"$PLOT\",
  \"minute_start\": 0, \"minute_end\": 0, \"threshold_pp\": 3
}"

echo "== 3. 人工撤回（首次成功）：记录时间与原因 =="
call withdraw POST "/api/recheck-orders/$ORDER/withdraw" \
  "{\"reason\": \"首次成功撤回原因（现场已确认）\"}"

echo "== 4. 重复撤回：应 409 already_withdrawn，且不改写首次时间与原因 =="
call withdraw_again POST "/api/recheck-orders/$ORDER/withdraw" \
  "{\"reason\": \"第二次不同原因（不应覆盖）\"}"

echo "== 5. 撤回之后才更正批次版号：照常改版号，单据保持已撤回 =="
call correct PATCH "/api/batches/$B_S/version" "{
  \"version\": \"MSG-V2\", \"reason\": \"撤回后补做版号更正\"
}"

echo "== 6. 回读单据、更正审计回执、批次版号 =="
call order_after GET "/api/recheck-orders/$ORDER"
call correction_audit GET "/api/corrections/$(cat "$WORK/correct.body" | python3 -c 'import json,sys;print(json.load(sys.stdin)["correction_id"])')"
call batch_after GET "/api/batches/$B_S"

echo "== 7. 已撤回单再尝试下发：应 409 order_withdrawn，不得改回已下发 =="
call issue_after POST "/api/recheck-orders/$ORDER/issue"
call order_final GET "/api/recheck-orders/$ORDER"

echo "== 8. 须撤回清单中不应再出现该单 =="
call withdraw_required GET "/api/recheck-orders?status=withdraw_required"

echo
echo "== 断言关键结果 =="
python3 - "$WORK" <<'PY'
import json, os, sys
from pathlib import Path

work = Path(sys.argv[1])
fails = []

def load(name):
    return json.loads((work / f"{name}.body").read_text(encoding="utf-8"))

def code(name):
    return (work / f"{name}.code").read_text().strip()

def expect(cond, msg):
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        fails.append(msg)

order = load("order")
expect(code("order") == "201" and order.get("status") == "issued",
       f"前置：新单直接已下发（实际 {order.get('status')}）")

wd = load("withdraw")
expect(code("withdraw") == "200" and wd.get("status") == "withdrawn",
       "首次撤回成功 -> withdrawn")
first_at = wd.get("withdrawn_at")
first_reason = wd.get("withdraw_reason")
expect(first_reason == "首次成功撤回原因（现场已确认）",
       f"首次撤回原因已记录（实际 {first_reason}）")

wd2 = load("withdraw_again")
expect(code("withdraw_again") == "409" and wd2.get("error") == "already_withdrawn",
       "重复撤回 -> 409 already_withdrawn")
again = wd2.get("order") or {}
expect(again.get("withdraw_reason") == first_reason and again.get("withdrawn_at") == first_at,
       "重复撤回响应中的记录仍是首次撤回（未被覆盖）")

corr = load("correct")
expect(code("correct") == "200" and corr.get("changed") is True,
       "撤回后的更正仍成功且 changed=true")
expect(corr.get("withdraw_required_orders") == [],
       f"更正不把已撤回单列入须撤回清单（实际 {corr.get('withdraw_required_orders')}）")
order_no = os.environ.get("ORDER") or load("order").get("order_no")
imp = next((o for o in corr.get("orders", []) if o["order_no"] == order_no), None)
expect(imp is not None and imp["new_status"] == "withdrawn"
       and imp["action"] == "withdrawn_untouched" and imp.get("previously_withdrawn") is True,
       "更正在逐单影响中记明该单原先已撤回且保持 withdrawn")
expect(order_no in corr.get("previously_withdrawn_orders", []),
       "更正响应 previously_withdrawn_orders 含该单")

audit = load("correction_audit")
kept = audit.get("receipt", {}).get("orders_kept_withdrawn", [])
expect(any(k["order_no"] == order_no and k["withdraw_reason"] == first_reason
           and k["withdrawn_at"] == first_at for k in kept),
       "更正审计回执记明原已撤回单及首次撤回时间/原因")

batch = load("batch_after")
expect(batch.get("version") == "MSG-V2", f"批次版号照常更正为 MSG-V2（实际 {batch.get('version')}）")

issued = load("issue_after")
expect(code("issue_after") == "409" and issued.get("error") == "order_withdrawn",
       "已撤回单下发请求被 409 order_withdrawn 拒绝")
final = load("order_final")
expect(final.get("status") == "withdrawn"
       and final.get("withdraw_reason") == first_reason
       and final.get("withdrawn_at") == first_at,
       "最终状态仍 withdrawn，时间/原因保持首次记录")

lst = load("withdraw_required")
expect(all(o["order_no"] != order_no for o in lst),
       f"须撤回清单不再包含该单（清单 {len(lst)} 张）")

print()
if fails:
    print(f"TRY_INTERLEAVE_FAILED: {len(fails)} 项断言失败")
    for m in fails:
        print(" -", m)
    sys.exit(1)
print("TRY_INTERLEAVE_OK：撤回→重复撤回→更正→下发被拒 交错链路全部符合预期")
PY
