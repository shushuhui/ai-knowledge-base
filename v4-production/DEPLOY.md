# DEPLOY.md — 腾讯云 Docker 部署手册（digest 日报服务）

目标形态：腾讯云服务器上定时跑一次性容器 `daily_digest.py`，
读 `knowledge/` 生成日报推 Telegram（/飞书）。不常驻、无暴露端口。

**当前状态（2026-12-03 部署完成）**：已上线，cron 每天 08:00 自动推送
（2026-12-04 定档，用户拍板八点整；曾临时改 09:50 验证 cron 自动触发；
用户手动开关机模式，须在 08:00 前开机，否则当天漏推）；
本机 WSL cron 与 Windows 兜底任务已停用（防双推，改回见「迁移回本机」）。

## 网络拓扑（大陆机房必读）

大陆地域 `api.telegram.org` 与 `github.com` 均不可直连，服务器上跑
**mihomo 代理容器**统一解决（复用本机 Clash 订阅的节点）：

- `mihomo` 容器：`--network host --restart unless-stopped`，
  配置 `/opt/mihomo/config.yaml`（Clash profile + GitHub 三条
  `DOMAIN-SUFFIX` 规则追加到 `MATCH,DIRECT` 之前），监听
  `127.0.0.1:7897`（mixed-port，HTTP + SOCKS）。
- `digest` 容器：`network_mode: host`，`.env` 的
  `HTTPS_PROXY=http://127.0.0.1:7897` 直接生效（publisher
  `trust_env=True` 遵循标准代理变量）。
- git over SSH 到 GitHub：`/root/.ssh/config` 里
  `ProxyCommand nc -X connect -x 127.0.0.1:7897 %h %p`。

**注意**：`.env` 行尾不得带 `\r`（CRLF 污染会让 aiohttp/git 解析代理
URL 失败，报 "Unsupported proxy syntax"）。从 Windows 复制后用
`sed -i 's/\r$//' .env` 清洗。

节点来自免费订阅，失效是常态：url-test 组（`TG`）会自动切换，
但长期应换稳定订阅——只需替换 `/opt/mihomo/config.yaml` 重启容器。

## 目录布局（实际部署路径）

| 路径 | 用途 |
| --- | --- |
| `/srv/ai-knowledge-base/` | 应用（compose + 镜像 + `.env` + `knowledge/` 挂卷 + `logs/`） |
| `/opt/ai-kb/` | 数据仓库（git clone，部署密钥只读；每日 `git pull` 同步） |
| `/opt/mihomo/config.yaml` | mihomo 代理配置（含节点凭证，600） |
| `/root/.ssh/ai-kb-deploy(.pub)` | GitHub 部署密钥（只读） |
| `/srv/ai-knowledge-base/scripts_daily.sh` | 每日 cron 脚本（含防双发） |

## 一次性初始化

```bash
# 1. 装 Docker（官方脚本）
curl -fsSL https://get.docker.com | sh

# 2. mihomo 代理（配置从本机 Clash Verge profile 改，安全通道复制）
mkdir -p /opt/mihomo && cp config.yaml /opt/mihomo/config.yaml && chmod 600 /opt/mihomo/config.yaml
docker run -d --name mihomo --network host --restart unless-stopped \
  -v /opt/mihomo/config.yaml:/root/.config/mihomo/config.yaml:ro \
  metacubex/mihomo:latest

# 3. 部署密钥（GitHub 仓库 Settings → Deploy keys 添加公钥，不勾 write）
ssh-keygen -t ed25519 -f /root/.ssh/ai-kb-deploy -N "" -C "ai-kb-deploy@tencent-cvm"
#   公钥加到 GitHub 后：
ssh -T git@github.com   # 应显示 "Hi shushuhui/ai-knowledge-base!"

# 4. 数据仓库 + 应用
git clone --depth 1 git@github.com:shushuhui/ai-knowledge-base.git /opt/ai-kb
#   应用放 /srv/ai-knowledge-base（代码 + .env 从本机 scp，勿走聊天工具明文）

# 5. 构建镜像（按 git 短哈希打 tag，便于回滚）
cd /srv/ai-knowledge-base
HASH=$(git -C /opt/ai-kb rev-parse --short HEAD)
docker build -t ai-knowledge-base:v4-$HASH -t ai-knowledge-base:latest .

# 6. 手动验证一次
docker compose run --rm digest python daily_digest.py --date $(date -d yesterday +%F)
#   验收：Telegram 收到日报
```

## 日常调度（crontab）

```cron
# 每天 08:00（Asia/Shanghai，服务器本地时区）推前一天批次
0 8 * * * /srv/ai-knowledge-base/scripts_daily.sh
```

`scripts_daily.sh` 做三件事：防双发检查（当天已推送则 skip）→
`/opt/ai-kb` 里 `git pull` 并 `cp -n` 新文章进 `knowledge/articles/` →
`docker compose run --rm digest python daily_digest.py --date 昨天`。

## 迁移回本机（如需）

1. 服务器：注释 crontab 中 `scripts_daily.sh` 行。
2. 本机：WSL cron 恢复 `~/crontab.bak.20261203` 中的日报行；
   `schtasks /Change /TN "AI Knowledge Digest Failsafe" /ENABLE`。

## 回滚

见 `Dockerfile` 头注释：`IMAGE_TAG=v4-<上个短哈希>` 换 tag 重跑即可；
旧镜像不 `docker image prune` 即可随时回切。`knowledge/` 挂载宿主机，
回滚只回代码不回数据。

## 变更记录

- **2026-12-06 镜像重建 `v4-ca44d52`**：旧镜像（`v4-e966594`）缺批次锚定
  formatter（a51c816），日报仍按 `collected_at` 归批——采集延迟跨午夜落库
  会漏批（12-05 漏推的根因之一）。更新代码配方：
  `git -C /opt/ai-kb pull` 后把 `daily_digest.py`、`requirements.txt`、
  `Dockerfile`、`distribution/`、`bot/` 复制进 `/srv/ai-knowledge-base/`，
  再 `docker build -t ai-knowledge-base:v4-<短哈希> -t ai-knowledge-base:latest .`。
  冒烟验证用**空日期**（如 `--date 2099-01-01`，应「加载 0 篇→跳过推送」），
  切勿用已有批次日期冒烟，会重复推送。
- **2026-12-06 采集器连环修复**（GitHub Actions 侧，详见当日提交）：
  ①`daily-collect.yml` permissions 重复键致 YAML 非法、调度停摆（`9607236`）；
  ②v4 流水线须 `python -m pipeline.pipeline`，`python pipeline/pipeline.py`
  撞包名（`9607236`）；③v4 校验 hook 补 `batch_date` 白名单（`c693daf`）；
  ④并发 push 竞态丢数据，push 前 `git pull --rebase`（`ca44d52`）。

## 上线验收清单

- [x] `daily_digest.py` 手动跑通，Telegram 收到（2026-12-03，message_id=47）
- [x] cron 注入 + 防双发验证（当天重跑正确 skip）
- [x] cron 自动触发产出（2026-12-04：08:30 因实例夜间关机未跑，改 09:50 当日验证成功 message_id=64，随后定档 08:00 整）
- [ ] 回滚演练一次（换旧 IMAGE_TAG 跑通）
