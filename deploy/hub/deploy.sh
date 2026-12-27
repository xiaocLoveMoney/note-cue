#!/usr/bin/env bash
# 在服务器上构建并切换到指定版本的管理后台（hub）。通常由部署入口 deploy-entry.sh 调用，要 root。
#
# 用法：<部署目录>/releases/<提交哈希>/deploy/hub/deploy.sh [--dry-run] <提交哈希>
#   --dry-run  只检查配置并打印会用哪些参数，不调用 docker，也不改任何文件
# 退出码：0 已上线，或这个版本已经在运行且正常    1 失败    2 参数不对
#
# 顺序：检查配置 → 构建镜像 → 停 hub → 备份数据库 → 换部署文件并启动 → 健康检查 → 记录版本。
# 先停再备份：hub 启动时会自动迁移数据库，在线备份之后写入的数据在恢复时会丢。
# 停 hub 之前失败不影响旧版本；之后任何一步失败或收到信号，都会恢复旧版本，数据库版本变了才恢复备份。
#
# 3 号描述符：步骤与结果，会出现在公开的 Actions 日志里，只写固定文字与提交哈希。其余输出都在标准输出与标准错误，
# 由部署入口写进服务器上的日志文件。手工运行时没有 3 号描述符，步骤直接打印。
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/hub/compose.sh
source "$script_dir/compose.sh"

readonly COMMIT_PATTERN='^[0-9a-f]{40}$'
readonly HUB_PROJECT="note-cue-hub"
readonly IMAGE_REPO="note-cue-hub"
readonly HUB_SERVICE="hub"
readonly GATEWAY_SERVICE="gateway"
readonly POSTGRES_SERVICE="postgres"
readonly HUB_CADDY_SERVICE="caddy"
readonly GATEWAY_CADDYFILE="$HUB_FILES_DIR/gateway.Caddyfile"
readonly HUB_DATA_DIR="$HUB_DEPLOY_DIR/data/hub/app"
readonly SQLITE_FILE="$HUB_DATA_DIR/hub.db"
readonly BACKUP_DIR="$HUB_DEPLOY_DIR/backups"
readonly BACKUP_PATTERN='^hub-[0-9]{8}T[0-9]{6}Z-([0-9a-f]{40}|none)\.(db|dump)$'
readonly DEPLOYED_COMMIT_FILE="$HUB_STATE_DIR/deployed-commit"
readonly HUB_UID="1000"
readonly KEEP_RELEASES=3
readonly KEEP_BACKUPS=5
readonly SECRET_FILE_MODE="600"
readonly LOG_LINES=50
readonly HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-120}"
readonly HEALTH_POLL_SECONDS="${HEALTH_POLL_SECONDS:-3}"
readonly SECONDS_PATTERN='^[0-9]{1,4}$'
readonly VERSION_TABLE="hub_alembic_version"
# 随版本更新的部署文件
readonly HUB_DEPLOYED_FILES=("$HUB_COMPOSE_FILE" "$GATEWAY_COMPOSE_FILE" "$GATEWAY_CADDYFILE" "$HUB_FILES_DIR/Caddyfile")
# 缺一个都不上线：带着默认值启动会得到登录不了、链接打不开或 owner 用占位账号的站点
HUB_REQUIRED=(SESSION_SECRET PUBLIC_BASE_URL OWNER_USERNAME OWNER_EMAIL HUB_DATABASE_URL)
readonly GATEWAY_REQUIRED=(GATEWAY_DOMAIN GATEWAY_ORIGIN_SECRET)

# 在 hub 容器里执行：进程活着，且登录页能渲染（要读数据库与模板）。
# 不从宿主机访问：runner 服务的网络限制对 sudo 出来的进程同样生效，连不上回环地址
readonly HEALTH_SCRIPT='
import json, urllib.request
base = "http://127.0.0.1:8000"
with urllib.request.urlopen(base + "/healthz", timeout=5) as response:
    assert json.load(response)["status"] == "ok"
with urllib.request.urlopen(base + "/login", timeout=5) as response:
    assert response.status == 200
'

usage() {
  echo "用法：deploy.sh [--dry-run] <提交哈希>" >&2
  exit 2
}

is_dry_run=false
commit=""
while (($# > 0)); do
  case "$1" in
    --dry-run) is_dry_run=true ;;
    -*) usage ;;
    *)
      [[ -z "$commit" ]] || usage
      commit="$1"
      ;;
  esac
  shift
done
[[ "$commit" =~ $COMMIT_PATTERN ]] || usage
readonly release_dir="$HUB_DEPLOY_DIR/releases/$commit"

