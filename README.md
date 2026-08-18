# WorkTool Codex Bot

将 WorkTool 消息回调交给 Codex 处理的 FastAPI 服务。收到消息后立即回复
“收到🫡，正在处理。”，Codex 执行完成后再通过 WorkTool 发送最终结果。

这是一个面向单个用户或单个公司的自部署服务，不是 SaaS 多租户系统。

主要能力：

- 支持多个 WorkTool 机器人，数据按机器人 ID 隔离
- 群聊按 `groupRemark`（没有备注时按 `groupName`）保持 Codex 上下文
- 单聊按 `receivedName` 保持上下文
- SQLite 持久化 Codex thread，服务重启后继续 `resume`
- 非流式回复，回调接口立即响应，任务在后台执行
- 支持 OpenAI-compatible Responses API

## 安全边界

一个部署实例代表一个信任域。多个 WorkTool 机器人可以共用同一实例，但它们
共享同一个宿主机、同一个 Docker 容器运行环境、同一个网络出口和同一套系统资源。
机器人 ID 只用于应用层的数据和会话区分，不提供操作系统级隔离。

默认 Docker 部署还会挂载：

- `/root/.ssh`：只读，用于让 Codex 使用宿主机 SSH 密钥连接远程服务器
- `/app`：项目源码目录，可写挂载，支持修改代码后重启生效
- `/root/.codex`：Docker named volume，保存 Codex thread 和运行状态

因此，同一实例内的机器人和群聊不应被视为互不信任的租户。获得 Codex 执行
能力的消息可以访问该实例允许访问的主机文件、网络、SSH 目标和共享工作目录。
这对“一个用户/一个公司独立部署一套服务”的场景是可控边界，但不适合把多个
互不信任的客户放进同一实例。需要客户级隔离时，应为每个客户单独部署 VM、
Docker Compose 项目、API 凭据和 SSH 密钥。

## Docker 快速部署

要求：Docker 20.10+，推荐安装 Docker Compose v2。

```bash
git clone YOUR_GITHUB_REPOSITORY_URL
cd wechat-codex
cp .env.example .env
```

编辑 `.env`，至少填写：

```dotenv
PUBLIC_BASE_URL=https://your-domain.example.com
OPENAI_API_KEY=your-api-key
OPENAI_BASE_URL=https://api.openai.com/v1
CODEX_MODEL=gpt-5
# 必须替换为随机长字符串
ADMIN_TOKEN=replace-with-a-long-random-token
```

可以用以下命令生成管理令牌：

```bash
openssl rand -hex 32
```

请将 `.env` 权限设为 `600`，不要把它提交到 Git：

```bash
chmod 600 .env
```

启动并检查状态：

```bash
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8000/health
```

管理控制台地址：`http://127.0.0.1:8000/admin`。输入 `.env` 中的
`ADMIN_TOKEN` 后可以查看机器人、工作目录、会话记录，并导入提示词和 Skill。
如果修改了 `HOST_PORT`，请将地址中的端口一起替换。

项目源码挂载在容器 `/app`，修改或拉取新代码后直接重启：

```bash
git pull
docker compose restart app
```

只有依赖或 `Dockerfile` 变化时才需要重新构建：

```bash
docker compose up -d --build
```

## 绑定机器人

公网服务启动后，为每个机器人执行一次：

```bash
docker compose exec app python manage_robot.py YOUR_ROBOT_ID
```

可以指定更直观的短工作目录名：

```bash
docker compose exec app python manage_robot.py YOUR_ROBOT_ID --workspace robot-a
```

未指定时会使用机器人 ID 前 8 位加 6 位哈希，例如 `wt1qqzsk-a1b2c3`，
既缩短路径又避免不同机器人前缀相同时发生目录冲突。

程序会注册并绑定以下专属地址：

```text
${PUBLIC_BASE_URL}/worktool/callback/YOUR_ROBOT_ID
```

