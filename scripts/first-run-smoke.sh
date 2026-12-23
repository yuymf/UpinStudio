#!/usr/bin/env bash
# =============================================================================
# scripts/first-run-smoke.sh — UpinStudio 首跑冒烟（隔离测试栈）
#
# 在新建的隔离 Lite 测试栈上，用镜像自带 ffmpeg 现生成短合成素材，跑通：
#   真实 HTTP 登录 → 上传 → worker 切镜 → 关键帧/缩略图 → 下载含有效事件的 EDL。
#
# 用法：
#   bash scripts/first-run-smoke.sh                  完整冒烟
#   bash scripts/first-run-smoke.sh --check-edl FILE 离线校验一个 EDL 文件
#   bash scripts/first-run-smoke.sh --help | -h      显示帮助
#
# 依赖：bash 3.2+、docker、docker compose（v2 或更新）、curl、awk/sed/grep、/dev/urandom。
#       不需要宿主 python / ffmpeg / jq；合成素材由镜像内 ffmpeg 现生成。
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/docker-compose.lite.yml"
QUICKSTART="$REPO_ROOT/scripts/quickstart.sh"

WORK=""
STACK=""
NET=""
IMAGE=""
PORT=""
SUBNET=""
PW_FILE=""

usage() {
  cat <<'USAGE'
用法：
  bash scripts/first-run-smoke.sh                  完整首跑冒烟（新建隔离 Lite 测试栈）
  bash scripts/first-run-smoke.sh --check-edl FILE 离线校验一个 CMX3600 EDL 文件
  bash scripts/first-run-smoke.sh --help | -h      显示帮助

依赖：
  bash 3.2+、docker、docker compose（v2 或更新）、curl、awk/sed/grep、/dev/urandom
  （不需要宿主 python / ffmpeg / jq；合成素材由镜像内 ffmpeg 现生成）

环境变量：
  INSP_SMOKE_READY_TIMEOUT  等待 /health 就绪的秒数（默认 300）
  INSP_SMOKE_JOB_TIMEOUT    等待导入任务完成的秒数（默认 120）
  INSP_SMOKE_KEEP=1         保留临时工作目录与测试镜像（便于排查）
USAGE
}

warn() {
  printf '警告：%s\n' "$*" >&2
}

gen_password() {
  local n="$1" pw
  pw="$(dd if=/dev/urandom bs=4096 count=1 2>/dev/null | LC_ALL=C tr -d -c 'A-Za-z0-9' | cut -c1-"$n")"
  if [ "${#pw}" -ne "$n" ]; then
    printf '错误：随机密码生成长度不足（期望 %s，实际 %s），拒绝使用弱口令。\n' "$n" "${#pw}" >&2
    return 1
  fi
  printf '%s' "$pw"
}

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    return 1
  fi
}

