#!/usr/bin/env bash
# 演示：展位在“原页 / 替换页”之间按场序轮展。
# 覆盖：选定两页 → 换页表 → 预计量按排定展页占额度 → 亮灯报实际展页 →
#       补录实测按实际展页扣账 → 改表冲突列场次并保留原表/原计划 →
#       合法改表与重排同时生效 → 替换页单列用量的启用/录入拦截。
# 用法：./scripts/demo_rotation.sh [BASE_URL]   （默认 http://127.0.0.1:8000）
set -uo pipefail

BASE="${1:-http://127.0.0.1:8000}"
DAY="${DAY:-2026-11-27}"
BAD_DAY="${BAD_DAY:-2026-11-28}"

if command -v jq >/dev/null 2>&1; then
  show() { jq . 2>/dev/null || cat; }
else
  show() { python3 -m json.tool 2>/dev/null || cat; }
fi

step() { printf '\n=== %s ===\n' "$1"; }

# req METHOD PATH [JSON_BODY]：打印响应体（美化）并另起一行显示 HTTP 状态码
req() {
  local method="$1" path="$2" data="${3:-}" out code body
  if [ -n "$data" ]; then
    out=$(curl -s -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$data" -w $'\n%{http_code}')
  else
    out=$(curl -s -X "$method" "$BASE$path" -w $'\n%{http_code}')
  fi
  code="${out##*$'\n'}"
  body="${out%$'\n'*}"
  printf '%s' "$body" | show
  printf '→ HTTP %s\n' "$code"
}

step "0. 健康检查 GET /health"
req GET /health

step "1. 登记两件已注册册页（也是展品）：原页额度 100，替换页额度 25"
req POST /exhibits '{"code":"page-orig","name":"山水册·原页","daily_quota":100}'
req POST /exhibits '{"code":"page-repl","name":"花鸟册·替换页","daily_quota":25}'

step "2. 登记 5 场（S1 必开，S2-S5 可选）；展位用量全部沿用原页编号 page-orig，每场 10"
req POST "/sessions?day=$DAY" '[
  {"code":"S1","seq":1,"mandatory":true, "estimates":{"page-orig":10}},
  {"code":"S2","seq":2,"mandatory":false,"estimates":{"page-orig":10}},
  {"code":"S3","seq":3,"mandatory":false,"estimates":{"page-orig":10}},
  {"code":"S4","seq":4,"mandatory":false,"estimates":{"page-orig":10}},
  {"code":"S5","seq":5,"mandatory":false,"estimates":{"page-orig":10}}
]'

step "3. 选定展位 booth-1 的原页/替换页并启用；换页表：从第 3 场起展替换页（前两场展原页）"
req POST "/booth-rotations?day=$DAY" '{
  "booth_code":"booth-1",
  "original_page_code":"page-orig",
  "replacement_page_code":"page-repl",
  "enabled":true,
  "rules":[{"from_seq":3,"page_code":"page-repl"}]
}'
echo "--- 场次查询：各场展页 display_page 与占额度口径 planned_estimates ---"
curl -s "$BASE/sessions?day=$DAY" | python3 -c '
import sys,json
for s in json.load(sys.stdin):
    print(s["code"], "seq", s["seq"], "->", s["display_page"],
          "| planned_estimates =", s["planned_estimates"])'

step "4. 亮灯校验：S3 按表应展替换页；故意报原页 → 409 不受理"
req POST "/lighting-records?day=$DAY" \
  '{"session_code":"S3","actual_page":"page-orig"}'

step "5. S3 登记亮灯（不带 amounts，按预计量）并报实际展页=替换页：从替换页额度扣 10"
req POST "/lighting-records?day=$DAY" \
  '{"session_code":"S3","actual_page":"page-repl"}'

step "6. 补录 S3 实测：读数仍沿用原页编号填 12，实际展替换页 → 替换页扣 12（原预计扣量留痕退回）"
req POST "/lighting-records?day=$DAY" \
  '{"session_code":"S3","amounts":{"page-orig":12},"actual_page":"page-repl","note":"补录：换页后实测"}'

step "7. 改表冲突：若改成从第 4 场起才换页，S3 将由替换页变原页 → 409 列出冲突场次，原表/原计划保留"
req PUT "/booth-rotations/booth-1/schedule?day=$DAY" \
  '{"rules":[{"from_seq":4,"page_code":"page-repl"}]}'
echo "--- 原表仍为 from_seq=3 ---"
req GET "/booth-rotations/booth-1/schedule?day=$DAY"

step "8. 合法改表：第 3 场仍展替换页（不碰已亮 S3），第 5 场起换回原页；换页表与重排结果同时生效"
req PUT "/booth-rotations/booth-1/schedule?day=$DAY" '{
  "rules":[{"from_seq":3,"page_code":"page-repl"},{"from_seq":5,"page_code":"page-orig"}]
}'

step "9. 启用后退回单列替换页用量的录入：新增 S6 同时写 page-repl → 400"
req POST "/sessions?day=$DAY" \
  '[{"code":"S6","seq":6,"estimates":{"page-orig":10,"page-repl":4}}]'

step "10. 另一个业务日：已有场次单列替换页用量 → 启用被拒并指出场次"
req POST "/sessions?day=$BAD_DAY" \
  '[{"code":"X1","seq":1,"estimates":{"page-orig":5,"page-repl":7}}]' >/dev/null
req POST "/booth-rotations?day=$BAD_DAY" '{
  "booth_code":"booth-1","enabled":false,
  "original_page_code":"page-orig","replacement_page_code":"page-repl"}' >/dev/null
req POST "/booth-rotations/booth-1/enable?day=$BAD_DAY"

step "11. 当天总览（额度按实际展页扣账、轮展配置、计划）"
req GET "/status?day=$DAY"

echo
echo "演示完成。浏览器打开 $BASE/docs 可按 README 的 /docs 步骤逐步 Try it out。"
