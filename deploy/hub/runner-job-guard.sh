#!/bin/bash
# 自托管 runner 的任务守卫：每个任务开始前由 runner 运行（ACTIONS_RUNNER_HOOK_JOB_STARTED），退出码非 0 时任务失败、
# 任何步骤都不会执行。由 setup-server.sh 安装到 /usr/local/libexec/note-cue-hub/，归 root，runner 账号改不了。
#
# 只放行官方仓库里、允许的分支上的 hub-deploy.yml，且由 push 或手动触发。外部 PR 即使改了工作流也会停在这里。
# 它不是唯一的防线：runner 账号本身没有权限，真正的核对在部署入口里（docs/hub-deploy.md「自动部署」）。
# 输出会出现在公开的 Actions 日志里，所以只说哪一项不符，不打印值。
set -euo pipefail
set -f

readonly DEPLOY_CONFIG="/etc/note-cue-hub/deploy.conf"
readonly WORKFLOW_FILE=".github/workflows/hub-deploy.yml"
readonly BRANCH_REF_PREFIX="refs/heads/"

refuse() {
  echo "job-guard: 拒绝运行这个任务：$1" >&2
  exit 1
}

# 读 deploy.conf 里的一项，不执行文件内容；只用 bash 内建命令，不受 PATH 影响
config_value() {
  local line value=""
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == "$1="* ]]; then value="${line#*=}"; fi
  done <"$DEPLOY_CONFIG"
  printf '%s' "$value"
}

is_allowed_ref() {
  local branch
  for branch in $1; do
    if [[ "${GITHUB_REF:-}" == "$BRANCH_REF_PREFIX$branch" ]]; then return 0; fi
  done
  return 1
}

[[ -r "$DEPLOY_CONFIG" ]] || refuse "读不到 deploy.conf"
repository="$(config_value REPOSITORY_NAME)"
branches="$(config_value ALLOWED_BRANCHES)"
[[ -n "$repository" && -n "$branches" ]] || refuse "deploy.conf 不完整"

[[ "${GITHUB_REPOSITORY:-}" == "$repository" ]] || refuse "不是官方仓库"
case "${GITHUB_EVENT_NAME:-}" in
  push | workflow_dispatch) ;;
  *) refuse "触发事件不在允许的范围内" ;;
esac
is_allowed_ref "$branches" || refuse "分支不在允许的范围内"
[[ "${GITHUB_WORKFLOW_REF:-}" == "$repository/$WORKFLOW_FILE@$GITHUB_REF" ]] || refuse "不是部署工作流"
echo "job-guard: 任务来源符合要求"
