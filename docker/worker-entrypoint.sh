#!/usr/bin/env bash
# ==============================================================================
# 常驻 worker 通用入口：worker-entrypoint.sh preview|tagger|whisper|bgm
#
# 职责（这版 worker 还没队列化，见下方「已知依赖」）：
#   1. 前置探针：DATABASE_URL / 各 worker 的 python 依赖 / VLM 端点 / systemd
#      —— 探不到就**打印明确错误并 exit 非 0**，绝不静默半死（容器 restart 策略会重试，
#      日志里永远有一行说清缺什么）
#   2. 心跳：/app/var/<name>_heartbeat.json（tagger 用 tag_heartbeat.json，面板直接读这个名）
#   3. 转发 SIGTERM 给 worker，等它把当前一批落库再退
#
# worker 种类与镜像边界（**Lite 只有 preview，其余三个都需要 Full 的重依赖**）：
#   preview = CPU 处理腿（方案 A / 打包 ）：消费 batch_jobs 队列里的本地导入作业，
#             跑 `scripts/batch_worker.py --watch` → ingest 入库 + scene_worker 切镜 +
#             关键帧 + 缩略图 + 运动量实测。**零模型**：只要 ffmpeg/ffprobe 和处理脚本在，
#             cv2/numpy/av 全都不需要（缺了就走诚实降级路径）。Lite/Full 都能跑。
#   tagger  = AI 语义打标，需要 cv2+numpy+外部 VLM 端点（只有 Full）
#   whisper = 本地转写，需要 faster-whisper + 烤进镜像的 CT2 快照（只有 Full）
#   bgm     = 听歌识曲，需要 shazamio + 出网（只有 Full）
#
# 已知依赖（另一张卡在做队列化，落地前这版就是这样）：
#   * tagger 仍通过 `systemctl --user` 观察/控制 timer（scripts/tag_runtime.py）。容器内
#     没有 systemd 时该函数返回「不可用」并放行 —— 打标本身不崩，但**面板的
#     start/stop 按钮与 timer 状态会降级**（返回未知/失败 JSON，不是 500）。
#     需要硬性 systemd 的场景：INSP_REQUIRE_SYSTEMD=1，此时直接 exit 78。
#   * tagger 需要外部 VLM 端点（TAGGER_BASE_URL / TAGGER_MODEL），容器里不带推理引擎。
#   * whisper：Full 镜像自带 faster-whisper + 烤进镜像的 base 模型（HF_HUB_CACHE=
#     /opt/whisper/hub），启动探针会真跑 panel.asr.resolve_whisper_model()，
#     解析不到就报 missing_model 退出 —— 绝不「静默联网下载然后卡死」。
#   * bgm：Full 镜像自带 shazamio，无模型文件；启动探针会预检 shazam 端点连通性，
#     不通就报 missing_network 退出（否则 worker 会把每条素材的 bgm_attempts 烧到
#     上限，等于永久放弃这批素材）。
# ==============================================================================
set -uo pipefail

NAME="${1:-}"
case "$NAME" in
    preview|tagger|whisper|bgm) ;;
    *)
        echo "usage: worker-entrypoint.sh preview|tagger|whisper|bgm" >&2
        exit 64
        ;;
esac

# 容器内 var 目录：**写死**，与 compose 里 `${INSP_VAR_DIR:-./var}:/app/var` 的挂载目标一致。
# 以前这里读 `${INSP_VAR_DIR}`，而 `INSP_VAR_DIR` 同时是 .env.selfhost 里的**宿主路径**旋钮
# —— 一个名字两个含义（宿主 `./var` vs 容器 `/app/var`）是陷阱。宿主路径只在 volumes 用，
# 容器路径由挂载契约固定，不需要第二个旋钮。
VAR_DIR="/app/var"
HB_INTERVAL="${INSP_HEARTBEAT_INTERVAL:-30}"

# tagger 的心跳文件名跟生产对齐（panel/tagging.py 读 var/tag_heartbeat.json）；
# 其余 worker 用 <name>_heartbeat.json。同时给 tagger 建一个 tagger_heartbeat.json 软链，
# 让「<name>_heartbeat.json」这套命名对三个 worker 一致可查。
if [ "$NAME" = "tagger" ]; then
    HB="${VAR_DIR}/tag_heartbeat.json"
