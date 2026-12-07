#!/usr/bin/env bash
# =============================================================================
# 墒情复测单服务 · 可试跑 API 端到端脚本（只用 curl + python3 标准库）
#
# 用法：
#   bash examples/try_api.sh                 # 打 http://127.0.0.1:8000
#   BASE_URL=http://127.0.0.1:8000 bash examples/try_api.sh
#   bash examples/try_api.sh http://127.0.0.1:8011
#
# 脚本会完整演示：导入两批报文 -> 登记主单并自动“已下发” ->
# 严格阈值/闭端点/交集边界 -> 更正批次版号 -> 列出失据分钟并标记“须撤回” ->
# 版号改回后粘性不复活 -> 人工撤回 -> 审计可查。
# 每次运行使用唯一 ID，可对同一个常驻服务重复执行。
# =============================================================================
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
RUN="$(date +%m%d%H%M%S)-$$"
WORK="$(mktemp -d /tmp/soil-api-demo-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

PLOT="P-DEMO-${RUN}"
B_S="B-SURFACE-${RUN}"
B_R="B-ROOT-${RUN}"
ORDER="RC-MAIN-${RUN}"
ORDER_EQ="RC-EQ-${RUN}"

echo "目标服务: $BASE_URL"
echo "本次运行 ID: $RUN  响应目录: $WORK"

# 等待服务健康（最多 ~30s，兼容 docker compose 启动）。
for i in $(seq 1 30); do
  if curl -fsS "$BASE_URL/api/health" -o "$WORK/health.json" 2>/dev/null; then
    echo "服务已就绪: $(cat "$WORK/health.json")"
    break
  fi
  echo "等待服务启动... ($i)"
  sleep 1
  [ "$i" -eq 30 ] && { echo "服务不可用：$BASE_URL/api/health" >&2; exit 2; }
done

# call <文件名> <METHOD> <path> [JSON body]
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
  printf '  -> %s %-6s %-55s HTTP %s\n' "$name" "$method" "$path" "$code"
}

echo
echo "== 1. 版号字典 =="
call versions GET /api/versions

