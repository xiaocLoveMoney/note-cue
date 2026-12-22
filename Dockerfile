FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# 可选的 PyPI 镜像（服务器部署时传入国内镜像，安装依赖与构建后端都走它）；为空时用 pip 默认源
ARG PIP_MIRROR=
# 先装锁定版本的依赖（利用层缓存），再装本项目且不再解析依赖
COPY requirements.lock ./
RUN pip install --no-cache-dir ${PIP_MIRROR:+--index-url "$PIP_MIRROR"} -r requirements.lock
COPY pyproject.toml alembic.ini ./
COPY migrations ./migrations
# 只带事务前台：管理后台（note_cue_hub）与发布工具（note_cue_release）不进这个镜像
COPY src/note_cue ./src/note_cue
COPY tests/fixtures ./tests/fixtures
RUN pip install --no-cache-dir ${PIP_MIRROR:+--index-url "$PIP_MIRROR"} --no-deps .

# 非 root 运行；data/ 存放数据库与录制数据，由宿主机挂载
RUN useradd --create-home --uid 1000 app && mkdir -p /app/data/records /app/config && chown -R app /app/data
USER app

EXPOSE 8000
CMD ["python", "-m", "note_cue.main"]
