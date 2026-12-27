# 管理后台（note_cue_hub）的镜像。构建上下文是仓库根目录，见同目录的 compose.hub.yaml。
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# 发布清单的签名用 /usr/bin/ssh-keygen 核对，slim 镜像里没有
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && rm -rf /var/lib/apt/lists/*

# 可选的 PyPI 镜像，国内服务器上使用；为空时用 pip 默认源
ARG PIP_MIRROR=
# 先装锁定版本的依赖（利用层缓存），再装本项目且不再解析依赖
COPY requirements.lock ./
RUN pip install --no-cache-dir ${PIP_MIRROR:+--index-url "$PIP_MIRROR"} -r requirements.lock
COPY pyproject.toml alembic_hub.ini ./
COPY hub_migrations ./hub_migrations
# note_cue 提供共用的账号代码，它的业务模块不会被加载（tests/hub/test_boundary.py）
COPY src/note_cue ./src/note_cue
COPY src/note_cue_release ./src/note_cue_release
COPY src/note_cue_hub ./src/note_cue_hub
RUN pip install --no-cache-dir ${PIP_MIRROR:+--index-url "$PIP_MIRROR"} --no-deps .
# 核对发布清单用的公钥，不是密钥；换签名密钥后要重新构建镜像
COPY deploy/node/allowed_signers ./deploy/node/allowed_signers

# 非 root 运行；data/ 由宿主机挂载
RUN useradd --create-home --uid 1000 app && mkdir -p /app/data && chown app /app/data
USER app

EXPOSE 8000
CMD ["python", "-m", "note_cue_hub.main"]
