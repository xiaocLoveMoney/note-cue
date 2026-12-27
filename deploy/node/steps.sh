# shellcheck shell=bash
# deploy.sh 的节点分支：自带服务器节点上由更新程序 note-cue-node 调用，只在带 --node 时载入。
# 对外约定（参数、环境变量、步骤文件、结果文件）见 docs/node.md「部署脚本接口」，改动要同时改 src/note_cue_node。
#
# 与服务器分支的不同：
# - 不在本机构建，按已验签的清单拉取镜像（见 pull_images）；
# - 改动开始前把现场写进 JOURNAL，断电或被强行结束后可以用 --recover 收尾；
# - 成功后把上一版写进 RECORD，供 --rollback 使用。
# 函数里用到的 fail、env_value、COMPOSE 等由 lib.sh 与 deploy.sh 提供。
# shellcheck disable=SC2034,SC2154  # 不少变量由 deploy.sh 定义或读取

readonly DEFAULT_NODE_DEPLOY_DIR="/opt/note-cue"
readonly DEFAULT_IMAGE_PREFIX="ghcr.io/xiaoclovemoney"
readonly DEFAULT_NODE_STATE_DIR="/var/lib/note-cue-node"
readonly NODE_TAG_PATTERN='^[0-9a-f]{40}$'
readonly SETUP_CODE_HASH_PATTERN='^[0-9a-f]{64}$'
readonly NODE_BACKUP_PATTERN='^auto-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{7,40}\.(db|dump)$'
readonly JOURNAL=".deploy-journal"
readonly RECORD=".deploy-record"
# 在版本目录里，每行「镜像名 完整引用」；回滚时不再需要清单
readonly IMAGE_LIST=".images"
# 与 deploy/compose.node.yaml 一致。标签固定、内容随版本换：标签带版本号的话，内容没变 compose 也会重建容器
readonly NODE_CADDY_IMAGE="note-cue/caddy:node"
readonly NODE_POSTGRES_IMAGE="note-cue/postgres:node"
readonly PULL_ATTEMPTS=3
readonly PULL_RETRY_SECONDS="${PULL_RETRY_SECONDS:-5}"
readonly RECOVER_LOCK_WAIT_SECONDS=120
# 拉取或备份失败时，剩余空间低于它就认为是磁盘满了
readonly DISK_FULL_KB=$((512 * 1024))
# 现场所处的阶段
readonly STAGE_BACKUP="backup"
readonly STAGE_MIGRATE="migrate"
readonly STAGE_START="start"
readonly STAGE_RESTORE="restore"
readonly STAGE_RESTORED="restored"
# image_refs.py 的退出码
readonly REFS_EXIT_ARCH_UNSUPPORTED=4
# rollback() 的返回值：第一次安装没有成功，没有旧版本可回
readonly ROLLBACK_ABANDONED=2

# ---------- 准备 ----------

# 解析完参数后立即调用：换成节点的部署目录、文件与检查项
setup_node() {
  readonly DEPLOY_DIR="${NOTE_CUE_DEPLOY_DIR:-$DEFAULT_NODE_DEPLOY_DIR}"
  export NOTE_CUE_NODE_STATE_DIR="${NOTE_CUE_NODE_STATE_DIR:-$DEFAULT_NODE_STATE_DIR}"
  DEPLOYED_PATHS+=("$NODE_COMPOSE" "$EXTERNAL_COMPOSE")
  REQUIRED_VARIABLES=(SESSION_SECRET PUBLIC_BASE_URL SETUP_CODE_HASH)
  RELEASE_MARKER="$BASE_COMPOSE"
  # 本机没有的镜像一律报错，不去 Docker Hub 找同名的
  UP_OPTIONS+=(--pull never)
  CHECK_OPTIONS=(--node)
  if [[ "$action" == recover ]]; then LOCK_OPTIONS=(-w "$RECOVER_LOCK_WAIT_SECONDS"); fi
  # 调用者的 umask 可能很严；部署文件要让容器里的 uid 1000 读得到
  umask 022
  step_error_code=internal
  has_finished=false
  is_switching=false
  rollback_status=0
  image_names=()
  image_refs=()
}

# 进入部署目录之后调用：从这里起，无论怎样退出都写结果文件
prepare_action() {
  if [[ "$is_dry_run" == false ]]; then
    trap on_exit EXIT
    trap 'step_error_code=interrupted; exit 1' HUP INT TERM PIPE
  fi
  if [[ "$action" == rollback ]]; then
    [[ -f "$RECORD" ]] || fail "没有可以回到的版本：还没有更新过，或者已经回滚过一次"
    tag="$(state_value "$RECORD" previous)"
  fi
  [[ "$tag" =~ $NODE_TAG_PATTERN ]] || fail "节点上的版本必须是完整的提交哈希，收到：'$tag'"
}

