#!/bin/sh
# picix-assistant UI 重构终验（外部可复跑）
# 用法: wsl -u root -e sh -c "sh /mnt/d/work/project/person/picix-assistant/docker/final_ui_check.sh"
# 宿主端口非 8000 时: PICIX_HOST_PORT=9000 sh docker/final_ui_check.sh
set -e
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
PORT="${PICIX_HOST_PORT:-8000}"   # 宿主端口，与 compose ports 左侧一致
BASE="http://localhost:$PORT"
FAIL=0

echo "== 1. 容器状态 =="
if docker ps --filter name=picix-assistant --format '{{.Names}} {{.Status}}' | grep -q picix-assistant; then
  echo "PASS container"
else
  echo "FAIL container"
  FAIL=1
fi

echo "== 2. 会话 =="
if curl -sS "$BASE/api/status" | grep -q '"logged_in":true'; then
  echo "PASS logged_in"
else
  echo "FAIL logged_in"
  FAIL=1
fi

echo "== 3. 前端产物可达性 =="
REMOTE_JS=$(curl -sS "$BASE/" | grep -o 'assets/index-[A-Za-z0-9_-]*\.js' | head -1 || true)
if [ -n "$REMOTE_JS" ]; then
  js_code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/$REMOTE_JS")
  if [ "$js_code" = "200" ]; then
    echo "PASS bundle $REMOTE_JS ($js_code)"
  else
    echo "FAIL bundle $REMOTE_JS ($js_code)"
    FAIL=1
  fi
  if [ -f "$REPO_DIR/frontend/dist/index.html" ]; then
    LOCAL_JS=$(grep -o 'assets/index-[A-Za-z0-9_-]*\.js' "$REPO_DIR/frontend/dist/index.html" | head -1 || true)
    if [ -n "$LOCAL_JS" ] && [ "$LOCAL_JS" != "$REMOTE_JS" ]; then
      echo "WARN local dist ($LOCAL_JS) differs from container ($REMOTE_JS)"
    fi
  fi
else
  echo "FAIL missing index bundle in container HTML"
  FAIL=1
fi

echo "== 4. DOM 断言 =="
if (cd "$REPO_DIR" && .venv/Scripts/python.exe .smoke/dom_analysis.py > /tmp/dom_out.txt 2>&1); then
  tail -1 /tmp/dom_out.txt
else
  echo "FAIL dom_analysis.py"
  tail -10 /tmp/dom_out.txt || true
  FAIL=1
fi

echo "== 5. 截图 6 张 =="
N=$(ls "$REPO_DIR"/.smoke/rebuild-*.png 2>/dev/null | wc -l | tr -d ' ')
if [ "$N" = "6" ]; then
  echo "PASS screenshots 6/6"
else
  echo "FAIL screenshots $N/6"
  FAIL=1
fi

echo "== 6. 线上三页可达 =="
for p in / /config /history; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE$p")
  echo "$p -> $code"
  if [ "$code" != "200" ]; then
    echo "FAIL page $p ($code)"
    FAIL=1
  fi
done

if [ "$FAIL" = "0" ]; then
  echo "ALL PASS"
else
  echo "HAS FAILURES"
  exit 1
fi
