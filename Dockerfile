FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# 先装锁定版本的依赖（利用层缓存），再装本项目且不再解析依赖
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .

# 非 root 运行
RUN useradd --create-home --uid 1000 app && mkdir -p /app/data/records && chown -R app /app/data
USER app
