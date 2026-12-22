#!/bin/sh
# picix-assistant 启动入口：确保 CloakBrowser Chromium 就绪后启动服务
#
# 缓存布局（/opt/cloakbrowser 为命名卷，升级/重建镜像不重新下载）：
#   /opt/cloakbrowser/chromium-<版本>-pro/chrome
# 就绪策略（三级）：
#   1. 卷内已有对应版本二进制 -> 直接命中
#   2. 无缓存但挂载了种子包(/tmp/cb.tar.gz) -> 解包到临时目录再原子落位（离线，约 5 秒）
#   3. 无缓存无种子 -> 从 GitHub Releases 直下免费包（无需 license；
#      CB_DOWNLOAD_URL 可覆盖下载地址；代理仅传给下载子进程，优先 HTTPS_PROXY，缺省复用 PICIX_PROXY）
set -e

CACHE="${CLOAKBROWSER_CACHE_DIR:-/opt/cloakbrowser}"
SEED_VER="${CB_SEED_VERSION:-146.0.7680.177.5}"
SEED_TAR="/tmp/cb.tar.gz"
# 下载代理：不 export，避免污染 uvicorn 运行时环境（破坏 PICIX_PROXY 隔离）
DL_PROXY="${HTTPS_PROXY:-${HTTP_PROXY:-${PICIX_PROXY:-}}}"

case "$(uname -m)" in
  aarch64|arm64) ARCH="arm64" ;;
  *) ARCH="x64" ;;
esac

if [ -z "$CLOAKBROWSER_BINARY_PATH" ]; then
  DIR="$CACHE/chromium-$SEED_VER-pro"
  if [ -x "$DIR/chrome" ]; then
    echo "[entrypoint] Chromium 缓存命中: $DIR/chrome"
    export CLOAKBROWSER_BINARY_PATH="$DIR/chrome"
  fi
  if [ -z "$CLOAKBROWSER_BINARY_PATH" ] && [ -f "$SEED_TAR" ]; then
    echo "[entrypoint] 首次初始化: 解包种子 -> $DIR"
    TMP_DIR="$DIR.tmp.$$"
    rm -rf "$TMP_DIR"
    mkdir -p "$TMP_DIR"
    if tar -xzf "$SEED_TAR" -C "$TMP_DIR" && (chmod +x "$TMP_DIR/chrome" 2>/dev/null || true) && [ -x "$TMP_DIR/chrome" ]; then
      rm -rf "$DIR"
      mv "$TMP_DIR" "$DIR"
      "$DIR/chrome" --version 2>/dev/null || true
      export CLOAKBROWSER_BINARY_PATH="$DIR/chrome"
    else
      rm -rf "$TMP_DIR"
      echo "[entrypoint] 种子包解包失败，继续回退"
    fi
  fi
  if [ -z "$CLOAKBROWSER_BINARY_PATH" ]; then
    echo "[entrypoint] 无可用缓存/种子，尝试在线下载（arch=$ARCH，GitHub Releases 优先）"
    HTTPS_PROXY="$DL_PROXY" HTTP_PROXY="$DL_PROXY" python - "$CACHE" "$SEED_VER" "$ARCH" <<'PYEOF' || true
import hashlib
import os
import shutil
import sys
import tarfile
import time

import httpx

cache, ver, arch = sys.argv[1], sys.argv[2], sys.argv[3]
archive_name = f"cloakbrowser-linux-{arch}.tar.gz"
release_base = f"https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v{ver}"
raw_url = f"{release_base}/{archive_name}"
sums_url = f"{release_base}/SHA256SUMS"
single = (os.environ.get("CB_DOWNLOAD_URL") or "").strip()
proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip() or None
expected_sha = (os.environ.get("CB_SEED_SHA256") or "").strip().lower()

if single:
    urls = [single]
    sum_urls = []