else
    HB="${VAR_DIR}/${NAME}_heartbeat.json"
fi

mkdir -p "$VAR_DIR" "${VAR_DIR}/logs" 2>/dev/null || true

log()  { printf '[worker-entrypoint:%s] %s\n' "$NAME" "$*"; }
beat() { python /app/docker/worker_heartbeat.py --path "$HB" --worker "$NAME" "$@" || true; }

# fail <status> <exit_code> <detail>
fail() {
    local status="$1" code="$2"; shift 2
    log "ERROR: $*"
    beat --status "$status" --detail "$*" --pid 0
    exit "$code"
}

# ---- 1. 通用前置：DSN ----
[ -n "${DATABASE_URL:-}" ] || fail missing_config 78 "缺少 DATABASE_URL（compose 里由 db 服务拼装；不要手填生产库）"

# ---- 2. systemd 探针（容器内通常没有；降级而非崩溃，除非显式要求） ----
SYSTEMD_OK=0
if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    SYSTEMD_OK=1
fi
if [ "${INSP_REQUIRE_SYSTEMD:-0}" = "1" ] && [ "$SYSTEMD_OK" != "1" ]; then
    fail systemd_unavailable 78 "本 worker 要求 systemd --user 控制单元，但容器内没有可用 systemd（systemctl 缺失或 --user 不可达）。请用宿主 systemd 部署，或等队列化改造落地。"
fi
if [ "$SYSTEMD_OK" != "1" ]; then
    log "WARN: 容器内无 systemd —— panel 的 start/stop 与 timer 状态会降级（不崩，返回未知/失败 JSON）"
fi

# ---- 2.5 生成 /app/.env（tagger 的 scripts 侧只认这个文件，不读 DATABASE_URL 环境变量） ----
# /app 不可写（非 root），镜像里 /app/.env 是指向 /app/var/.env 的软链；var 是挂载卷。
if [ -d "${VAR_DIR}" ] && [ -w "${VAR_DIR}" ]; then
    ( umask 077; printf '# 由 docker/worker-entrypoint.sh 启动时生成（/app/.env 软链到这里）\nDATABASE_URL=%s\n' "$DATABASE_URL" > "${VAR_DIR}/.env" )
    chmod 600 "${VAR_DIR}/.env" 2>/dev/null || true
    log "已生成 ${VAR_DIR}/.env（600）供 scripts 侧读取 DSN"
else
    log "WARN: ${VAR_DIR} 不可写，无法生成 /app/.env —— tagger 会因「没有 DSN」退出"
fi

# ---- 3. 各 worker 的依赖与命令 ----
# 注意：探针跑完之前**不写 starting**。否则一个缺依赖的 worker 会反复把心跳刷成
# "starting"，healthcheck 抓到那一瞬间就会误判成健康（实测踩到过）。
case "$NAME" in
    preview)
        # ---- CPU 处理腿（Lite 的立身之本）：只做切镜/关键帧/缩略图，零模型 ----
        # 探针口径与 panel/local_import.py 的能力位**逐字对齐**（ffmpeg + 处理脚本在），
        # 这样「入口说能跑」和「/api/capabilities 说能跑」不可能分叉。
        command -v ffmpeg >/dev/null 2>&1 \
            || fail missing_dependency 69 "处理腿需要 ffmpeg（切镜 scene-detect + 抽关键帧/缩略图）。本镜像没有：Lite/Full 现在都已内置静态 ffmpeg，请确认用的是 upinstudio:lite/full 且已 docker compose build 重建（旧镜像比代码旧是这张卡的老坑）。"
        command -v ffprobe >/dev/null 2>&1 \
            || fail missing_dependency 69 "处理腿需要 ffprobe（时长/帧率/音轨数探测）。本镜像没有，请重建镜像。"
        python - <<'PY' || fail missing_dependency 69 "处理腿的脚本不在本构建里（需要 scripts/ingest.py、scripts/scene_worker.py、scripts/batch_worker.py、vendor/reelbench/motion.py）。Dockerfile 缺 COPY scripts/vendor 时就是这种状态，能力位 preview_worker 也会如实报 false。"
