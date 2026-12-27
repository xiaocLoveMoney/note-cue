#!/usr/bin/env bash
# 在服务器上构建并切换到指定版本的 note-cue；从源码部署的人在服务器上手工运行。
#
# 用法：bash ~/note-cue/releases/<提交哈希>/deploy/deploy.sh [--dry-run] <提交哈希>
#       自带服务器节点另有 --node <提交哈希>、--node --rollback、--node --recover <提交哈希>，由更新程序 note-cue-node 调用，
#       见 deploy/node/steps.sh 与 docs/node.md「部署脚本接口」
#   --dry-run  只检查 .env 并打印会启用哪些部分、用哪些 compose 文件，不调用 docker，也不改任何文件
# 前提：源码包已解压到 ~/note-cue/releases/<提交哈希>/；~/note-cue/.env 已在服务器上手工创建（不进 Git）；
#       Docker 已配置可用的镜像源（服务器访问不了 Docker Hub）。
# 启用哪些可选部分（槽位、PostgreSQL、公网入口）由服务器上的配置决定，见 lib.sh 开头。
#
# 顺序：检查配置 → 构建镜像 → 用新镜像核对配置与数据库版本 → （需要迁移时）停应用、备份、迁移 → 切换 → 健康检查。
# 前三步失败不影响正在运行的旧版本；之后任何一步失败都会恢复数据库备份与旧的部署文件，重新启动旧版本。
# 失败时退出码非 0。
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/lib.sh
source "$script_dir/lib.sh"

readonly DEFAULT_PIP_MIRROR="https://mirrors.cloud.tencent.com/pypi/simple"
# 必须是不跳转 https 的 http 源：slim 镜像里没有 CA 证书（apt 仍会校验软件包签名）。
# mirrors.cloud.tencent.com 会跳转到 https，证书校验失败，不能用
readonly DEFAULT_APT_MIRROR="http://mirrors.ustc.edu.cn"
readonly APP_UID="1000"
# nginx 等本机反向代理访问的地址；启用公网入口后 app 不再发布这个端口
readonly HOST_URL="http://127.0.0.1:8000/login"
readonly HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-90}"
readonly HEALTH_POLL_SECONDS="${HEALTH_POLL_SECONDS:-3}"
readonly KEEP_RELEASES=3
UP_OPTIONS=(--no-build)
CHECK_OPTIONS=()
readonly SOURCE_HASH_LENGTH=12
readonly LOCK_FILE=".deploy.lock"
LOCK_OPTIONS=(-n)
# 版本目录里有这个文件才算完整；节点的发布包不含源码，改看 compose.yaml
RELEASE_MARKER="Dockerfile"
readonly SNAPSHOT_DIR=".deploy-previous"
readonly ROLLBACK_LOG=".deploy-rollback.log"
readonly CADDYFILE="deploy/Caddyfile"
readonly SLOT_SERVICE_PATTERN='^slot[0-9]+-(llbot|egress)$'
readonly CADDY_SERVICE="caddy"
readonly COMPOSE_PG_URL_PATTERN='^postgresql[^:]*://([^@/]*@)?postgres(:[0-9]+)?/'
readonly DATABASE_NAME_PATTERN='^[A-Za-z0-9_]+$'
# 随版本更新的部署文件：切换时从版本目录复制到部署目录，回退时还原。
# 不含 deploy/compose.slots.yaml：它由服务器上的 gen_slots.py 生成，部署不改它。
DEPLOYED_PATHS=("$BASE_COMPOSE" "$PUBLIC_COMPOSE" "$CADDYFILE" deploy/lib.sh deploy/compose.sh
  deploy/gen_slots.py deploy/slot_watchdog.py deploy/slot-watchdog.cron deploy/systemd deploy/llbot-slot
  deploy/proxy-slot)
# 缺一个都不上线：带着默认值启动会得到登录不了、邮件没有链接或 owner 用占位账号的站点
REQUIRED_VARIABLES=(SESSION_SECRET OWNER_USERNAME OWNER_EMAIL PUBLIC_BASE_URL)

# 在 app 容器里执行：看板进程活着，且登录页能渲染（要读数据库与模板）。所有部署组合都适用，不依赖端口是否发布。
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
  echo "      deploy.sh --node [--dry-run] [--recover] <提交哈希>" >&2
  echo "      deploy.sh --node [--dry-run] --rollback" >&2
  exit 2
}

