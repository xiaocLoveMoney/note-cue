#!/usr/bin/env bash
# 在服务器上构建并切换到指定版本的 note-cue；由 GitHub Actions 经 SSH 调用。
#
# 用法：bash ~/note-cue/releases/<提交哈希>/deploy/deploy.sh <提交哈希>
# 前提：源码包已解压到 ~/note-cue/releases/<提交哈希>/；~/note-cue/.env 已在服务器上手工创建（不进 Git）；
#       Docker 已配置可用的镜像源（服务器访问不了 Docker Hub）。
# 失败时退出码非 0，GitHub Actions 的部署任务随之失败；构建失败不会影响正在运行的旧版本。
set -euo pipefail

readonly DEPLOY_DIR="${DEPLOY_DIR:-$HOME/note-cue}"
readonly DEFAULT_PIP_MIRROR="https://mirrors.cloud.tencent.com/pypi/simple"
readonly APP_IMAGE_REPO="note-cue"
readonly APP_UID="1000"
readonly HEALTH_URL="http://127.0.0.1:8000/login"
readonly HEALTH_TIMEOUT_SECONDS=90
readonly HEALTH_POLL_SECONDS=3
readonly KEEP_RELEASES=3
readonly TAG_PATTERN='^[0-9a-f]{7,40}$'

tag="${1:-}"
if [[ ! "$tag" =~ $TAG_PATTERN ]]; then
  echo "deploy: 版本必须是 git 提交哈希，收到：'$tag'" >&2
  exit 2
fi

cd "$DEPLOY_DIR"
release_dir="releases/$tag"
if [[ ! -f "$release_dir/Dockerfile" ]]; then
  echo "deploy: $DEPLOY_DIR/$release_dir 下没有源码包" >&2
  exit 1
fi
if [[ ! -f .env ]]; then
  echo "deploy: $DEPLOY_DIR/.env 不存在，请先在服务器上创建（见 README「服务器部署」）" >&2
  exit 1
fi

# .env、data、config 留在部署目录，不随版本变化
mkdir -p deploy data/llbot config
# 应用容器以 uid 1000 运行，数据目录要归它所有；config 缺文件时程序用默认值并打印提示
if [[ "$(stat -c %u data)" != "$APP_UID" ]]; then
  sudo chown "$APP_UID:$APP_UID" data
fi

export NOTE_CUE_TAG="$tag"
export PIP_MIRROR="${PIP_MIRROR:-$DEFAULT_PIP_MIRROR}"
# 拉取与构建直接用新版本自带的 compose 文件（相对路径仍以部署目录为准），成功后才覆盖部署目录里的那一份：
# 构建失败时，部署目录里的 compose 文件与正在运行的旧版本保持一致。
release_compose=(docker compose --project-directory . -f "$release_dir/compose.yaml"
  -f "$release_dir/deploy/compose.deploy.yaml" --profile llbot)
# LLBot 镜像按摘要固定、内容不会变，本机已有时不必再访问镜像源
"${release_compose[@]}" pull --policy missing llbot
"${release_compose[@]}" build app

cp "$release_dir/compose.yaml" compose.yaml
cp "$release_dir/deploy/compose.deploy.yaml" deploy/compose.deploy.yaml
compose=(docker compose -f compose.yaml -f deploy/compose.deploy.yaml --profile llbot)
"${compose[@]}" up -d --no-build --remove-orphans

deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
until [[ "$(curl -s -o /dev/null -w '%{http_code}' "$HEALTH_URL" || true)" == "200" ]]; do
  if ((SECONDS >= deadline)); then
    echo "deploy: ${HEALTH_TIMEOUT_SECONDS}s 内看板没有就绪，最近日志：" >&2
    "${compose[@]}" logs --tail 50 app >&2
    exit 1
  fi
  sleep "$HEALTH_POLL_SECONDS"
done
echo "deploy: note-cue:$tag 已就绪"

# 清理按目录修改时间排序：手工重新部署旧版本时目录时间还是当初上传的，先刷新，免得刚上线的版本被当成最旧的删掉
touch "$release_dir"

# 只保留最近几个版本的源码与镜像；正在运行的镜像 docker 不会删。
# 先删镜像再删目录：镜像删除失败时目录留着，下次清理还会轮到它。
# shellcheck disable=SC2010,SC2012  # 目录名经 TAG_PATTERN 过滤，只会是提交哈希
ls -1t releases | grep -E "$TAG_PATTERN" | tail -n +$((KEEP_RELEASES + 1)) | while read -r old_tag; do
  if docker image inspect "$APP_IMAGE_REPO:$old_tag" >/dev/null 2>&1 \
    && ! docker image rm "$APP_IMAGE_REPO:$old_tag" >/dev/null; then
    echo "deploy: 旧镜像 $APP_IMAGE_REPO:$old_tag 删除失败，保留 releases/$old_tag 留待下次清理" >&2
    continue
  fi
  rm -rf "releases/$old_tag"
done