else:
    prefixes = [
        p.strip().rstrip("/")
        for p in os.environ.get(
            "CB_MIRROR_PREFIXES",
            "https://ghfast.top/,https://ghproxy.net/,https://gh.llkk.cc/",
        ).split(",")
        if p.strip()
    ]
    urls = [raw_url] + [f"{p}/{raw_url}" for p in prefixes]
    sum_urls = [sums_url] + [f"{p}/{sums_url}" for p in prefixes]


def fetch_expected_sha(client: httpx.Client) -> str:
    if expected_sha:
        return expected_sha
    for surl in sum_urls:
        try:
            r = client.get(surl, timeout=15.0)
            if r.status_code != 200:
                continue
            for line in r.text.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1].lstrip("*").endswith(archive_name):
                    digest = parts[0].lower()
                    if len(digest) == 64:
                        print(f"[entrypoint] 已获取官方 SHA256: {digest[:12]}…", flush=True)
                        return digest
        except Exception:  # noqa: BLE001
            continue
    return ""


dest_dir = os.path.join(cache, f"chromium-{ver}-pro")
os.makedirs(cache, exist_ok=True)
tmp_tar = os.path.join(cache, f".cb-download.{os.getpid()}.tar.gz")
tmp_dir = f"{dest_dir}.tmp.{os.getpid()}"
last = None
timeout = httpx.Timeout(connect=15.0, read=120.0, write=15.0, pool=15.0)

with httpx.Client(proxy=proxy, trust_env=False, follow_redirects=True, timeout=timeout) as client:
    want_sha = fetch_expected_sha(client)
    plan = urls * 2
    for attempt, url in enumerate(plan, 1):
        try:
            print(f"[entrypoint] 下载（{attempt}/{len(plan)}）: {url}", flush=True)
            h = hashlib.sha256()
            total = 0
            milestone = 0
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                with open(tmp_tar, "wb") as f:
                    for chunk in resp.iter_bytes(1 << 20):
                        if not chunk:
                            continue
                        f.write(chunk)
                        h.update(chunk)
                        total += len(chunk)
                        if total - milestone >= 32 << 20:
                            milestone = total
                            print(f"[entrypoint]   已下载 {total >> 20} MB…", flush=True)
            if total < 50 * 1024 * 1024:
                raise RuntimeError(f"下载不完整（{total} 字节）")
            got_sha = h.hexdigest().lower()
            if want_sha and got_sha != want_sha:
                raise RuntimeError(f"SHA256 校验失败: got={got_sha[:12]} want={want_sha[:12]}")
            shutil.rmtree(tmp_dir, ignore_errors=True)
            os.makedirs(tmp_dir, exist_ok=True)
            with tarfile.open(tmp_tar, "r:gz") as tf:
                tf.extractall(tmp_dir, filter="data")
            os.remove(tmp_tar)
            chrome_tmp = os.path.join(tmp_dir, "chrome")
            if not os.path.exists(chrome_tmp):
                raise RuntimeError("归档内缺少 chrome 可执行文件")
            if not os.access(chrome_tmp, os.X_OK):
                os.chmod(chrome_tmp, 0o755)
            shutil.rmtree(dest_dir, ignore_errors=True)
            os.replace(tmp_dir, dest_dir)
            chrome = os.path.join(dest_dir, "chrome")
            print(f"[entrypoint] Chromium 就绪: {chrome}")
            sys.exit(0)
        except Exception as exc:  # noqa: BLE001
            last = f"{url} -> {exc}"
            for p in (tmp_tar,):
                try:
                    os.remove(p)
                except OSError:
                    pass
            shutil.rmtree(tmp_dir, ignore_errors=True)
            time.sleep(3)

print(f"[entrypoint] 全部下载源失败（最后错误: {last}），浏览器功能将不可用")
print("[entrypoint] 可选处理：compose 加 HTTPS_PROXY（缺省复用 PICIX_PROXY）/ 挂载种子包 /tmp/cb.tar.gz / CB_MIRROR_PREFIXES 自定义镜像前缀")
sys.exit(1)
PYEOF
    if [ -x "$DIR/chrome" ]; then
      export CLOAKBROWSER_BINARY_PATH="$DIR/chrome"
    fi
  fi
fi

exec python -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
