# DEPLOY.md — 腾讯云 Docker 部署手册（digest 日报服务）

目标形态：腾讯云服务器上定时跑一次性容器 `daily_digest.py`，
读 `knowledge/` 生成日报推 Telegram（/飞书）。不常驻、无暴露端口。

## 前置条件（上线前必须确认）

1. **服务器**：腾讯云 CVM（建议 1C1G 足够），可 SSH，安全组无需开入站端口。
2. **地域与 Telegram 出口**：大陆地域访问 `api.telegram.org` 不通，
   必须保证 `.env` 里的 `HTTPS_PROXY` 从服务器可达；HK/海外地域可直连
   （此时移除 `HTTPS_PROXY` 即可）。**这是最常见的上线卡点，先验证再往下。**
3. **密钥**：把本机 `v4-production/.env` 复制到服务器同路径（gitignored，
   不进镜像）。至少需要：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、
   `HTTPS_PROXY`（大陆地域）；飞书渠道可选（`FEISHU_*`）。
4. **Docker**：Docker Engine + compose plugin（`docker compose version` 可用）。

## 一次性初始化（服务器上执行）

```bash
# 1. 装 Docker（官方脚本）
curl -fsSL https://get.docker.com | sh

# 2. 取代码（数据真相源随仓库走，knowledge/ 挂载给容器）
git clone https://github.com/shushuhui/ai-knowledge-base.git /opt/ai-kb

# 3. 配密钥（从本机安全通道复制，勿走聊天工具明文）
#    scp v4-production/.env <server>:/opt/ai-kb/v4-production/.env

# 4. 构建镜像（按 git 短哈希打 tag，便于回滚）
cd /opt/ai-kb/v4-production
HASH=$(git rev-parse --short HEAD)
docker build -t ai-knowledge-base:v4-$HASH -t ai-knowledge-base:latest .
echo "IMAGE_TAG=v4-$HASH" > .image_tag

# 5. 手动跑一次验证（先试昨天的日报）
set -a; source .env; set +a
docker compose run --rm digest python daily_digest.py --date $(TZ=Asia/Shanghai date -d yesterday +%F)
#   验收：Telegram 收到日报；logs/ 出现运行日志
```

## 日常调度（crontab）

```cron
# 每天 08:30（Asia/Shanghai）拉数据、跑日报
30 8 * * * cd /opt/ai-kb && git pull -q && cd v4-production && set -a && . ./.env && set +a && docker compose run --rm digest python daily_digest.py >> logs/cron.log 2>&1
```

说明：`git pull` 保证 `knowledge/` 是最新库（Actions 每天 17:00 入库新文章，
次日晨报即可见）；`logs/` 已挂载宿主机且轮转 10m×3。

## 回滚

见 `Dockerfile` 头注释：`IMAGE_TAG=v4-<上个短哈希>` 换 tag 重跑即可；
旧镜像不 `docker image prune` 即可随时回切。`knowledge/` 挂载宿主机，
回滚只回代码不回数据。

## 上线验收清单

- [ ] `docker compose run --rm digest python daily_digest.py` 手动跑通，Telegram 收到
- [ ] cron 注入后次日自动产出，`logs/cron.log` 无报错
- [ ] 回滚演练一次（换旧 IMAGE_TAG 跑通）
