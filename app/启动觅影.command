#!/bin/bash
# 玩椰 YEEHX · 觅影 —— 双击启动（后台运行版）
# 行为：已在运行 → 直接开浏览器；没在运行 → 装/查依赖（没变就跳过）→ 后台起服务
#       → 等健康检查通过 → 开浏览器 → 本窗口自动关闭。
# 服务在后台持续运行（空闲只占几十 MB），日志在 app/out/app.log；
# 要停止 / 重启：双击「停止觅影.command」（再双击本文件即重启）。原素材全程只读。
set -e
cd "$(dirname "$0")"          # app/
ROOT="$(cd .. && pwd)"        # 仓库根（含 app/ 包）
APP_DIR="$(pwd)"
PORT=8788
LOG="$APP_DIR/out/app.log"
PIDF="$APP_DIR/out/server.pid"

# 记住本窗口 id，结束时自动关掉（仅 Terminal.app；其他终端只会停在"已完成"）
WIN_ID=$(osascript -e 'tell application "Terminal" to id of front window' 2>/dev/null || true)

close_window_and_exit() {
  if [ -n "$WIN_ID" ]; then
    ( sleep 0.4; osascript -e "tell application \"Terminal\" to close (every window whose id is $WIN_ID)" ) >/dev/null 2>&1 &
  fi
  exit 0
}

alive() { curl -s -m 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"ok"'; }

echo "=== 玩椰 YEEHX · 觅影 ==="

# 0) 已经在运行？→ 先对版本号：同版本直接开浏览器；不同版本（比如刚下载的新版，
#    旧版服务还在后台跑）绝不能把用户带进旧界面——落到下面第 3 步的接管逻辑，
#    停掉旧实例换本版本。（2026-07-06 真实用户踩坑：下载 2.1.0 双击启动，
#    看到的还是后台没退的 2.0.0，且一直提示"有更新"。）
MY_VER=$(grep -o '__version__ = "[^"]*"' "$APP_DIR/__init__.py" | cut -d'"' -f2)
if alive; then
  RUN_VER=$(curl -s -m 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -o '"version":"[^"]*"' | cut -d'"' -f4)
  if [ "$RUN_VER" = "$MY_VER" ]; then
    echo "觅影已在运行 → http://127.0.0.1:$PORT （要重启请先双击「停止觅影.command」）"
    open "http://127.0.0.1:$PORT"
    close_window_and_exit
  fi
  echo "端口上运行着另一个版本的觅影（v${RUN_VER:-未知} → 本包 v$MY_VER），自动停旧换新…"
fi

# 1) 找 Python ≥ 3.10（v2.1.2 起用户什么都不用装）：
#    自带便携版 runtime/python → 系统 python3 → 自动下载便携版（国内镜像，约 24MB，
#    只进觅影自己的文件夹，不碰系统）→ 全失败才打开浏览器引导手动安装
PYOK() { "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; }
PYBIN=""
if [ -x "$APP_DIR/runtime/python/bin/python3" ] && PYOK "$APP_DIR/runtime/python/bin/python3"; then
  PYBIN="$APP_DIR/runtime/python/bin/python3"
elif command -v python3 >/dev/null 2>&1 && PYOK "$(command -v python3)"; then
  PYBIN="$(command -v python3)"
else
  echo "没找到合适的 Python —— 自动下载便携版（约 24MB，只装进觅影自己的文件夹，不碰你的系统）…"
  ARCH=$(uname -m)
  case "$ARCH" in
    arm64)  PBS_T="aarch64-apple-darwin" ;;
    *)      PBS_T="x86_64-apple-darwin" ;;
  esac
  PBS_FILE="cpython-3.12.13+20260623-${PBS_T}-install_only_stripped.tar.gz"
  PBS_URL="https://registry.npmmirror.com/-/binary/python-build-standalone/20260623/$PBS_FILE"
  CHECKSUMS="$APP_DIR/runtime-checksums.sha256"
  EXPECTED_SHA=""
  if [ -f "$CHECKSUMS" ]; then
    EXPECTED_SHA=$(awk -v file="$PBS_FILE" '$2 == file { print $1; exit }' "$CHECKSUMS")
  fi
  if ! printf '%s' "$EXPECTED_SHA" | grep -Eq '^[0-9a-f]{64}$'; then
    echo "✗ 安全校验清单缺失或无此机型：$PBS_FILE"
    echo "  为防止安装来源不明的运行时，已停止自动下载。"
    open "https://www.python.org/downloads/macos/"
    read -n1 -p "请从 Python 官网安装 3.12 后，按任意键退出"; exit 1
  fi
  mkdir -p "$APP_DIR/runtime"
  # 下载后必须与仓库内固定 SHA-256 一致；不匹配时 fail closed，绝不解压执行。
  if curl -L --retry 3 -C - --max-time 600 -o "$APP_DIR/runtime/pbs.tar.gz" "$PBS_URL" \
     && [ "$(shasum -a 256 "$APP_DIR/runtime/pbs.tar.gz" | awk '{print $1}')" = "$EXPECTED_SHA" ] \
     && tar -xzf "$APP_DIR/runtime/pbs.tar.gz" -C "$APP_DIR/runtime" \
     && PYOK "$APP_DIR/runtime/python/bin/python3"; then
    rm -f "$APP_DIR/runtime/pbs.tar.gz"
    PYBIN="$APP_DIR/runtime/python/bin/python3"
    echo "便携版 Python 就绪。"
  else
    rm -f "$APP_DIR/runtime/pbs.tar.gz"
    echo ""
    echo "自动下载未通过（网络故障、文件不完整或 SHA-256 不一致）。"
    echo "  为安全起见没有安装该文件。即将打开 Python 官方下载页。"
    echo "装好后请再双击一次本文件。"
    open "https://www.python.org/downloads/macos/"
    read -n1 -p "按任意键退出"; exit 1
  fi
