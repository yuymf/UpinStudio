#!/usr/bin/env bash
# ==============================================================================
# 面板容器入口：等库 → 首启初始化 schema → 起 uvicorn（单进程）
#
# 纪律：
#   * 等库用轮询，不 sleep 猜（compose 的 depends_on: service_healthy 只在启动那一刻
#     成立，db 重启/慢启动时仍要靠这里兜住）；探测实现见 docker/wait_db.py
#   * schema 只在空库跑一次，见 docker/init_schema.py
#   * 最后 exec 成 uvicorn 进程（PID 1 收到 SIGTERM 直接透传给应用，不留孤儿）
# ==============================================================================
set -euo pipefail

PORT="${INSP_PORT:-3920}"

log() { printf '[entrypoint-panel] %s\n' "$*"; }

# ---- 1. 等 db 就绪（docker/wait_db.py：pg_isready 有就用，没有就 psycopg 连接轮询） ----
# 为什么不 sleep 猜：compose 的 depends_on: service_healthy 只在启动那一刻成立，
# db 重启 / 慢盘时仍要靠这里兜住，而 sleep 出来的时间要么白等要么不够。
python /app/docker/wait_db.py

# ---- 1.5 确保上传落点可写（issue #3）----
# bind mount 源目录若不存在，docker 以 root 建之，容器 uid 写不进。
# 这里尽力 mkdir + 检测可写；不可写则打警告（不崩，上传 API 会返回明确错误）。
INCOMING_DIR="${INSP_INCOMING_DIR:-/mnt/data/incoming}"
if ! mkdir -p "$INCOMING_DIR" 2>/dev/null; then
  echo "[entrypoint-panel] WARN: 无法创建 $INCOMING_DIR（可能权限不足），上传功能将不可用"
elif ! [ -w "$INCOMING_DIR" ]; then
  echo "[entrypoint-panel] WARN: $INCOMING_DIR 不可写（容器 uid=$(id -u)），请检查宿主目录权限：chown $(id -u):$(id -g) $INCOMING_DIR"
fi

# ---- 2. 空库时初始化 schema（幂等；已初始化会自己跳过） ----
python /app/docker/init_schema.py

# ---- 3. 起服务 ----
log "启动 uvicorn（${INSP_HOST:-0.0.0.0}:${PORT}，flavor=${INSP_IMAGE_FLAVOR:-?}）"
exec python /app/docker/panel_launch.py
