# Mac mini 部署说明

这份说明适用于在公司内网的 Mac mini 上运行 Web 工作台。服务使用单个 Uvicorn worker，数据保存到 `OCR_DATA_DIR` 指定的本地目录。

## 准备环境

```bash
cd /path/to/OCR
python3 --version
node --version
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm ci --prefix web
npm run build --prefix web
```

Python 需要 3.11 或更新版本，Node.js 需要 20 或更新版本。

## 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，至少填写以下变量：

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
OCR_DATA_DIR=/Users/Shared/lab-ocr-data
```

`PUBLIC_BASE_URL` 必须与同事实际打开工作台的地址一致。当前后端只允许 localhost 使用 HTTP，Mac mini 的局域网地址需要 HTTPS，或由后续部署改造放宽这一校验。飞书应用的 OAuth 回调地址填写为 `{PUBLIC_BASE_URL}/api/auth/callback`。

## 启动和检查

```bash
.venv/bin/python run.py web
```

浏览器打开 `PUBLIC_BASE_URL`，完成飞书登录后上传测试图片。健康检查地址为 `/api/health`，它会显示 OCR、飞书应用和目标表配置是否完整。

需要长期运行时，使用 macOS `launchd` 或其他进程管理工具执行同一条启动命令。不要为同一个 `OCR_DATA_DIR` 同时启动多个 Web 进程。

## 升级和备份

升级前停止服务并备份 `OCR_DATA_DIR`。升级代码后重新执行依赖安装和前端构建，再启动服务。数据目录包含 SQLite 数据库、OAuth 状态、任务记录和上传文件，恢复时应整体恢复目录。

上传文件默认保留 14 天，任务记录默认保留 90 天。可通过 `OCR_MAX_FILE_BYTES`、`OCR_MAX_FILES_PER_JOB` 和 `OCR_MAX_PDF_PAGES` 调整上传限制。

## CLI 维护命令

`sync-master` 和 `run` 需要额外安装并登录 `lark-cli`。这两个命令使用操作员账号权限，适合管理员本地维护，不是 Web worker 的启动依赖。
