#!/usr/bin/env bash
# 自带服务器节点的端到端演练：在本机 Docker 里走完安装、更新、灰度、恢复、回滚、吊销、重新登记与接管旧部署。不进 CI。
#
# 用法：tests/e2e/node_e2e.sh [阶段…]     不写阶段就从头到尾跑一遍，结束后全部清理
#       tests/e2e/node_e2e.sh services images hub adopt     只演练接管旧部署，约需 2.6 GB 空闲内存
#       NC4E2E_KEEP=1 tests/e2e/node_e2e.sh …   保留环境，之后可以只重跑某个阶段；最后用 clean 清理
#
# 隔离：
# - 容器、网络、卷、镜像都以 nc4e2e- 开头，并带标签 nc4e2e=1，清理只认这个标签；
# - 节点是带 systemd 的特权容器，里面有自己的 Docker；不挂宿主机的 Docker socket，不用宿主机的网络与进程空间，
#   也不挂宿主机目录（发布页等公共服务只挂临时目录）；
# - 开头与结尾核对 note-cue-llbot-1 没有被动过。
# 需要：Docker、仓库里的 .venv、能访问 Debian/Ubuntu 软件源与 download.docker.com。约需 1.6 GB 空闲内存。
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly root
readonly LABEL="nc4e2e=1"
readonly PROTECTED_CONTAINER="note-cue-llbot-1"
readonly WORK_LINK="${TMPDIR:-/tmp}/nc4e2e-current"

protected_state() {
  docker inspect --format '{{.Id}} {{.State.StartedAt}}' "$PROTECTED_CONTAINER" 2>/dev/null || echo "不存在"
}

clean() {
  local kind ids
  local -a options
  for kind in container volume network image; do
    case "$kind" in
      container) ids="$(docker ps --all --quiet --filter "label=$LABEL")" ;;
      volume) ids="$(docker volume ls --quiet --filter "label=$LABEL")" ;;
      network) ids="$(docker network ls --quiet --filter "label=$LABEL")" ;;
      image) ids="$(docker image ls --quiet --filter "label=$LABEL" | sort -u)" ;;
    esac
    options=(--force)
    # 镜像自己声明的匿名卷（如镜像仓库的数据目录）没有标签，只能随容器一起删。
    if [[ "$kind" == container ]]; then options+=(--volumes); fi
    if [[ -n "$ids" ]]; then xargs docker "$kind" rm "${options[@]}" >/dev/null <<<"$ids"; fi
  done
  if [[ -L "$WORK_LINK" ]]; then
    rm -rf "$(readlink "$WORK_LINK")"
    rm -f "$WORK_LINK"
  fi
}

finish() {
  local status=$?
  if [[ "${NC4E2E_KEEP:-}" != 1 ]]; then clean; fi
  if [[ "$(protected_state)" != "$protected_before" ]]; then
    echo "e2e: ${PROTECTED_CONTAINER} 与开始时不同了，请检查" >&2
    status=1
  else
    echo "e2e: ${PROTECTED_CONTAINER} 没有变化（${protected_before}）"
  fi
  exit "$status"
}

protected_before="$(protected_state)"
readonly protected_before
if [[ "${1:-}" == clean ]]; then
  clean
  exit 0
fi
trap finish EXIT

if [[ ! -L "$WORK_LINK" ]]; then
  work_dir="$(mktemp -d "${TMPDIR:-/tmp}/nc4e2e-XXXXXX")"
  ln -s "$work_dir" "$WORK_LINK"
fi
work_dir="$(readlink "$WORK_LINK")"
cd "$root"
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tests/e2e/node_e2e.py "$work_dir" "$@"
