#!/bin/sh
# 最终验证（外部可复跑）：容器健康 + 关键路由 + 最新 run 终态
# 用法: wsl -u root -e sh -c "sh /mnt/d/work/project/person/picix-assistant/docker/final_check.sh"
# 宿主端口非 8000 时: PICIX_HOST_PORT=9000 sh docker/final_check.sh
set -e
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
PORT="${PICIX_HOST_PORT:-8000}"
BASE="http://localhost:$PORT"
FAIL=0

cd "$REPO_DIR"

echo "== 1. 容器与版本 =="
docker compose ps --format '{{.Name}} {{.Status}}' 2>/dev/null || docker ps --filter name=picix-assistant --format '{{.Names}} {{.Status}}'

echo "== 2. /api/status =="
curl -sS "$BASE/api/status" | docker exec -i picix-assistant python -c "
import sys, json
s = json.load(sys.stdin)
uc = s.get('user_config') or {}
pts = uc.get('points') if 'points' in uc else uc.get('pointBalance')
print('version:', s.get('version'), '| logged_in:', s.get('logged_in'), '| session_invalid:', s.get('session_invalid'), '| points:', pts, '| tasks:', len(s.get('tasks') or []))
assert s.get('logged_in') is True, 'logged_in is not True'
" || FAIL=1

echo "== 3. 关键路由 =="
for p in /api/config /api/lists /api/mall/packages /api/runs /api/tg/status; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE$p")
  echo "$p -> $code"
  if [ "$code" != "200" ]; then
    echo "FAIL route $p ($code)"
    FAIL=1
  fi
done

echo "== 4. 最新 run 终态 =="
curl -sS "$BASE/api/runs?limit=1" | docker exec -i picix-assistant python -c "
import sys, json
runs = json.load(sys.stdin)
assert isinstance(runs, list), 'runs response is not a list'
if not runs:
    print('no runs yet')
else:
    r = runs[0]
    d = r.get('detail') or {}
    print('id:', r.get('id'), '| trigger:', r.get('trigger'), '| status:', r.get('status'), '| confirmed_unlocks:', d.get('confirmed_unlocks'), '| errors:', len(d.get('errors') or []))
" || FAIL=1

echo "== 5. 前端产物 =="
JS=$(curl -sS "$BASE/" | grep -o 'assets/index-[A-Za-z0-9_-]*\.js' | head -1 || true)
if [ -n "$JS" ]; then
  code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/$JS")
  echo "$JS -> $code"
  [ "$code" = "200" ] || FAIL=1
else
  echo "FAIL missing index js bundle"
  FAIL=1
fi

if [ "$FAIL" = "0" ]; then
  echo "ALL PASS"
else
  echo "HAS FAILURES"
  exit 1
fi
