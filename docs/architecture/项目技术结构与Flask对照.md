# 项目技术结构与 Flask 对照

这份说明按项目当前代码解释它的前后端组成、FastAPI 的职责，以及一次 OCR 上传任务从浏览器到飞书的流转。可以把它当作从 CS50 Flask 入门到阅读这个项目的路线图。

## 先看整体

项目包含三类代码：

| 部分 | 目录或文件 | 主要职责 |
| --- | --- | --- |
| 命令行 | `run.py`、`ocr_lab/cli.py` | 启动 Web 服务，提供同步、识别和离线测试命令 |
| Python 后端 | `ocr_lab/webapp/` | 提供 HTTP API、登录认证、任务排队、OCR 处理、SQLite 存储和飞书读写 |
| 浏览器前端 | `web/src/` | 展示页面、读取飞书当前多维表格、选择并上传文件、查询进度和结果 |

前端使用 React 和 TypeScript；Vite 用来开发和构建前端。后端使用 FastAPI，Uvicorn 是实际监听 HTTP 端口、运行 FastAPI 应用的 ASGI 服务器。OCR 处理代码还会调用 OCR 模型 API，并访问飞书多维表格。

```mermaid
flowchart LR
    U[用户浏览器 / 飞书多维表格扩展] -->|HTTP、JSON、文件上传| A[FastAPI API]
    A --> D[(SQLite 任务数据库)]
    A --> F[(本地上传文件)]
    A --> W[后台任务 worker]
    W --> O[OCR 模型 API]
    W --> L[飞书多维表格 API]
    A -->|构建后提供 web/dist| U
```

## 目录地图

### 后端 `ocr_lab/webapp/`

- `app.py`：FastAPI 应用工厂、HTTP 路由、文件接收、静态前端托管，以及后台 worker 的启动和停止。
- `auth.py`：飞书 OAuth 登录流程、会话 token 签发和验证，以及认证依赖。
- `config.py`：读取 `.env` 和环境变量，形成 `Settings` 配置对象，确定数据目录和运行前置条件。
- `jobs.py`：在 SQLite 中创建任务、领取队列任务、更新进度、保存结果和清理旧数据。
- `database.py`：SQLite 连接和表结构初始化。核心表包括任务、任务文件、核对结果和 OAuth 状态。
- `processor.py`：串起 OCR、PDF 页面处理、结果匹配、人工复核分类和飞书回写。
- `matching.py`：把 OCR 识别行与飞书已有记录匹配，判断结果是否可回写。
- `feishu.py`：封装飞书 OAuth 和多维表格 API 请求。

### 前端 `web/`

- `src/main.tsx`：浏览器入口，挂载 React 应用。
- `src/App.tsx`：共享的飞书登录、模块导航和批次轮询。
- `src/ColonyWorkflow.tsx` 和 `src/DevelopmentWorkflow.tsx`：各模块的文件选择、批次界面和核对结果。
- `src/api.ts`：封装浏览器到后端的 `fetch` 请求。
- `src/types.ts`：定义任务、结果和健康检查数据的 TypeScript 类型。
- `src/style.css`：页面样式。
- `vite.config.ts`：配置 React 插件和开发时的 `/api` 代理。目标表格在后端配置。
- `package.json`：前端依赖和开发、构建命令。

### 根目录常用文件

- `run.py`：把命令行参数交给 `ocr_lab/cli.py`。
- `requirements.txt`：Python 依赖，例如 FastAPI、Uvicorn、SQLite 以外的 OCR/PDF 支持库。
- `.env`：本机运行配置和凭据，不应提交到 Git 或分享内容。
- `.data/`：本地 Web 任务数据库和上传文件。

## 用 Flask 的概念理解 FastAPI

Flask 中可能会这样写一个 JSON 路由：

```python
@app.route("/api/hello")
def hello():
    return jsonify({"message": "hello"})
```

FastAPI 写法非常相似：

```python
@app.get("/api/health")
def health():
    return {"ok": True}
```

`@app.get(...)` 表示响应 GET 请求。`@app.post(...)` 表示处理 POST 请求。FastAPI 会把字典自动转换成 JSON，并根据参数的类型和声明验证请求数据、生成接口文档。

几个常见概念可以这样对应：

| Flask / Web 概念 | 本项目中的 FastAPI 用法 |
| --- | --- |
| 路由函数 | `app.py` 中带 `@app.get` 或 `@app.post` 的函数 |
| Blueprint | `auth.py` 用 `APIRouter` 集中组织认证路由，再由主应用 `include_router` 注册 |
| 请求参数校验 | 类型注解、`File(...)`、`Query(...)` 等声明 |
| `request.files` | `UploadFile` 和 `File(...)`，用于接收上传文件 |
| `before_request` / 手动认证 | `Depends(auth)`，由依赖函数解析 `Authorization` 请求头并返回当前用户 |
| 应用启动/关闭钩子 | `create_app()` 里的 `lifespan`，负责初始化 SQLite 和启动/停止 worker |
| Flask 开发服务器 | Uvicorn；它负责运行 ASGI 应用，不是 FastAPI 本身 |

FastAPI 不要求所有路由都是异步函数。普通 `def` 也可以处理请求；需要异步 I/O 时可以用 `async def` 和 `await`。本项目的文件上传路由是异步的，耗时 OCR 工作则放到后台 worker，并用线程执行同步处理函数。

