#!/usr/bin/env bash
# 在服务器上对管理后台执行 docker compose，自动带上全部配置文件与正在使用的版本号。
# 手工漏带其中一个，就可能换掉镜像版本或丢掉入口网关，所以自动部署的服务器上一律用它，不要手工拼 -f。
#
# 用法（root）：/opt/note-cue-hub/current/deploy/hub/compose.sh <docker compose 的子命令与参数>
#   compose.sh ps
#   compose.sh logs --tail 50 hub
#   compose.sh up -d --no-build --wait     改过 .env.hub 或 .env.gateway 之后
#
# deploy.sh 也用 source 引入它，参数只在这里组装。
set -euo pipefail

HUB_DEPLOY_DIR="${HUB_DEPLOY_DIR:-/opt/note-cue-hub}"
HUB_STATE_DIR="${HUB_STATE_DIR:-/var/lib/note-cue-hub}"
readonly HUB_DEPLOY_DIR HUB_STATE_DIR
readonly HUB_ENV_FILE="$HUB_DEPLOY_DIR/.env.hub"
readonly GATEWAY_ENV_FILE="$HUB_DEPLOY_DIR/.env.gateway"
readonly DEPLOYED_ENV_FILE="$HUB_STATE_DIR/deployed.env"
readonly HUB_FILES_DIR="deploy/hub"
readonly HUB_COMPOSE_FILE="$HUB_FILES_DIR/compose.hub.yaml"
readonly GATEWAY_COMPOSE_FILE="$HUB_FILES_DIR/compose.gateway.yaml"
readonly SQLITE_URL="sqlite+aiosqlite:///data/hub.db"
readonly PG_URL_PATTERN='^postgresql[^:]*://([^@/]*@)?postgres(:[0-9]+)?/([A-Za-z0-9_]+)(\?.*)?$'

hub_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HUB_LIB="$hub_script_dir/../lib.sh"
# 调用者环境里的这些变量会改变 compose 读哪些文件、用哪个项目名
unset COMPOSE_FILE COMPOSE_PROFILES COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES
DEPLOY_ENV_FILE="$HUB_ENV_FILE"
# shellcheck source=deploy/lib.sh
source "$HUB_LIB"

# 读 .env.gateway 里的一项。env_value 只认加载时确定的那一个文件，所以另起一个 shell
gateway_value() {
  # shellcheck disable=SC2016  # 参数在子 shell 里展开
  DEPLOY_ENV_FILE="$GATEWAY_ENV_FILE" bash -c 'source "$1" && env_value "$2"' bash "$HUB_LIB" "$1"
}

# 按 HUB_DATABASE_URL 决定数据库种类，写到全局变量 HUB_DATABASE（sqlite / postgresql）与 HUB_DATABASE_NAME。
# 其他地址返回 1：脚本备份不了它们。
load_hub_database() {
  local url
  url="$(env_value HUB_DATABASE_URL)"
  HUB_DATABASE_NAME=""
  if [[ "$url" == "$SQLITE_URL" ]]; then
    HUB_DATABASE=sqlite
  elif [[ "$url" =~ $PG_URL_PATTERN ]]; then
    HUB_DATABASE=postgresql
    # shellcheck disable=SC2034  # 给 deploy.sh 用
    HUB_DATABASE_NAME="${BASH_REMATCH[3]}"
  else
    return 1
  fi
}

# 组装 docker compose 的参数，写到全局数组 COMPOSE；先调用 load_hub_database。
# 用法：build_hub_compose <compose 文件的来源目录>：已上线的用部署目录，还没切换的新版本用它自己的版本目录。
# 项目目录固定在部署目录下，../../data 与 ../../.env.hub 不受来源影响。
build_hub_compose() {
  COMPOSE=(docker compose --env-file "$HUB_ENV_FILE" --env-file "$GATEWAY_ENV_FILE")
  # 第一次部署还没有这个文件
  if [[ -f "$DEPLOYED_ENV_FILE" ]]; then COMPOSE+=(--env-file "$DEPLOYED_ENV_FILE"); fi
  COMPOSE+=(--project-directory "$HUB_DEPLOY_DIR/$HUB_FILES_DIR"
    -f "$1/$HUB_COMPOSE_FILE" -f "$1/$GATEWAY_COMPOSE_FILE")
  if [[ "$HUB_DATABASE" == postgresql ]]; then COMPOSE+=(--profile pg); fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  for file in "$HUB_ENV_FILE" "$GATEWAY_ENV_FILE" "$DEPLOYED_ENV_FILE"; do
    [[ -r "$file" ]] || fail "读不到 ${file}：要用 root 运行，并且至少成功部署过一次"
  done
  load_hub_database || fail "HUB_DATABASE_URL 只支持默认的 SQLite 地址，或 compose 里的 postgres"
  build_hub_compose "$HUB_DEPLOY_DIR"
  exec "${COMPOSE[@]}" "$@"
fi