json_str() {
  awk -v key="$2" '
    { line = line $0 " " }
    END {
      pat = "\"" key "\"[[:space:]]*:[[:space:]]*\"[^\"]*\""
      if (match(line, pat)) {
        s = substr(line, RSTART, RLENGTH)
        sub(/^[^:]*:[[:space:]]*"/, "", s)
        sub(/"$/, "", s)
        printf "%s", s
      }
    }
  ' "$1"
}

json_num() {
  awk -v key="$2" '
    { line = line $0 " " }
    END {
      pat = "\"" key "\"[[:space:]]*:[[:space:]]*[0-9]+"
      if (match(line, pat)) {
        s = substr(line, RSTART, RLENGTH)
        sub(/^[^:]*:[[:space:]]*/, "", s)
        printf "%s", s
      }
    }
  ' "$1"
}

port_in_use() {
  local p="$1"
  if (exec 3<>/dev/tcp/127.0.0.1/$p) 2>/dev/null; then
    return 0
  fi
  if [ -n "$(docker ps --filter "publish=$p" -q 2>/dev/null || true)" ]; then
    return 0
  fi
  return 1
}

pick_port() {
  local p=3930
  while [ "$p" -le 3999 ]; do
    if [ "$p" != "3920" ] && ! port_in_use "$p"; then
      printf '%s' "$p"
      return 0
    fi
    p=$((p + 1))
  done
  return 1
}

pick_subnet() {
  local ids dump third cand
  ids="$(docker network ls -q 2>/dev/null || true)"
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    dump="$(docker network inspect $ids 2>/dev/null || true)"
  else
    dump=""
  fi
  third=240
  while [ "$third" -le 250 ]; do
    cand="10.89.${third}.0/24"
    if ! grep -Fq "$cand" <<< "$dump"; then
      printf '%s' "$cand"
      return 0
    fi
    third=$((third + 1))
  done
  return 1
}

# CMX3600 EDL 校验。成功时 stdout 输出事件数并返回 0；失败打印具体原因并返回 1。
validate_edl() {
  local file="$1" count
  if [ ! -f "$file" ]; then
    printf 'EDL 校验失败：文件不存在：%s\n' "$file" >&2
    return 1
  fi
  if ! grep -Eq '^TITLE:[[:space:]]*[^[:space:]]' "$file"; then
    printf 'EDL 校验失败：缺少非空 TITLE: 行\n' >&2
    return 1
  fi
  if ! grep -Eq '^FCM:[[:space:]]*NON-DROP FRAME[[:space:]]*$' "$file"; then
    printf 'EDL 校验失败：缺少 FCM: NON-DROP FRAME 行\n' >&2
    return 1
  fi
  count="$(awk '
    BEGIN {
      n = 0
      pending = 0
      bad = 0
      event_re = "^[0-9][0-9][0-9][[:space:]]+AX[[:space:]]+V[[:space:]]+C[[:space:]]+[0-9][0-9]:[0-9][0-9]:[0-9][0-9]:[0-9][0-9][[:space:]]+[0-9][0-9]:[0-9][0-9]:[0-9][0-9]:[0-9][0-9][[:space:]]+[0-9][0-9]:[0-9][0-9]:[0-9][0-9]:[0-9][0-9][[:space:]]+[0-9][0-9]:[0-9][0-9]:[0-9][0-9]:[0-9][0-9][[:space:]]*$"
      clip_re = "^[*][[:space:]]+FROM CLIP NAME:"
      ev_prefix = "^[0-9][0-9][0-9][[:space:]]+AX[[:space:]]"
    }
    {
      line = $0
      sub(/\r$/, "", line)
      if (line ~ ev_prefix && line !~ event_re) {
        printf "EDL 校验失败：第 %d 行事件格式或时间码畸形：%s\n", NR, line > "/dev/stderr"
        bad = 1
        next
      }
      if (line ~ event_re) {
        if (pending) {
          printf "EDL 校验失败：第 %d 行的上一条事件缺少 * FROM CLIP NAME: 行\n", NR > "/dev/stderr"
          bad = 1
        }
        nt = split(line, f, /[[:space:]]+/)
        if (nt < 6 || f[5] == f[6]) {
          printf "EDL 校验失败：第 %d 行事件 start 与 end 时间码相同：%s\n", NR, f[5] > "/dev/stderr"
          bad = 1
        }
        n++
        pending = 1
        next
      }
      if (pending && line ~ clip_re) {
        pending = 0
      }
    }
    END {
      if (pending) {
        printf "EDL 校验失败：最后一条事件缺少 * FROM CLIP NAME: 行\n" > "/dev/stderr"
        bad = 1
      }
      if (n < 2) {
        printf "EDL 校验失败：有效事件数 %d < 2\n", n > "/dev/stderr"
        bad = 1
      }
      if (bad) exit 1
      printf "%d", n
    }
  ' "$file")" || return 1
  printf '%s' "$count"
}

preflight_smoke() {
  if ! command -v docker >/dev/null 2>&1; then
    printf '错误：找不到 docker 命令（完整冒烟需要 docker）。\n' >&2
    return 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    printf '错误：需要 Docker Compose 的 docker compose 子命令（docker compose version 执行失败）。\n' >&2
    return 1
  fi
  if ! command -v curl >/dev/null 2>&1; then
    printf '错误：找不到 curl 命令（完整冒烟需要 curl）。\n' >&2
    return 1
  fi
  if [ ! -f "$COMPOSE_FILE" ]; then
    printf '错误：找不到 %s\n' "$COMPOSE_FILE" >&2
    return 1
  fi
  if [ ! -f "$QUICKSTART" ]; then
    printf '错误：找不到 %s\n' "$QUICKSTART" >&2
    return 1
  fi
  return 0
}

cleanup() {
  local rc=$? tmp_base
  trap - EXIT INT TERM
  set +u

  if [ -n "${PW_FILE:-}" ] && [ -f "${PW_FILE:-}" ]; then
    rm -f "$PW_FILE" 2>/dev/null || true
  fi

  if [ -n "${WORK:-}" ] && [ -d "$WORK" ]; then
    if [ -f "$WORK/smoke.env" ]; then
      INSP_QUICKSTART_ENV_FILE="$WORK/smoke.env" bash "$QUICKSTART" stop >/dev/null 2>&1 || \
        warn "quickstart.sh stop 失败（继续清理）"
      docker compose -p "$STACK" --env-file "$WORK/smoke.env" -f "$COMPOSE_FILE" \
        down --remove-orphans --timeout 10 >/dev/null 2>&1 || \
        warn "docker compose down 失败（继续清理）"
    fi
    if [ "${INSP_SMOKE_KEEP:-}" = "1" ]; then
      printf 'INSP_SMOKE_KEEP=1，保留冒烟工作目录：%s\n' "$WORK"
    else
      if [ -n "${IMAGE:-}" ]; then
        docker run --rm -u 0 -v "$WORK:/w" --entrypoint sh "$IMAGE" \
          -c 'rm -rf /w/pgdata' >/dev/null 2>&1 || \
          warn "容器清理 pgdata 失败"
      fi
      tmp_base="${TMPDIR:-/tmp}"
      while [ -n "$tmp_base" ] && [ "${tmp_base%/}" != "$tmp_base" ]; do
        tmp_base="${tmp_base%/}"
      done
      case "$WORK" in
        "$tmp_base"/upinstudio-smoke.*)
          rm -rf "$WORK" 2>/dev/null || warn "删除工作目录失败：$WORK"
          ;;
        *)
          warn "工作目录路径异常，拒绝 rm -rf：$WORK"
          ;;
      esac
    fi
  fi

  if [ "${INSP_SMOKE_KEEP:-}" != "1" ] && [ -n "${IMAGE:-}" ]; then
    docker image rm "$IMAGE" >/dev/null 2>&1 || true
  fi

  exit "$rc"
}