from panel.local_import import _probe_worker_scripts
raise SystemExit(0 if _probe_worker_scripts() else 1)
PY
        # 消费的是 batch_jobs 队列：认领走 SKIP LOCKED + 令牌，多个 preview 并存也安全。
        # --watch = 常驻轮询（空队列不退出），所以不需要 INSP_WORKER_IDLE_LOOP。
        CMD=(python scripts/batch_worker.py --watch
             --poll-interval "${INSP_PREVIEW_POLL_INTERVAL:-5}"
             --heartbeat-interval "${INSP_PREVIEW_HEARTBEAT_INTERVAL:-10}")
        ;;
    tagger)
        python -c 'import cv2, numpy' 2>/dev/null \
            || fail missing_dependency 69 "tagger 需要 cv2 + numpy（拆镜拼宫格）；本镜像没有，请用 Full 镜像。"
        [ -n "${TAGGER_BASE_URL:-}" ] \
            || fail missing_config 78 "tagger 需要 TAGGER_BASE_URL（VLM 端点，如 http://host:1234/v1）；容器内不带推理引擎。"
        [ -n "${TAGGER_MODEL:-}" ] \
            || fail missing_config 78 "tagger 需要 TAGGER_MODEL（如 qwen3.8-27b）；与 TAGGER_BASE_URL 成对配置。"
        ln -sf "$(basename "$HB")" "${VAR_DIR}/tagger_heartbeat.json" 2>/dev/null || true
        # 参数与生产 unit 对齐（--no-camera --camera-geo auto 是 2026-10-28 止血后的值）
        CMD=(python scripts/grid_tagger_v3.py
             --write
             --grid "${TAGGER_GRID:-4}"
             --batch "${TAGGER_BATCH:-48}"
             --parallel "${TAGGER_PARALLEL:-4}"
             --long-side "${TAGGER_LONG_SIDE:-480}"
             --max-seconds "${TAGGER_MAX_SECONDS:-172800}"
             --schema-version 2
             --no-camera --camera-geo auto
             --model "$TAGGER_MODEL"
             --base-url "$TAGGER_BASE_URL"
             --heartbeat "$HB"
             --ledger "${VAR_DIR}/logs/tag_loop_ledger.jsonl")
        ;;
    whisper)
        python -c 'import faster_whisper' 2>/dev/null \
            || fail missing_dependency 69 "whisper worker 需要 faster-whisper；本镜像没有，请用 Full 镜像（upinstudio:full）。"
        # 模型解析探针：与 worker 用的是同一个函数（panel.asr.resolve_whisper_model），
        # 所以「探针过 = worker 一定过」。Full 镜像把 base 快照烤在 HF_HUB_CACHE 里，
        # 正常是纯本地读盘；用户挂了更大的快照卷就自动挑 turbo → large-v3 → base。
        python - <<'PY' || fail missing_model 69 "whisper 模型不可用：panel.asr 在 HF_HUB_CACHE 里找不到完整 CT2 快照（需 model.bin+config.json+tokenizer.json）。Full 镜像自带 base；想用 turbo/large-v3 请把带快照的目录挂到 /opt/whisper/hub 或设 HF_HUB_CACHE。"
import os
from panel import asr
choice = asr.resolve_whisper_model()
size = sum(os.path.getsize(os.path.join(dp, f))
           for dp, _, fs in os.walk(choice.path) for f in fs)
print(f"[preflight] whisper 模型 {choice.label} @ {choice.path} ({size/1048576:.1f} MiB)")
PY
        CMD=(python scripts/whisper_worker.py)
        ;;
    bgm)
        python -c 'import shazamio' 2>/dev/null \
            || fail missing_dependency 69 "bgm worker 需要 shazamio（听歌识曲指纹）；本镜像没有，请用 Full 镜像。"
        # 网络预检：shazam 不通时**必须**在启动阶段就失败。否则 bgm_worker 会把每条
        # 待识别素材的 bgm_attempts 各 +1，两次之后整批素材被永久跳过（比崩溃更坏）。
        # 探测顺序：api.shazam.com → api.shazam.io（shazamio 0.8 用前者）。
        python - <<'PY' || fail missing_network 69 "bgm worker 需要出网访问 shazam 指纹 API，但 api.shazam.com/api.shazam.io 都连不上。容器看不到宿主 127.0.0.1 的代理，请设 INSP_HTTP_PROXY=http://<宿主IP>:<端口> 后重启。"
