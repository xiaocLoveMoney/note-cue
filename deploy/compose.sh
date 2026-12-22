#!/usr/bin/env bash
# 在服务器上执行 docker compose：自动带上部署覆盖文件、当前版本号，以及已启用的槽位 / PostgreSQL / 公网入口。
# 手工漏带其中一个文件再执行 up --remove-orphans，会删掉对应的容器，所以服务器上一律用它，不要手工拼 -f。
#
# 用法：bash ~/note-cue/deploy/compose.sh <docker compose 的子命令与参数>
#   bash deploy/compose.sh ps
#   bash deploy/compose.sh logs --tail 50 app
#   bash deploy/compose.sh up -d --no-build
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/lib.sh
source "$script_dir/lib.sh"

cd "$script_dir/.."
[[ -f "$ENV_FILE" ]] || fail "$PWD/$ENV_FILE 不存在"
NOTE_CUE_TAG="${NOTE_CUE_TAG:-$(current_tag)}"
[[ -n "$NOTE_CUE_TAG" ]] || fail "找不到 app 容器，无法得知当前版本；请设置环境变量 NOTE_CUE_TAG=<提交哈希>"
export NOTE_CUE_TAG
if [[ -f "$NODE_COMPOSE" ]]; then IS_NODE=true; fi
load_options
build_compose .
exec "${COMPOSE[@]}" "$@"