echo "== 2. 导入表层批（MSG-V1，moisture=表层；m0 双报数交集 [22,24]） =="
call batch_s POST /api/batches "{
  \"batch_id\": \"$B_S\", \"version\": \"MSG-V1\", \"plot\": \"$PLOT\",
  \"note\": \"try_api 换探头前表层批\",
  \"readings\": [
    {\"minute\": 0, \"moisture_low\": 20, \"moisture_high\": 24, \"ref\": \"S0-a\"},
    {\"minute\": 0, \"moisture_range\": [22, 25], \"ref\": \"S0-b\"},
    {\"minute\": 1, \"moisture_interval\": [21, 23]},
    {\"minute\": 2, \"interval\": {\"low\": 20, \"high\": 22}},
    {\"minute\": 3, \"moisture_range\": [23, 25]},
    {\"minute\": 4, \"low\": 21, \"high\": 23},
    {\"minute\": 5, \"moisture_range\": [20, 22]}
  ]
}"

echo "== 3. 导入根层批（MSG-V2，moisture=根层） =="
call batch_r POST /api/batches "{
  \"batch_id\": \"$B_R\", \"version\": \"MSG-V2\", \"plot\": \"$PLOT\",
  \"note\": \"try_api 换探头后根层批\",
  \"readings\": [
    {\"minute\": 0, \"moisture_range\": [14, 16]},
    {\"minute\": 1, \"moisture_range\": [15, 17]},
    {\"minute\": 2, \"moisture_range\": [13, 15]},
    {\"minute\": 3, \"moisture_range\": [16, 18]},
    {\"minute\": 4, \"moisture_range\": [14, 16]},
    {\"minute\": 5, \"moisture_range\": [13, 15]}
  ]
}"

echo "== 4. 登记主复测单 [0,5] 阈值 3：最小差值 4>3，应直接已下发 =="
call order_main POST /api/recheck-orders "{
  \"order_no\": \"$ORDER\", \"plot\": \"$PLOT\",
  \"minute_start\": 0, \"minute_end\": 5, \"threshold_pp\": 3
}"

echo "== 5. 边界单阈值 4（最小差值恰为 4，不满足严格超过）：应登记未下发 =="
call order_eq POST /api/recheck-orders "{
  \"order_no\": \"$ORDER_EQ\", \"plot\": \"$PLOT\",
  \"minute_start\": 0, \"minute_end\": 5, \"threshold_pp\": 4
}"

echo "== 6. 更正表层批版号 MSG-V1 -> MSG-V2：应原子标记主单须撤回并列出失据分钟 =="
call correct PATCH "/api/batches/$B_S/version" "{
  \"version\": \"MSG-V2\", \"reason\": \"try_api 演示版号更正\"
}"

echo "== 7. 查单 / 审计 / 批次回读 =="
call order_after GET "/api/recheck-orders/$ORDER"
call corrections GET /api/corrections
call batch_after GET "/api/batches/$B_S"

echo "== 8. 版号改回（依据恢复）：核算通过但须撤回标记粘性，不自动生效 =="
call revert PATCH "/api/batches/$B_S/version" "{
  \"version\": \"MSG-V1\", \"reason\": \"try_api 改回\"
}"
call evaluate POST "/api/recheck-orders/$ORDER/evaluate"
call issue_sticky POST "/api/recheck-orders/$ORDER/issue"
call withdraw POST "/api/recheck-orders/$ORDER/withdraw" "{\"reason\": \"try_api 人工撤回\"}"

echo
echo "== 断言关键结果 =="
WORK="$WORK" RUN="$RUN" PLOT="$PLOT" B_S="$B_S" B_R="$B_R" ORDER="$ORDER" ORDER_EQ="$ORDER_EQ" \
python3 - "$WORK" <<'PY'
import json, os, sys
from pathlib import Path

work = Path(sys.argv[1])
env = os.environ
fails = []

def load(name):
    return json.loads((work / f"{name}.body").read_text(encoding="utf-8"))

def code(name):
    return (work / f"{name}.code").read_text().strip()

def expect(cond, msg):
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        fails.append(msg)

expect(code("batch_s") == "201", "表层批导入 HTTP 201")
expect(code("batch_r") == "201", "根层批导入 HTTP 201")

main = load("order_main")
ev = main.get("evaluation", {})
expect(main.get("status") == "issued", f"主单登记为已下发（实际 {main.get('status')}）")
expect(ev.get("passes") is True, "主单核算通过")
expect(ev.get("min_gap_lower") == 4.0 and ev.get("min_gap_minute") == 1,
       f"跨分钟最小保守差值=4 且在第1分钟（实际 {ev.get('min_gap_lower')}@{ev.get('min_gap_minute')}）")
m0 = ev["minutes"][0]
expect(m0["surface"]["intersection"] == [22.0, 24.0] and m0["surface"]["report_count"] == 2,
       "同分钟同层两份报数取交集 [22,24]")

eq = load("order_eq")
expect(eq.get("status") == "registered" and eq["evaluation"]["passes"] is False,
       "阈值等于最小差值时不通过（严格超过，不含等于）")

corr = load("correct")
expect(code("correct") == "200" and corr.get("changed") is True, "更正请求成功且 changed=true")
expect(corr.get("withdraw_required_orders") == [env["ORDER"]],
       f"新标记须撤回单号 = {env['ORDER']}（实际 {corr.get('withdraw_required_orders')}）")
imp = next((o for o in corr.get("orders", []) if o["order_no"] == env["ORDER"]), None)
expect(imp is not None and imp["new_status"] == "withdraw_required",
       "更正影响中主单 new_status=withdraw_required")
expect(imp is not None and imp["lost_basis_minutes"] == [0, 1, 2, 3, 4, 5],
       f"失去依据分钟=[0..5]（实际 {imp and imp['lost_basis_minutes']}）")
eq_imp = next((o for o in corr.get("orders", []) if o["order_no"] == env["ORDER_EQ"]), None)
expect(eq_imp is not None and eq_imp["lost_basis_minutes"] == [0, 1, 2, 3, 4, 5],
       "原未下发边界单也被重核并列出失据分钟")

after = load("order_after")
expect(after.get("status") == "withdraw_required" and bool(after.get("withdraw_marked_at")),
       "查单确认状态=须撤回且有标记时间")

ca = load("corrections")
expect(isinstance(ca, list) and any(c.get("batch_id") == env["B_S"] for c in ca),
       "更正记录可通过 GET /api/corrections 查询")

rev = load("revert")
rev_imp = next((o for o in rev.get("orders", []) if o["order_no"] == env["ORDER"]), None)
expect(rev_imp is not None and rev_imp["still_satisfies"] is True
       and rev_imp["new_status"] == "withdraw_required",
       "版号改回后核算恢复满足，但单子保持须撤回（粘性）")

ev2 = load("evaluate")
expect(ev2.get("evaluation", {}).get("passes") is True
       and ev2.get("status") == "withdraw_required" and ev2.get("sticky_withdraw") is True,
       "手动重新核算：事实恢复但状态不自动生效")

expect(code("issue_sticky") == "409" and load("issue_sticky").get("error") == "withdraw_required_sticky",
       "对须撤回单下发被 409 拒绝（粘性）")
wd = load("withdraw")
expect(code("withdraw") == "200" and wd.get("status") == "withdrawn", "人工撤回成功 -> withdrawn")

print()
if fails:
    print(f"TRY_API_FAILED: {len(fails)} 项断言失败")
    for m in fails:
        print(" -", m)
    sys.exit(1)
print("TRY_API_OK：导入→登记下发→改版号重核→须撤回→粘性→撤回 全链路通过")
PY