fi

# 2) 虚拟环境 + 依赖（requirements.txt 没变就整段跳过，启动快几秒到几十秒）
VENV="$APP_DIR/.venv"
# venv 坏了自动重建（比如整个文件夹被手动挪过位置，venv 里的解释器链接会断）
if [ -d "$VENV" ] && ! "$VENV/bin/python" -c 'import sys' >/dev/null 2>&1; then
  echo "检测到虚拟环境失效（文件夹挪过位置？），自动重建…"
  rm -rf "$VENV"
fi
if [ ! -d "$VENV" ]; then
  echo "首次运行：创建虚拟环境…"
  "$PYBIN" -m venv "$VENV"
fi
source "$VENV/bin/activate"
REQ_FILE="$APP_DIR/requirements.lock.txt"
OPTIONAL_FILE="$APP_DIR/requirements-optional.lock.txt"
if [ ! -f "$REQ_FILE" ]; then
  echo "✗ 缺少固定依赖清单 requirements.lock.txt，拒绝安装未锁定依赖。"
  read -n1 -p "按任意键退出"; exit 1
fi
REQ_HASH=$({ shasum -a 256 "$REQ_FILE"; [ -f "$OPTIONAL_FILE" ] && shasum -a 256 "$OPTIONAL_FILE"; } | shasum -a 256 | awk '{print $1}')
HASH_FILE="$VENV/.req_hash"
MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"
if [ ! -f "$HASH_FILE" ] || [ "$(cat "$HASH_FILE" 2>/dev/null)" != "$REQ_HASH" ]; then
  echo "检查/安装依赖（共约 80MB，首次约 1-5 分钟；进度条在动就没卡住。之后启动秒开）…"
  # 清华镜像优先（用户几乎全在国内；官方源直连常年只有几十 kB/s，
  # "慢"不会触发失败回退，用户会误以为卡死——2026-07-06 朋友实测教训）；镜像挂了才回官方源。
  # 不在启动时升级 pip；所有安装内容均由带哈希的锁文件决定。
  if ! pip install --require-hashes -i "$MIRROR" -r "$REQ_FILE" 2>"$APP_DIR/pip_err.log"; then
    echo "国内镜像安装失败，自动换官方源重试…"
    pip install --require-hashes -r "$REQ_FILE" 2>>"$APP_DIR/pip_err.log" || {
      echo ""
      echo "✗ 依赖安装失败（两个源都试过了）。常见原因：网络不通 / 代理拦截。"
      echo "  报错细节在 app/pip_err.log，把它发给玩椰即可。"
      read -n1 -p "按任意键退出"; exit 1; }
  fi
  # 可选组件：同样用完整哈希锁；装不上不影响启动（缺 pywebview 就走浏览器）。
  if [ -f "$OPTIONAL_FILE" ]; then
    pip install --require-hashes -i "$MIRROR" -r "$OPTIONAL_FILE" >/dev/null 2>&1 \
      || pip install --require-hashes -r "$OPTIONAL_FILE" >/dev/null 2>&1 || true
  fi
  echo "$REQ_HASH" > "$HASH_FILE"
  echo "依赖就绪。"
else
  echo "依赖未变化，跳过安装。"
fi

