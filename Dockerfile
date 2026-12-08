# Stage 1: 构建阶段（装依赖、编译/校验，最终不会进入运行镜像）
FROM python:3.12-slim AS builder

WORKDIR /build

# 先单独拷贝依赖清单：只要依赖不变，这一层永远命中缓存
COPY requirements.txt .
RUN mkdir -p /install && pip install --no-cache-dir --prefix=/install -r requirements.txt

# Stage 2: 生产运行阶段（最小体积、非 root、无构建垃圾）
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    APP_VERSION=0.1.0

# 创建非 root 运行用户（成熟公司安全红线）
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

# 只从 builder 拿装好的依赖，再拷应用代码（不含 test_app.py）
COPY --from=builder /install /usr/local
COPY --chown=appuser:appuser app.py .

USER appuser

EXPOSE 8000

# 不额外装 curl，直接用镜像内现成的 python 探活 /healthz
HEALTHCHECK --interval=5s --timeout=2s --start-period=3s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]

# 必须用 exec 数组格式，保证 python 就是 PID 1，能直接收到 docker stop 的 SIGTERM
CMD ["python", "app.py"]
