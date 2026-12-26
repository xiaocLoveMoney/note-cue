#!/usr/bin/env bash
# 安装或更新发布镜像站，要 root，可重复执行。说明见 docs/mirror.md。
#
# 用法：sudo /opt/note-cue-hub/current/deploy/mirror/setup.sh
#
# 前提：已运行 deploy/hub/setup-server.sh（创建共用网络 note-cue-mirror），并且管理后台已成功部署过一次。
# 同步程序的代码与验签公钥随管理后台自动更新；改了本目录里的 compose、仓库配置、单元或 mirror.env 时，要重新运行本脚本。
# 已有的 /etc/note-cue-mirror/mirror.env 不会改动。
#
# 退出码：0 成功，1 失败，2 用法不对。
set -euo pipefail

# 只供测试改到临时目录，服务器上为空
readonly ROOT="${MIRROR_ROOT:-}"
SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly SOURCE_DIR
readonly HUB_CURRENT="$ROOT/opt/note-cue-hub/current"
readonly MIRROR_DIR="$ROOT/opt/note-cue-mirror"
readonly CONFIG_DIR="$ROOT/etc/note-cue-mirror"
readonly CONFIG_FILE="$CONFIG_DIR/mirror.env"
readonly STATE_DIR="$ROOT/var/lib/note-cue-mirror"
readonly UNIT_DIR="$ROOT/etc/systemd/system"
readonly TMPFILES_FILE="$ROOT/etc/tmpfiles.d/note-cue-mirror.conf"
readonly LOCK_FILE="$ROOT/run/note-cue-mirror/lock"
readonly COMPOSE_NAME="compose.mirror.yaml"
readonly ACCOUNT="note-cue-mirror"
readonly NETWORK="note-cue-mirror"
readonly FORBIDDEN_GROUPS='^(docker|sudo|adm|root)$'
readonly DEPLOY_FILES=("$COMPOSE_NAME" registry-pinned.yml registry-cache.yml)
readonly TIMERS=(note-cue-mirror-sync.timer note-cue-mirror-gc.timer)
readonly UNITS=(note-cue-mirror-sync.service note-cue-mirror-gc.service "${TIMERS[@]}")
readonly REQUIRED_COMMANDS=(docker systemctl systemd-tmpfiles python3 ssh-keygen flock)
readonly LOCK_WAIT_SECONDS=600
readonly START_TIMEOUT_SECONDS=300
readonly EXIT_USAGE=2

done_step() { echo "完成：$*"; }
skip_step() { echo "已存在，跳过：$*"; }
fail() {
  echo "失败：$*" >&2
  exit 1
}

# 用法：install_file <来源> <目标>。内容相同时不改动。
install_file() {
  if [[ -f "$2" ]] && cmp -s -- "$1" "$2"; then
    skip_step "$2"
    return 0
  fi
  install -o root -g root -m 0644 -- "$1" "$2" || fail "写不了 $2"
  done_step "写入 $2"
}

check_environment() {
  local name
  [[ "$(id -u)" == 0 ]] || fail "请用 sudo 运行"
  for name in "${REQUIRED_COMMANDS[@]}"; do
    command -v "$name" >/dev/null || fail "没有 $name 命令"
  done
  # 单元用到 -P（Python 3.11 起）
  python3 -s -P -c '' 2>/dev/null || fail "系统自带的 Python 要 3.11 及以上"
  docker network inspect "$NETWORK" >/dev/null 2>&1 \
    || fail "没有 Docker 网络 ${NETWORK}，请先运行 deploy/hub/setup-server.sh install"
  [[ -d "$HUB_CURRENT/src/note_cue_mirror" && -f "$HUB_CURRENT/deploy/node/allowed_signers" ]] \
    || fail "$HUB_CURRENT 不存在或不完整，请先成功部署一次管理后台"
  done_step "检查环境"
}

install_skopeo() {
  if command -v skopeo >/dev/null; then
    skip_step "skopeo"
    return 0
  fi
  export DEBIAN_FRONTEND=noninteractive
  apt-get update || fail "apt-get update 出错"
  apt-get install --yes --no-install-recommends skopeo || fail "没能安装 skopeo"
  done_step "安装 skopeo"
}

