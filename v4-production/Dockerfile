# ai-knowledge-base — 知识日报推送镜像
# 构建:docker build -t ai-knowledge-base:v4-<git短哈希> -t ai-knowledge-base:latest .
# 密钥不进镜像:运行时经 env_file(.env)注入,见 docker-compose.yml。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

RUN pip install --no-cache-dir \
    aiohttp \
    python-dotenv \
    tenacity

COPY daily_digest.py ./
COPY distribution/ ./distribution/
COPY bot/ ./bot/
COPY knowledge/ ./knowledge/

CMD ["python", "daily_digest.py"]
