# 个人全栈博客实战（七）：1 GB 小机上的轻量级后台日志系统（API + SSE 全生命周期可观测性）

> 个人 VPS 只有 1 GB 内存，上 ELK 或 Loki + Grafana 显然太重；但如果只靠 SSH 上服务器敲 `journalctl`，排查问题又很不直观——特别是引入 SSE 流式接口后，传统 HTTP 日志根本看不到流式响应的真实耗时和输出内容。本文记录如何用不到 200 行 Python + 一个前端抽屉，搭出一套零外部依赖的结构化后台日志系统。

## 一、传统 Flask 日志监控 SSE 的“盲区”

在改造之前，博客里已经有一个 `RequestMiddleware`，会在 Flask 的 `before_request` 和 `after_request` 里计算耗时并打印日志。它监控普通 REST API 没问题，但遇到 **SSE 流式接口（`/api/chat`）** 时立刻暴露出两个盲区：

1. **耗时失真**：Flask 返回 `Response(generate())` 的瞬间，`after_request` 就触发了——日志里显示 `POST /api/chat -> 200 (8.3ms)`，但实际上大模型可能思考了 1 秒、流式吐字跑了 4 秒，甚至中途被用户点「停止」或上游报 503 断开了，这些信息在传统请求日志里**一片空白**。
2. **排查门槛高**：日志散落在 `systemd` 里，每次想看一眼线上接口返回了什么、谁访问了什么路径，都要开终端 SSH 连 VPS。

---

## 二、轻量级设计方案：双通道结构化日志

核心设计原则：**不引入任何外部存储服务、不撑爆 20 GB 硬盘、不泄漏敏感令牌、发版不丢历史日志**。

```text
[普通 API 请求] (middleware.py)  ──┐
                                    ├─▶ log_event() ──▶ ① logs/app.jsonl (5MB × 3 自动轮转)
[SSE 流式生命周期] (chat.py)     ──┘                 └─▶ ② blog_api stdout (兼容 journalctl)
                                                               │
                                                               ▼
                                          GET /api/logs (@jwt_required 鉴权读取)
                                                               │
                                                               ▼
                                          [博客前端「📋 后台日志」抽屉（仅登录后可见）]
```

### 1. 日志格式选择：JSONL（每行一条 JSON）

相比纯文本日志，JSONL（JSON Lines）既方便用 `tail` / `grep` 在终端直接看，又能被后端 API 零成本反序列化，直接支持前端按类型、级别、关键词筛选。每条记录统一结构如下：

```json
{
  "ts": "2026-11-29 11:55:52",
  "level": "INFO",
  "category": "sse",
  "event": "SSE_END",
  "request_id": "81e9f26b",
  "message": "流式对话完成：总耗时 2180.5ms，TTFT 430.2ms，输出 326 字（14 chunks）",
  "meta": {
    "user": "tonyzou",
    "model": "gemini-3.1-flash-lite",
    "ttft_ms": 430.2,
    "total_ms": 2180.5,
    "chunks": 14,
    "chars": 326,
    "quota_remaining": 45,
    "response": "关于这篇博客的建议..."
  }
}
```

### 2. 自动轮转与部署保护

- **磁盘保护**：`app/utils/logger.py` 使用 Python 标准库 `RotatingFileHandler(maxBytes=5*1024*1024, backupCount=3)`，单个日志文件满 5 MB 自动切分，最多保留 3 份归档，硬盘占用硬封顶在 **20 MB 以内**。
- **发版不丢日志**：在 `.github/workflows/deploy.yml` 的 `rsync --delete` 中显式加上 `--exclude 'logs/'`，同时在 `.gitignore` 中忽略 `logs/`，确保代码发版不会把线上日志清掉。

---

## 三、两大核心埋点：API 响应体 & SSE 全生命周期

### 1. 普通 API 日志：真实 IP + 脱敏响应体（`app/utils/middleware.py`）

- **真实 IP 提取**：按优先级依次读取 `CF-Connecting-IP` → `X-Real-IP` → `X-Forwarded-For` → `request.remote_addr`，穿透 Cloudflare 和 Nginx 拿到真实访客 IP。
- **自动级别分级**：`2xx/3xx` 记 `INFO`，`4xx` 记 `WARNING`，`5xx` 记 `ERROR`。
- **记录给前端的 `response`（带脱敏与截断）**：
  - 跳过 `text/event-stream` 流式响应与图片等二进制响应（避免破坏流或塞进乱码）；
  - 递归扫描 JSON 响应，自动把 `access_token`、`refresh_token`、`token`、`password`、`api_key`、`secret` 替换为 **`***`**，避免登录日志明文落盘 JWT；
  - 超过 **2000 字符** 的大响应（如文章列表）自动截断并标注总字数。
- **避免自我刷屏**：跳过 `/api/logs` 自身的访问记录，否则在网页端开着「5 秒自动刷新」时，日志列表会被 `GET /api/logs` 刷满。

### 2. SSE 全生命周期埋点（`app/routes/chat.py`）

把埋点直接写进 `@stream_with_context` 生成器内部，用同一个 `request_id` 把外层 HTTP 请求和内部流式事件串联起来，完整记录 5 个关键节点：

| 事件名 | 级别 | 触发时机 | 关键可观测指标 |
| :--- | :--- | :--- | :--- |
| **`SSE_START`** | `INFO` | 流式连接刚建立 | 用户名、真实 IP、模型名、命中站内笔记数、问题预览 |
| **`SSE_FIRST_TOKEN`** | `INFO` | 收到模型吐出的第一个非空文本块 | **TTFT（Time To First Token，首字延迟毫秒数）**——AI 交互体验最核心的指标 |
| **`SSE_END`** | `INFO` | 流式回复正常结束 | 总耗时 `total_ms`、TTFT、chunk 数、总字数、剩余额度、完整回复 `response` |
| **`SSE_ABORTED`** | `WARNING` | `finally` 中检测到未完成且未报错 | 用户点击「停止」或浏览器中途断连时的已耗时与已吐出内容 |
| **`SSE_ERROR`** | `ERROR` | 调用 Gemini API 抛异常（如 503/网络错误） | 失败耗时与上游报错详情 |

---

## 四、后台日志查询接口与前端面板

### 1. 鉴权查询接口（`GET /api/logs`）

`app/routes/logs.py` 强制挂载 `@jwt_required`，未登录直接返回 `401`。倒序读取 `logs/app.jsonl`（最新日志排在最前），支持 4 个查询参数：
- `category`：`all` / `api` / `sse`
- `level`：`all` / `INFO` / `WARNING` / `ERROR`
- `q`：全文关键词搜索（可搜路径、IP、模型名、`request_id` 或报错内容）
- `limit`：返回条数（默认 100，上限 300）

### 2. 前端网页抽屉（`frontend/index.html`）

与 AI 助手保持一致的权限策略：**未登录完全隐藏**；管理员登录后顶部出现 **📋 后台日志** 按钮，点开抽屉支持：
- 一键切换 **全部 / API 请求 / SSE 连接 / 仅错误**；
- 输入关键词回车过滤；
- 勾选 **5 秒自动刷新**（关闭抽屉或退出登录时自动清理定时器，防止内存泄漏）；
- 点击每条日志下方的 **详情字段** 展开完整的 JSON 元数据与脱敏后的 `response`。

---

## 五、小结

整套日志系统没有引入任何新的第三方依赖，内存几乎零增量，却补齐了 AI 应用后端最关键的**可观测性（Observability）**——现在无论是接口报错、异常 IP 试探，还是大模型首字延迟（TTFT）抖动与实际回复内容，打开博客后台点一下就能一目了然。
