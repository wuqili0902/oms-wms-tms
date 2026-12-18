# 部署手册

## 目录

1. [环境要求](#1-环境要求)
2. [本地开发环境](#2-本地开发环境)
3. [Docker Compose 部署](#3-docker-compose-部署)
4. [Kubernetes Helm 部署](#4-kubernetes-helm-部署)
5. [数据库迁移](#5-数据库迁移)
6. [CI/CD 流水线](#6-cicd-流水线)
7. [备份与恢复](#7-备份与恢复)
8. [监控与告警](#8-监控与告警)
9. [故障排查](#9-故障排查)
10. [发布与BUG修复工作流](#10-发布与bug修复工作流)

---

## 1. 环境要求

| 组件 | 版本要求 |
|------|---------|
| Python | >= 3.12 |
| PostgreSQL | >= 16 |
| Redis | >= 7 |
| Node.js | >= 22（仅前端构建） |
| Docker | >= 24（容器化部署） |
| Helm | >= 3.12（K8s 部署） |

---

## 2. 本地开发环境

### 2.1 克隆并初始化

```bash
git clone https://github.com/wuqili0902/oms-wms-tms.git
cd oms-wms-tms

# 启动基础服务
docker run -d --name pg-dev -p 5432:5432 \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=oms_wms_tms postgres:16-alpine
docker run -d --name redis-dev -p 6379:6379 redis:7-alpine

# 配置环境变量
cp .env.example .env
```

### 2.2 安装依赖

```bash
pip install -e ".[dev]"
alembic upgrade head

cd frontend && npm install
```

### 2.3 启动服务

```bash
# 终端 1: 后端 API
python -m uvicorn src.main:app --reload --host 0.0.0.0 --port 8000

# 终端 2: 前端
cd frontend && npm run dev

# 终端 3: Celery Worker
celery -A src.celeryconf worker --loglevel=info --concurrency=4

# 终端 4: Celery Beat
celery -A src.celeryconf beat --loglevel=info
```

> `-A` 必须指向 `src.celeryconf`（或 `src.celery_app`）：`src.tasks` 只是任务包，里面没有 Celery app 对象，
> `celery -A src.tasks …` 会直接报 `Module 'src.tasks' has no attribute 'celery'`。

#### 2.3.1 定时任务清单（beat 真的会跑什么）

调度表定义在 `src/celery_app.py` 的 `beat_schedule`（`src/celeryconf.py` 是命令行入口，复用同一份表）。
下表就是 beat 会安排的全部任务；名字要与装饰器注册的名字一致，`tests/test_celery_schedule_contract.py` 会在名字对不上时失败
（旧版本把注册写在 `try: … except ImportError: pass` 里，任务模块导入失败就静默消失，beat 每晚报
`Received unregistered task of type '…'`——一个没人看的日志，不是一次看得见故障）。

| 任务 | 频率 | 作用 |
|------|------|------|
| `src.tasks.orders.process_stale_orders` | 每 30 分钟 | 处理卡在中间状态过久的订单 |
| `src.tasks.orders.auto_complete_picked_orders` | 每 6 小时 | 拣货完成超 48 小时的订单自动完成 |
| `src.tasks.orders.cancel_abandoned_drafts` | 每天 03:00 | 取消 7 天以上的草稿单 |
| `tasks.inventory.check_low_stock` | 每 6 小时 | 低于最小库存的 SKU 触发库存预警通知 |
| `tasks.inventory.release_locked` | 每天 02:00 | 释放已取消订单占用的锁定库存 |
| `src.tasks.outbox.dispatch_outbox_events` | 每分钟 | 投递待发的 outbox 事件（HTTP POST） |
| `src.tasks.maintenance.compute_abc_xyz_analysis` | 每天 02:00 | ABC-XYZ 库存分层分析 |
| `src.tasks.maintenance.health_check` | 每 5 分钟 | 依赖与数据库健康检查 |
| `src.tasks.maintenance.cleanup_old_sync_logs` | 每天 04:00 | 清理过期同步日志 |
| `src.tasks.maintenance.cleanup_expired_tokens` | 每小时 | 清理过期令牌 |
| `src.tasks.maintenance.daily_aggregation` | 每天 01:00 | 订单/库存日汇总 |

未被调度的任务（注册了，但没有定时安排，需要时手动调用）：
`tasks.inventory.sync`、`tasks.inventory.snapshot`、`tasks.order.cancel_expired`、`tasks.order.process_pending`、
`src.tasks.sync.process_pda_sync_queue`。

```bash
# 验证 worker 注册了哪些任务 / beat 的表是否都被注册
celery -A src.celeryconf inspect registered
celery -A src.celeryconf inspect scheduled
```

### 2.4 验证

```bash
curl http://localhost:8000/api/v1/health
python -m pytest tests/ -x -q
```

---

## 3. Docker Compose 部署

### 3.1 准备生产配置

```bash
cp deploy/.env.production.example deploy/.env
```

必填项：

```env
SECRET_KEY=<生成 32 位随机字符串: openssl rand -hex 32>
PG_USER=postgres
PG_PASSWORD=<强密码>
PG_DATABASE=oms_wms_tms
DATABASE_URL=postgresql+asyncpg://postgres:<密码>@postgres:5432/oms_wms_tms
DATABASE_SYNC_URL=postgresql://postgres:<密码>@postgres:5432/oms_wms_tms
REDIS_URL=redis://redis:6379/0
```

> 另建议设置 `ADMIN_INIT_PASSWORD`(admin 种子账号初始密码;留空则首次启动时在 app 日志里打印一次性随机密码)。`TRUSTED_PROXY_IPS` 默认 `172.28.0.10`——生产 compose 给 nginx 在 `oms-net` 网段上的固定 IP,app 只信任来自它的 `X-Forwarded-For`(按客户端 IP 限流与 extend 签名客户端绑定的前提),改网段时才需要动。

### 3.2 构建与启动

```bash
docker build -f docker/Dockerfile -t oms-wms-tms:latest .
cd deploy
docker compose -f docker-compose.prod.yml up -d
```

### 3.3 服务清单

| 服务 | 端口(容器内) | 资源(limit) | 说明 |
|------|------|------|------|
| postgres | 5432 | 2 CPU / 1G | PostgreSQL 16 数据库(不发布宿主机端口) |
| redis | 6379 | 1 CPU / 512M | Redis 7 缓存/消息队列(maxmemory 256MB,不发布宿主机端口) |
| app | 8000 | 2 CPU / 1G | FastAPI 后端(默认 2 worker,`UVICORN_WORKERS` 可调) |
| celery_worker | - | 2 CPU / 768M | Celery 异步任务(默认 2 并发,`CELERY_CONCURRENCY` 可调) |
| celery_beat | - | 0.5 CPU / 256M | Celery 定时调度 |
| nginx | 80(HTTPS 见 §3.5.4) | 0.5 CPU / 256M | Nginx 反向代理 + 前端静态资源(**唯一**发布宿主机的服务,端口由 `HTTP_PORT` 控制) |

> 上表为 4 GB 共存瘦身默认值(limit 合计约 3.75 GB,实际占用约 2~2.5 GB);大内存服务器放大档位见 §3.5.7。

### 3.4 常用操作

```bash
# 查看状态
docker compose -f docker-compose.prod.yml ps

# 查看日志
docker compose -f docker-compose.prod.yml logs -f app
docker compose -f docker-compose.prod.yml logs -f celery_worker

# 重启单个服务
docker compose -f docker-compose.prod.yml restart app

# 停止全部
docker compose -f docker-compose.prod.yml down

# 停止并清除数据（危险）
docker compose -f docker-compose.prod.yml down -v
```

### 3.5 Ubuntu 云服务器部署(推荐路径)

仓库根目录的 `deploy.sh` 是一键 bash 脚本,覆盖 前置检查 → 生成 `.env` → 构建前端 → 构建镜像 → 数据库迁移 → 启动 → 健康检查 全流程。以下是在一台全新 Ubuntu 22.04/24.04 上的完整步骤。

#### 3.5.1 服务器选型与初始化

| 项目 | 建议 |
|------|------|
| 规格 | **建议 4 vCPU / 8 GB**。生产 compose 默认值已按「4 GB 共存服务器」瘦身(uvicorn 2 worker、celery 并发 2、redis 上限 256 MB、容器 limit 合计约 3.75 GB);4 GB 同机共存照 **§3.5.7** 执行(加 swap 是必做项)。8 GB 以上可在 `deploy/.env` 调大 `UVICORN_WORKERS` 等 |
| 端口 | 云安全组 + UFW 只放行:80(启用 HTTPS 后加 443)。5432/6379 在生产 compose 里**不映射到宿主机**,不要放行。服务器上还跑着别的应用(如费用报销系统)时先做 §3.5.6 的共存检查 |
| 域名 | 有域名则提前解析到服务器 IP(certbot 签发需要) |

```bash
# Docker(官方脚本,自带 compose v2 插件)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"    # 重新登录生效

# Node.js 22 —— 服务器上构建前端需要。deploy.sh 检测不到 node 会跳过前端构建,
# 但 nginx 挂的 frontend/dist 就是空目录 → 访问首页 403,所以务必装。
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs

# 防火墙
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
```

#### 3.5.2 部署

```bash
sudo mkdir -p /srv && sudo chown "$USER" /srv
git clone https://github.com/wuqili0902/oms-wms-tms.git /srv/oms-wms-tms
cd /srv/oms-wms-tms

cp deploy/.env.production.example deploy/.env
vim deploy/.env
#   至少填:PG_PASSWORD、CORS_ORIGINS(前端实际域名)
#   SECRET_KEY 留模板值即可,deploy.sh 会自动生成随机 64 位十六进制
#   建议填:ADMIN_INIT_PASSWORD(否则首次启动在日志里打印随机管理员密码)
#   服务器上已有别的应用占着 80 端口时,先设 HTTP_PORT / HTTP_BIND_IP,见 §3.5.6

./deploy.sh
```

完成后:前端 `http://<服务器IP>/`(改了 `HTTP_PORT` 则带端口,如 `:8080`),健康检查 `http://<服务器IP>:<端口>/api/v1/health`。后续升级用 `./deploy.sh update`(git pull + 重新构建部署)。

> **网段说明**:生产 compose 定义了 `oms-net`(172.28.0.0/24),nginx 固定 IP `172.28.0.10`,app 的 `TRUSTED_PROXY_IPS` 默认信任该地址。若服务器内网/VPN 已占用 172.28.0.0/24,需同时修改 compose 底部 subnet、nginx `ipv4_address`、`.env` 里 `TRUSTED_PROXY_IPS` 三处。

#### 3.5.3 日常运维

```bash
./deploy.sh status    # 服务状态 + 容器资源占用 + 健康检查
./deploy.sh logs      # 实时跟踪全部服务日志
./deploy.sh backup    # pg_dump → backups/oms_wms_tms_<时间戳>.sql.gz(自动清理 30 天前)
./deploy.sh restore backups/oms_wms_tms_<时间戳>.sql.gz   # 覆盖恢复(pg_restore --clean)
./deploy.sh update    # 拉新代码并重新部署
```

本机备份只滚动保留 30 天,建议再加异机/对象存储副本:

```bash
sudo tee /etc/cron.d/oms-backup >/dev/null <<'EOF'
0 3 * * * root cd /srv/oms-wms-tms && ./deploy.sh backup >> /var/log/oms-backup.log 2>&1
0 4 * * * root rsync -a /srv/oms-wms-tms/backups/ user@backup-host:/backup/oms-wms-tms/
EOF
```

#### 3.5.4 启用 HTTPS(Let's Encrypt)

生产 compose 默认只监听 80。启用步骤(前提:域名已解析、80 端口可达):

```bash
# 1. 安装 certbot,准备 webroot 目录
sudo apt-get install -y certbot
mkdir -p /srv/oms-wms-tms/deploy/acme-webroot

# 2. 把 webroot 挂进 nginx 容器 —— docker-compose.prod.yml 的 nginx.volumes 追加一行:
#      - ../deploy/acme-webroot:/usr/share/nginx/html/.well-known/acme-challenge:ro
docker compose -f docker-compose.prod.yml up -d nginx

# 3. 签发证书(certbot 把校验文件写进 webroot,Let's Encrypt 经 80 端口拉取)
sudo certbot certonly --webroot \
  -w /srv/oms-wms-tms/deploy/acme-webroot \
  -d oms.example.com

# 4. 生成并启用 TLS 配置
cp docker/nginx/tls.conf.example docker/nginx/tls.conf
sed -i 's/<domain>/oms.example.com/g' docker/nginx/tls.conf
#    docker-compose.prod.yml 的 nginx 服务再追加:
#      ports:     - "443:443"
#      volumes:   - ../docker/nginx/tls.conf:/etc/nginx/conf.d/tls.conf:ro
#                 - /etc/letsencrypt:/etc/letsencrypt:ro
docker compose -f docker-compose.prod.yml up -d nginx

# 5. 自动续期:Ubuntu 的 certbot 包自带 systemd timer,只需加续期后重载 nginx 的钩子
sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null <<'EOF'
#!/bin/sh
docker exec "$(docker ps -qf name=nginx)" nginx -s reload
EOF
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
sudo certbot renew --dry-run    # 验证续期链路
```

> 80 端口的 server 块**保留**——webroot 续期依赖它。确认 HTTPS 稳定后,如想让 80 强制跳 443,在 `default.conf` 的 80 server 块里把各 location 替换为 `return 301 https://$host$request_uri;` 即可(但要保留 `/.well-known/acme-challenge/` 的 location,否则续期会失败)。
>
> 若前面还有云负载均衡/CDN(阿里云 SLB、腾讯云 CLB、CloudFlare 等)终结 TLS,可跳过本节,服务器只开 80。

#### 3.5.5 常见坑

| 现象 | 原因 / 处理 |
|------|------|
| 首页 403 或目录空白 | `frontend/dist` 不存在——部署时没装 Node,前端构建被跳过。装 Node 22 后 `./deploy.sh update` |
| 登录几次就 429 | `TRUSTED_PROXY_IPS` 与 nginx 实际 IP 不一致(常见:改了 subnet 没同步三处),所有客户端共享一个限流桶 |
| 发版后用户看不到新前端 | 旧缓存。index.html 现已 `no-cache`(见 default.conf),新用户不再复现;老用户强刷一次 |
| 内存高峰被 OOM kill | 4 GB 机器跑默认 limit。调低 `deploy.resources` 或加 2G swap |
| 数据库迁移失败 | `./deploy.sh logs app` 看 alembic 输出;迁移在容器 entrypoint 里,每次 app 启动都会执行 `alembic upgrade head`(幂等) |
| 启动报 `bind 0.0.0.0:80 failed: address already in use` | 80 被同服务器其他应用(如费用报销系统的 nginx)占用。在 `deploy/.env` 设 `HTTP_PORT=8080` 等空闲端口后 `./deploy.sh update`,见 §3.5.6 |

#### 3.5.6 与同服务器已有应用共存(如费用报销系统)

服务器上已运行其他业务时,OMS-WMS-TMS 仍按**独立栈**部署:compose 项目名已固定为 `oms-wms-tms`,容器/卷/网络名全部带该前缀;PG、Redis 不发布宿主机端口,即使费用报销系统自己也跑了 PG/Redis(占 5432/6379)也不冲突。需要协调的只有三样:**对外端口、docker 网段、内存**。

**第一步:共存检查(部署前必做)**

```bash
# 1. 端口占用情况(重点看 80 / 443 / 8080 是否已被占)
sudo ss -tlnp | grep -E ':(80|443|8080|8000|5432|6379)\b'

# 2. 已有 docker 栈占用的网段(我们的 oms-net 固定用 172.28.0.0/24)
docker network inspect $(docker network ls -q) 2>/dev/null | grep -oE '"Subnet": "[^"]+"' | sort -u

# 3. 内存余量(本栈瘦身默认 limit 合计约 3.75 GB、实际占用约 2~2.5 GB;4 GB 共存清单见 §3.5.7)
free -h
docker stats --no-stream
```

**第二步:按 80 端口占用情况二选一**

- **方案 A —— 80 空闲**:什么都不用改,按 §3.5.2 直接部署。
- **方案 B —— 80 已被费用报销系统占用**:
  - **B1 独立端口(最简单)**:`deploy/.env` 里设 `HTTP_PORT=8080`(任选空闲端口,等号后不加引号),安全组放行 8080,访问 `http://服务器IP:8080`。`./deploy.sh` 的健康检查会自动跟随该端口。
  - **B2 宿主机 nginx 统一反代(有域名时推荐)**:`deploy/.env` 里设 `HTTP_BIND_IP=127.0.0.1` 和 `HTTP_PORT=8080`(容器只监听回环,不对公网直接暴露),然后在宿主机 nginx 加:

    ```nginx
    server {
        listen 80;
        server_name wms.example.com;
        location / {
            proxy_pass http://127.0.0.1:8080;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            # WebSocket(通知推送 / PDA 实时通道)
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
            proxy_read_timeout 86400;
        }
    }
    ```

    TLS 改由宿主机 nginx 终结(`certbot --nginx -d wms.example.com` 最省事),§3.5.4 的容器级 443 方案不再需要。注意此链路上 app 看到的直连对端仍是容器 nginx(172.28.0.10),**`TRUSTED_PROXY_IPS` 不用改**,真实客户端 IP 经两层 `X-Forwarded-For` 正确传递。

**资源**:生产 compose 的默认值已按 4 GB 共存服务器瘦身(uvicorn 2 worker、celery 并发 2、redis 上限 256 MB、limit 合计约 3.75 GB、实际占用约 2~2.5 GB)。4 GB 同机共存的完整清单(必加 swap、实际占用验证、再压缩档位、何时该加机器)见 **§3.5.7**。

**网段**:若第一步查出已有 docker 网络占用 172.28.0.0/24,同步修改三处:compose 底部 `subnet`、nginx `ipv4_address`、`deploy/.env` 的 `TRUSTED_PROXY_IPS`(改完 `./deploy.sh update` 生效)。

#### 3.5.7 4 GB 内存共存瘦身清单(与费用报销系统同机)

生产 compose 的默认值已从「8 GB 档」调成「4 GB 共存档」:

| 项目 | 默认值 | 说明 |
|------|--------|------|
| uvicorn worker | **2**(`UVICORN_WORKERS`) | Dockerfile 默认 4;每个 worker 都是一份完整应用内存拷贝 |
| celery 并发 | **2**(`CELERY_CONCURRENCY`) | prefork 模型,每个子进程同样一份拷贝;`--max-tasks-per-child=1000` 定期回收子进程防内存泄漏累积 |
| redis 上限 | **256 MB**(`REDIS_MAXMEMORY`) | 容器 limit 同步降到 512 M |
| postgres limit | 1 G | 中小数据量够用;数据量大了按实际监测回调 |
| app / worker limit | 1 G / 768 M | |
| beat / nginx limit | 各 256 M | |
| **合计** | limit ≈ 3.75 G,**实际占用约 2~2.5 G** | limit 是上限不是预留,正常跑不到 |

**第一步(必做):加 swap。** 4 GB 物理内存下,费用报销系统 + 本栈 + OS 在业务高峰几乎没有余量,swap 是防 OOM kill 的最后防线:

```bash
free -h    # 先看当前余量
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab    # 重启后仍在
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swappiness.conf >/dev/null && sudo sysctl --system >/dev/null
```

**第二步:部署后验证实际占用。** 跑几天真实业务,观察:

```bash
docker stats --no-stream                        # 各容器实际内存(能看到所有栈的容器)
sudo dmesg -T | grep -iE "oom|killed process"   # 内核有没有杀过进程
```

判断标准:本栈 + 费用报销系统 + OS 的实际合计持续低于 3.5 G、swap 使用率低于 20% → 稳定,不用再做第三步。

**第三步(仅当仍紧张):再压一档。** `deploy/.env` 里设好后 `./deploy.sh update`:

```env
UVICORN_WORKERS=1      # 代价:API 并发吞吐减半
CELERY_CONCURRENCY=1   # 代价:定时任务/异步任务处理变慢
REDIS_MAXMEMORY=128mb  # 代价:缓存命中率下降,route plan 缓存等更早被逐出
```

**压无可压的判断**:费用报销系统自己就占 2 G 以上、且 swap 长期使用率超过 50% → 别再挤了,加一台 2 GB 小机器单独跑本栈更划算(部署步骤与 §3.5.2 完全相同,`git clone` 到新机器即可;两台机器各自独立备份)。

**大内存机器回调**:8 GB 以上时在 `deploy/.env` 设 `UVICORN_WORKERS=4`、`CELERY_CONCURRENCY=4`、`REDIS_MAXMEMORY=512mb`,并把 compose 里对应的 `deploy.resources.limits` 调回(postgres 2G、redis 1G、app/worker 1G)。

**传输压缩**:`default.conf` 已在 http 级开启 gzip(comp_level 5,覆盖 JS/CSS/JSON/SVG;woff2/ttf 内部已压缩、不列入),前端最大单文件 756KB 压到约 200KB,2 核机器上 CPU 成本可忽略。更高阶的 `gzip_static`(构建期预压 .gz)在这个流量量级收益很小,不值得为此加构建步骤。仓库 git 历史仅约 3 MB,clone 成本可忽略,不需要 `--depth 1`。

#### 3.5.8 实机评估档案:139.155.19.160(与费用报销系统 feiyong 同机)

> 2026-12-18 经 SSH 只读探测核实。**结论:可以安装**,按本节方案执行。

**服务器画像(实测):**

| 项目 | 实测值 | 对本系统的影响 |
|------|--------|-----------|
| 系统 | Ubuntu 24.04.4 LTS / 内核 6.8 | ✓ 满足要求 |
| CPU | **2 vCPU**(Xeon 8255C) | ⚠ 真正的瓶颈,资源建议见下 |
| 内存 | 共 3.6 GiB,**可用 ~2.7 GiB**(feiyong 栈实测仅占 ~200 MB) | ✓ 瘦身档(实际 ~1.6–2.1 GB)装得下 |
| Swap | **已有 1.9 GB**(/swap.img,几乎未用) | ✓ 不必新加;紧张可扩到 4G |
| 磁盘 | 59 GB,**空闲 48 GB** | ✓ 充裕 |
| Docker | 29.10.2 + Compose v5.8.1 | ✓ 支持 `name:`/ipam/变量端口语法 |
| 已有栈 | feiyong 三容器,网段 **172.18.0.0/16**,全部绑 127.0.0.1(8000/3000/5432) | ✓ 与本系统 172.28.0.0/24 零冲突;本系统 DB 也不发布宿主机端口 |
| 宿主机 nginx | nginx/1.24.0(apt 安装),**80/443 已占用**,服务 xyweimeng.site;**certbot 2.9.0 已配好自动续期 timer** | → 走 B2:本系统 nginx 容器绑 `127.0.0.1:8080`,宿主机 nginx 反代子域名 |
| Node.js | **未安装** | deploy.sh 服务器构建前端需要 → 先装 Node 22(或本地构建后 scp dist) |
| ubuntu 用户 | **不在 docker 组**(socket 是 root:docker);**免密 sudo 可用** | 建议 `sudo usermod -aG docker ubuntu` 后重新登录;否则全程 sudo 跑 deploy.sh |
| UFW | inactive(端口由云安全组控制) | 8080 只绑回环,**安全组无需任何改动** |

**资源建议(2 vCPU 是瓶颈,不是内存):**

- 保持默认瘦身档(uvicorn 2 worker / celery 并发 2 / redis 256 MB)上线,`docker stats` 观察 3~7 天;
- 预估合计:feiyong(~0.2 GB)+ 本系统(~1.6–2.1 GB)+ OS(~0.7 GB)≈ **2.5–3.0 GB**,落在「可用 2.7 GB + swap 1.9 GB」内;
- 若 CPU 持续 >80% 或 swap 使用率 >30%:`deploy/.env` 改 `UVICORN_WORKERS=1`、`CELERY_CONCURRENCY=1`、`REDIS_MAXMEMORY=128mb` 后 `./deploy.sh update`。

**为这台机器定制的部署步骤:**

```bash
# 0.(腾讯云控制台 → DNSPod)给 xyweimeng.site 加 A 记录:wms → 139.155.19.160

# 1.ubuntu 加入 docker 组(之后重新 SSH 一次)
sudo usermod -aG docker ubuntu

# 2.装 Node 22(服务器构建前端用)
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs

# 3.克隆 + 配置(与 feiyong 一样放 /opt 下)
sudo mkdir -p /opt && sudo chown "$USER" /opt
git clone https://github.com/wuqili0902/oms-wms-tms.git /opt/oms-wms-tms
cd /opt/oms-wms-tms
cp deploy/.env.production.example deploy/.env
```

`deploy/.env` 本机关键项:

```env
PG_PASSWORD=<强密码>
CORS_ORIGINS=["https://wms.xyweimeng.site"]
ADMIN_INIT_PASSWORD=<admin 初始密码>
HTTP_BIND_IP=127.0.0.1
HTTP_PORT=8080
PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple
```

> **2026-12-18 部署实测坑(一)——PyPI 国际出口**:该机到 pypi.org 仅 **~19 KB/s**,`pip install` 下载 numpy wheel 时挂起 30 分钟零进展(判据:网络吞吐 ~20 KB/s、buildkit 存储零增长、pip 进程状态 S 且无流量——是连接被拖死而非慢)。换腾讯镜像 `mirrors.cloud.tencent.com/pypi/simple` 后实测 **~4 MB/s**(快 200 倍),整段 pip 安装从"无限挂起"降到几分钟。`PIP_INDEX_URL` 由 `deploy.sh` 在 `docker build` 时自动透传(Dockerfile 的 `ARG PIP_INDEX_URL`,默认官方源);其他云厂商换对应镜像即可。

> **2026-12-18 部署实测坑(二)——依赖漂移**:pyproject 全用 `>=` 开区间,无 lockfile。首次生产镜像构建装上了当天的最新版(fastapi 0.163.2 / celery+kombu 5.7.0),而本地 .venv 与 CI 历史运行的是旧版,于是出现"2571 测试全绿、生产一跑就崩":① fastapi 0.163 的 `_IncludedRouter` 没有 `.path`,instrumentator 7.x 每个请求 500,且其原生 telemetry 包装器吞掉 lifespan(ws_fanout/rate_limiter 不启动);② kombu 5.7 要求 redis-py≥6.1 与 `redis<6` 钉死冲突,worker 崩溃循环。**修复:fastapi<0.116 / uvicorn<0.55 / celery<5.7 钉回已验证基线**(pyproject 内有注释)。教训:生产镜像构建前,用与 .venv 相同的解析结果跑一次冒烟;或将来引入 lockfile(uv pip compile / poetry lock)彻底消除漂移。

> **2026-12-18 部署实测坑(三)——应用层三件套(测试不可见、生产即炸)**:依赖钉回基线后 health 仍 400、lifespan 仍不跑、nginx 仍 502——三个独立 bug,全被"测试全绿 + 首次部署"掩盖:① `src/core/middleware.py` 的四个自定义 ASGI 中间件(TraceContext/RequestID/RequestLogging/AuditLog)直接构造 `Request(scope)`,而 starlette `Request.__init__` 断言 `scope["type"] == "http"`——应用把**所有** scope(含 lifespan)都送进中间件栈 → lifespan scope 撞 AssertionError → uvicorn(lifespan="auto")吞异常报 "ASGI 'lifespan' protocol appears unsupported",ws_fanout/rate_limiter 静默不启动;WS 握手同死(全套测试没有一个 `websocket_connect` 用例,2571 全绿从未覆盖)。修复:四个中间件对非连接 scope 透传(只读 headers 的三个改用 `Headers(scope)` 保持 ws 可用;AuditLog 只处理 http)。② `TrustedHostMiddleware(allowed_hosts=cors_origins_list)`——列表里是**带 scheme 的 origin**(`https://域名`),TrustedHost 比较的是裸 Host(无 scheme 无 port)→ 连站点自己的域名都 400 "Invalid host header",容器 HEALTHCHECK 探 localhost 永远 unhealthy。修复:剥离 scheme/port 推导裸 host,另放行 localhost/127.0.0.1(健康检查)与 `app`(outbox 直连 http://app:8000 派发)。③ `upstream app { server app:8000; }` 只在 nginx 启动时解析一次容器 IP;`deploy.sh update` 重建 app 后 IP 变了 → 反代全 502 直到重启 nginx。修复:`resolver 127.0.0.11` + 变量 `proxy_pass $app_backend`(每请求重解析,秒级自愈),deploy.sh 部署后自动 `nginx -t && nginx -s reload`(零停机)。另:worker/beat 继承镜像 HEALTHCHECK(探 uvicorn:8000)永远 unhealthy,compose 用空操作探针覆盖,进程存活性由 restart 策略保证。回归守卫:`python tests/smoke_production_path.py`(覆盖以上三条路径,生产部署前跑一次)。

```bash
# 4.一键部署(自动构建前端/镜像、跑迁移、健康检查)
./deploy.sh

# 5.宿主机 nginx 加 wms 子域名 vhost(沿用 feiyong 的写法;注意它注释里的教训——不写 [::]:80)
sudo tee /etc/nginx/sites-available/wms >/dev/null <<'EOF'
server {
    # 显式 listen 80。不要写 listen [::]:80:部分云镜像关掉了 IPv6,写了 nginx 起不来;
    # certbot 的 nginx 解析器对显式 listen 的 server 块处理也更稳(隐式默认 80 时
    # 2026-12-18 实测签发前需补显式声明)。
    listen 80;
    server_name wms.xyweimeng.site;
    client_max_body_size 10m;   # 与应用容器内 nginx 的上限一致

    access_log /var/log/nginx/wms.access.log;
    error_log  /var/log/nginx/wms.error.log;

    location / {
        proxy_pass http://127.0.0.1:8080;   # oms-wms-tms 的 nginx 容器(仅回环)
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;       # 通知推送 / PDA WebSocket
        proxy_set_header Connection "upgrade";
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
    }
}
EOF
sudo ln -sf /etc/nginx/sites-available/wms /etc/nginx/sites-enabled/wms
sudo nginx -t && sudo systemctl reload nginx

# 6.签发证书(certbot 已装好、自动续期 timer 已在跑,直接复用)
sudo certbot --nginx -d wms.xyweimeng.site

# 7.验证
curl -s https://wms.xyweimeng.site/api/v1/health     # 期望 {"status":"ok",...}
# 浏览器打开 https://wms.xyweimeng.site → 登录页
```

> **vhost 管道编码坑**:用脚本/管道写上面这个 vhost 时,中文注释经非 UTF-8 管道(如 PowerShell → ssh)传输可能丢失换行,`server_name` 被吞进注释行——`nginx -t` 照样通过,但 vhost 不生效,请求落到默认 server 得到 404。用 `sudo nginx -T | grep -A4 wms` 检查 `server_name` 是否真的在配置里;vhost 内容改用英文注释最稳(本次部署最终写法)。

> 公网到本系统的完整链路:云安全组(80/443 已放行)→ 宿主机 nginx(TLS 终结)→ `127.0.0.1:8080` → oms-wms-tms nginx 容器 → app:8000。app 的直连对端始终是容器 nginx(172.28.0.10),**`TRUSTED_PROXY_IPS` 不需要改**;真实客户端 IP 经两层 `X-Forwarded-For` 正确传递(与 feiyong vhost 里那条"不要删 XFF"的注释同理)。
>
> 本机**不需要** §3.5.4(容器级 443)也不需要 §3.5.6 B1(0.0.0.0:8080 直出)——80/443 已被宿主机 nginx 占用且 certbot 就绪,B2 是最顺路径。

---

## 4. Kubernetes Helm 部署

### 4.1 前置条件

- Kubernetes >= 1.25，Helm >= 3.12
- ingress-nginx + cert-manager 已安装
- kubectl 已配置集群访问

### 4.2 创建 Secret

```bash
kubectl create namespace oms-wms-tms

kubectl create secret generic oms-wms-tms-secret \
  --from-literal=SECRET_KEY=$(openssl rand -hex 32) \
  --from-literal=PG_PASSWORD=<强密码> \
  -n oms-wms-tms
```

### 4.3 安装

```bash
cd deploy/helm
helm dependency update tms/

helm upgrade --install oms-wms-tms tms/ \
  --namespace oms-wms-tms \
  --set postgresql.auth.postgresPassword=<PG密码> \
  --set postgresql.auth.database=oms_wms_tms \
  --set ingress.hosts[0].host=tms.your-domain.com \
  --set ingress.tls[0].hosts[0]=tms.your-domain.com \
  --set ingress.tls[0].secretName=tms-tls
```

### 4.4 K8s 资源清单

| 资源 | 说明 |
|------|------|
| Deployment (app) | 2~10 副本, HPA 自动扩缩 |
| Deployment (worker) | 2 副本, Celery Worker |
| Deployment (beat) | 1 副本, Celery Beat |
| Service | ClusterIP:8000 |
| Ingress | Nginx + TLS (cert-manager) |
| ConfigMap | 非敏感配置 |
| Secret | 敏感配置 (SECRET_KEY, DB, SMTP) |
| HPA | CPU 75% / Memory 80% 触发扩缩 |
| Migration Job | post-install/post-upgrade 钩子执行 alembic |
| Backup CronJob | 每日 02:00 pg_dump, 保留 30 天 |

### 4.5 常用操作

```bash
# 查看 Pod 状态
kubectl get pods -n oms-wms-tms

# 查看日志
kubectl logs -f deployment/oms-wms-tms -n oms-wms-tms

# 手动触发迁移
kubectl exec -it deployment/oms-wms-tms -n oms-wms-tms -- alembic upgrade head

# 扩缩容
kubectl scale deployment/oms-wms-tms --replicas=3 -n oms-wms-tms

# 卸载
helm uninstall oms-wms-tms -n oms-wms-tms
```

---

## 5. 数据库迁移

### 5.1 Alembic 基本操作

```bash
# 查看当前版本
alembic current

# 执行全部迁移
alembic upgrade head

# 回滚一步
alembic downgrade -1

# 查看迁移历史
alembic history

# 生成迁移（自动生成 diff）
alembic revision --autogenerate -m "描述"
```

### 5.2 注意事项

- 迁移链使用 SAVEPOINT 助手 `_best_effort()`，单步失败不会中止整个事务
- CI 中 `alembic upgrade head` 对全新 PG 验证迁移链完整性
- 生产环境迁移由 Helm migration-job 自动执行（post-install/post-upgrade hook）
- SQLite 仅用于测试，生产必须使用 PostgreSQL

---

## 6. CI/CD 流水线

### 6.1 CI (ci.yml)

触发条件：push to main/master/develop，PR to main/master

```
lint → test → frontend-build
```

| Job | 内容 |
|-----|------|
| lint | `ruff check src/ tests/` + mypy（soft fail） |
| test | 启动 PG 16 + Redis 7 → `alembic upgrade head` → `pytest tests/ -x` |
| frontend-build | `npm ci && npm run build` |

### 6.2 CD (deploy.yml)

触发条件：push to main/master，release

```
test → build-and-push → deploy
```

| Job | 内容 |
|-----|------|
| test | 同 CI |
| build-and-push | Docker Buildx 构建 → 推送 GHCR (`ghcr.io/wuqili0902/oms-wms-tms`) |
| deploy | `helm upgrade --install`（main/master 分支） |

镜像标签策略：
- `sha-<7位commit>` — 每次 push
- `<semver>` — release tag
- `branch-<name>` — 分支名

---

## 7. 备份与恢复

### 7.1 手动备份

```bash
# 备份（自定义压缩）
PGPASSWORD=<密码> pg_dump -h localhost -U postgres \
  --format=custom --compress=9 oms_wms_tms \
  > backup_$(date +%Y%m%d_%H%M%S).dump

# 备份为 SQL 文本
PGPASSWORD=<密码> pg_dump -h localhost -U postgres \
  --clean --if-exists oms_wms_tms \
  > backup_$(date +%Y%m%d_%H%M%S).sql
```

### 7.2 自动备份

Helm 部署已包含 CronJob（默认每日 02:00，保留 30 天）：

```bash
# 查看备份 CronJob
kubectl get cronjob -n oms-wms-tms

# 手动触发一次备份
kubectl create job --from=cronjob/oms-wms-tms-backup manual-backup-$(date +%s) -n oms-wms-tms
```

### 7.3 恢复

```bash
# 从 .dump 恢复
pg_restore -h localhost -U postgres -d oms_wms_tms --clean backup.dump

# 从 .sql 恢复
psql -h localhost -U postgres -d oms_wms_tms < backup.sql
```

---

## 8. 监控与告警

### 8.1 健康检查端点

```
GET /api/v1/health    — 完整检查（DB + Redis）
GET /api/v1/ready     — Readiness Probe（仅就绪状态）
```

K8s 已配置 liveness/readiness probe：
- liveness: `/api/v1/health`，period 30s
- readiness: `/api/v1/ready`，period 10s

### 8.2 可观测性

| 组件 | 配置项 |
|------|--------|
| Sentry | `SENTRY_DSN` — 异常追踪 |
| OpenTelemetry | `OTEL_EXPORTER_OTLP_ENDPOINT` — 分布式链路追踪 |
| 日志 | JSON 格式, `LOG_LEVEL=info`, max 10MB rotation |

### 8.3 速率限制

```env
RATE_LIMIT_REQUESTS=100   # 窗口内最大请求数
RATE_LIMIT_WINDOW=60       # 时间窗口（秒）
```

开发环境自动绕过（`settings.testing = True`）。

---

## 9. 故障排查

### 9.1 应用启动失败

```bash
# 检查日志
docker compose -f docker-compose.prod.yml logs app --tail=100

# 常见原因：
# 1. DATABASE_URL 连接失败 → 检查 PG 是否启动、密码是否正确
# 2. REDIS_URL 连接失败 → 检查 Redis 是否启动
# 3. SECRET_KEY 未设置 → 必须设置 >= 32 字符
# 4. alembic 迁移未执行 → alembic upgrade head
```

### 9.2 数据库连接满

```env
# 调整连接池
DB_POOL_SIZE=20
DB_MAX_OVERFLOW=10
```

```bash
# 查看当前连接数
docker exec oms-wms-tms-postgres psql -U postgres -c "SELECT count(*) FROM pg_stat_activity;"
```

### 9.3 Celery 任务不执行

```bash
# 检查 Redis 连接
docker exec oms-wms-tms-redis redis-cli ping

# 检查 Worker 状态
docker exec oms-wms-tms-celery_worker celery -A src.celeryconf inspect active

# 查看计划任务
docker exec oms-wms-tms-celery_worker celery -A src.celeryconf inspect scheduled

# 重启 Worker
docker compose -f docker-compose.prod.yml restart celery_worker
```

### 9.4 Nginx 502 Bad Gateway

```bash
# 检查 app 是否健康
docker compose -f docker-compose.prod.yml ps app

# 检查端口是否暴露
docker compose -f docker-compose.prod.yml port app 8000

# Nginx upstream 配置
cat docker/nginx/default.conf
```

### 9.5 前端页面空白

1. 确认后端 API 正常：`curl http://<host>/api/v1/health`
2. 检查 `CORS_ORIGINS` 是否包含前端域名
3. 浏览器 DevTools → Network → 检查 401/403

### 9.6 性能调优建议

| 配置 | 开发环境 | 生产环境 |
|------|---------|---------|
| DB_POOL_SIZE | 5 | 20 |
| DB_MAX_OVERFLOW | 5 | 10 |
| Celery concurrency | 2 | 2(4GB 共存档;8GB+ 用 4,见 §3.5.7) |
| App workers | 1 | 2(同左) |
| Redis maxmemory | 256MB | 1GB |
| Rate limit | 1000/60s | 100/60s |

---

## 10. 发布与BUG修复工作流

### 10.1 云端部署的到底是什么:源代码 checkout + 产物运行

| 层 | 服务器上的状态 | 说明 |
|------|------------|------|
| 磁盘 checkout | 源代码(`git clone` 到 `/opt/oms-wms-tms`) | 角色是**构建输入**;约定只读——只通过 `git pull` / `./deploy.sh update` 更新,不在服务器上手改文件 |
| 后端运行态 | Docker 镜像 | 多阶段 Dockerfile 把 `src/` + 依赖烧进镜像层;容器跑镜像里的代码,不是宿主机 venv 直跑源码 |
| 前端运行态 | 构建产物 | vite build 出的 `dist`(打包、压缩、带内容 hash 的文件名),挂进 nginx 容器 |
| 数据库 / 缓存 | 独立容器 + 独立卷 | 每栈各自一套,见 §3.5.6 |

两个推论:

- **服务器不是开发机**:没有 venv、pytest、前端开发工具链(node 只为 `deploy.sh` 构建前端而装);
- **一切"写"操作发生在本地开发机**:服务器 checkout 永远是 origin/master 的镜像。在服务器上手改文件会与仓库分叉,下次 `update` 的 git pull 要么冲突要么覆盖。

> 可选形态:改拉 CI 构建好推在 GHCR 的镜像(`ghcr.io/wuqili0902/oms-wms-tms`),服务器连源码和 node 都不需要,纯产物态部署。默认形态是服务器本地构建,少一个外部依赖。

### 10.2 BUG 修复闭环(七步)

| # | 动作 | 在哪 | 命令 / 工具 |
|---|------|------|---------|
| 1 | 定位 | 云端 | `./deploy.sh logs`;必要时上云查库确认现象 |
| 2 | 复现 + 修复 + 补回归测试 | 本地开发机 | 编辑器 / opencode |
| 3 | 本地验证 | 本地 | `ruff check src/ tests/` + `pytest tests/ -x -q`(全量约 6 分钟) |
| 4 | 提交推送 | 本地 | `git push` → CI 四道闸复核(lint / test / frontend-build / 镜像) |
| 5 | 发布 | 云端 | `./deploy.sh update`(git pull → 重建前端 → 重建镜像 → alembic 迁移 → 滚动重启 → 健康检查),中断窗口只有重启那几秒 |
| 6 | 上线后验证 | 云端 + 浏览器 | `curl -s https://<域名>/api/v1/health`;手测原 BUG 场景 |
| 7 | 数据类 BUG 不发布 | 云端 | 脏数据直接 SQL / 管理界面修,不动代码 |

**为什么不在云端直接改代码**(三条硬理由):

1. **没有安全网**:生产机上边跑边改,没有 pytest 兜底,确认不了没碰坏别的;给 2C4G 生产机装全套开发工具链本身就是负担;
2. **漂移风险**:见 §10.1「服务器 checkout 永远是镜像」的约定;
3. **资源争抢**:前端构建、跑测试都是吃 CPU/内存的大户,与其他栈同机时互相放大抖动。

### 10.3 schema 变更与回滚保险

- **表结构变更必须走迁移**:本地 `alembic revision --autogenerate` 写迁移;发布时 `./deploy.sh update` 经 entrypoint / `run_migrate` 自动执行。不要在云端手 ALTER TABLE——迁移链有 SAVEPOINT 容错助手,手改的内容不进链,下次迁移会撞车。
- **镜像 sha 打标签**:`deploy.sh` 每次构建自动给镜像追加 `oms-wms-tms:sha-<7位commit>` 标签(与 `latest` 并存)。
- **回滚**(秒级,不用等重建):

```bash
./deploy.sh rollback              # 列出本机可回滚的镜像标签
./deploy.sh rollback <sha前缀>    # latest 指向该镜像并滚动重启 app/worker/beat
```

> 回滚只回**代码与镜像**,不回数据库:被回滚的版本若与新 schema 不兼容(加列通常兼容;改名/删列不兼容),schema 按迁移链单独处理。