import socket, sys
targets = [("api.shazam.com", 443), ("api.shazam.io", 443)]
errors = []
for host, port in targets:
    try:
        with socket.create_connection((host, port), timeout=8):
            print(f"[preflight] shazam 可达：{host}:{port}")
            sys.exit(0)
    except OSError as exc:
        errors.append(f"{host}:{port} {type(exc).__name__}: {exc}")
print("[preflight] shazam 全部不可达：" + " | ".join(errors), file=sys.stderr)
sys.exit(1)
PY
        CMD=(python scripts/bgm_worker.py)
        ;;
esac

CHILD=""
HB_PID=""

term() {
    log "收到 SIGTERM → 转发给 worker"
    [ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null
    [ -n "$HB_PID" ] && kill "$HB_PID" 2>/dev/null
    [ -n "$CHILD" ] && wait "$CHILD" 2>/dev/null
    beat --status stopped --detail "SIGTERM 退出" --pid 0
    exit 143
}
trap term TERM INT

# 常驻语义：
#   * tagger 是「跑完就退」的作业型脚本（没有待打标镜头 → exit 0）。靠这里循环 +
#     空闲休眠把它变成真正常驻（= 生产 systemd unit 的 Restart=always），否则空库时
#     会 1 秒一次重启风暴。INSP_WORKER_IDLE_LOOP=1 打开（compose 里给 tagger 设）。
#   * whisper/bgm 自己就是无限循环，退出即异常 → 按退出码收场，不循环。
#   * 心跳：tagger 每批自写（字段更全），这里不抢写；whisper/bgm 由循环保证 mtime 新鲜。
IDLE_LOOP="${INSP_WORKER_IDLE_LOOP:-0}"
IDLE_SLEEP="${INSP_WORKER_IDLE_SLEEP:-60}"

beat --status starting --detail "前置探针全部通过，准备启动 ${NAME}" --pid 0

while :; do
    log "启动：${CMD[*]}"
    "${CMD[@]}" &
    CHILD=$!
    if [ "$NAME" != "tagger" ]; then
        # 常驻健康态用 `ok`（不是 `running`）：whisper/bgm 的进程在 = 依赖齐、模型能加载、
        # 循环在转，对外只有「健康 / 明确失败」两种语义。健康检查
        # (docker/worker_healthcheck.py) 认 FAILED_STATUSES 里的状态为 unhealthy，
        # `ok` 就是「探针全过 + 进程活着 + 心跳新鲜」。
        beat --status ok --detail "worker pid ${CHILD} 运行中（心跳每 ${HB_INTERVAL}s 刷新）" --pid "$CHILD" --loop "$HB_INTERVAL" &
        HB_PID=$!
    else
        beat --status running --detail "worker pid ${CHILD}（心跳由 tagger 每批自写）" --pid "$CHILD"
    fi

    wait "$CHILD"; RC=$?
    CHILD=""
    if [ -n "$HB_PID" ]; then kill "$HB_PID" 2>/dev/null; HB_PID=""; fi

    if [ "$RC" -ne 0 ]; then
        beat --status error --detail "worker 退出码 ${RC}（详见容器日志）" --pid 0
        log "worker 异常退出 rc=${RC}"
        exit "$RC"
    fi

    if [ "$IDLE_LOOP" != "1" ]; then
        beat --status stopped --detail "worker 正常退出" --pid 0
        log "worker 正常退出"
        exit 0
    fi

    beat --status idle --detail "本轮无待处理任务，${IDLE_SLEEP}s 后重试" --pid 0
    log "本轮正常结束（无待处理任务），${IDLE_SLEEP}s 后重试"
    sleep "$IDLE_SLEEP" &
    CHILD=$!
    wait "$CHILD"; CHILD=""   # 让 SIGTERM 能打断这段休眠（trap 里 kill 掉它）
done