check_node_options() {
  local name
  is_enabled NODE_MODE || fail "$ENV_FILE 里没有设置 NODE_MODE=true"
  [[ "$HAS_PUBLIC" == true || "$HAS_EXTERNAL" == true ]] || fail "$ENV_FILE 里没有设置 DEPLOY_PUBLIC=true；请运行 sudo note-cue-node setup"
  [[ "$(env_value SETUP_CODE_HASH)" =~ $SETUP_CODE_HASH_PATTERN ]] \
    || fail "$ENV_FILE 里的 SETUP_CODE_HASH 格式不对；请运行 sudo note-cue-node setup-code"
  for name in PROXY_SLOT_IMAGE LLBOT_SLOT_IMAGE; do
    [[ -z "$(env_value "$name")" ]] || fail "节点只用发布清单里的镜像，请从 $ENV_FILE 删掉 $name"
  done
  if [[ "$is_dry_run" == true ]]; then return 0; fi
  check_mount_sources || fail "数据目录里有不该有的符号链接，没有改动任何东西"
  for name in public requests; do
    [[ -d "$NOTE_CUE_NODE_STATE_DIR/$name" ]] || fail "缺少目录 $NOTE_CUE_NODE_STATE_DIR/${name}，请重新运行安装脚本"
  done
}