多个机器人可以共用一个服务。出站发送、Codex thread、会话锁和 SQLite
记录都包含机器人 ID，应用层不会混用会话上下文；但它们仍共享本节“安全边界”
中列出的宿主机、容器、网络和 SSH 资源。服务不做消息去重，每次 WorkTool
回调都会完整处理一次。

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | 无 | WorkTool 可访问的公网地址，绑定机器人时必填 |
| `HOST_PORT` | `8000` | 映射到宿主机的端口 |
| `ADMIN_TOKEN` | 空 | 管理控制台 API 访问令牌，公网部署必须设置；为空会关闭管理 API 鉴权 |
| `OPENAI_API_KEY` | 无 | OpenAI-compatible API key |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Responses API 基础地址 |
| `CODEX_MODEL` | `gpt-5` | Codex 使用的模型 |
| `CODEX_REASONING_EFFORT` | `medium` | 推理强度 |
| `CODEX_SANDBOX` | `full-access` | Codex 执行权限；默认允许宿主机和网络访问（包括 SSH） |
| `CODEX_WORKSPACE_ROOT` | `/workspaces` | 每个机器人独立工作目录的根目录 |
| `CODEX_SESSION_DB` | `/data/codex_sessions.sqlite3` | 状态数据库路径 |
| `CODEX_BASE_INSTRUCTIONS` | 空 | 预设 Codex 上下文/基础指令 |
| `CODEX_INSTRUCTIONS_FILE` | 空 | 从挂载文件读取多行基础指令，优先于上面的变量 |
| `WORKTOOL_ROBOT_ID` | 空 | 仅供旧版无 robot ID 回调路径使用 |
| `PIP_INDEX_URL` | 官方 PyPI | Docker 构建使用的 Python 镜像源 |
| `LOG_LEVEL` | `INFO` | 日志级别 |

Docker 启动脚本会根据这些变量生成容器内的 `/root/.codex/auth.json` 和
`/root/.codex/config.toml`，不依赖宿主机的 Codex 配置目录。Codex 状态由
`codex_state` volume 持久化。SSH 密钥仍由 Compose 显式挂载 `/root/.ssh`；
如果不需要远程 SSH，可以删除该挂载。

`openai_compatible` 是程序内部的 Codex provider 名称，使用者无需配置。

工作目录按机器人 ID 自动创建：

```text
/workspaces/
  robot-a/  # robot-a 下的所有群聊共享文件
  robot-b/  # 与 robot-a 完全隔离
```

Codex thread 仍按“机器人 ID + 群聊”区分，因此同一机器人下的不同群聊共享
工作文件，但不会共享对话历史。

可以在具体机器人的目录放置 `instructions.md`，仅作为该机器人的预设上下文：

```text
/workspaces/WORKSPACE_NAME/instructions.md
```

也可以挂载一个所有机器人共用的全局规则文件：

```yaml
volumes:
  - ./instructions.md:/app/instructions.md:ro
environment:
  CODEX_INSTRUCTIONS_FILE: /app/instructions.md
```

修改模型或工作目录根路径后，新消息会使用新配置；已有 thread 会继续保留历史上下文。
如需完全开始新会话，删除对应机器人/会话的 SQLite 映射后再发送消息。

## 数据与日志

Compose 使用以下 named volumes：

| Volume | 内容 |
| --- | --- |
| `codex_data` | SQLite 数据库（由 `CODEX_SESSION_DB` 指定时使用） |
| `codex_workspaces` | 机器人工作目录和 Skill（由 `CODEX_WORKSPACE_ROOT` 指定时使用） |
| `codex_state` | Codex thread、rollout 和内部运行状态 |

删除容器不会删除这些数据；`docker compose down -v` 或删除 volume 会永久清除
对应数据。建议定期备份 SQLite、工作目录和 `codex_state`。

```bash
docker compose logs -f app
docker compose exec app python manage_robot.py --help
```

## 本地 Python 运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn app:app --host 0.0.0.0 --port 8000
```

本地运行时需要自行准备 `~/.codex/auth.json` 和 `~/.codex/config.toml`，或先
通过 Docker 入口脚本使用环境变量生成配置。

## 开发

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 上线检查

- 每个用户或公司使用独立 VM/主机和独立 Compose 项目，不把互不信任的客户混在一起
- 修改 `.env.example` 中的 `ADMIN_TOKEN` 占位值，并将 `.env` 设为 `600`
- 通过 HTTPS 反向代理暴露管理页面和 WorkTool 回调，限制来源 IP 或网络范围
- 只挂载确实需要的 SSH 密钥；不需要远程 SSH 时删除 `/root/.ssh` 挂载
- 不要挂载 Docker socket，不要把宿主机敏感目录随意加入 `/app` 或其他 volume
- 备份 `codex_data`、`codex_workspaces` 和 `codex_state`
- 了解 `CODEX_SANDBOX=full-access` 会允许 Codex 执行主机网络和 SSH 操作；如不需要，改为更严格的沙箱模式

消息内容会作为任务交给 Codex。该项目的安全模型是“单组织、受信任用户、自主管理
宿主机”，不是面向陌生用户的公共 SaaS 隔离模型。

## License

[MIT](LICENSE)
