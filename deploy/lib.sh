# shellcheck shell=bash
# deploy.sh 与 compose.sh 共用的函数：读 .env、决定启用哪些可选部分、组装 compose 参数。只定义函数与常量，source 时不执行任何操作。
#
# 约定：调用者已经 cd 到部署目录（compose.yaml 与 .env 所在目录），下面的相对路径都以它为准。
# 启用哪些可选部分只看服务器上的配置；什么都不配时只有 llbot 与 app：
#   deploy/compose.slots.yaml 存在（由 gen_slots.py 生成）  带上全部槽位
#   .env 里 DEPLOY_PG=true                               带上 postgres（profile pg）
#   .env 里 DEPLOY_PUBLIC=true                           带上 Caddy 公网入口
#   .env 里 DEPLOY_EXTERNAL_PROXY=true                   只用于节点：用本机已有的反向代理作入口，不用 Caddy
# 自带服务器节点（IS_NODE=true）用 deploy/compose.node.yaml 代替 deploy/compose.deploy.yaml，说明见 docs/node.md。
# 兼容 bash 3.2（本机 macOS 上跑测试用），不使用关联数组与 mapfile。

readonly ENV_FILE="${DEPLOY_ENV_FILE:-.env}"
readonly SLOTS_COMPOSE="deploy/compose.slots.yaml"
readonly PUBLIC_COMPOSE="deploy/compose.public.yaml"
readonly DEPLOY_COMPOSE="deploy/compose.deploy.yaml"
readonly NODE_COMPOSE="deploy/compose.node.yaml"
readonly EXTERNAL_COMPOSE="deploy/compose.external.yaml"
readonly BASE_COMPOSE="compose.yaml"
readonly PROJECT_NAME="${COMPOSE_PROJECT_NAME:-note-cue}"
readonly APP_IMAGE_REPO="note-cue"
readonly TAG_PATTERN='^[0-9a-f]{7,40}$'

# 是否节点：deploy.sh 由 --node 决定；compose.sh 看部署目录里有没有 NODE_COMPOSE（只有节点分支会放进去）
IS_NODE=false

log() { echo "deploy: $*"; }
warn() { echo "deploy: 警告：$*" >&2; }
fail() {
  echo "deploy: $*" >&2
  exit 1
}

# 读 .env 里的一个变量，不执行文件内容。同名多行取最后一行；去掉成对的引号，没加引号时去掉行尾「 # 注释」。
# 用法：env_value <变量名>；没有这一行时输出空串。
env_value() {
  local line value quote
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" "$ENV_FILE" | tail -n 1 | tr -d '\r' || true)"
  value="${line#*=}"
  value="${value#"${value%%[![:space:]]*}"}"
  quote="${value:0:1}"
  if [[ "$quote" == '"' || "$quote" == "'" ]]; then
    value="${value:1}"
    value="${value%%"$quote"*}"
  else
    [[ "$value" == '#'* ]] && value=""
    value="${value%%[[:space:]]#*}"
    value="${value%"${value##*[![:space:]]}"}"
  fi
  printf '%s' "$value"
}

# 读 .env 里的开关：true / false / 留空（等于 false），其他写法直接报错，免得写错了却悄悄按关闭处理。
is_enabled() {
  local value
  value="$(env_value "$1")"
  case "$value" in
    true) return 0 ;;
    false | "") return 1 ;;
    *) fail "$ENV_FILE 里的 $1 只能是 true 或 false" ;;
  esac
}

# 读出各可选部分是否启用，写到全局变量 HAS_SLOTS / HAS_PG / HAS_PUBLIC / HAS_EXTERNAL（true / false）。
# 调用之前要先定好 IS_NODE。
load_options() {
  HAS_SLOTS=false
  HAS_PG=false
  HAS_PUBLIC=false
  HAS_EXTERNAL=false
  if [[ -f "$SLOTS_COMPOSE" ]]; then HAS_SLOTS=true; fi
  if is_enabled DEPLOY_PG; then HAS_PG=true; fi
  if is_enabled DEPLOY_PUBLIC; then HAS_PUBLIC=true; fi
  if is_enabled DEPLOY_EXTERNAL_PROXY; then HAS_EXTERNAL=true; fi
  if [[ "$HAS_EXTERNAL" == true && "$IS_NODE" == false ]]; then fail "DEPLOY_EXTERNAL_PROXY 只用于节点"; fi
  # 放在这里而不是 deploy.sh：手工运行 compose.sh 时也要拦住，两个都开会让 Caddy 停用、应用端口也不发布
  if [[ "$HAS_EXTERNAL" == true && "$HAS_PUBLIC" == true ]]; then
    fail "DEPLOY_PUBLIC 与 DEPLOY_EXTERNAL_PROXY 只能开一个"
  fi
}

# 组装 docker compose 的参数，写到全局数组 COMPOSE。
# 用法：build_compose <compose 文件所在目录>：部署目录用 "."，尚未切换的新版本用 "releases/<提交哈希>"。
# 槽位文件由服务器自己生成，总是取部署目录里的那份；项目目录固定为部署目录，数据卷的相对路径不受文件位置影响。
# 缺外部入口文件时返回非 0：跳过它的话，来源地址不对，Caddy 还会跟着启动。
build_compose() {
  local base="$1"
  COMPOSE=(docker compose --project-directory . -f "$base/$BASE_COMPOSE")
  if [[ "$IS_NODE" == false ]]; then COMPOSE+=(-f "$base/$DEPLOY_COMPOSE"); fi
  # 回退到还没有公网入口文件的旧版本时跳过它
  if [[ "$HAS_PUBLIC" == true && -f "$base/$PUBLIC_COMPOSE" ]]; then COMPOSE+=(-f "$base/$PUBLIC_COMPOSE"); fi
  # 放在公网入口之后：节点上 Caddy 的镜像由它覆盖
  if [[ "$IS_NODE" == true ]]; then COMPOSE+=(-f "$base/$NODE_COMPOSE"); fi
  if [[ "$HAS_EXTERNAL" == true ]]; then
    if [[ ! -f "$base/$EXTERNAL_COMPOSE" ]]; then
      echo "deploy: $ENV_FILE 设置了 DEPLOY_EXTERNAL_PROXY=true，但没有 $base/$EXTERNAL_COMPOSE" >&2
      return 1
    fi
    COMPOSE+=(-f "$base/$EXTERNAL_COMPOSE")
  fi
  if [[ "$HAS_SLOTS" == true ]]; then COMPOSE+=(-f "$SLOTS_COMPOSE"); fi
  COMPOSE+=(--profile llbot)
  if [[ "$HAS_PG" == true ]]; then COMPOSE+=(--profile pg); fi
}

# 当前 app 容器（含已停止的）用的版本号；没有容器或镜像不是本脚本构建的，输出空串。
# 取创建容器时写的镜像名：docker ps 显示的镜像在同一提交重新构建后会变成镜像 ID，看起来也像提交哈希。
current_tag() {
  local container image tag
  container="$(docker ps --all --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --filter "label=com.docker.compose.service=app" --filter "label=com.docker.compose.oneoff=False" \
    --format '{{.ID}}' | head -n 1)"
  if [[ -z "$container" ]]; then return 0; fi
  image="$(docker inspect --format '{{.Config.Image}}' "$container")"
  tag="${image#"$APP_IMAGE_REPO:"}"
  if [[ "$image" == "$APP_IMAGE_REPO:"* && "$tag" =~ $TAG_PATTERN ]]; then printf '%s' "$tag"; fi
}