# 节点模式才有的动作；不带 --node 时什么都不做
on_node() {
  if [[ "$IS_NODE" == true ]]; then "$@"; fi
}

is_dry_run=false
action=deploy
tag=""
while (($# > 0)); do
  case "$1" in
    --dry-run) is_dry_run=true ;;
    --node) IS_NODE=true ;;
    --rollback | --recover)
      [[ "$action" == deploy ]] || usage
      action="${1#--}"
      ;;
    -*) usage ;;
    *)
      [[ -z "$tag" ]] || usage
      tag="$1"
      ;;
  esac
  shift
done
if [[ "$action" != deploy && "$IS_NODE" == false ]]; then usage; fi
if [[ "$IS_NODE" == true ]]; then
  # shellcheck source=deploy/node/steps.sh
  source "$script_dir/node/steps.sh"
  setup_node
else
  readonly DEPLOY_DIR="${DEPLOY_DIR:-$HOME/note-cue}"
  DEPLOYED_PATHS+=("$DEPLOY_COMPOSE")
fi
if [[ "$action" == rollback ]]; then
  [[ -z "$tag" ]] || usage
elif [[ ! "$tag" =~ $TAG_PATTERN ]]; then
  echo "deploy: 版本必须是 git 提交哈希，收到：'$tag'" >&2
  exit 2
fi

# ---------- 检查：不调用 docker，不改文件 ----------