create_account() {
  if id -u "$ACCOUNT" >/dev/null 2>&1; then
    skip_step "账号 $ACCOUNT"
  else
    useradd --system --user-group --home-dir "/var/lib/$ACCOUNT" --no-create-home --shell /usr/sbin/nologin "$ACCOUNT" \
      || fail "没能创建账号 $ACCOUNT"
    done_step "创建账号 $ACCOUNT"
  fi
  # 在 docker 组里等于有 root 权限
  local groups
  groups="$(id -nG "$ACCOUNT")" || fail "查不到账号 $ACCOUNT 所在的组"
  if tr ' ' '\n' <<<"$groups" | grep -Eq "$FORBIDDEN_GROUPS"; then
    fail "账号 $ACCOUNT 不能在 docker、sudo、adm 或 root 组里，请先移除"
  fi
}

create_directories() {
  install -d -o root -g root -m 0755 "$MIRROR_DIR" "$MIRROR_DIR/deploy" "$MIRROR_DIR/data" "$CONFIG_DIR"
  install -d -o root -g root -m 0700 "$MIRROR_DIR/data/pinned" "$MIRROR_DIR/data/cache"
  # 入口网关只读挂载 releases：只改属主，不能删掉重建，否则容器里看到的还是旧目录
  install -d -o "$ACCOUNT" -g "$ACCOUNT" -m 0755 "$MIRROR_DIR/releases"
  install -d -o "$ACCOUNT" -g "$ACCOUNT" -m 0750 "$STATE_DIR"
  done_step "目录"
}

# 用同步程序自己的规则核对配置：不带单位的保留时间会被仓库当成纳秒，要在启动容器之前发现。
check_config() {
  local line output
  local settings=()
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == MIRROR_*=* ]]; then settings+=("$line"); fi
  done <"$CONFIG_FILE"
  if ! output="$(env -i PATH="$PATH" PYTHONPATH="$HUB_CURRENT/src" PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 \
    ${settings[@]+"${settings[@]}"} python3 -s -P -c \
    'import os; from note_cue_mirror.config import load_config; load_config(os.environ)' 2>&1)"; then
    fail "$CONFIG_FILE 不对：${output##*$'\n'}"
  fi
}

install_config() {
  if [[ -e "$CONFIG_FILE" ]]; then
    skip_step "$CONFIG_FILE"
  else
    install -o root -g root -m 0644 -- "$SOURCE_DIR/mirror.env.example" "$CONFIG_FILE"
    done_step "写入 $CONFIG_FILE"
  fi
  check_config
}

install_files() {
  local name
  for name in "${DEPLOY_FILES[@]}"; do install_file "$SOURCE_DIR/$name" "$MIRROR_DIR/deploy/$name"; done
  for name in "${UNITS[@]}"; do install_file "$SOURCE_DIR/$name" "$UNIT_DIR/$name"; done
  install_file "$SOURCE_DIR/note-cue-mirror.tmpfiles.conf" "$TMPFILES_FILE"
  systemd-tmpfiles --create "$TMPFILES_FILE" || fail "没能创建锁文件"
  systemctl daemon-reload || fail "systemctl daemon-reload 出错"
}

start_registries() {
  # 持有锁，免得与正在进行的同步或垃圾回收冲突：回收期间启动常驻仓库会损坏数据
  exec 9<"$LOCK_FILE" || fail "打不开 $LOCK_FILE"
  flock --wait "$LOCK_WAIT_SECONDS" 9 || fail "同步或垃圾回收一直在进行，请稍后重试"
  # 总是重建：配置文件是单独挂载的，只换了文件而 compose 没变时，不重建容器就仍在用旧的那份
  docker compose --env-file "$CONFIG_FILE" -f "$MIRROR_DIR/deploy/$COMPOSE_NAME" up \
    --detach --force-recreate --wait --wait-timeout "$START_TIMEOUT_SECONDS" || fail "两个仓库没能启动"
  exec 9<&-
  done_step "启动两个仓库"
}

start_timers() {
  systemctl enable "${TIMERS[@]}" || fail "没能启用定时器"
  # 不用 enable --now：它不会让已在运行的定时器读入新的时间
  systemctl restart "${TIMERS[@]}" || fail "没能启动定时器"
  done_step "启用定时器"
}

main() {
  if (($# > 0)); then
    echo "用法：sudo ${0}（没有参数）" >&2
    return "$EXIT_USAGE"
  fi
  umask 022
  check_environment
  install_skopeo
  create_account
  create_directories
  install_config
  install_files
  start_registries
  start_timers
  echo "镜像站已就绪。查看同步情况：journalctl -u note-cue-mirror-sync.service"
}

main "$@"