# 3) 清掉没退干净的旧实例：只按 PID 文件杀自己人，绝不 pkill 误伤其他项目
if [ -f "$PIDF" ]; then
  OLD=$(cat "$PIDF" 2>/dev/null || true)
  if [ -n "$OLD" ] && ps -p "$OLD" -o command= 2>/dev/null | grep -q "uvicorn app.main:app"; then
    echo "发现上次残留的服务进程（PID $OLD），先停掉…"
    kill "$OLD" 2>/dev/null || true; sleep 1
    kill -9 "$OLD" 2>/dev/null || true
  fi
  rm -f "$PIDF"
fi
# 端口被占但不是我们的 PID 文件记录（比如 MCP 自动拉起的实例）：验明正身后接管
PORT_PID=$(lsof -ti tcp:$PORT 2>/dev/null || true)
if [ -n "$PORT_PID" ] && ps -p "$PORT_PID" -o command= 2>/dev/null | grep -q "uvicorn app.main:app"; then
  echo "端口 $PORT 上有一个旧的觅影实例（PID $PORT_PID），先停掉…"
  kill "$PORT_PID" 2>/dev/null || true; sleep 1
  kill -9 "$PORT_PID" 2>/dev/null || true
fi

# 4) 启动（日志进 app/out/app.log，超 5MB 截一刀）
cd "$ROOT"
mkdir -p "$APP_DIR/out"
if [ -f "$LOG" ] && [ "$(stat -f%z "$LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
  tail -c 1048576 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
# 局域网访问（设置页开关）：开了就绑 0.0.0.0，同 WiFi 手机可用带口令地址访问
HOST=127.0.0.1
if grep -q '"lan_access"[[:space:]]*:[[:space:]]*true' "$APP_DIR/out/app_settings.json" 2>/dev/null; then
  HOST=0.0.0.0
  echo "已开启局域网访问：手机地址见 设置页「手机/局域网访问」（带口令）"
fi
# 独立窗口模式（默认开）：设置页关了、或 pywebview 没装上 → 回落浏览器模式
WINDOW=1
grep -q '"window_mode"[[:space:]]*:[[:space:]]*false' "$APP_DIR/out/app_settings.json" 2>/dev/null && WINDOW=0
python -c 'import webview' >/dev/null 2>&1 || WINDOW=0
# 残留的旧窗口进程也验明正身收掉（desktop 会自带服务子进程）。先温和退出并
# 确认进程消失，再启动新窗口，避免两个 WKWebView 同时争用同一 storage_path。
OLD_WINDOWS=$(ps ax -o pid= -o command= 2>/dev/null | grep "[a]pp.desktop" | awk '{print $1}')
for P in $OLD_WINDOWS; do
  kill "$P" 2>/dev/null || true
done
for _ in $(seq 1 20); do
  STILL_RUNNING=""
  for P in $OLD_WINDOWS; do
    if ps -p "$P" >/dev/null 2>&1; then
      STILL_RUNNING="$STILL_RUNNING $P"
    fi
  done
  [ -z "$STILL_RUNNING" ] && break
  sleep 0.1
done
for P in $STILL_RUNNING; do
  kill -9 "$P" 2>/dev/null || true
done
if [ "$WINDOW" = "1" ]; then
  echo "启动觅影（独立窗口）…（日志：app/out/app.log）"
  YEEHX_PORT=$PORT nohup python -m app.desktop >>"$LOG" 2>&1 &
  APP_PID=$!
  disown "$APP_PID" 2>/dev/null || true
else
  echo "启动服务 http://127.0.0.1:$PORT …（日志：app/out/app.log）"
  nohup python -m uvicorn app.main:app --host $HOST --port $PORT >>"$LOG" 2>&1 &
  SRV_PID=$!
  disown "$SRV_PID" 2>/dev/null || true
  echo "$SRV_PID" > "$PIDF"
fi

# 5) 等服务就绪（最多 60 秒）；窗口模式下窗口会自己弹出，浏览器模式才 open
for i in $(seq 1 60); do
  if alive; then
    if [ "$WINDOW" = "1" ]; then
      echo "觅影已就绪，窗口即将弹出。关闭窗口=退出觅影；本终端窗口自动关闭。"
    else
      echo "服务已就绪，打开浏览器。本窗口将自动关闭；停止服务请双击「停止觅影.command」。"
      open "http://127.0.0.1:$PORT"
    fi
    close_window_and_exit
  fi
  # 窗口模式下 desktop 进程若已死，提前报错（不用干等 60 秒）
  if [ "$WINDOW" = "1" ] && ! ps -p "$APP_PID" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

echo ""
echo "✗ 60 秒内服务没起来。最近日志："
echo "──────────────────────────────"
tail -n 30 "$LOG" 2>/dev/null || true
echo "──────────────────────────────"
echo "完整日志在 app/out/app.log，把上面的报错发我即可。"
read -n1 -p "按任意键退出"
exit 1
