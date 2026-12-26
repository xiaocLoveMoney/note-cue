#!/bin/bash
# 管理后台的部署入口，runner 账号唯一能经 sudo 运行的程序。由 setup-server.sh 安装为 /usr/local/sbin/note-cue-hub-deploy；
# 不会随部署自动更新，改了要重新运行 setup-server.sh install。
#
# 用法：note-cue-hub-deploy <40 位提交哈希>
# 退出码：0 已上线，或这个提交已经在运行且正常    1 取代码或部署失败，旧版本是否恢复看输出的最后一行
#         2 参数不对    3 拒绝：不在允许的分支上，或早于已部署的提交    75 另一个部署正在进行
#
# 调用者不可信：只接受一个提交哈希，仓库地址与允许的分支写在 root 所有的 deploy.conf 里，代码由这里自己从官方仓库取。
# 标准输出会出现在公开的 Actions 日志里，只打印固定的步骤名、提交哈希与结果；命令输出全部写进服务器上的日志文件。
set -euo pipefail
set -f

readonly SYSTEM_PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
readonly DEPLOY_CONFIG="/etc/note-cue-hub/deploy.conf"
readonly DEPLOY_DIR="/opt/note-cue-hub"
readonly STATE_DIR="/var/lib/note-cue-hub"
readonly LOG_DIR="/var/log/note-cue-hub"
readonly LOCK_FILE="/run/lock/note-cue-hub-deploy.lock"
readonly ROOT_HOME="/root"

readonly REPOSITORY="$DEPLOY_DIR/repository.git"
readonly RELEASES_DIR="$DEPLOY_DIR/releases"
readonly DEPLOYED_COMMIT_FILE="$STATE_DIR/deployed-commit"
readonly DEPLOY_SCRIPT="deploy/hub/deploy.sh"
readonly FETCH_TIMEOUT_SECONDS=300
readonly COMMIT_PATTERN='^[0-9a-f]{40}$'
readonly BRANCH_PATTERN='^[A-Za-z0-9][A-Za-z0-9._/-]*$'
readonly URL_PATTERN='^[a-z]+://[^[:space:]]+$'
readonly BRANCH_REF_PREFIX="refs/heads/"

readonly EXIT_FAILED=1
readonly EXIT_USAGE=2
readonly EXIT_REFUSED=3
readonly EXIT_BUSY=75

export PATH="$SYSTEM_PATH"
export HOME="$ROOT_HOME"
umask 022
# 清掉调用者可能带进来的 git 变量，再关掉系统与用户级配置
for name in "${!GIT_@}"; do unset "$name"; done
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0