# data 归前台容器所有，它可以把里面的目录换成符号链接；docker 会跟随链接，把部署目录以外的内容挂进容器
check_mount_sources() {
  local path
  for path in data/{llbot,postgres,caddy,llbot-slots,proxy-slots} data/caddy/{data,config} data/{llbot,proxy}-slots/*; do
    if [[ -L "$path" ]]; then
      warn "$DEPLOY_DIR/$path 是符号链接，不能使用。请查清是谁放的，删掉后再运行一次"
      return 1
    fi
  done
}

# 上次部署中断后现场还没有收拾，不能在上面接着部署
refuse_pending_journal() {
  if [[ ! -f "$JOURNAL" ]]; then return 0; fi
  step_error_code=interrupted
  fail "上次部署（$(state_value "$JOURNAL" tag)）中断了，请先用 --recover 恢复"
}

# 有不是节点方式部署的旧版本时拒绝。直接覆盖它的话，失败后回不去：旧部署没有 NODE_COMPOSE，回退时这个文件会被删掉，
# compose 报错，网站停住。有现场时不在这里判断，由 refuse_pending_journal 处理
refuse_legacy_deployment() {
  local service services
  if [[ -f "$JOURNAL" || -f "$NODE_COMPOSE" ]]; then return 0; fi
  services="$(docker ps --all --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --filter "label=com.docker.compose.oneoff=False" --format '{{.Label "com.docker.compose.service"}}')" \
    || fail "读不到本机的容器列表，没有改动任何东西"
  while read -r service; do
    if [[ "$service" == app || "$service" == llbot ]]; then
      fail "这台服务器上有不是节点方式部署的 note-cue，请用 note-cue-node adopt 接管"
    fi
  done <<<"$services"
}

# ---------- 本机文件 ----------

# 把标准输入原子写进文件：先写同目录的临时文件并落盘，再改名
write_atomic() {
  local temporary="$1.tmp"
  cat >"$temporary" || return 1
  # 不支持指定文件的 sync 会报错，改为全部落盘
  sync "$temporary" 2>/dev/null || sync
  mv -f "$temporary" "$1"
}

# 读「键=值」文件里的一项；没有时输出空串
state_value() { sed -n "s/^$2=//p" "$1" | head -n 1; }

# 进入一步：<步骤名> <这一步失败时的错误码>
enter_step() {
  step_error_code="$2"
  if [[ -z "${NOTE_CUE_STEP_FILE:-}" ]]; then return 0; fi
  printf '%s\n' "$1" | write_atomic "$NOTE_CUE_STEP_FILE" || warn "写不了步骤文件 $NOTE_CUE_STEP_FILE"
}

is_disk_low() {
  local available
  available="$(df -Pk . | awk 'NR == 2 { print $4 }')"
  [[ "$available" =~ ^[0-9]+$ ]] && ((available < DISK_FULL_KB))
}

# 退出前写结果文件：<退出码>
write_result() {
  local result=failed code="$step_error_code"
  if [[ "$has_finished" == true || "$1" == 0 ]]; then
    result=succeeded
    code=""
  elif [[ "$is_switching" == true && "$rollback_status" == 0 ]]; then
    result=rolled_back
  elif [[ "$is_switching" == true && "$rollback_status" != "$ROLLBACK_ABANDONED" ]]; then
    code=restore_failed
  fi
  if [[ "$code" == pull_failed || "$code" == backup_failed ]] && is_disk_low; then code=disk_full; fi
  if [[ -z "${NOTE_CUE_RESULT_FILE:-}" ]]; then return 0; fi
  printf '{"result": "%s", "error_code": "%s"}\n' "$result" "$code" | write_atomic "$NOTE_CUE_RESULT_FILE" \
    || warn "写不了结果文件 $NOTE_CUE_RESULT_FILE"
}

# ---------- 镜像 ----------

node_arch() {
  case "$(uname -m)" in
    x86_64 | amd64) echo amd64 ;;
    aarch64 | arm64) echo arm64 ;;
    *) uname -m ;;
  esac
}

# 从已验签的清单取出本机架构的镜像引用，记进版本目录，再拉取
pull_images() {
  local status=0 list
  refuse_pending_journal
  enter_step download pull_failed
  if [[ "${NOTE_CUE_MANIFEST:-}" != /* || ! -f "$NOTE_CUE_MANIFEST" ]]; then
    step_error_code=manifest_invalid
    fail "NOTE_CUE_MANIFEST 要指向已验签的清单（绝对路径）"
  fi
  list="$(python3 -I "$script_dir/node/image_refs.py" "$NOTE_CUE_MANIFEST" --commit "$tag" --arch "$(node_arch)" \
    --prefix "${NOTE_CUE_IMAGE_PREFIX:-$DEFAULT_IMAGE_PREFIX}")" || status=$?
  if ((status != 0)); then
    step_error_code=manifest_invalid
    if ((status == REFS_EXIT_ARCH_UNSUPPORTED)); then step_error_code=arch_unsupported; fi
    fail "不能按这份清单部署，原因见上"
  fi
  write_atomic "$release_dir/$IMAGE_LIST" <<<"$list"
  pull_release_images
  step_error_code=internal
}

# 拉取版本目录里登记的镜像。app 的标签带版本号，拉完就打；其余的标签正在被旧版本使用，记下来等切换时再换
pull_release_images() {
  local name ref index
  [[ -s "$release_dir/$IMAGE_LIST" ]] || fail "$release_dir 里没有镜像清单，不能使用这个版本"
  while read -r name ref; do
    image_names+=("$name")
    image_refs+=("$ref")
  done <"$release_dir/$IMAGE_LIST"
  for ((index = 0; index < ${#image_names[@]}; index++)); do
    pull_release_image "${image_names[index]}" "${image_refs[index]}"
  done
}

pull_release_image() {
  local image previous_id
  case "$1" in
    note-cue) image="$APP_IMAGE_REPO:$tag" ;;
    caddy)
      if [[ "$HAS_PUBLIC" == false ]]; then return 0; fi
      image="$NODE_CADDY_IMAGE"
      ;;
    postgres)
      if [[ "$HAS_PG" == false ]]; then return 0; fi
      image="$NODE_POSTGRES_IMAGE"
      ;;
    llbot-slot | proxy-slot)
      if [[ "$HAS_SLOTS" == false ]]; then return 0; fi
      if [[ "$1" == llbot-slot ]]; then
        image="$(slot_image_name LLBOT_SLOT_IMAGE)"
      else
        image="$(slot_image_name PROXY_SLOT_IMAGE)"
      fi
      if [[ -z "$image" ]]; then return 0; fi
      ;;
    *) fail "镜像清单里有不认识的镜像：$1" ;;
  esac
  fetch_image "$2"
  previous_id="$(image_id "$image")"
  if [[ "$1" == note-cue || -z "$previous_id" ]]; then
    # 还没有容器在用这个标签，可以直接打
    docker tag "$2" "$image"
  elif [[ "$previous_id" != "$(image_id "$2")" ]]; then
    slot_images+=("$image")
    slot_content_images+=("$2")
    slot_previous_ids+=("$previous_id")
  fi
}

# 镜像 ID；本机没有时输出空串
image_id() { docker image inspect --format '{{.Id}}' "$1" 2>/dev/null || true; }

fetch_image() {
  local attempt output
  if [[ -n "$(image_id "$1")" ]]; then return 0; fi
  for ((attempt = 1; attempt <= PULL_ATTEMPTS; attempt++)); do
    log "正在下载 $1"
    if output="$(docker pull --quiet "$1" 2>&1)"; then return 0; fi
    warn "下载失败（第 $attempt 次）：$output"
    if [[ "$output" == *"no space left on device"* ]]; then
      step_error_code=disk_full
      break
    fi
    if ((attempt < PULL_ATTEMPTS)); then sleep "$PULL_RETRY_SECONDS"; fi
  done
  fail "镜像没有下载成功，正在运行的版本不受影响"
}

# 删掉一个旧版本独有的镜像；别的版本还在用的保留
remove_release_images() {
  local name ref list own_list="releases/$1/$IMAGE_LIST"
  if [[ ! -f "$own_list" ]]; then return 0; fi
  while read -r name ref; do
    for list in releases/*/"$IMAGE_LIST"; do
      if [[ "$list" != "$own_list" ]] && grep -qxF "$name $ref" "$list"; then continue 2; fi
    done
    if [[ -z "$(image_id "$ref")" ]]; then continue; fi
    docker image rm "$ref" >/dev/null </dev/null || warn "旧镜像 $ref 没有删掉"
  done < <(cat "$own_list")
}