FastAPI 服务启动后，可以打开 `http://127.0.0.1:8000/docs` 查看自动生成的 Swagger API 文档。

## 一次上传任务是怎样运行的

```mermaid
sequenceDiagram
    participant UI as React 前端
    participant API as FastAPI
    participant DB as SQLite 与文件目录
    participant Worker as 后台 worker
    participant OCR as OCR 模型 API
    participant Feishu as 飞书多维表格

    UI->>API: 登录后 POST /api/jobs 上传文件
    API->>DB: 校验并保存文件、创建 queued 任务
    API-->>UI: 返回 202 Accepted 和 job_id
    Worker->>DB: 领取任务并更新进度
    Worker->>OCR: 识别图片或 PDF 页面
    Worker->>Feishu: 读取表格、匹配记录、回写合格结果
    Worker->>DB: 保存核对明细和任务最终状态
    loop 每 2 秒
        UI->>API: GET /api/jobs/{job_id}
        API-->>UI: 返回排队状态或处理进度
    end
    UI->>API: GET /api/jobs/{job_id}/results
    API-->>UI: 返回核对明细
```

这套流程有一个重要特点：上传请求不会一直等待 OCR 和飞书回写完成。`POST /api/jobs` 接收并保存文件、登记任务后就返回 HTTP `202 Accepted`。后台 worker 再异步处理队列中的任务，因此页面能及时拿到任务 ID 并显示进度。

在 Flask 入门示例里，常见做法是在路由请求里同步完成全部工作，再返回结果。这里把耗时流程拆成“提交任务”和“查询任务状态”两个阶段。当前 worker 是 FastAPI 进程启动时创建的后台循环，任务状态存 SQLite；项目没有引入 Celery 这类独立任务服务。

## API 路由速览

| 方法和路径 | 用途 |
| --- | --- |
| `GET /api/health` | 检查服务状态、必需配置和队列信息 |
| `GET /api/auth/login` | 取得飞书 OAuth 登录地址 |
| `GET /api/auth/callback` | 接收飞书授权回调并建立本地会话 |
| `GET /api/auth/me` | 查询当前登录用户，需要会话 token |
| `POST /api/jobs` | 上传 JPG、PNG 或 PDF，创建任务，需要登录 |
| `GET /api/jobs` | 查询当前用户最近的任务，需要登录 |
| `GET /api/jobs/{job_id}` | 查询一个任务的状态，需要登录且必须属于当前用户 |
| `GET /api/jobs/{job_id}/results` | 分页读取 OCR 核对结果，需要登录且必须属于当前用户 |

`api.ts` 中的 `request()` 会在有 token 时自动附加 `Authorization: Bearer ...`。上传函数则用 `FormData` 传文件。后端通过 `Depends(auth)` 检查这个 token，并按用户身份限制任务历史和结果访问。

## 登录时的两种身份

1. 操作人员在浏览器中通过飞书 OAuth 登录。后端验证授权回调，取得用户的 `open_id`，再用本地会话密钥签发带签名的短期 token。前端把 token 放在 `sessionStorage`，请求 API 时带给后端。
2. 后端用 `.env` 里的飞书应用凭据向多维表格 API 读取记录和回写结果。

第一种身份回答“当前是谁在操作”，第二种身份回答“后端应用以什么权限访问飞书数据”。它们用途不同。

## 前端如何找到后端

开发时，Vite 前端开发服务器通常运行在一个单独端口。`vite.config.ts` 把发往 `/api` 的请求代理到 `http://127.0.0.1:8000`，因此浏览器代码只使用同源路径，例如 `/api/health`。

构建时，`npm run build` 先用 TypeScript 检查并构建，再由 Vite 生成 `web/dist/`。如果这个目录存在，FastAPI 会提供生成的网页和资源。这样开发阶段前后端分开运行，构建后可以由 FastAPI 同时提供 API 和前端页面。

## 从哪里开始读代码

建议按下面顺序阅读：

1. `run.py` 和 `ocr_lab/cli.py`：了解命令如何进入程序、`web` 命令如何启动 Uvicorn。
2. `ocr_lab/webapp/app.py`：先看 `create_app()`、路由和 `lifespan`。
3. `web/src/api.ts`：看浏览器请求的数据和 URL。
4. `web/src/App.tsx`：看页面如何提交任务、轮询状态和展示结果。
5. `ocr_lab/webapp/jobs.py` 和 `database.py`：看任务如何排队和持久化。
6. `ocr_lab/webapp/processor.py`：最后看 OCR、匹配、复核和飞书回写的业务流程。

可以从这些小问题练习理解代码：

- 上传接口返回的 `job_id` 是在哪里创建和保存的？
- 页面用哪个 API 定时刷新任务状态？
- worker 怎样把 `queued` 任务改为 `processing`？
- OCR 结果在哪一步和飞书记录匹配？
- 为什么异常结果不会像正常结果一样直接回写？

## 本机常用命令

启动 FastAPI 后端：

```powershell
python run.py web
```

浏览器打开：

```text
http://127.0.0.1:8000/docs
```

前端开发服务器（需先在 `web/` 安装 npm 依赖）：

```powershell
npm --prefix web run dev
```

构建前端：

```powershell
npm --prefix web run build
```

Python 依赖清单在 `requirements.txt`，前端依赖和脚本在 `web/package.json`。实际运行还需要按项目说明配置 `.env` 中的飞书和 OCR 服务参数。
