# 云端版本镜像：用于 Hugging Face Spaces / Render 等免费容器托管
# 这些平台只给临时磁盘，SQLite 数据在实例重启后会重建，需要重新抓取一次行情。
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=7860 \
    DB_PATH=/data/radar.db \
    FETCH_DIRECT=true

WORKDIR /app

# 系统依赖：lxml / akshare 需要编译工具与 tzdata
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libxml2-dev libxslt1-dev tzdata curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# 种子库：让访问者一打开就有完整数据，不必等抓取
COPY seed/ /seed/

# 免费容器通常以非 root 用户运行，数据目录要可写
RUN mkdir -p /data && (cp -n /seed/radar.db /data/radar.db || true) && chmod -R 777 /data

EXPOSE 7860

# Render / Koyeb 会注入 PORT 环境变量（默认 10000），Hugging Face 用 7860：
# 统一读 ${PORT:-7860}，同一份镜像在两边都能起来
HEALTHCHECK --interval=60s --timeout=10s --start-period=40s --retries=3 \
    CMD sh -c 'curl -fsS "http://127.0.0.1:${PORT:-7860}/api/overview" >/dev/null || exit 1'

CMD ["sh", "-c", "python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