has_caller=true
{ : >&3; } 2>/dev/null || has_caller=false

# 给调用者看的步骤。调用者可能已经断开，写失败不能中断部署：忽略 SIGPIPE 与写错误，日志里另有一份
step() {
  echo "$1"
  if [[ "$has_caller" == false ]]; then return 0; fi
  (
    trap '' PIPE
    echo "$1" >&3
  ) 2>/dev/null || true
}

failure_reason="部署脚本中途出错"
# 失败退出；说明会公开，不能带命令输出或配置的值
abort() {
  failure_reason="$1"
  exit 1
}

# ---------- 检查：不调用 docker，不改文件 ----------

file_mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }

check_env_files() {
  local file name missing=()
  for file in "$HUB_ENV_FILE" "$GATEWAY_ENV_FILE"; do
    [[ -f "$file" ]] || abort "服务器上没有 ${file##*/}，请先运行 setup-server.sh install"
    [[ "$(file_mode "$file")" == "$SECRET_FILE_MODE" ]] || abort "${file##*/} 的权限必须是 0600"
  done
  # 初始口令只在第一次启动时使用，之后可以从文件里删掉
  if [[ -z "$old_commit" ]]; then HUB_REQUIRED+=(DASHBOARD_PASSWORD); fi
  if [[ "$(env_value HUB_DATABASE_URL)" == postgresql* ]]; then HUB_REQUIRED+=(POSTGRES_PASSWORD); fi
  for name in "${HUB_REQUIRED[@]}"; do
    if [[ -z "$(env_value "$name")" ]]; then missing+=("$name"); fi
  done
  for name in "${GATEWAY_REQUIRED[@]}"; do
    if [[ -z "$(gateway_value "$name")" ]]; then missing+=("$name"); fi
  done
  if ((${#missing[@]} > 0)); then abort "配置缺少：${missing[*]}（见 docs/hub-deploy.md）"; fi
  load_hub_database \
    || abort "HUB_DATABASE_URL 只支持默认的 SQLite 地址或 compose 里的 postgres；其他数据库这个脚本不会备份，不能自动部署"
}

read_old_commit() {
  old_commit=""
  if [[ ! -e "$DEPLOYED_COMMIT_FILE" ]]; then return 0; fi
  old_commit="$(<"$DEPLOYED_COMMIT_FILE")"
  [[ "$old_commit" =~ $COMMIT_PATTERN ]] || abort "deployed-commit 的内容不是提交哈希"
}

print_plan() {
  echo "commit=$commit"
  echo "previous=$old_commit"
  echo "database=$HUB_DATABASE"
  echo "compose=${COMPOSE[*]}"
}

# ---------- 构建 ----------

# 自带的 caddy 与入口网关用同一个固定地址，同时启动会有一个起不来
check_caddy_is_off() {
  local containers
  containers="$(docker ps --quiet --filter "label=com.docker.compose.project=$HUB_PROJECT" \
    --filter "label=com.docker.compose.service=$HUB_CADDY_SERVICE")" || abort "docker 命令执行失败"
  [[ -z "$containers" ]] || abort "自带的 caddy（--profile public）还在运行，它与入口网关只能二选一，请先停掉它"
}

build_image() {
  local mirror arguments=()
  mirror="$(env_value PIP_MIRROR)"
  if [[ -n "$mirror" ]]; then arguments=(--build-arg "PIP_MIRROR=$mirror"); fi
  # bash 4.3 及更早、开了 set -u 时，直接展开空数组会报错
  docker build -f "$release_dir/$HUB_FILES_DIR/Dockerfile" ${arguments[@]+"${arguments[@]}"} \
    -t "$IMAGE_REPO:$commit" "$release_dir"
}

# 其他镜像也在停 hub 之前拉好，免得停机期间等下载；按摘要固定，本机已有时不访问镜像源
pull_images() {
  local services=("$GATEWAY_SERVICE")
  if [[ "$HUB_DATABASE" == postgresql ]]; then services+=("$POSTGRES_SERVICE"); fi
  "${COMPOSE[@]}" pull --policy missing "${services[@]}"
}

# ---------- 数据库 ----------

# 用新镜像的一次性容器执行 hub_db.py，不接网络
hub_database_job() {
  docker run --rm --network none --user "$HUB_UID:$HUB_UID" --entrypoint python \
    --volume "$HUB_DATA_DIR:/app/data" \
    --volume "$release_dir/$HUB_FILES_DIR/hub_db.py:/hub_db.py:ro" \
    "$IMAGE_REPO:$commit" -I /hub_db.py "$@" </dev/null
}

# 在 postgres 容器里执行一段脚本，$1 是数据库名；用户名取容器自己的环境变量
in_postgres() { "${COMPOSE[@]}" exec -T "$POSTGRES_SERVICE" sh -c "$1" sh "$HUB_DATABASE_NAME"; }

postgres_query() {
  # shellcheck disable=SC2016  # 变量在容器里展开
  "${COMPOSE[@]}" exec -T "$POSTGRES_SERVICE" \
    sh -c 'exec psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "$2"' \
    sh "$HUB_DATABASE_NAME" "$1" </dev/null
}

# 打印数据库的结构版本；还没有数据库或版本表时打印空串
read_revision() {
  local table
  if [[ "$HUB_DATABASE" == sqlite ]]; then
    if [[ ! -e "$SQLITE_FILE" ]]; then return 0; fi
    hub_database_job revision
    return $?
  fi
  table="$(postgres_query "SELECT to_regclass('public.$VERSION_TABLE')")" || return 1
  if [[ -z "$table" ]]; then return 0; fi
  postgres_query "SELECT version_num FROM $VERSION_TABLE"
}

# 备份到 backups/，核对过才算数，名字写到全局变量 backup_name；还没有数据库时留空
back_up_database() {
  local name target
  name="hub-$(date -u +%Y%m%dT%H%M%SZ)-${old_commit:-none}"
  if [[ "$HUB_DATABASE" == sqlite ]]; then
    if [[ ! -e "$SQLITE_FILE" ]]; then return 0; fi
    name+=".db"
    hub_database_job backup "$name" || return 1
    [[ -s "$HUB_DATA_DIR/$name" && ! -L "$HUB_DATA_DIR/$name" ]] || return 1
    target="$BACKUP_DIR/$name"
    mv "$HUB_DATA_DIR/$name" "$target" || return 1
    chown 0:0 "$target" || return 1
  else
    name+=".dump"
    target="$BACKUP_DIR/$name"
    # shellcheck disable=SC2016  # 变量在容器里展开
    (umask 077 && in_postgres 'exec pg_dump -U "$POSTGRES_USER" -d "$1" --format=custom' \
      </dev/null >"$target.part") || return 1
    # 能列出目录才说明转储是完整的归档
    in_postgres 'exec pg_restore --list' <"$target.part" >/dev/null || return 1
    mv "$target.part" "$target" || return 1
  fi
  chmod 600 "$target" || return 1
  backup_name="$name"
  log "数据库已备份到 $target"
}

restore_database() {
  local source="$BACKUP_DIR/$backup_name" temporary="$HUB_DATA_DIR/.hub-restore.db"
  if [[ "$HUB_DATABASE" == sqlite ]]; then
    rm -f "${temporary:?}" || return 1
    cp "$source" "$temporary" || return 1
    chown "$HUB_UID:$HUB_UID" "$temporary" || return 1
    chmod 600 "$temporary" || return 1
    # 新版本留下的 WAL 不能套在旧文件上
    rm -f "${SQLITE_FILE:?}-wal" "${SQLITE_FILE:?}-shm" || return 1
    mv "$temporary" "$SQLITE_FILE"
    return $?
  fi
  # 在一个事务里清空重建：新版本建的表不在转储里，pg_restore --clean 清不掉
  # shellcheck disable=SC2016  # 变量在容器里展开
  in_postgres '
    set -o pipefail
    {
      echo "BEGIN; DROP SCHEMA public CASCADE; CREATE SCHEMA public;" &&
        pg_restore --no-owner -f - &&
        echo "COMMIT;"
    } | psql -X -v ON_ERROR_STOP=1 -q -o /dev/null -U "$POSTGRES_USER" -d "$1"' <"$source"
}

# ---------- 切换与恢复 ----------

# 把部署文件换成 <来源目录> 里的。记下网关配置有没有变化：没变就不重启网关，免得打断正在下载的镜像
install_files() {
  local file installed="$HUB_DEPLOY_DIR/$GATEWAY_CADDYFILE"
  if [[ -e "$installed" ]] && ! cmp -s "$1/$GATEWAY_CADDYFILE" "$installed"; then
    is_gateway_config_changed=true
  fi
  mkdir -p "$HUB_DEPLOY_DIR/$HUB_FILES_DIR" || return 1
  for file in "${HUB_DEPLOYED_FILES[@]}"; do
    cp "$1/$file" "$HUB_DEPLOY_DIR/$file" || return 1
  done
}

compose_up() { "${COMPOSE[@]}" up -d --no-build --wait --wait-timeout "$HEALTH_TIMEOUT_SECONDS"; }

# 用部署目录里的文件启动 HUB_TAG 指定的版本
start_stack() {
  build_hub_compose "$HUB_DEPLOY_DIR"
  compose_up || return 1
  if [[ "$is_gateway_config_changed" == false ]]; then return 0; fi
  "${COMPOSE[@]}" restart "$GATEWAY_SERVICE" || return 1
  # 再等一次：新的网关配置有错时，重启后起不来
  compose_up || return 1
  is_gateway_config_changed=false
}

is_healthy() { "${COMPOSE[@]}" exec -T "$HUB_SERVICE" python -c "$HEALTH_SCRIPT" </dev/null >/dev/null 2>&1; }

wait_until_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
  until is_healthy; do
    if ((SECONDS >= deadline)); then return 1; fi
    sleep "$HEALTH_POLL_SECONDS"
  done
}

# 先写临时文件再改名，中途断电也不会留下半个文件
write_state() {
  echo "$2" >"$1.tmp" || return 1
  chmod 644 "$1.tmp" || return 1
  mv "$1.tmp" "$1"
}

# 原子地把 current 指向一个版本。mv 会把目标当成目录、移到它里面去，所以用 os.replace
point_current_to() {
  ln -sfn "releases/$1" "$HUB_DEPLOY_DIR/.current.tmp" || return 1
  python3 -I -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' \
    "$HUB_DEPLOY_DIR/.current.tmp" "$HUB_DEPLOY_DIR/current"
}

# deployed-commit 最后写：它决定下次部署时谁是旧版本
record_version() {
  write_state "$DEPLOYED_ENV_FILE" "HUB_TAG=$1" || return 1
  point_current_to "$1" || return 1
  write_state "$DEPLOYED_COMMIT_FILE" "$1"
}

forget_version() {
  rm -f "${DEPLOYED_ENV_FILE:?}" "${DEPLOYED_COMMIT_FILE:?}" "${HUB_DEPLOY_DIR:?}/current"
}

# 数据库能不能交给旧版本用。只有结构版本变了才恢复备份：没变时，切换期间写入的数据要保留
recover_database() {
  local revision
  if [[ "$has_backup_step_finished" == false ]]; then return 0; fi
  revision="$(read_revision)" || return 1
  if [[ "$revision" == "$old_revision" ]]; then return 0; fi
  if [[ -z "$backup_name" ]]; then
    # 切换前还没有数据库，没有可以恢复的内容，也没有旧版本要用它
    [[ -z "$old_commit" ]]
    return $?
  fi
  restore_database || return 1
  log "数据库版本变了，已恢复切换前的备份 $backup_name"
}

# 恢复旧版本；最后打印的一行说明结果
restore_old_version() {
  # 部署目录里的文件可能只换了一半，停服务用新版本自带的那份
  build_hub_compose "$release_dir"
  if ! "${COMPOSE[@]}" stop "$HUB_SERVICE"; then
    step "失败：${failure_reason}。停不下新版本，没有动数据库，请登录服务器处理"
    return 1
  fi
  if ! recover_database; then
    step "失败：${failure_reason}。数据库没能恢复，hub 保持停止，请登录服务器处理"
    return 1
  fi
  if [[ -z "$old_commit" ]]; then
    forget_version
    step "失败：${failure_reason}。没有旧版本可以恢复，hub 保持停止"
    return 1
  fi
  export HUB_TAG="$old_commit"
  if install_files "$HUB_DEPLOY_DIR/releases/$old_commit" && record_version "$old_commit" \
    && start_stack && wait_until_healthy; then
    step "失败：${failure_reason}。已恢复旧版本 $old_commit"
    return 0
  fi
  step "失败：${failure_reason}。旧版本 $old_commit 没有恢复正常，请登录服务器处理"
  return 1
}

on_exit() {
  local status=$?
  trap - EXIT
  # 恢复途中不再被打断
  trap '' HUP INT TERM PIPE
  if ((status == 0)); then exit 0; fi
  if [[ "$is_switching" == true ]]; then
    set +e
    step "切换没有完成，恢复旧版本"
    restore_old_version
  else
    step "失败：${failure_reason}。旧版本没有受影响"
  fi
  exit 1
}

# ---------- 清理 ----------

# 只按确切的名字删；这台服务器上还有别的项目，不能用任何全局清理命令。
# 先删镜像再删目录：镜像删不掉时目录留着，下次清理还会轮到它。
clean_old_releases() {
  local name status=0
  # 按目录时间排序；重新部署早先导出的版本时要先刷新
  touch "$release_dir" || return 1
  # shellcheck disable=SC2010,SC2012  # 目录名经 COMMIT_PATTERN 过滤，只会是提交哈希
  while IFS= read -r name; do
    if [[ -z "$name" || "$name" == "$commit" || "$name" == "$old_commit" ]]; then continue; fi
    if docker image inspect "$IMAGE_REPO:$name" >/dev/null 2>&1 \
      && ! docker image rm "$IMAGE_REPO:$name"; then
      status=1
      continue
    fi
    rm -rf "${HUB_DEPLOY_DIR:?}/releases/${name:?}" || status=1
  done <<<"$(ls -1t "$HUB_DEPLOY_DIR/releases" | grep -E "$COMMIT_PATTERN" | tail -n +$((KEEP_RELEASES + 1)))"
  return "$status"
}

# 名字以 UTC 时间开头，按名字倒序就是从新到旧
clean_old_backups() {
  local name status=0
  # shellcheck disable=SC2010  # 文件名经 BACKUP_PATTERN 过滤
  while IFS= read -r name; do
    if [[ -z "$name" ]]; then continue; fi
    rm -f "${BACKUP_DIR:?}/${name:?}" || status=1
  done <<<"$(ls -1 "$BACKUP_DIR" | grep -E "$BACKUP_PATTERN" | LC_ALL=C sort -r | tail -n +$((KEEP_BACKUPS + 1)))"
  return "$status"
}

# ---------- 主流程 ----------

old_commit=""
old_revision=""
backup_name=""
has_backup_step_finished=false
is_gateway_config_changed=false
is_switching=false
trap on_exit EXIT
trap 'failure_reason="部署被中断"; exit 1' HUP INT TERM PIPE

[[ "$(id -u)" == 0 ]] || abort "要用 root 运行"
[[ "$HEALTH_TIMEOUT_SECONDS" =~ $SECONDS_PATTERN && "$HEALTH_POLL_SECONDS" =~ $SECONDS_PATTERN ]] \
  || abort "HEALTH_TIMEOUT_SECONDS 与 HEALTH_POLL_SECONDS 必须是整数"
[[ -f "$release_dir/$HUB_FILES_DIR/Dockerfile" ]] || abort "没有这个提交的源码目录"
cd "$HUB_DEPLOY_DIR"
read_old_commit
check_env_files
build_hub_compose "$release_dir"
if [[ "$is_dry_run" == true ]]; then
  print_plan
  exit 0
fi

export HUB_TAG="$commit"
check_caddy_is_off
if [[ "$old_commit" == "$commit" && -f "$HUB_DEPLOY_DIR/$HUB_COMPOSE_FILE" ]] && is_healthy; then
  step "$commit 已经在运行且正常，不重复部署"
  exit 0
fi

step "构建镜像"
build_image || abort "构建镜像失败"
pull_images || abort "拉取镜像失败"
if [[ "$HUB_DATABASE" == postgresql ]]; then
  # 已在运行的不重建：旧版本还在用它
  "${COMPOSE[@]}" up -d --no-build --no-recreate --wait --wait-timeout "$HEALTH_TIMEOUT_SECONDS" "$POSTGRES_SERVICE" \
    || abort "PostgreSQL 没有启动"
fi

is_switching=true
step "停止旧版本并备份数据库"
"${COMPOSE[@]}" stop "$HUB_SERVICE" || abort "停不下旧版本"
old_revision="$(read_revision)" || abort "读不到数据库版本"
back_up_database || abort "备份数据库失败"
has_backup_step_finished=true

step "启动新版本"
install_files "$release_dir" || abort "更新部署文件失败"
if ! start_stack; then
  "${COMPOSE[@]}" logs --tail "$LOG_LINES" "$HUB_SERVICE" "$GATEWAY_SERVICE" || warn "读不到容器日志"
  abort "新版本没有正常启动"
fi
step "健康检查"
if ! wait_until_healthy; then
  "${COMPOSE[@]}" logs --tail "$LOG_LINES" "$HUB_SERVICE" || warn "读不到容器日志"
  abort "新版本没有通过健康检查"
fi
record_version "$commit" || abort "记录版本失败"
is_switching=false

# 新版本已经上线，清理失败不改变结果。重新部署同一个版本时不清理：不知道上一个版本是哪个
if [[ "$old_commit" != "$commit" ]]; then
  clean_old_releases || warn "旧版本没有清理干净，下次部署会再清理"
  clean_old_backups || warn "旧备份没有清理干净，下次部署会再清理"
fi
step "$commit 已上线"
