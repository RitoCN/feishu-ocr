# 部署说明

本说明适用于 Windows、macOS 和 Linux 上运行实验室 OCR 工作台。Web 服务使用单个 Uvicorn worker，任务和上传文件保存到 `OCR_DATA_DIR` 指定的本地目录。

## 环境要求

- Python 3.11 或更新版本
- Node.js 20 或更新版本，包含 npm
- 可写的持久化数据目录

## 安装依赖

在 Windows 上，可运行项目根目录的 `首次使用-安装环境.bat` 创建 `.venv` 并安装 Python 后端依赖。该脚本不安装 Node.js，也不安装或构建前端。随后在项目根目录执行：

```powershell
npm ci --prefix web
npm run build --prefix web
```

在 macOS 或 Linux 上，从项目根目录运行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm ci --prefix web
npm run build --prefix web
```

## 配置

将 `.env.example` 复制为 `.env`，并填写飞书应用凭据、DashScope API Key、会话签名密钥和目标 Base 配置。Windows PowerShell 可运行：

```powershell
Copy-Item .env.example .env
```

macOS 或 Linux 可运行：

```bash
cp .env.example .env
```

需要配置的主要变量如下。其他运行选项及默认值见 `.env.example`。

```env
FEISHU_APP_ID=
FEISHU_APP_SECRET=
SESSION_SIGNING_SECRET=
DASHSCOPE_API_KEY=
PUBLIC_BASE_URL=http://127.0.0.1:8000
LARK_BASE_TOKEN=
LARK_TABLE_ID=
LARK_DEVELOPMENT_BASE_TOKEN=
LARK_DEVELOPMENT_TABLE_ID=
LARK_DEVELOPMENT_BASE_URL=
OCR_DATA_DIR=/srv/lab-ocr-data
```

为 `OCR_DATA_DIR` 设置一个服务进程可写的绝对路径，例如 Linux 上的 `/srv/lab-ocr-data` 或 Windows 上的 `D:/lab-ocr-data`。该目录保存 SQLite 数据库、OAuth 状态、任务记录和上传文件。备份或迁移时应在停止服务后整体复制此目录。

将 `PUBLIC_BASE_URL` 设为用户实际打开工作台时使用的地址。该地址必须与飞书 OAuth 回调配置一致，回调地址为 `{PUBLIC_BASE_URL}/api/auth/callback`。本地 localhost 可使用 HTTP，其他访问地址需要 HTTPS。

`SESSION_SIGNING_SECRET` 至少需要 32 个字符。可用 Python 生成随机值：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

不要将 `.env` 提交到 Git 或分享给他人。

## 启动和检查

在 Windows 上运行：

```powershell
.venv\Scripts\python.exe run.py web
```

在 macOS 或 Linux 上运行：

```bash
.venv/bin/python run.py web
```

打开 `PUBLIC_BASE_URL` 并完成飞书登录。健康检查地址为 `/api/health`，会显示 OCR、飞书应用和目标表配置状态。需要长期运行时，可用对应操作系统的服务管理工具启动同一命令。不要为同一个 `OCR_DATA_DIR` 同时启动多个 Web 进程。

## 升级和数据保留

升级前停止服务并备份 `OCR_DATA_DIR`。更新代码后重新安装 Python 依赖、运行 `npm ci --prefix web` 和 `npm run build --prefix web`，再启动服务。

上传文件默认保留 14 天，任务记录默认保留 90 天。可通过 `OCR_MAX_FILE_BYTES`、`OCR_MAX_FILES_PER_JOB` 和 `OCR_MAX_PDF_PAGES` 调整上传限制。

## 命令行维护

`sync-master` 和 `run` 需要额外安装并登录 `lark-cli`。这两个命令使用操作员账号权限，适合管理员本地维护，不是 Web 服务的启动依赖。
