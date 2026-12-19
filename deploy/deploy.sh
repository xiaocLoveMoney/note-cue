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

# compose 文件随版本更新；.env、data、config 留在部署目录，不随版本变化
cp "$release_dir/compose.yaml" compose.yaml
mkdir -p deploy data/llbot config
cp "$release_dir/deploy/compose.deploy.yaml" deploy/compose.deploy.yaml
# 应用容器以 uid 1000 运行，数据目录要归它所有；config 缺文件时程序用默认值并打印提示
if [[ "$(stat -c %u data)" != "$APP_UID" ]]; then
  sudo chown "$APP_UID:$APP_UID" data
fi

export NOTE_CUE_TAG="$tag"
export PIP_MIRROR="${PIP_MIRROR:-$DEFAULT_PIP_MIRROR}"
compose=(docker compose -f compose.yaml -f deploy/compose.deploy.yaml --profile llbot)
"${compose[@]}" pull llbot
"${compose[@]}" build app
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

# 只保留最近几个版本的源码与镜像；正在运行的镜像 docker 不会删
# shellcheck disable=SC2012  # 目录名都是提交哈希，下面还会再校验
ls -1t releases | tail -n +$((KEEP_RELEASES + 1)) | while read -r old_tag; do
  if [[ ! "$old_tag" =~ $TAG_PATTERN ]]; then
    echo "deploy: releases/ 下有不认识的目录 '$old_tag'，跳过清理" >&2
    continue
  fi
  rm -rf "releases/$old_tag"
  if docker image inspect "$APP_IMAGE_REPO:$old_tag" >/dev/null 2>&1; then
    docker image rm "$APP_IMAGE_REPO:$old_tag" >/dev/null \
      || echo "deploy: 旧镜像 $APP_IMAGE_REPO:$old_tag 删除失败，留待下次清理" >&2
  fi
done