if (($# != 1)) || [[ ! "$1" =~ $COMMIT_PATTERN ]]; then
  echo "用法：note-cue-hub-deploy <40 位提交哈希>" >&2
  exit "$EXIT_USAGE"
fi
readonly COMMIT="$1"

# 3 号描述符是调用者看得到的输出，打开日志之后标准输出与标准错误都进日志文件。
# runner 可能已经断开，写失败不能影响部署：忽略 SIGPIPE 与写错误，日志里另有一份。
exec 3>&1
is_log_open=false
say() {
  if [[ "$is_log_open" == true ]]; then echo "$1"; fi
  (
    trap '' PIPE
    echo "$1" >&3
  ) 2>/dev/null || true
}

finish() {
  say "$2"
  exit "$1"
}

config_value() { sed -n "s/^$1=//p" "$DEPLOY_CONFIG" | tail -n 1; }

in_repository() { git --git-dir="$REPOSITORY" "$@"; }

# 是否同一个提交或它的祖先：0 是，1 不是。git 的其他返回值是出错，直接失败，不能当成「不是」
is_ancestor() {
  local status=0
  in_repository merge-base --is-ancestor "$1" "$2" || status=$?
  if ((status > 1)); then finish "$EXIT_FAILED" "失败：git 核对提交时出错"; fi
  return "$status"
}

# 对象在仓库里的类型；没有这个对象时输出「<哈希> missing」。不用 cat-file -e：它分不清「没有」与「出错」
object_type() { in_repository cat-file --batch-check='%(objecttype)' <<<"$1"; }

# 把允许的分支更新到官方仓库的最新状态，存在的分支写进数组 available_branches
update_branches() {
  local branch listed remote_refs
  if [[ ! -f "$REPOSITORY/HEAD" ]]; then
    git init --quiet --bare "$REPOSITORY" || return 1
    chmod 700 "$REPOSITORY" || return 1
  fi
  # 不自动清理：分支改写过历史后，仍要认得出原来部署的提交
  in_repository config gc.auto 0 || return 1
  listed="$(timeout "$FETCH_TIMEOUT_SECONDS" git ls-remote --heads "$repository_url")" || return 1
  remote_refs="$(cut -f 2 <<<"$listed")"
  available_branches=()
  for branch in $allowed_branches; do
    if ! grep -Fxq "$BRANCH_REF_PREFIX$branch" <<<"$remote_refs"; then
      # 官方仓库里已经删掉的分支，本地留下的旧引用不能再算数
      in_repository update-ref -d "$BRANCH_REF_PREFIX$branch" || return 1
      continue
    fi
    timeout "$FETCH_TIMEOUT_SECONDS" git --git-dir="$REPOSITORY" fetch --quiet --force --no-tags \
      "$repository_url" "+$BRANCH_REF_PREFIX$branch:$BRANCH_REF_PREFIX$branch" || return 1
    available_branches+=("$branch")
  done
  ((${#available_branches[@]} > 0))
}

check_commit() {
  local branch deployed is_on_branch=false type
  type="$(object_type "$COMMIT")" || finish "$EXIT_FAILED" "失败：git 核对提交时出错"
  [[ "$type" == commit ]] || finish "$EXIT_REFUSED" "拒绝：官方仓库允许的分支上没有这个提交"
  for branch in "${available_branches[@]}"; do
    if is_ancestor "$COMMIT" "$BRANCH_REF_PREFIX$branch"; then is_on_branch=true; fi
  done
  [[ "$is_on_branch" == true ]] || finish "$EXIT_REFUSED" "拒绝：提交不在允许的分支上"

  if [[ ! -e "$DEPLOYED_COMMIT_FILE" ]]; then return 0; fi
  deployed="$(<"$DEPLOYED_COMMIT_FILE")"
  [[ "$deployed" =~ $COMMIT_PATTERN ]] || finish "$EXIT_FAILED" "失败：deployed-commit 的内容不是提交哈希"
  type="$(object_type "$deployed")" || finish "$EXIT_FAILED" "失败：git 核对提交时出错"
  if [[ "$type" != commit ]] || ! is_ancestor "$deployed" "$COMMIT"; then
    finish "$EXIT_REFUSED" "拒绝：提交早于已部署的版本，或分支改写过历史（处理办法见 docs/hub-deploy.md）"
  fi
}

export_source() {
  local temporary="$RELEASES_DIR/.$COMMIT.tmp"
  if [[ -d "$RELEASES_DIR/$COMMIT" ]]; then return 0; fi
  rm -rf "$temporary" || return 1
  mkdir -p "$temporary" || return 1
  in_repository -c tar.umask=022 archive --format=tar "$COMMIT" \
    | tar -x --no-same-owner -C "$temporary" || return 1
  mv "$temporary" "$RELEASES_DIR/$COMMIT"
}

# ---------- 主流程 ----------

[[ -r "$DEPLOY_CONFIG" ]] || finish "$EXIT_FAILED" "失败：读不到 deploy.conf，请先运行 setup-server.sh install"
repository_url="$(config_value REPOSITORY_URL)"
allowed_branches="$(config_value ALLOWED_BRANCHES)"
[[ "$repository_url" =~ $URL_PATTERN && -n "$allowed_branches" ]] \
  || finish "$EXIT_FAILED" "失败：deploy.conf 不完整"
for branch in $allowed_branches; do
  [[ "$branch" =~ $BRANCH_PATTERN && "$branch" != *..* ]] || finish "$EXIT_FAILED" "失败：deploy.conf 里的分支名不合格"
done

# 锁目录别的账号可能也能写，不跟随别人放的符号链接
[[ ! -L "$LOCK_FILE" ]] || finish "$EXIT_FAILED" "失败：部署锁不是普通文件"
# 部署脚本会继承 9 号描述符：即使这个进程先被结束，部署没做完之前锁也不会放开
exec 9>>"$LOCK_FILE"
chmod 600 "$LOCK_FILE"
lock_status=0
flock -n 9 || lock_status=$?
if ((lock_status != 0)); then finish "$EXIT_BUSY" "另一个部署正在进行，这次没有执行"; fi

log_file="$LOG_DIR/$(date -u +%Y%m%dT%H%M%SZ)-$COMMIT.log"
(umask 077 && : >>"$log_file")
exec >>"$log_file" 2>&1
is_log_open=true

say "部署 $COMMIT"
say "取官方仓库"
update_branches || finish "$EXIT_FAILED" "失败：取不到官方仓库的代码，旧版本没有受影响"
say "核对提交"
check_commit
say "导出源码"
export_source || finish "$EXIT_FAILED" "失败：导出源码出错，旧版本没有受影响"

script="$RELEASES_DIR/$COMMIT/$DEPLOY_SCRIPT"
[[ -f "$script" ]] || finish "$EXIT_FAILED" "失败：这个提交里没有 ${DEPLOY_SCRIPT}，旧版本没有受影响"
deploy_status=0
env -i PATH="$PATH" HOME="$HOME" LANG=C.UTF-8 HUB_DEPLOY_DIR="$DEPLOY_DIR" HUB_STATE_DIR="$STATE_DIR" \
  /bin/bash "$script" "$COMMIT" </dev/null || deploy_status=$?
case "$deploy_status" in
  0) exit 0 ;;
  # 最后一行由部署脚本写，说明旧版本有没有恢复
  1) exit "$EXIT_FAILED" ;;
  *) finish "$EXIT_FAILED" "失败：部署脚本异常退出，请登录服务器查看日志" ;;
esac