# --rollback 要回到的版本不清理
is_rollback_target() { [[ -f "$RECORD" && "$(state_value "$RECORD" previous)" == "$1" ]]; }

# ---------- 现场：中断后靠它恢复 ----------

save_journal() {
  local index
  journal_stage="$1"
  {
    printf '%s=%s\n' action "$action" stage "$journal_stage" tag "$tag" old_tag "$old_tag" \
      backup_name "$backup_name" has_backup "$has_backup" has_started_migration "$has_started_migration" \
      db_backend "$db_backend" db_name "$db_name" db_revision "$db_revision" db_is_external "$db_is_external"
    for ((index = 0; index < ${#slot_images[@]}; index++)); do
      printf 'image=%s %s %s\n' "${slot_images[index]}" "${slot_content_images[index]}" "${slot_previous_ids[index]}"
    done
  } | write_atomic "$JOURNAL"
}

load_journal() {
  local image content_image previous_id
  action="$(state_value "$JOURNAL" action)"
  journal_stage="$(state_value "$JOURNAL" stage)"
  old_tag="$(state_value "$JOURNAL" old_tag)"
  backup_name="$(state_value "$JOURNAL" backup_name)"
  has_backup="$(state_value "$JOURNAL" has_backup)"
  has_started_migration="$(state_value "$JOURNAL" has_started_migration)"
  db_backend="$(state_value "$JOURNAL" db_backend)"
  db_name="$(state_value "$JOURNAL" db_name)"
  db_revision="$(state_value "$JOURNAL" db_revision)"
  db_is_external="$(state_value "$JOURNAL" db_is_external)"
  while read -r image content_image previous_id; do
    slot_images+=("$image")
    slot_content_images+=("$content_image")
    slot_previous_ids+=("$previous_id")
  done < <(sed -n 's/^image=//p' "$JOURNAL")
}

clear_journal() { rm -f "$JOURNAL"; }

# 从这里起开始改动。先记现场再停旧版本；旧的部署文件已经在 SNAPSHOT_DIR
begin_switch() { save_journal "$STAGE_BACKUP" && enter_step backup backup_failed; }

begin_migration() { save_journal "$STAGE_MIGRATE" && enter_step migrate migrate_failed; }

begin_start() { save_journal "$STAGE_START" && enter_step start start_failed; }

begin_health() { enter_step health health_failed; }

# rollback() 开头调用。数据库已经恢复过的不再恢复：旧版本可能启动过并写了新数据
begin_restore() {
  if [[ "$journal_stage" == "$STAGE_RESTORED" ]]; then
    has_started_migration=false
    return 0
  fi
  save_journal "$STAGE_RESTORE"
}

end_restore() { save_journal "$STAGE_RESTORED"; }

# 新版本已经就绪：记下能回到哪一版，再清掉现场
finish_switch() {
  if [[ "$action" == rollback || -z "$old_tag" ]]; then
    # 只能回一版；第一次安装没有更早的版本
    rm -f "$RECORD"
  elif [[ "$old_tag" != "$tag" ]]; then
    printf '%s=%s\n' current "$tag" previous "$old_tag" is_migrated "$has_started_migration" \
      backup "$backup_name" backend "$db_backend" | write_atomic "$RECORD"
  fi
  has_finished=true
  # 已经成功，之后的收尾不再因为调用者退出而改变结果
  trap '' HUP INT TERM PIPE
  clear_journal
  rm -rf "$SNAPSHOT_DIR"
}

# 第一次安装没有成功：没有旧版本可回，删掉没起来的 app，下次按第一次安装重来
abandon_first_install() {
  "${COMPOSE[@]}" rm --force --stop app || return 1
  clear_journal
  rm -rf "$SNAPSHOT_DIR"
  echo "deploy: 第一次安装没有成功，已停下；处理后可以再运行一次" >&2
  return "$ROLLBACK_ABANDONED"
}

# ---------- 回滚与恢复 ----------

# 回到上一次成功部署之前的版本。那次做过迁移的，数据库也恢复到当时的备份，之后产生的数据会丢失
run_rollback() {
  local is_migrated target_backup backup_backend
  refuse_pending_journal
  old_tag="$(current_tag)"
  is_migrated="$(state_value "$RECORD" is_migrated)"
  target_backup="$(state_value "$RECORD" backup)"
  backup_backend="$(state_value "$RECORD" backend)"
  if [[ -z "$old_tag" || "$old_tag" != "$(state_value "$RECORD" current)" ]]; then
    fail "正在运行的版本与上次部署的记录对不上，不能自动回滚"
  fi
  if [[ "$is_migrated" == true && ! "$target_backup" =~ $NODE_BACKUP_PATTERN ]]; then
    fail "上次更新改过数据库结构，而且没有自动备份，不能自动回滚"
  fi
  if [[ "$is_migrated" == true && ! -s "data/backups/$target_backup" ]]; then
    fail "更新前的数据库备份 $target_backup 已经不在了，不能回滚"
  fi
  [[ -f "releases/$old_tag/$BASE_COMPOSE" ]] || fail "releases/$old_tag 不完整，不能回滚"

  # 数据库现在归当前版本管，检查与备份都用当前版本的镜像与 compose 文件
  job_tag="$old_tag"
  build_compose "releases/$old_tag"
  enter_step download pull_failed
  pull_release_images
  step_error_code=internal
  check_database
  [[ "$needs_migration" == false ]] || fail "数据库与正在运行的版本不一致，不能自动回滚"
  if [[ "$is_migrated" == true && ("$db_backend" != "$backup_backend" || "$db_is_external" == true) ]]; then
    fail "更新之后换过数据库，备份不能用来回滚"
  fi

  snapshot_files
  begin_switch
  is_switching=true
  if [[ "$is_migrated" == true ]]; then
    "${COMPOSE[@]}" stop app
    # 先备份现在的数据库：旧版本起不来时要能回到回滚之前
    kept_backups=("$target_backup")
    backup_database
    has_started_migration=true
    begin_migration
    restore_database "$target_backup" || fail "数据库备份没能恢复，原因见上"
  fi
  switch_version
  finish_switch
  is_switching=false
  log "已回到 note-cue:$tag"
}

# 部署或回滚中途断电、被强行结束之后收尾。可以重复执行
run_recover() {
  step_error_code=interrupted
  remove_leftover_jobs
  if [[ ! -f "$JOURNAL" ]]; then
    confirm_without_journal
    return 0
  fi
  if [[ "$(state_value "$JOURNAL" tag)" != "$tag" ]]; then
    fail "中断的是 $(state_value "$JOURNAL" tag)，不是 $tag"
  fi
  load_journal
  is_recovering=true
  if [[ "$action" == rollback ]]; then job_tag="$old_tag"; fi
  build_compose "releases/$job_tag"
  is_switching=true
  # 新版本的容器已经建好：确认它能用就补完剩下的步骤，否则退回
  if [[ "$journal_stage" == "$STAGE_START" && "$(current_tag)" == "$tag" ]]; then
    switch_version
    finish_switch
    is_switching=false
    log "note-cue:$tag 已就绪，中断的操作已补完"
    return 0
  fi
  fail "note-cue:$tag 没有切换完成"
}

# 没有现场：要么还没开始改动，要么已经全部做完
confirm_without_journal() {
  if [[ "$(current_tag)" != "$tag" ]]; then
    step_error_code=""
    fail "note-cue:$tag 还没有开始切换，没有改动任何东西"
  fi
  build_compose .
  if ! wait_until_healthy; then
    step_error_code=health_failed
    fail "note-cue:$tag 已经切换完成，但现在没有就绪"
  fi
  log "note-cue:$tag 已就绪"
}

# 脚本被强行结束时，一次性容器（迁移、备份）可能还在跑，不停掉就会和恢复同时写数据库
remove_leftover_jobs() {
  local container
  docker ps --all --quiet --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --filter "label=com.docker.compose.oneoff=True" | while read -r container; do
    docker rm --force "$container" >/dev/null </dev/null
  done
}