run_smoke() {
  local start_ts epoch pg_pw login_pw sha_before sha_after code
  local tmp_base synth ts job_id total_items job_timeout job_deadline
  local status done_n failed_n reason last_job_status
  local assets_json count asset_id kf_file th_file kf_bytes th_bytes
  local magic edl_file event_count elapsed url jar

  preflight_smoke || return 1

  start_ts="$(date +%s)"
  tmp_base="${TMPDIR:-/tmp}"
  while [ -n "$tmp_base" ] && [ "${tmp_base%/}" != "$tmp_base" ]; do
    tmp_base="${tmp_base%/}"
  done
  WORK="$(umask 077; mktemp -d "$tmp_base/upinstudio-smoke.XXXXXX")" || {
    printf '错误：无法创建临时工作目录\n' >&2
    return 1
  }
  trap cleanup EXIT

  epoch="$(date +%s)"
  STACK="upinstudio-smoke-${epoch}-$$"
  NET="$STACK"
  IMAGE="upinstudio:lite-smoke-${epoch}-$$"

  PORT="$(pick_port)" || {
    printf '错误：3930 起找不到空闲端口\n' >&2
    return 1
  }
  SUBNET="$(pick_subnet)" || {
    printf '错误：10.89.240.0/24..10.89.250.0/24 都已被 docker 网络占用\n' >&2
    return 1
  }

  mkdir -p "$WORK/pgdata" "$WORK/data" "$WORK/var" "$WORK/incoming" || {
    printf '错误：无法创建冒烟工作目录\n' >&2
    return 1
  }

  pg_pw="$(gen_password 32)" || return 1
  login_pw="$(gen_password 24)" || return 1

  (
    umask 077
    cat > "$WORK/smoke.env" <<ENVF
# UpinStudio 首跑冒烟专用（一次性，0600；绝不提交、绝不打印密码）
INSP_STACK_NAME=$STACK
INSP_NET_NAME=$NET
INSP_IMAGE=$IMAGE
INSP_PG_PASSWORD=$pg_pw
INSP_LOGIN_PASSWORD=$login_pw
INSP_PG_USER=upin
INSP_PG_DB=upin
INSP_PGDATA=$WORK/pgdata
INSP_DATA_DIR=$WORK/data
INSP_VAR_DIR=$WORK/var
INSP_INCOMING_DIR=$WORK/incoming
INSP_PANEL_PORT=$PORT
INSP_BIND_IP=127.0.0.1
INSP_SUBNET=$SUBNET
INSP_UID=$(id -u)
INSP_GID=$(id -g)
INSP_SUPERVISOR=queue
INSP_PREVIEW_POLL_INTERVAL=1
ENVF
  ) || {
    printf '错误：写不出 %s\n' "$WORK/smoke.env" >&2
    return 1
  }
  chmod 600 "$WORK/smoke.env" || return 1

  url="http://127.0.0.1:$PORT"
  jar="$WORK/cookies.txt"

  printf '==> 启动隔离测试栈 %s（端口 %s，子网 %s）\n' "$STACK" "$PORT" "$SUBNET"
  if ! INSP_QUICKSTART_ENV_FILE="$WORK/smoke.env" \
       INSP_QUICKSTART_TIMEOUT="${INSP_SMOKE_READY_TIMEOUT:-300}" \
       bash "$QUICKSTART" up; then
    printf '冒烟失败：quickstart.sh up 失败\n' >&2
    return 1
  fi

  sha_before="$(sha256_file "$WORK/smoke.env")" || {
    printf '冒烟失败：无法计算 smoke.env 的 sha256\n' >&2
    return 1
  }
  if ! INSP_QUICKSTART_ENV_FILE="$WORK/smoke.env" \
       INSP_QUICKSTART_TIMEOUT="${INSP_SMOKE_READY_TIMEOUT:-300}" \
       bash "$QUICKSTART" up; then
    printf '冒烟失败：二次 quickstart.sh up 失败\n' >&2
    return 1
  fi
  sha_after="$(sha256_file "$WORK/smoke.env")" || return 1
  if [ "$sha_before" != "$sha_after" ]; then
    printf '冒烟失败：二次 quickstart up 改动了 smoke.env（sha256 变化）\n' >&2
    return 1
  fi
  code="$(curl -sS -o "$WORK/health2.json" -w '%{http_code}' "$url/health" 2>/dev/null)" || code=""
  if [ "$code" != "200" ] || [ ! -f "$WORK/health2.json" ] || \
     ! grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"' "$WORK/health2.json"; then
    printf '冒烟失败：二次启动后 /health 不是 ok（HTTP %s）\n' "${code:-无响应}" >&2
    return 1
  fi

  ts="$(date +%s)"
  synth="$WORK/synthetic-$ts.mp4"
  printf '==> 用镜像内 ffmpeg 生成合成素材\n'
  if ! docker run --rm -u "$(id -u):$(id -g)" -v "$WORK:/work" --entrypoint ffmpeg "$IMAGE" \
      -v error \
      -f lavfi -i smptebars=size=320x240:rate=25:duration=1.2 \
      -f lavfi -i testsrc2=size=320x240:rate=25:duration=1.2 \
      -filter_complex "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]" \
      -map "[v]" -c:v libx264 -preset ultrafast -y "/work/synthetic-$ts.mp4"; then
    printf '冒烟失败：ffmpeg 生成合成素材失败\n' >&2
    return 1
  fi
  if [ ! -s "$synth" ]; then
    printf '冒烟失败：合成素材不存在或为空：%s\n' "$synth" >&2
    return 1
  fi

  PW_FILE="$WORK/.pw"
  ( umask 077; awk -v key="INSP_LOGIN_PASSWORD" '
      { line = $0; sub(/\r$/, "", line) }
      index(line, key "=") == 1 { val = substr(line, length(key) + 2); found = 1 }
      END { if (found) printf "%s", val }
    ' "$WORK/smoke.env" > "$PW_FILE" ) || {
    printf '冒烟失败：无法提取登录密码到临时文件\n' >&2
    return 1
  }
  chmod 600 "$PW_FILE" || return 1

  printf '==> 登录\n'
  code="$(curl -sS -c "$jar" -b "$jar" -o /dev/null -w '%{http_code}' \
    --data-urlencode "password@$PW_FILE" \
    --data-urlencode "next=/" \
    "$url/login" 2>/dev/null)" || code=""
  rm -f "$PW_FILE"
  PW_FILE=""
  if [ "$code" != "303" ]; then
    printf '冒烟失败：登录返回 HTTP %s（期望 303）\n' "${code:-无响应}" >&2
    return 1
  fi

  printf '==> 上传合成素材\n'
  code="$(curl -sS -b "$jar" -c "$jar" -o "$WORK/upload.json" -w '%{http_code}' \
    -F "files[]=@$synth;type=video/mp4" \
    "$url/api/import/upload" 2>/dev/null)" || code=""
  if [ "$code" != "202" ]; then
    printf '冒烟失败：上传返回 HTTP %s（期望 202）\n' "${code:-无响应}" >&2
    return 1
  fi
  job_id="$(json_num "$WORK/upload.json" job_id)"
  total_items="$(json_num "$WORK/upload.json" total_items)"
  case "$job_id" in
    ''|*[!0-9]*)
      printf '冒烟失败：上传响应缺少有效 job_id\n' >&2
      return 1
      ;;
  esac
  case "$total_items" in
    ''|*[!0-9]*)
      printf '冒烟失败：上传响应缺少有效 total_items\n' >&2
      return 1
      ;;
  esac
  if [ "$total_items" -lt 1 ]; then
    printf '冒烟失败：上传响应 total_items=%s < 1\n' "$total_items" >&2
    return 1
  fi

  job_timeout="${INSP_SMOKE_JOB_TIMEOUT:-120}"
  case "$job_timeout" in
    ''|*[!0-9]*)
      printf '冒烟失败：INSP_SMOKE_JOB_TIMEOUT 必须是正整数（当前：%s）\n' "$job_timeout" >&2
      return 1
      ;;
  esac
  job_timeout=$((10#$job_timeout))
  if [ "$job_timeout" -le 0 ]; then
    printf '冒烟失败：INSP_SMOKE_JOB_TIMEOUT 必须是正整数\n' >&2
    return 1
  fi

  printf '==> 等待导入任务 #%s 完成（超时 %s 秒）\n' "$job_id" "$job_timeout"
  job_deadline=$(( $(date +%s) + job_timeout ))
  last_job_status="尚未查询"
  while :; do
    code="$(curl -sS -b "$jar" -o "$WORK/job.json" -w '%{http_code}' \
      "$url/api/import/jobs/$job_id" 2>/dev/null)" || code=""
    if [ "$code" = "200" ] && [ -f "$WORK/job.json" ]; then
      status="$(json_str "$WORK/job.json" status)"
      done_n="$(json_num "$WORK/job.json" done)"
      failed_n="$(json_num "$WORK/job.json" failed)"
      last_job_status="status=${status:-?} done=${done_n:-?} failed=${failed_n:-?}"
      case "$status" in
        done)
          if [ "${failed_n:-0}" -ne 0 ]; then
            reason="$(json_str "$WORK/job.json" error_reason)"
            printf '冒烟失败：导入任务 failed=%s，error_reason=%s\n' "$failed_n" "${reason:-无}" >&2
            return 1
          fi
          if [ "${done_n:-0}" -ge 1 ]; then
            break
          fi
          printf '冒烟失败：导入任务已 done 但 done=%s < 1\n' "${done_n:-0}" >&2
          return 1
          ;;
        failed|partially_done|cancelled)
          reason="$(json_str "$WORK/job.json" error_reason)"
          printf '冒烟失败：导入任务 status=%s，error_reason=%s\n' "$status" "${reason:-无}" >&2
          return 1
          ;;
        pending|running)
          : ;;
        *)
          reason="$(json_str "$WORK/job.json" error_reason)"
          printf '冒烟失败：导入任务状态异常 status=%s，error_reason=%s\n' "${status:-<空>}" "${reason:-无}" >&2
          return 1
          ;;
      esac
      if [ "${failed_n:-0}" -gt 0 ]; then
        reason="$(json_str "$WORK/job.json" error_reason)"
        printf '冒烟失败：导入任务出现 failed=%s，error_reason=%s\n' "$failed_n" "${reason:-无}" >&2
        return 1
      fi
    else
      last_job_status="HTTP ${code:-无响应}"
    fi
    if [ "$(date +%s)" -ge "$job_deadline" ]; then
      printf '冒烟失败：等待导入任务完成超时（%s 秒），最后状态：%s\n' "$job_timeout" "$last_job_status" >&2
      return 1
    fi
    sleep 1
  done

  printf '==> 校验资产列表\n'
  assets_json="$WORK/assets.json"
  code="$(curl -sS -b "$jar" -o "$assets_json" -w '%{http_code}' "$url/api/assets" 2>/dev/null)" || code=""
  if [ "$code" != "200" ]; then
    printf '冒烟失败：GET /api/assets 返回 HTTP %s\n' "${code:-无响应}" >&2
    return 1
  fi
  count="$(json_num "$assets_json" count)"
  if [ "${count:-}" != "1" ]; then
    printf '冒烟失败：全新栈应有 1 个资产，实际 count=%s\n' "${count:-<空>}" >&2
    return 1
  fi
  asset_id="$(json_num "$assets_json" id)"
  case "$asset_id" in
    ''|*[!0-9]*)
      printf '冒烟失败：资产列表里取不到有效 id\n' >&2
      return 1
      ;;
  esac

  printf '==> 校验关键帧与缩略图\n'
  kf_file="$WORK/keyframe-0.jpg"
  code="$(curl -sS -b "$jar" -o "$kf_file" -w '%{http_code}' \
    "$url/keyframes/$asset_id/0.jpg" 2>/dev/null)" || code=""
  if [ "$code" != "200" ]; then
    printf '冒烟失败：GET /keyframes/%s/0.jpg 返回 HTTP %s\n' "$asset_id" "${code:-无响应}" >&2
    return 1
  fi
  kf_bytes="$(wc -c < "$kf_file" 2>/dev/null | tr -d '[:space:]')"
  if [ "${kf_bytes:-0}" -le 0 ]; then
    printf '冒烟失败：关键帧为空\n' >&2
    return 1
  fi
  magic="$(od -An -tx1 -N2 "$kf_file" 2>/dev/null | tr -d ' \n' | tr 'A-F' 'a-f')"
  if [ "$magic" != "ffd8" ]; then
    printf '冒烟失败：关键帧不是 JPEG（魔数 %s）\n' "${magic:-空}" >&2
    return 1
  fi

  th_file="$WORK/thumb-0.jpg"
  code="$(curl -sS -b "$jar" -o "$th_file" -w '%{http_code}' \
    "$url/thumbs/$asset_id/0.jpg" 2>/dev/null)" || code=""
  if [ "$code" != "200" ]; then
    printf '冒烟失败：GET /thumbs/%s/0.jpg 返回 HTTP %s\n' "$asset_id" "${code:-无响应}" >&2
    return 1
  fi
  th_bytes="$(wc -c < "$th_file" 2>/dev/null | tr -d '[:space:]')"
  if [ "${th_bytes:-0}" -le 0 ]; then
    printf '冒烟失败：缩略图为空\n' >&2
    return 1
  fi
  magic="$(od -An -tx1 -N2 "$th_file" 2>/dev/null | tr -d ' \n' | tr 'A-F' 'a-f')"
  if [ "$magic" != "ffd8" ]; then
    printf '冒烟失败：缩略图不是 JPEG（魔数 %s）\n' "${magic:-空}" >&2
    return 1
  fi

  printf '==> 下载并校验 EDL\n'
  edl_file="$WORK/asset-$asset_id.edl"
  code="$(curl -sS -b "$jar" -o "$edl_file" -w '%{http_code}' \
    "$url/api/assets/$asset_id/timeline.edl" 2>/dev/null)" || code=""
  if [ "$code" != "200" ]; then
    printf '冒烟失败：GET /api/assets/%s/timeline.edl 返回 HTTP %s\n' "$asset_id" "${code:-无响应}" >&2
    return 1
  fi
  event_count="$(validate_edl "$edl_file")" || return 1

  elapsed=$(( $(date +%s) - start_ts ))
  printf '首跑冒烟通过\n'
  printf '  job_id: %s\n' "$job_id"
  printf '  资产 id: %s\n' "$asset_id"
  printf '  EDL 事件数: %s\n' "$event_count"
  printf '  关键帧字节数: %s\n' "$kf_bytes"
  printf '  缩略图字节数: %s\n' "$th_bytes"
  printf '  总耗时: %s 秒\n' "$elapsed"
  printf '  EDL 路径: %s\n' "$edl_file"
  return 0
}

main() {
  local mode="smoke" check_file=""

  while [ $# -gt 0 ]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      --check-edl)
        if [ $# -lt 2 ]; then
          usage >&2
          exit 2
        fi
        mode="check"
        check_file="$2"
        shift 2
        ;;
      --check-edl=*)
        mode="check"
        check_file="${1#--check-edl=}"
        shift
        ;;
      *)
        printf '未知参数：%s\n' "$1" >&2
        usage >&2
        exit 2
        ;;
    esac
  done

  if [ "$mode" = "check" ]; then
    validate_edl "$check_file" >/dev/null || exit 1
    printf 'EDL 校验通过\n'
    exit 0
  fi

  run_smoke
  exit $?
}

main "$@"
