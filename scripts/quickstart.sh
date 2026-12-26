#!/usr/bin/env bash
# =============================================================================
# scripts/quickstart.sh — UpinStudio 自托管一键启动 / 停止
#
# 用法：
#   bash scripts/quickstart.sh [up] [--env-file PATH] [--timeout SECONDS]
#   bash scripts/quickstart.sh stop [--env-file PATH]
#   bash scripts/quickstart.sh --help | -h | help
#
# 兼容 macOS 自带 bash 3.2。依赖：bash、docker、docker compose（v2 或更新）、curl。
# 绝不对用户 env 文件 source / eval，绝不打印任何密码值。
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/docker-compose.lite.yml"
EXAMPLE_FILE="$REPO_ROOT/docker/selfhost.env.example"
CALL_PWD="$(pwd)"

TMP_WORK=""
ENV_TMP_FILE=""

usage() {
  cat <<'USAGE'
用法：
  bash scripts/quickstart.sh [up] [--env-file PATH] [--timeout SECONDS]
  bash scripts/quickstart.sh stop [--env-file PATH]
  bash scripts/quickstart.sh --help | -h | help

命令：
  up      生成/补齐自托管 env 文件、创建数据目录、启动 Lite 栈并等待 /health 就绪（默认）
  stop    停止本栈容器（不 down、不删除数据；再次运行 quickstart.sh 可恢复）

选项：
  --env-file PATH   指定 env 文件（默认 <repo>/.env.selfhost）
  --timeout SEC     up 等待 /health 就绪的秒数（默认 180）

环境变量：
  INSP_QUICKSTART_ENV_FILE   默认 env 文件路径（--env-file 优先）
  INSP_QUICKSTART_TIMEOUT    默认就绪超时秒数（--timeout 优先）

依赖：
  bash、docker、docker compose（v2 或更新）、curl
USAGE
}

cleanup_tmp() {
  if [ -n "${TMP_WORK:-}" ] && [ -d "$TMP_WORK" ]; then
    rm -f "$TMP_WORK/health.body" "$TMP_WORK/health.code" 2>/dev/null || true
    rmdir "$TMP_WORK" 2>/dev/null || true
  fi
  if [ -n "${ENV_TMP_FILE:-}" ] && [ -f "$ENV_TMP_FILE" ]; then
    rm -f "$ENV_TMP_FILE" 2>/dev/null || true
  fi
}

