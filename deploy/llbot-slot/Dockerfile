# note-cue 的 LLBot 槽位镜像：在官方镜像上预装版本固定的 NTQQ 协议与 OneBot 11 插件，并关掉后台自动检查核心更新。
#
# 为什么要派生：官方镜像的 `--plugin <包名>` 装的是插件目录审核过的最新版，2026-12-21 起是 nt-protocol 1.3.0，
# 它要求 plugin-sdk ^1.3.0，而 9.0.13 本体只提供 1.2.0，全新数据目录会一直崩溃重启。
# 详见 docs/design/multi-user/llbot-instances.md 第 11 节。
#
# 构建（国内服务器：基础镜像走镜像加速，digest 固定，换了来源内容也不会变）：
#   docker build -t note-cue/llbot-slot:9.0.13-p1 \
#     --build-arg LLBOT_IMAGE=docker.m.daocloud.io/linyuchen/llbot:9.0.13@sha256:24e9a9e37773391769a78e4f67d195f39a07e2ea6890cf8825760622daba4f71 \
#     deploy/llbot-slot
# npm 包按 plugins/package-lock.json 里的地址下载（npm.cnb.cool 与 registry.npmmirror.com），逐个校验 sha512。
#
# 改插件版本：改 plugins/package.json，然后在基础镜像里重新生成锁文件（不要在宿主机上生成）：
#   docker run --rm --entrypoint sh -v "$PWD/deploy/llbot-slot/plugins:/w" -w /w <LLBOT_IMAGE> \
#     -c 'npm install --package-lock-only --ignore-scripts --no-audit --no-fund'
#
# 运行：容器数据目录照旧挂到 /app/llbot/data；环境变量 NTQQ_MODE=direct 与 ONEBOT_WS_HOST 让 default 实例启动时
# 自动启用并信任这两个插件（插件在 llbot.launch 里声明了这些变量）。不要再传 `--plugin`。

ARG LLBOT_IMAGE=linyuchen/llbot:9.0.13@sha256:24e9a9e37773391769a78e4f67d195f39a07e2ea6890cf8825760622daba4f71
FROM ${LLBOT_IMAGE}

# 插件放在镜像里的额外插件目录（--plugin-dir），不放进挂载的数据目录：
# - 换数据目录、回收槽位都不会丢插件；
# - 插件市场只管理 data/plugins 里的包，这里的包不会被启动时的自动更新（9.1.1 起有）改掉。
WORKDIR /opt/llbot-plugins
COPY plugins/package.json plugins/package-lock.json plugins/.npmrc ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
    && npm cache clean --force \
    && test -f node_modules/@luckylillia-dev/plugin-nt-protocol/package.json \
    && test -f node_modules/@luckylillia-dev/plugin-onebot11/package.json \
    && ls -d node_modules/@luckylillia-dev/plugin-nt-protocol-linux-*-musl

# 管理器启动 15 秒后会检查核心更新并预取 GitHub 更新日志，之后每 6 小时一次，没有开关。
# 槽位不在线升级（换镜像升级），所以把这一行去掉；补丁没打上时构建失败，避免换了基础镜像而悄悄失效。
WORKDIR /app/llbot
RUN grep -q 'stopAutoCheck = scheduleAutoCheck(updater, { log });' llbot-manager.js \
    && sed -i 's/stopAutoCheck = scheduleAutoCheck(updater, { log });/stopAutoCheck = void 0;/' llbot-manager.js \
    && ! grep -q 'scheduleAutoCheck(updater' llbot-manager.js

CMD ["--plugin-dir", "/opt/llbot-plugins/node_modules"]
