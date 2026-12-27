#!/usr/bin/env bash
# 释放常驻仓库里已删除镜像占用的磁盘。由 note-cue-mirror-gc.timer 每天以 root 运行，说明见 docs/mirror.md。
#
# 没有 gc-requested 标记时立即退出 0。有标记时：取锁 → 停常驻仓库 → 回收 → 重新启动仓库 → 成功才删标记。
# 官方要求回收时仓库停止或只读，否则正在上传的层会被误删。停机期间入口网关改用缓存仓库，对外不中断。
#
# 不能给 garbage-collect 加「删除无标签镜像」的参数：我们按摘要推送，全部镜像都没有标签，加上会清空仓库。
#
# 退出码：0 成功或不需要回收，1 失败，75 同步正在进行。
set -euo pipefail

# 只供测试改到临时目录，服务器上为空
readonly ROOT="${MIRROR_ROOT:-}"
readonly MARKER="$ROOT/var/lib/note-cue-mirror/gc-requested"
readonly LOCK_FILE="$ROOT/run/note-cue-mirror/lock"
readonly ENV_FILE="$ROOT/etc/note-cue-mirror/mirror.env"
readonly COMPOSE_FILE="$ROOT/opt/note-cue-mirror/deploy/compose.mirror.yaml"
readonly SERVICE="registry-pinned"
readonly CONTAINER="note-cue-mirror-gc"
readonly REGISTRY_CONFIG="/etc/distribution/config.yml"
readonly LOCK_WAIT_SECONDS=600
readonly EXIT_BUSY=75
readonly COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE")

log() { echo "mirror-gc: $*"; }

# 回收用的一次性容器正常会自己删除；上次被强行中断时可能还在，同一份数据不能有两个进程在改。
remove_container() {
  local container
  container="$(docker ps --all --quiet --filter "name=^/${CONTAINER}\$")" || return 1
  if [[ -z "$container" ]]; then return 0; fi
  docker rm --force "$CONTAINER" >/dev/null
}

# 无论回收成败、是否收到信号，都要让仓库重新工作。
restore_registry() {
  local status=$?
  trap - EXIT
  trap '' INT TERM
  if ! remove_container; then
    log "一次性容器 $CONTAINER 没能删除，请人工检查" >&2
    status=1
  fi
  if ! "${COMPOSE[@]}" start "$SERVICE"; then
    log "常驻仓库没能重新启动，请人工检查" >&2
    status=1
  fi
  exit "$status"
}

main() {
  if [[ ! -e "$MARKER" ]]; then
    log "没有删除过镜像，不需要回收"
    return 0
  fi

  exec 9<"$LOCK_FILE"
  if ! flock --wait "$LOCK_WAIT_SECONDS" 9; then
    log "同步正在进行，下次再回收"
    return "$EXIT_BUSY"
  fi

  trap restore_registry EXIT
  trap 'exit 1' INT TERM
  remove_container
  "${COMPOSE[@]}" stop "$SERVICE"
  # 放到后台再等：bash 要等前台命令结束才处理信号，超时后就来不及重新启动仓库
  "${COMPOSE[@]}" run --rm --no-deps --name "$CONTAINER" "$SERVICE" garbage-collect "$REGISTRY_CONFIG" &
  wait "$!"
  rm -f -- "$MARKER"
  log "回收完成"
}

main "$@"