resolve_abs_path() {
  local p="$1"
  case "$p" in
    /*) printf '%s' "$p" ;;
    *) printf '%s/%s' "$CALL_PWD" "$p" ;;
  esac
}

resolve_repo_path() {
  local p="$1"
  case "$p" in
    /*) printf '%s' "$p" ;;
    ./*) printf '%s/%s' "$REPO_ROOT" "${p#./}" ;;
    *) printf '%s/%s' "$REPO_ROOT" "$p" ;;
  esac
}

# 只解析 KEY=VALUE：取最后一次赋值，去掉成对单/双引号与行尾 CR。绝不 source / eval。
env_get() {
  local file="$1" key="$2"
  [ -f "$file" ] || return 0
  awk -v key="$key" -v sq="'" '
    {
      line = $0
      sub(/\r$/, "", line)
      if (line ~ /^[[:space:]]*#/) next
      if (index(line, "=") == 0) next
      k = substr(line, 1, index(line, "=") - 1)
      sub(/^[[:space:]]+/, "", k)
      sub(/[[:space:]]+$/, "", k)
      if (k != key) next
      v = substr(line, index(line, "=") + 1)
      sub(/^[[:space:]]+/, "", v)
      sub(/[[:space:]]+$/, "", v)
      if (length(v) >= 2) {
        first = substr(v, 1, 1)
        last = substr(v, length(v), 1)
        if ((first == "\"" && last == "\"") || (first == sq && last == sq)) {
          v = substr(v, 2, length(v) - 2)
        }
      }
      val = v
      found = 1
    }
    END { if (found) printf "%s", val }
  ' "$file"
}

# 原位替换（只动目标键所在行；不存在则追加），同目录临时文件 0600 + mv 原子替换。
set_env_value() {
  local file="$1" key="$2" value="$3" dir tmp
  dir="$(dirname "$file")"
  tmp="$(umask 077; mktemp "$dir/.quickstart-env.XXXXXX")" || {
    printf '错误：无法在 %s 创建临时文件\n' "$dir" >&2
    return 1
  }
  ENV_TMP_FILE="$tmp"
  if ! ENV_NEW_KEY="$key" ENV_NEW_VALUE="$value" awk '
    BEGIN {
      key = ENVIRON["ENV_NEW_KEY"]
      newval = ENVIRON["ENV_NEW_VALUE"]
      done = 0
    }
    {
      raw = $0
      line = raw
      sub(/\r$/, "", line)
      if (line ~ /^[[:space:]]*#/ || index(line, "=") == 0) { print raw; next }
      k = substr(line, 1, index(line, "=") - 1)
      sub(/^[[:space:]]+/, "", k)
      sub(/[[:space:]]+$/, "", k)
      if (k == key) {
        print key "=" newval
        done = 1
        next
      }
      print raw
    }
    END { if (!done) print key "=" newval }
  ' "$file" > "$tmp"; then
    rm -f "$tmp"
    ENV_TMP_FILE=""
    return 1
  fi
  if ! chmod 600 "$tmp"; then
    rm -f "$tmp"
    ENV_TMP_FILE=""
    return 1
  fi
  if ! mv -f "$tmp" "$file"; then
    rm -f "$tmp"
    ENV_TMP_FILE=""
    return 1
  fi
  ENV_TMP_FILE=""
  return 0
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

dir_nonempty() {
  local dir="$1" entries
  [ -d "$dir" ] || return 1
  entries="$(ls -A "$dir" 2>/dev/null)" || return 1
  [ -n "$entries" ]
}

dir_owner_uid() {
  stat -c %u "$1" 2>/dev/null || stat -f %u "$1" 2>/dev/null || true
}

check_dir_writable() {
  local dir="$1" want_uid="$2" want_gid="$3" label="$4" cur_uid owner
  cur_uid="$(id -u)"
  if [ "$cur_uid" = "$want_uid" ]; then
    if [ ! -w "$dir" ]; then
      printf '错误：目录 %s（%s）对当前用户不可写。\n' "$dir" "$label" >&2
      printf '请修复权限后重试，例如：chmod u+rwx "%s"\n' "$dir" >&2
      return 1
    fi
    return 0
  fi
  owner="$(dir_owner_uid "$dir")"
  if [ "$owner" != "$want_uid" ]; then
    printf '错误：目录 %s（%s）属主 uid=%s，与生效的 INSP_UID=%s 不一致。\n' \
      "$dir" "$label" "${owner:-未知}" "$want_uid" >&2
    printf '请执行：sudo chown -R %s:%s "%s"（或把 INSP_UID/INSP_GID 改成当前用户 %s:%s）\n' \
      "$want_uid" "$want_gid" "$dir" "$cur_uid" "$(id -g)" >&2
    return 1
  fi
  return 0
}

preflight() {
  if ! command -v docker >/dev/null 2>&1; then
    printf '错误：找不到 docker 命令，请先安装 Docker。\n' >&2
    return 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    printf '错误：需要 Docker Compose 的 docker compose 子命令（docker compose version 执行失败）。\n' >&2
    return 1
  fi
  if ! command -v curl >/dev/null 2>&1; then
    printf '错误：找不到 curl 命令，请先安装 curl。\n' >&2
    return 1
  fi
  if [ ! -f "$COMPOSE_FILE" ]; then
    printf '错误：找不到 %s\n' "$COMPOSE_FILE" >&2
    return 1
  fi
  if [ ! -f "$EXAMPLE_FILE" ]; then
    printf '错误：找不到 %s\n' "$EXAMPLE_FILE" >&2
    return 1
  fi
  return 0
}

cmd_up() {
  local env_file="$1" timeout="$2"
  local created_new=0 fill_template=0
  local pg_pw login_pw uid_val gid_val pgdir
  local eff_uid eff_gid eff_pgdata eff_data eff_var eff_incoming
  local stack port bind_ip probe_host health_url
  local body_file code_file code last_status deadline ready rc

  preflight || return 1

  if [ -e "$env_file" ] && [ ! -f "$env_file" ]; then
    printf '错误：env 文件路径不是普通文件：%s\n' "$env_file" >&2
    return 1
  fi

  if [ ! -e "$env_file" ]; then
    mkdir -p "$(dirname "$env_file")" || {
      printf '错误：无法创建 env 文件所在目录：%s\n' "$(dirname "$env_file")" >&2
      return 1
    }
    ( umask 077; cp "$EXAMPLE_FILE" "$env_file" ) || {
      printf '错误：无法从 %s 创建 %s\n' "$EXAMPLE_FILE" "$env_file" >&2
      return 1
    }
    chmod 600 "$env_file" || return 1
    created_new=1
  fi

  if [ "$created_new" = "1" ]; then
    pg_pw="$(gen_password 32)" || return 1
    set_env_value "$env_file" INSP_PG_PASSWORD "$pg_pw" || return 1
    fill_template=1
  else
    pg_pw="$(env_get "$env_file" INSP_PG_PASSWORD)"
    if [ -z "$pg_pw" ]; then
      pgdir="$(env_get "$env_file" INSP_PGDATA)"
      [ -n "$pgdir" ] || pgdir="./pgdata"
      pgdir="$(resolve_repo_path "$pgdir")"
      if dir_nonempty "$pgdir"; then
        printf '错误：pgdata 目录非空（已有数据库数据）：%s\n' "$pgdir" >&2
        printf '但 %s 中 INSP_PG_PASSWORD 为空。不能给既有数据库换密码：\n' "$env_file" >&2
        printf '请恢复原密码，或清空 pgdata 后再启动。\n' >&2
        return 1
      fi
      pg_pw="$(gen_password 32)" || return 1
      set_env_value "$env_file" INSP_PG_PASSWORD "$pg_pw" || return 1
      fill_template=1
    else
      case "$pg_pw" in
        *[!A-Za-z0-9]*)
          printf '警告：INSP_PG_PASSWORD 含非字母数字字符；DATABASE_URL 不做百分号编码，可能连接失败。\n' >&2
          ;;
      esac
    fi
  fi

  login_pw="$(env_get "$env_file" INSP_LOGIN_PASSWORD)"
  if [ -z "$login_pw" ]; then
    if [ "$fill_template" = "1" ]; then
      login_pw="$(gen_password 24)" || return 1
      set_env_value "$env_file" INSP_LOGIN_PASSWORD "$login_pw" || return 1
    else
      printf '提示：INSP_LOGIN_PASSWORD 为空，登录鉴权未启用。\n' >&2
    fi
  fi

  if [ "$created_new" = "1" ]; then
    set_env_value "$env_file" INSP_UID "$(id -u)" || return 1
    set_env_value "$env_file" INSP_GID "$(id -g)" || return 1
  elif [ "$fill_template" = "1" ]; then
    uid_val="$(env_get "$env_file" INSP_UID)"
    gid_val="$(env_get "$env_file" INSP_GID)"
    if [ -z "$uid_val" ]; then
      set_env_value "$env_file" INSP_UID "$(id -u)" || return 1
    fi
    if [ -z "$gid_val" ]; then
      set_env_value "$env_file" INSP_GID "$(id -g)" || return 1
    fi
  fi

  chmod 600 "$env_file" || return 1

  eff_uid="$(env_get "$env_file" INSP_UID)"
  [ -n "$eff_uid" ] || eff_uid="1000"
  eff_gid="$(env_get "$env_file" INSP_GID)"
  [ -n "$eff_gid" ] || eff_gid="1000"
  eff_pgdata="$(env_get "$env_file" INSP_PGDATA)"
  [ -n "$eff_pgdata" ] || eff_pgdata="./pgdata"
  eff_data="$(env_get "$env_file" INSP_DATA_DIR)"
  [ -n "$eff_data" ] || eff_data="./data"
  eff_var="$(env_get "$env_file" INSP_VAR_DIR)"
  [ -n "$eff_var" ] || eff_var="./var"
  eff_incoming="$(env_get "$env_file" INSP_INCOMING_DIR)"
  [ -n "$eff_incoming" ] || eff_incoming="./incoming"

  eff_pgdata="$(resolve_repo_path "$eff_pgdata")"
  eff_data="$(resolve_repo_path "$eff_data")"
  eff_var="$(resolve_repo_path "$eff_var")"
  eff_incoming="$(resolve_repo_path "$eff_incoming")"

  mkdir -p "$eff_pgdata" "$eff_data" "$eff_var" "$eff_incoming" || {
    printf '错误：无法创建数据目录。\n' >&2
    return 1
  }

  check_dir_writable "$eff_data" "$eff_uid" "$eff_gid" "INSP_DATA_DIR" || return 1
  check_dir_writable "$eff_var" "$eff_uid" "$eff_gid" "INSP_VAR_DIR" || return 1
  check_dir_writable "$eff_incoming" "$eff_uid" "$eff_gid" "INSP_INCOMING_DIR" || return 1

  stack="$(env_get "$env_file" INSP_STACK_NAME)"
  [ -n "$stack" ] || stack="upinstudio-lite"

  cd "$REPO_ROOT" || return 1
  if ! docker compose -p "$stack" --env-file "$env_file" -f "$COMPOSE_FILE" up -d --build; then
    printf '错误：docker compose up 失败。查看日志：docker compose -p %s --env-file %s -f %s logs\n' \
      "$stack" "$env_file" "$COMPOSE_FILE" >&2
    return 1
  fi

  port="$(env_get "$env_file" INSP_PANEL_PORT)"
  [ -n "$port" ] || port="3920"
  bind_ip="$(env_get "$env_file" INSP_BIND_IP)"
  [ -n "$bind_ip" ] || bind_ip="127.0.0.1"
  case "$bind_ip" in
    127.0.0.1|0.0.0.0|::) probe_host="127.0.0.1" ;;
    *) probe_host="$bind_ip" ;;
  esac
  health_url="http://$probe_host:$port/health"
  body_file="$TMP_WORK/health.body"
  code_file="$TMP_WORK/health.code"

  last_status="尚未探测"
  deadline=$(( $(date +%s) + timeout ))
  ready=0
  while :; do
    rm -f "$body_file" "$code_file"
    if curl -sS --max-time 5 -o "$body_file" -w '%{http_code}' "$health_url" > "$code_file" 2>/dev/null; then
      code="$(cat "$code_file" 2>/dev/null || true)"
      if [ ! -f "$body_file" ]; then
        # 兼容只往 stdout 打响应体的极简 curl 替身（如测试 shim）
        printf '%s' "$code" > "$body_file"
        code="200"
      fi
      if [ "$code" = "200" ] && grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"' "$body_file"; then
        ready=1
        break
      fi
      last_status="HTTP ${code:-?}（响应未含 status=ok）"
    else
      rc=$?
      last_status="curl 退出码 ${rc}（连接失败）"
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      break
    fi
    sleep 1
  done

  if [ "$ready" = "1" ]; then
    printf 'UpinStudio 已就绪: http://%s:%s\n' "$probe_host" "$port"
    login_pw="$(env_get "$env_file" INSP_LOGIN_PASSWORD)"
    if [ -n "$login_pw" ]; then
      printf '登录密码：请查看 %s 中的 INSP_LOGIN_PASSWORD\n' "$env_file"
    else
      printf '登录鉴权未启用（INSP_LOGIN_PASSWORD 为空）\n'
    fi
    return 0
  fi

  printf '超时（%s 秒）：UpinStudio 未就绪。\n' "$timeout" >&2
  printf '最后观测状态：%s\n' "$last_status" >&2
  printf '探测地址：%s\n' "$health_url" >&2
  printf '排查：docker compose -p %s --env-file %s -f %s ps / logs\n' \
    "$stack" "$env_file" "$COMPOSE_FILE" >&2
  return 1
}

cmd_stop() {
  local env_file="$1" stack

  if [ ! -f "$env_file" ]; then
    printf '错误：找不到 env 文件：%s（无法确定要停止哪套栈）。\n' "$env_file" >&2
    return 1
  fi

  preflight || return 1

  stack="$(env_get "$env_file" INSP_STACK_NAME)"
  [ -n "$stack" ] || stack="upinstudio-lite"

  cd "$REPO_ROOT" || return 1
  if ! docker compose -p "$stack" --env-file "$env_file" -f "$COMPOSE_FILE" stop; then
    printf '错误：docker compose stop 失败。\n' >&2
    return 1
  fi
  printf '已停止（容器与数据保留；再次运行 quickstart.sh 可恢复）\n'
  return 0
}

main() {
  local cmd="" env_arg="" timeout_arg="" env_file timeout_raw timeout

  while [ $# -gt 0 ]; do
    case "$1" in
      -h|--help|help)
        usage
        exit 0
        ;;
      up|stop)
        if [ -n "$cmd" ]; then
          usage >&2
          exit 2
        fi
        cmd="$1"
        shift
        ;;
      --env-file)
        if [ $# -lt 2 ]; then
          usage >&2
          exit 2
        fi
        env_arg="$2"
        shift 2
        ;;
      --env-file=*)
        env_arg="${1#--env-file=}"
        shift
        ;;
      --timeout)
        if [ $# -lt 2 ]; then
          usage >&2
          exit 2
        fi
        timeout_arg="$2"
        shift 2
        ;;
      --timeout=*)
        timeout_arg="${1#--timeout=}"
        shift
        ;;
      *)
        printf '未知参数：%s\n' "$1" >&2
        usage >&2
        exit 2
        ;;
    esac
  done

  [ -n "$cmd" ] || cmd="up"

  if [ "$cmd" = "stop" ] && [ -n "$timeout_arg" ]; then
    printf 'stop 不接受 --timeout\n' >&2
    usage >&2
    exit 2
  fi

  if [ -n "$env_arg" ]; then
    env_file="$(resolve_abs_path "$env_arg")"
  elif [ -n "${INSP_QUICKSTART_ENV_FILE:-}" ]; then
    env_file="$(resolve_abs_path "$INSP_QUICKSTART_ENV_FILE")"
  else
    env_file="$REPO_ROOT/.env.selfhost"
  fi

  timeout_raw="${timeout_arg:-${INSP_QUICKSTART_TIMEOUT:-180}}"
  case "$timeout_raw" in
    ''|*[!0-9]*)
      printf '无效的 --timeout：%s（需要正整数秒）\n' "$timeout_raw" >&2
      usage >&2
      exit 2
      ;;
  esac
  timeout=$((10#$timeout_raw))
  if [ "$timeout" -le 0 ]; then
    printf '无效的 --timeout：%s（需要正整数秒）\n' "$timeout_raw" >&2
    usage >&2
    exit 2
  fi

  if [ "$cmd" = "stop" ]; then
    cmd_stop "$env_file"
    exit $?
  fi

  TMP_WORK="$(umask 077; mktemp -d "${TMPDIR:-/tmp}/upinstudio-quickstart.XXXXXX")" || {
    printf '错误：无法创建临时目录\n' >&2
    exit 1
  }
  trap cleanup_tmp EXIT

  cmd_up "$env_file" "$timeout"
  exit $?
}

main "$@"
