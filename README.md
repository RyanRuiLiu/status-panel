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

- **服务端**：FastAPI · SQLAlchemy（async）+ SQLite（WAL）· Alembic · APScheduler · httpx · LiteStream（WAL 实时副本）
- **小程序**：原生 TypeScript，运行时零 npm 依赖
- **质量门**：pytest + pyright（strict）+ ruff，CI 全绿方可合入；Dependabot 周更四生态
- **部署**：Docker Compose（非 root、只读根文件系统、cap_drop ALL）+ Caddy 自动 TLS + 签名 webhook 自动部署

## 仓库结构

```
status-panel/
├── status-panel.env.example        # 部署配置模板（复制为 status-panel.env）
├── status-panel.local.env.example  # 本地覆盖模板（复制为 status-panel.local.env）
├── compose.env                     # Compose 插值（服务器生成，未跟踪）
├── data/                           # 运行数据（未跟踪）
├── backup/                         # 运行备份（未跟踪）
├── server/                   # FastAPI 服务端、配置与测试（uv 管理）
│   ├── app/                  # electricity 域模块 + ntu/wecom 集成层
│   ├── config/               # 洗衣机清单与告警文案（随镜像发布，改后需重建）
│   ├── alembic/              # 数据库迁移
│   └── tests/                # 契约测试（respx 全链路 mock）
├── miniprogram/              # 微信小程序客户端（页面、utils、typings）
├── compose.yaml              # migrate（一次性）+ 应用 + LiteStream 三服务编排
├── Dockerfile                # 服务端镜像（uv 双段构建，非 root 运行）
└── litestream.yml            # WAL 副本目标
```

## 快速开始

### 后端

前置：Python 3.15、[uv](https://docs.astral.sh/uv/)。

```bash
cp status-panel.env.example status-panel.env             # 部署配置；填入实际值，不入库
cp status-panel.local.env.example status-panel.local.env # 本地覆盖；不入库、不加密
cd server
uv sync
uv run --env-file ../status-panel.env --env-file ../status-panel.local.env \
  uvicorn app.main:app --reload --port 8000
```

`status-panel.env` 是部署配置的唯一来源；`status-panel.local.env` 仅承载本地专用键，不参与部署加密。仓库根 `data/` 保存数据库与登录会话，`backup/` 保存副本。服务器上的 `compose.env` 仅用于 Compose 变量插值，不承载应用配置。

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
cp status-panel.env.example status-panel.env   # 填入实际值；该文件不入库
docker compose up -d --build
```

### 小程序

前置：Node 26、微信开发者工具。详见 [miniprogram/README.md](miniprogram/README.md)。

```bash
cd miniprogram
npm ci
npm run check
```

开发者工具导入本目录即可；本地联调时在「详情 → 本地设置」关闭域名校验，并把 `config.ts` 的 `API_BASE_URL` 改为本地地址（该改动不得提交）。

## 配置

全部经环境变量注入（键清单见 [status-panel.env.example](status-panel.env.example)）：

| 组 | 键 | 说明 |
| --- | --- | --- |
| 认证 | `CAS_USERNAME` / `CAS_PASSWORD` | 学校统一身份认证凭据（密码错误 5 次锁号，勿试错） |
| 认证 | `CAS_BROWSER_FINGERPRINT` | 服务器专用可信浏览器指纹（32 位十六进制；必填） |
| 告警 | `WECOM_BOT_KEY` | 企业微信群机器人；留空禁用告警 |
| 房间 | `NTU_XIAOQU_ID` / `NTU_LOUDONG_ID` / `NTU_ROOM_ID` | 抓取房间（单房间，必填） |
| 浴室 | `SHOWER_BASE_URL` / `SHOWER_DEVICE_ID` | ntu-shower 服务端地址与目标设备 |
| 本地覆盖 | `DB_PATH` | 由 `status-panel.local.env` 提供，模板值 `../data/status-panel.db`，相对 `server/` 解析到仓库根 `data/`；容器内由 compose 覆盖为 `/data/status-panel.db` |

## 统一身份认证验证

学校要求多因子认证时，服务端自动发送短信并向企业微信群推送验证卡片；卡片链接指向 `/api/v1/auth/verify`，验证码在手机页面填写。验证成功后立即恢复电量采样。

## 部署

推送 `main` 后自动执行：CI 构建镜像 → 双推 GHCR/ACR → 签名 webhook 触发服务器 `deploy.sh status-panel`（`git reset` 至 origin/main → `docker compose pull && up -d` → 健康检查）。回滚 = 在服务器重新部署上一镜像标签。

| 项 | 值 |
| --- | --- |
| 应用目录 | `/opt/status-panel` |
| 数据 / 备份 | `/opt/status-panel/data`（容器内 `/data`）· `/opt/status-panel/backup`（容器内 `/backup`） |
| 应用配置 | `/opt/status-panel/status-panel.env`（600，不入库） |
| Compose 插值 | `/opt/status-panel/compose.env`（`IMAGE`、`LITESTREAM_IMAGE`；600，不入库） |
| 镜像标签 | `main`（单可变标签，与 compose 对应） |

容器用户与运行数据属主均为 `33:33`。

## 约束

- 应用单实例运行：SQLite 写锁与调度器均不支持多副本，禁止扩容。
- `data/` 与 `backup/` 为未跟踪的运行数据目录，不得在应用目录执行 `git clean -fdx`。
- `server/config/` 下静态配置随镜像发布，修改后须重新构建部署。
