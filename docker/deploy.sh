#!/bin/sh
# picix-assistant 一键部署：构建 → 启动 → 终验
# 前置：WSL dockerd 运行中（wsl -u root -e sh -c "nohup dockerd > /tmp/dockerd.log 2>&1 &"）
# 用法: wsl -u root -e sh -c "sh /mnt/d/work/project/person/picix-assistant/docker/deploy.sh"
set -e
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
PORT="${PICIX_HOST_PORT:-8000}"

cd "$REPO_DIR"
echo "== 1/3 构建 =="
docker compose build
echo "== 2/3 启动 =="
docker compose up -d

echo "等待服务就绪 (http://localhost:$PORT/api/config)..."
i=0
ready=0
while [ "$i" -lt 30 ]; do
  if curl -fsS "http://localhost:$PORT/api/config" >/dev/null 2>&1; then
    ready=1
    break
  fi
  i=$((i + 1))
  sleep 1
done
if [ "$ready" != "1" ]; then
  echo "服务在 30s 内未就绪"
  exit 1
fi

echo "== 3/3 终验 =="
sh "$SCRIPT_DIR/final_ui_check.sh"
