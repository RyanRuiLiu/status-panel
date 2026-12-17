# status-panel

宿舍生活服务面板：宿舍电量查询、洗衣机状态、浴室喷头状态——三卡片独立刷新的微信小程序，配套 FastAPI 服务端。

[![ci](https://github.com/RyanRuiLiu/status-panel/actions/workflows/ci.yml/badge.svg)](https://github.com/RyanRuiLiu/status-panel/actions/workflows/ci.yml)

## 功能

| 卡片 | 数据源 | 刷新时机 |
| --- | --- | --- |
| 电量 | 学校缴费平台——服务端每 30 分钟定时采样入库，提供余额、日/周/月用量统计与预计可用天数；连续失败经企业微信机器人推送告警卡片 | 服务端 cron（:00/:30） |
| 洗衣机 | 厂商「胖乖生活」API，小程序直连查询；展示机器清单由服务端配置下发 | 进入页面 / 下拉 |
| 浴室 | ntu-shower 服务端公开只读端点，喷头状态快照（以各喷头 `reported_at` 最大值标注新鲜度） | 进入页面 / 下拉 |

## 技术栈

- **服务端**：FastAPI · SQLAlchemy（async）+ SQLite（WAL）· Alembic · APScheduler · httpx
- **小程序**：原生 TypeScript，运行时零 npm 依赖
- **质量门**：pytest + pyright（strict）+ ruff，CI 全绿方可合入；Dependabot 周更四生态
- **部署**：Docker Compose（非 root、只读根文件系统、cap_drop ALL）+ Caddy 自动 TLS + 签名 webhook 自动部署

## 仓库结构

```
status-panel/
├── .env.example                    # 部署配置模板（复制为 .env）
├── .env.local.example              # 本地覆盖模板（复制为 .env.local）
├── compose.env                     # Compose 插值（服务器生成，未跟踪）
├── data/                           # 运行数据（未跟踪）
├── server/                         # FastAPI 服务端、配置与测试（uv 管理）
│   ├── app/                        # electricity 域模块 + ntu/wecom 集成层
│   ├── config/                     # 洗衣机清单与告警文案（随镜像发布，改后需重建）
│   ├── alembic/                    # 数据库迁移
│   └── tests/                      # 契约测试（respx 全链路 mock）
├── miniprogram/                    # 微信小程序客户端（页面、utils、typings）
├── compose.yaml                    # migrate（一次性）+ 应用两服务编排
└── Dockerfile                      # 服务端镜像（uv 双段构建，非 root 运行）
```

## 快速开始

### 后端

前置：Python 3.15.3、[uv](https://docs.astral.sh/uv/) 0.13.14。

```bash
cp .env.example .env                 # 部署配置；填入实际值，不入库
cp .env.local.example .env.local     # 本地覆盖；不入库、不加密
cd server
uv sync
uv run --env-file ../.env --env-file ../.env.local \
  uvicorn app.main:app --reload --port 8000
```

`.env` 是本地编辑副本；服务器运行时配置由 infra 的 `secrets/status-panel.env.enc` 解密生成，变更通过 infra 的 `set-project-env.ps1` 提交并部署。`.env.local` 仅承载本地专用键，不参与部署加密。仓库根 `data/` 保存数据库与登录会话；infra 每日在线生成 SQLite 一致性副本，并将 `session.json` 作为独立文件对象一并备份到 Cloudflare R2。两类对象处于同一项目快照，但不构成同一事务时刻；恢复后需检查登录会话状态。服务器上的 `compose.env` 仅用于 Compose 变量插值，不承载应用配置。

校验命令（与 CI 一致）：

```bash
uv run pytest --cov=app --cov-report=term-missing
uv run pyright
uv run ruff check app tests
uv run ruff format --check app tests
```

健康检查端点：`GET /healthz`。

### Docker 运行

```bash
cp .env.example .env                        # 填入实际值；该文件不入库
docker compose up -d --build
```

### 小程序

前置：Node.js 26.15.0、微信开发者工具。详见 [miniprogram/README.md](miniprogram/README.md)。

```bash
cd miniprogram
npm ci
npm run check
```

开发者工具导入本目录即可；本地联调时在「详情 → 本地设置」关闭域名校验，并把 `config.ts` 的 `API_BASE_URL` 改为本地地址（该改动不得提交）。

## 配置

全部经环境变量注入（键清单见 [.env.example](.env.example)）：

| 组 | 键 | 说明 |
| --- | --- | --- |
| 认证 | `CAS_USERNAME` / `CAS_PASSWORD` | 学校统一身份认证凭据（密码错误 5 次锁号，勿试错） |
| 认证 | `CAS_BROWSER_FINGERPRINT` | 服务器专用可信浏览器指纹（32 位十六进制；必填） |
| 告警 | `WECOM_WEBHOOK_URL` | 企业微信群机器人完整 webhook URL；留空禁用告警 |
| 房间 | `NTU_XIAOQU_ID` / `NTU_LOUDONG_ID` / `NTU_ROOM_ID` | 抓取房间（单房间，必填） |
| 浴室 | `SHOWER_BASE_URL` / `SHOWER_DEVICE_ID` | ntu-shower 服务端地址与目标设备 |
| 本地覆盖 | `DB_PATH` | 由 `.env.local` 提供，模板值 `../data/status-panel.db`，相对 `server/` 解析到仓库根 `data/`；容器内由 compose 覆盖为 `/data/status-panel.db` |

## 统一身份认证验证

学校要求多因子认证时，服务端自动发送短信并向企业微信群推送验证卡片；卡片链接指向 `/api/v1/auth/verify`，验证码在手机页面填写。验证成功后立即恢复电量采样。

## 部署

推送 `main` 后自动执行：CI 构建镜像 → 推送 ACR（单一 `main` 标签）→ 以提交 SHA 与镜像 digest 签名的 webhook 触发服务器 `deploy.sh status-panel release` → 服务器校验 SOPS 环境、检出该 SHA 的配置、按 `main@digest` 拉取镜像、健康检查并写入发布记录。回滚在服务器执行 `deploy.sh status-panel rollback`。

| 项 | 值 |
| --- | --- |
| 应用目录 | `/opt/status-panel` |
| 数据 | `/opt/status-panel/data`（容器内 `/data`） |
| 备份 | 由 infra 统一管理：SQLite 在线快照、`session.json` 与其他登记文件写入同一项目 restic 快照；Cloudflare R2 桶为 `ryanliu-backup`，保留日备 7、周备 5、月备 12 |
| 应用配置 | `/opt/status-panel/.env`（600，不入库） |
| Compose 插值 | `/opt/status-panel/compose.env`（`IMAGE`；600，不入库） |
| 镜像标签 | `main`（单可变标签；部署按 digest 固定） |

容器用户与运行数据属主均为 `33:33`。

## 约束

- 应用单实例运行：SQLite 写锁与调度器均不支持多副本，禁止扩容。
- `data/` 为未跟踪的运行数据目录，不得在应用目录执行 `git clean -fdx`。
- `server/config/` 下静态配置随镜像发布，修改后须重新构建部署。