# 一次列出 .env 里缺的全部变量，免得补一个再失败一次
check_required_variables() {
  local name missing=() required=("${REQUIRED_VARIABLES[@]}")
  if [[ "$HAS_PG" == true ]]; then required+=(POSTGRES_PASSWORD DATABASE_URL); fi
  if [[ "$HAS_PUBLIC" == true || "$HAS_EXTERNAL" == true ]]; then required+=(NOTE_CUE_DOMAIN); fi
  # 公网入口的 compose 文件会固定设为 true
  if [[ "$HAS_EXTERNAL" == true || ("$HAS_PUBLIC" == false && "$(env_value PUBLIC_BASE_URL)" == https://*) ]]; then
    required+=(WEB_HTTPS_ONLY)
  fi
  for name in "${required[@]}"; do
    if [[ -z "$(env_value "$name")" ]]; then missing+=("$name"); fi
  done
  if ((${#missing[@]} > 0)); then
    fail "$DEPLOY_DIR/$ENV_FILE 缺少：${missing[*]}。没有改动数据库和正在运行的版本；各项含义见 docs/deploy.md「从单用户版升级到多用户版」"
  fi
}

check_option_consistency() {
  if [[ "$HAS_PG" == false && "$(env_value DATABASE_URL)" =~ $COMPOSE_PG_URL_PATTERN ]]; then
    fail "DATABASE_URL 指向 compose 里的 postgres，但 $ENV_FILE 没有设置 DEPLOY_PG=true"
  fi
  if [[ "$HAS_SLOTS" == false && -n "$(env_value SLOT_MANIFEST_PATH)" ]]; then
    fail "$ENV_FILE 设置了 SLOT_MANIFEST_PATH，但没有 ${SLOTS_COMPOSE}；请在部署目录重新运行 deploy/gen_slots.py"
  fi
  if [[ "$HAS_SLOTS" == true && -z "$(env_value SLOT_MANIFEST_PATH)" ]]; then
    warn "有 ${SLOTS_COMPOSE}，但 $ENV_FILE 没有设置 SLOT_MANIFEST_PATH：槽位容器会启动，note-cue 不会使用它们"
  fi
  if [[ "$IS_NODE" == false && -z "$(env_value ONEBOT_TOKEN)" ]]; then
    warn "$ENV_FILE 没有设置 ONEBOT_TOKEN：owner 的 LLBot 接口没有鉴权"
  fi
  if [[ -n "$(env_value CLIENT_IP_HEADER)$(env_value TRUSTED_PROXY_CIDRS)" ]]; then
    warn "$ENV_FILE 里的 CLIENT_IP_HEADER / TRUSTED_PROXY_CIDRS 在服务器部署时不生效，以 deploy/ 下的 compose 文件为准"
  fi
}

print_plan() {
  build_compose "$release_dir"
  echo "tag=$tag"
  echo "slots=$HAS_SLOTS"
  echo "pg=$HAS_PG"
  echo "public=$HAS_PUBLIC"
  echo "external=$HAS_EXTERNAL"
  echo "compose=${COMPOSE[*]}"
}

# 运行着槽位或 Caddy，而这次的配置里没有它们：--remove-orphans 会把它们删掉，多半是配置文件丢了
check_unexpected_removal() {
  local service services
  services="$(docker ps --all --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --format '{{.Label "com.docker.compose.service"}}')"
  while read -r service; do
    if [[ "$HAS_SLOTS" == false && "$service" =~ $SLOT_SERVICE_PATTERN ]]; then
      fail "容器 $service 还在，但没有 ${SLOTS_COMPOSE}，继续部署会删掉全部槽位（用户的 QQ 会掉线）。请重新运行 gen_slots.py；确实要停用槽位就先手工删除这些容器"
    fi
    if [[ "$HAS_PUBLIC" == false && "$service" == "$CADDY_SERVICE" ]]; then
      fail "Caddy 容器还在，但 $ENV_FILE 没有设置 DEPLOY_PUBLIC=true，继续部署会关掉公网入口。确实要停用就先手工删除这个容器"
    fi
  done <<<"$services"
}

# ---------- 构建 ----------

# 目录内容的摘要：文件名与内容都算，与文件时间、所在位置无关
source_hash() {
  (cd "$1" && find . -type f | LC_ALL=C sort | while IFS= read -r file; do
    printf '%s\n' "$file"
    cat "$file"
  done) | sha256_stdin | cut -c "1-$SOURCE_HASH_LENGTH"
}

# 节点上更新程序本来就是 root，精简系统里也不一定有 sudo
as_root() {
  if [[ "$IS_NODE" == true && "$(id -u)" == 0 ]]; then "$@"; else sudo "$@"; fi
}

sha256_stdin() {
  if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi
}

# 槽位 compose 文件里某个镜像变量的默认镜像名（形如 image: ${变量:-镜像名}）；没有用到这个变量时为空
slot_image_name() {
  sed -n "s/^  image: \${$1:-\([^}]*\)}\$/\1/p" "$SLOTS_COMPOSE" | head -n 1
}

# 构建一种槽位镜像。镜像先打内容摘要的标签，内容没变就不重新构建：重新构建会换镜像 ID，compose 随之重建全部槽位容器、
# 用户的 QQ 掉线。compose 文件用的那个标签等到切换时才改（见 retag_slot_images）。
# 用法：build_slot_image <目录名> <镜像变量名> [docker build 的其他参数…]
build_slot_image() {
  local context="$release_dir/deploy/$1" variable="$2" image content_image
  shift 2
  if [[ -n "$(env_value "$variable")" ]]; then
    log "$ENV_FILE 指定了 ${variable}，不构建这个镜像"
    return 0
  fi
  image="$(slot_image_name "$variable")"
  if [[ -z "$image" ]]; then return 0; fi
  content_image="${image%:*}:src-$(source_hash "$context")"
  if ! docker image inspect "$content_image" >/dev/null 2>&1; then
    docker build --tag "$content_image" "$@" "$context"
  fi
  slot_images+=("$image")
  slot_content_images+=("$content_image")
}

build_images() {
  local services=(llbot) apt_mirror llbot_image llbot_arguments=()
  if [[ "$HAS_PG" == true ]]; then services+=(postgres); fi
  if [[ "$HAS_PUBLIC" == true ]]; then services+=("$CADDY_SERVICE"); fi
  # 这些镜像按摘要固定、内容不会变，本机已有时不必再访问镜像源
  "${COMPOSE[@]}" pull --policy missing "${services[@]}"
  "${COMPOSE[@]}" build app
  if [[ "$HAS_SLOTS" == false ]]; then return 0; fi
  apt_mirror="$(env_value APT_MIRROR)"
  build_slot_image proxy-slot PROXY_SLOT_IMAGE --build-arg "APT_MIRROR=${apt_mirror:-$DEFAULT_APT_MIRROR}"
  llbot_image="$(env_value LLBOT_IMAGE)"
  if [[ -n "$llbot_image" ]]; then llbot_arguments=(--build-arg "LLBOT_IMAGE=$llbot_image"); fi
  # bash 4.3 及更早、开了 set -u 时，直接展开空数组会报错
  build_slot_image llbot-slot LLBOT_SLOT_IMAGE ${llbot_arguments[@]+"${llbot_arguments[@]}"}
}

# ---------- 数据库 ----------

# 用新版本镜像跑一次性容器，不接入项目网络（原因见 compose.job.yaml）
run_job() {
  NOTE_CUE_TAG="$job_tag" "${COMPOSE[@]}" -f "$script_dir/compose.job.yaml" run --rm --no-deps -T app "$@"
}

# 执行 db_guard.py；脚本经参数传入，stdin 留给转储内容
guard() { run_job python -c "$(cat "$script_dir/db_guard.py")" "$@"; }

# 本项目里正在运行的 postgres 容器 ID；没有时为空
postgres_container() {
  docker ps --quiet --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --filter "label=com.docker.compose.service=postgres" | head -n 1
}

# 启动 postgres（已在运行就不动它：旧版本还在用），并确定一次性容器的网络模式
prepare_database_access() {
  local url
  url="$(env_value DATABASE_URL)"
  if [[ "$HAS_PG" == true && -z "$(postgres_container)" ]]; then
    "${COMPOSE[@]}" up -d "${UP_OPTIONS[@]}" --no-recreate --wait postgres
  fi
  if [[ "$url" =~ $COMPOSE_PG_URL_PATTERN ]]; then
    DEPLOY_JOB_NETWORK="container:$(postgres_container)"
  elif [[ "$url" == postgresql* ]]; then
    DEPLOY_JOB_NETWORK=bridge
  else
    DEPLOY_JOB_NETWORK=none
  fi
  export DEPLOY_JOB_NETWORK
}

report_value() { sed -n "s/^$1=//p" <<<"$db_report"; }

check_database() {
  prepare_database_access
  db_report="$(guard check ${CHECK_OPTIONS[@]+"${CHECK_OPTIONS[@]}"} </dev/null)" || fail "配置或数据库检查没有通过（原因见上），没有改动数据库和正在运行的版本"
  db_state="$(report_value state)"
  db_backend="$(report_value backend)"
  db_revision="$(report_value revision)"
  db_is_external="$(report_value is_external)"
  db_name="$(report_value database)"
  if [[ "$db_backend" == postgresql && ! "$db_name" =~ $DATABASE_NAME_PATTERN ]]; then
    fail "DATABASE_URL 里的数据库名只能包含字母、数字、下划线"
  fi
  case "$db_state" in
    fresh | current) needs_migration=false ;;
    upgrade | single_user) needs_migration=true ;;
    *) fail "数据库检查没有返回可识别的结果" ;;
  esac
  if [[ "$needs_migration" == true && "$db_is_external" == true && "${DEPLOY_BACKUP_CONFIRMED:-}" != "$tag" ]]; then
    fail "这次部署要迁移外部 PostgreSQL，脚本无法替你备份。请先用 pg_dump 备份，再在服务器上执行：DEPLOY_BACKUP_CONFIRMED=$tag bash $DEPLOY_DIR/$release_dir/deploy/deploy.sh $tag"
  fi
}

backup_database() {
  local extension=db name keep_options=()
  # 清理旧备份时保留这些，节点的 --rollback 要用
  for name in ${kept_backups[@]+"${kept_backups[@]}"}; do keep_options+=(--keep "$name"); done
  if [[ "$db_backend" == postgresql ]]; then extension=dump; fi
  if [[ "$db_is_external" == true ]]; then
    log "外部 PostgreSQL：已确认人工备份"
    return 0
  fi
  backup_name="auto-$(date -u +%Y%m%dT%H%M%SZ)-$tag.$extension"
  if [[ "$db_backend" == postgresql ]]; then
    # shellcheck disable=SC2016  # 变量在容器里展开
    "${COMPOSE[@]}" exec -T postgres sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$1" --format=custom' sh "$db_name" \
      </dev/null | guard receive "$backup_name"
    guard finalize "$backup_name" ${keep_options[@]+"${keep_options[@]}"} </dev/null
  else
    guard backup "$backup_name" ${keep_options[@]+"${keep_options[@]}"} </dev/null
  fi
  has_backup=true
  log "数据库已备份到 $DEPLOY_DIR/data/backups/$backup_name"
}

# 用 data/backups/<名字> 换掉当前数据库。PostgreSQL 在一个事务里清空重建：新版本建的表不在转储里，pg_restore --clean 清不掉。
restore_database() {
  if [[ "$db_backend" != postgresql ]]; then
    # 不能写成不带值的 return：在 EXIT 陷阱里它返回的是进入陷阱之前的状态
    guard restore "$1" </dev/null
    return $?
  fi
  # shellcheck disable=SC2016  # 变量在容器里展开
  guard send "$1" </dev/null | "${COMPOSE[@]}" exec -T postgres sh -c '
    set -o pipefail
    {
      echo "BEGIN; DROP SCHEMA public CASCADE; CREATE SCHEMA public;" &&
        pg_restore --no-owner -f - &&
        echo "COMMIT;"
    } | psql -v ON_ERROR_STOP=1 -q -o /dev/null -U "$POSTGRES_USER" -d "$1"' sh "$db_name"
}

# ---------- 切换与回退 ----------

copy_path() {
  rm -rf "${2:?}"
  if [[ -e "$1" ]]; then
    mkdir -p "$(dirname "$2")"
    cp -Rp "$1" "$2"
  fi
}

snapshot_files() {
  local path
  rm -rf "$SNAPSHOT_DIR"
  mkdir -p "$SNAPSHOT_DIR"
  for path in "${DEPLOYED_PATHS[@]}"; do copy_path "$path" "$SNAPSHOT_DIR/$path"; done
}

# 把部署文件换成 <来源目录> 里的；来源里没有的就从部署目录删掉
install_files() {
  local path
  # 接着处理中断的部署时，不知道 Caddy 有没有读过现在这份文件，一律重启它
  is_caddyfile_changed="$is_recovering"
  if ! cmp -s "$1/$CADDYFILE" "$CADDYFILE"; then is_caddyfile_changed=true; fi
  for path in "${DEPLOYED_PATHS[@]}"; do copy_path "$1/$path" "$path"; done
}

retag_slot_images() {
  local index
  for ((index = 0; index < ${#slot_images[@]}; index++)); do
    # 节点在拉取镜像时已经记下
    [[ "$IS_NODE" == true ]] || slot_previous_ids+=("$(docker image inspect --format '{{.Id}}' "${slot_images[index]}" 2>/dev/null || true)")
    docker tag "${slot_content_images[index]}" "${slot_images[index]}"
  done
}

restore_slot_images() {
  local index
  for ((index = 0; index < ${#slot_previous_ids[@]}; index++)); do
    if [[ -n "${slot_previous_ids[index]}" ]]; then
      docker tag "${slot_previous_ids[index]}" "${slot_images[index]}" || return 1
    fi
  done
}

start_stack() {
  build_compose . || return 1
  # 开始时查过一次，但下载期间前台容器还在运行
  on_node check_mount_sources || return 1
  # 清掉本项目里没有容器在用的网络（例如上次启用公网入口失败后留下的）：定义变过时，compose 想把 app 从里面断开再重建，
  # 而 app 并不在里面，up 会报错
  docker network prune --force --filter "label=com.docker.compose.project=$PROJECT_NAME" >/dev/null || return 1
  "${COMPOSE[@]}" up -d "${UP_OPTIONS[@]}" --remove-orphans || return 1
  # 单文件挂载：替换宿主机上的文件后，运行中的 Caddy 看到的仍是旧文件
  if [[ "$HAS_PUBLIC" == true && -f "$CADDYFILE" && "$is_caddyfile_changed" == true ]]; then
    "${COMPOSE[@]}" restart "$CADDY_SERVICE" || return 1
  fi
}

is_healthy() {
  "${COMPOSE[@]}" exec -T app python -c "$HEALTH_SCRIPT" </dev/null >/dev/null 2>&1 || return 1
  if [[ "$HAS_PUBLIC" == true ]]; then return 0; fi
  [[ "$(curl -s -o /dev/null -w '%{http_code}' "$HOST_URL" || true)" == "200" ]]
}

wait_until_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
  until is_healthy; do
    if ((SECONDS >= deadline)); then return 1; fi
    sleep "$HEALTH_POLL_SECONDS"
  done
}

# 数据库是否能交给旧版本用；不能时旧版本不能启动
recover_database() {
  if [[ "$has_started_migration" == false ]]; then return 0; fi
  # 切换时 postgres 可能被重建过，重新取它的容器
  prepare_database_access || return 1
  if [[ "$has_backup" == true ]]; then
    restore_database "$backup_name" || return 1
    log "数据库已恢复到迁移前"
    return 0
  fi
  # 外部 PostgreSQL 没有自动备份：迁移在一个事务里，失败会整体撤销；版本没变就可以继续用
  db_report="$(guard check ${CHECK_OPTIONS[@]+"${CHECK_OPTIONS[@]}"} </dev/null)" || return 1
  [[ "$(report_value revision)" == "$db_revision" ]]
}

# 换上新版本的部署文件与镜像，启动并等它就绪；失败时退出，由 on_exit 回退
switch_version() {
  on_node begin_start
  install_files "$release_dir"
  retag_slot_images
  start_stack || fail "容器没有全部启动，原因见上"
  on_node begin_health
  if ! wait_until_healthy; then
    "${COMPOSE[@]}" logs --tail 50 app >&2 || warn "读不到 app 的日志"
    fail "${HEALTH_TIMEOUT_SECONDS}s 内看板没有就绪，最近日志见上"
  fi
}

rollback() {
  echo "deploy: note-cue:$tag 没有上线，旧版本：${old_tag:-无}" >&2
  on_node begin_restore
  # 新版本的容器可能还在写库，先停掉再恢复
  if ! "${COMPOSE[@]}" stop app; then
    echo "deploy: 停不下 app 容器，没有动数据库；请人工处理后重新部署" >&2
    return 1
  fi
  if ! recover_database; then
    echo "deploy: 数据库没能恢复，app 保持停止，不要直接启动旧版本。备份：${backup_name:+$DEPLOY_DIR/data/backups/}${backup_name:-你自己做的 pg_dump}；步骤见 docs/deploy.md「回滚」" >&2
    return 1
  fi
  on_node end_restore
  if [[ -z "$old_tag" && "$IS_NODE" == true ]]; then
    abandon_first_install
    return $?
  fi
  if [[ -z "$old_tag" ]]; then
    echo "deploy: 没有可以回到的旧版本，app 保持停止" >&2
    return 1
  fi
  install_files "$SNAPSHOT_DIR" || return 1
  restore_slot_images || return 1
  export NOTE_CUE_TAG="$old_tag"
  if start_stack && wait_until_healthy; then
    on_node clear_journal
    rm -rf "$SNAPSHOT_DIR"
    echo "deploy: 已回到旧版本 note-cue:$old_tag" >&2
    return 0
  fi
  echo "deploy: 旧版本 note-cue:$old_tag 没有恢复正常，请人工处理：docker logs --tail 50 $PROJECT_NAME-app-1" >&2
  return 1
}

on_exit() {
  local status=$?
  trap - EXIT
  # 回退途中不再被打断；ssh 断开后写输出会失败，也不能因此中止
  trap '' HUP INT TERM PIPE
  if [[ "$is_switching" == true ]]; then
    set +e
    # ssh 已断开时没有地方输出，改写到文件，事后还能查到回退结果
    if ! echo "deploy: 切换没有完成，开始回退" >&2; then exec >>"$ROLLBACK_LOG" 2>&1; fi
    rollback
    rollback_status=$?
    if ((status == 0)); then status=1; fi
  fi
  on_node write_result "$status"
  exit "$status"
}

# ---------- 清理 ----------

# 只保留最近几个版本的源码与镜像；正在运行的镜像 docker 不会删。
# 先删镜像再删目录：镜像删除失败时目录留着，下次清理还会轮到它。
clean_old_releases() {
  # 按目录修改时间排序：手工重新部署旧版本时目录时间还是当初上传的，先刷新，免得刚上线的版本被当成最旧的删掉
  touch "$release_dir"
  # shellcheck disable=SC2010,SC2012  # 目录名经 TAG_PATTERN 过滤，只会是提交哈希
  ls -1t releases | grep -E "$TAG_PATTERN" | tail -n +$((KEEP_RELEASES + 1)) | while read -r old_release; do
    if [[ "$IS_NODE" == true ]] && is_rollback_target "$old_release"; then continue; fi
    if docker image inspect "$APP_IMAGE_REPO:$old_release" >/dev/null 2>&1 \
      && ! docker image rm "$APP_IMAGE_REPO:$old_release" >/dev/null; then
      warn "旧镜像 $APP_IMAGE_REPO:$old_release 删除失败，保留 releases/$old_release 留待下次清理"
      continue
    fi
    on_node remove_release_images "$old_release"
    rm -rf "releases/$old_release"
  done
}

# ---------- 主流程 ----------

cd "$DEPLOY_DIR"
on_node prepare_action
release_dir="releases/$tag"
[[ -f "$release_dir/$RELEASE_MARKER" ]] || fail "$DEPLOY_DIR/$release_dir 下没有源码包"
[[ -f "$ENV_FILE" ]] || fail "$DEPLOY_DIR/$ENV_FILE 不存在，请先在服务器上创建（见 README「服务器部署」）"
load_options
on_node check_node_options
check_required_variables
check_option_consistency
if [[ "$is_dry_run" == true ]]; then
  print_plan
  exit 0
fi

# 放在建目录、加锁之前：拒绝时部署目录要原样不动
if [[ "$action" == deploy ]]; then on_node refuse_legacy_deployment; fi

if command -v flock >/dev/null; then
  exec 9>"$LOCK_FILE"
  flock "${LOCK_OPTIONS[@]}" 9 || fail "另一个部署正在进行"
fi
check_unexpected_removal

# .env、data、config 留在部署目录，不随版本变化
mkdir -p deploy config
if [[ ! -d data ]]; then mkdir -p data/llbot; fi
# 应用容器以 uid 1000 运行，数据目录要归它所有；config 缺文件时程序用默认值并打印提示
if [[ "$(stat -c %u data 2>/dev/null || stat -f %u data)" != "$APP_UID" ]]; then
  as_root chown "$APP_UID:$APP_UID" data
fi

export NOTE_CUE_TAG="$tag"
# 一次性容器（检查、备份、迁移）用哪一版的镜像
job_tag="$tag"
export PIP_MIRROR="${PIP_MIRROR:-$DEFAULT_PIP_MIRROR}"
slot_images=()
slot_content_images=()
slot_previous_ids=()
backup_name=""
has_backup=false
has_started_migration=false
is_caddyfile_changed=false
is_switching=false
is_recovering=false
rollback_status=0
kept_backups=()

if [[ "$action" != deploy ]]; then
  "run_$action"
  exit 0
fi

# 切换之前都直接用新版本自带的 compose 文件（相对路径仍以部署目录为准），部署目录里的那份与正在运行的旧版本保持一致
build_compose "$release_dir"
"${COMPOSE[@]}" config --quiet
old_tag="$(current_tag)"
if [[ "$IS_NODE" == true ]]; then pull_images; else build_images; fi
check_database

if [[ "$db_state" == single_user ]]; then
  log "这次从单用户版升级到多用户版：现有数据全部归 owner。迁移前会自动备份；上线后再退回单用户版会丢数据（见 docs/deploy.md「回滚」）"
fi

snapshot_files
if [[ "$IS_NODE" == false ]]; then
  trap on_exit EXIT
  trap 'exit 1' HUP INT TERM PIPE
fi
on_node begin_switch
is_switching=true
if [[ "$needs_migration" == true ]]; then
  # 停了再备份：备份里包含旧版本写下的最后一条数据，回退时不丢
  "${COMPOSE[@]}" stop app
  backup_database
  has_started_migration=true
  on_node begin_migration
  run_job python -m alembic upgrade head </dev/null \
    || fail "数据库迁移失败，原因见上"
fi
switch_version
on_node finish_switch
is_switching=false
rm -rf "$SNAPSHOT_DIR"
log "note-cue:$tag 已就绪"
if [[ "$HAS_PUBLIC" == true ]]; then
  log "公网入口的证书由 Caddy 在后台申请，请确认 https://$(env_value NOTE_CUE_DOMAIN)/login 能打开"
fi
if [[ "$IS_NODE" == true ]]; then
  # 新版本已经上线，清理失败不能改变结果
  clean_old_releases || warn "旧版本没有清理干净，下次更新会再清理"
else
  clean_old_releases
fi
