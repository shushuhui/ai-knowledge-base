# ai-knowledge-base — 知识日报推送镜像
# 构建:docker build -t ai-knowledge-base:v4-<git短哈希> -t ai-knowledge-base:latest .
# 回滚:IMAGE_TAG=v4-<上个git短哈希> docker compose run --rm digest python daily_digest.py
#   旧镜像 tag 不可变、不 prune 即可随时回切;./knowledge 为宿主机挂载,
#   回滚只回代码不回数据(数据真相源在 git,恢复见 git checkout/clone)。
# 密钥不进镜像:运行时经 env_file(.env)注入,见 docker-compose.yml。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY daily_digest.py ./
COPY distribution/ ./distribution/
COPY bot/ ./bot/
COPY knowledge/ ./knowledge/

CMD ["python", "daily_digest.py"]
