# 个人全栈博客实战（六）：AI 聊天模块前后端技术设计与 AG-UI + SSE 原理（重点剖析后端）

> 这篇文档重点拆解如何在一个轻量级 Flask + 原生 HTML 博客里，零外部重型依赖地实现一套具备 **JWT 鉴权、每日 50 次服务端硬限额、站内博客 RAG 检索、[AG-UI 协议](https://docs.ag-ui.com/introduction) 和 SSE 流式输出** 的 AI 聊天模块。

## 一、整体架构与数据流

先看一次完整对话请求在系统里的流转路径：

```text
[浏览器前端 index.html]
   │  1. POST /api/chat (携带 Authorization: Bearer <JWT>)
   ▼
[Nginx 反向代理]  (关闭 proxy_buffering & gzip，透传实时流)
   ▼
[Flask 后端 app/routes/chat.py]
   ├─ 2. @jwt_required 校验登录态（未登录直接 401）
   ├─ 3. 查询并扣减 SQLite chat_usages 表（超 50 次/天直接 429）
   ├─ 4. 检索 SQLite articles 表，抽取相关博客笔记（轻量 RAG）
   ├─ 5. 组装 System Prompt + 最近 12 轮历史对话
   ├─ 6. 强制 IPv4 调用 Gemini REST SSE 接口 (streamGenerateContent?alt=sse)
   └─ 7. 将上游增量文本封装为标准 AG-UI JSON 事件帧，通过 SSE 逐帧吐给前端
   ▼
[浏览器 ReadableStream]
   └─ 8. 按 \n\n 拆帧 → 解析 AG-UI 事件 → 实时渲染工具检索胶囊、Markdown 打字机与额度更新
```

---

## 二、后端核心设计原理（重点）

作为前端转全栈/AI 工程的实践，这次后端刻意**没有引入 LangChain 或重型 SDK**，而是用最直观的 Flask + SQLite + Python 标准库把关键机制全部手写透明化。

### 1. 安全第一道门：为什么不能只靠“前端隐藏入口”？

很多初学者做个人工具时，只在前端写 `if (loggedIn) showChatButton()`，以为普通访客看不到按钮就安全了。实际上只要接口地址 `/api/chat` 暴露，别人直接用 `curl` 就能绕过前端把 API 额度刷干。

后端的双保险设计：
- **接口强鉴权**：`GET /api/chat/quota` 和 `POST /api/chat` 全部挂上 `@jwt_required` 装饰器，未携带有效 `Authorization: Bearer <token>` 一律在进入业务逻辑前返回 `401 Unauthorized`。
- **关闭公开注册**：`config.py` 中默认 `ALLOW_REGISTER = False`，确保只有管理员账号能拿到合法 JWT。

### 2. 服务端每日 50 次硬限额（SQLite 持久化）

如果把计数器放在 Python 内存字典里，会有两个致命缺陷：一是 Gunicorn 重启后计数清零，二是 `-w 2` 两个 worker 进程之间内存不共享（每个 worker 各自算 50 次，实际变成 100 次）。

因此单独建了一张 `chat_usages` 表（`app/models/chat_usage.py`）：

```python
class ChatUsage(db.Model):
    __tablename__ = 'chat_usages'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'usage_date', name='uq_chat_usage_user_date'),
    )
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    usage_date = db.Column(db.String(10), nullable=False)  # 按东八区 YYYY-MM-DD
    count = db.Column(db.Integer, nullable=False, default=0)
```

关键工程细节：
- **按东八区自然日（`UTC+8`）切分**：避免用服务器默认 UTC 时间导致北京时间早上 8 点才重置额度。
- **扣减时机在调用上游之前**：校验 `usage.count >= 50` 立即返回 `429 Too Many Requests`；通过后立即 `count += 1` 并 `db.session.commit()`，防止并发请求穿透额度。

### 3. 轻量化站内博客 RAG 与 DB 会话生命周期管理

开启「结合本站博客检索」后，后端会从用户最新一条消息里用正则提取中英文关键词，对 `articles` 表的 `title` 和 `content` 做 `ILIKE` 模糊匹配（最多取 3 篇，每篇截取前 600 字；若未命中关键词，则附带最近 2 篇笔记作为上下文），最后拼进 Gemini 的 `systemInstruction`。

> **后端避坑点**：数据库查询 `_search_blog_articles()` **必须在进入 `generate()` 流式生成器之前完成**！如果把 ORM 查询放进长时间挂起的 SSE 生成器内部，会导致 SQLAlchemy 数据库连接在流式输出期间一直被占着不释放，极易引发 SQLite 锁表或连接池耗尽。

### 4. 零依赖流式调用 Gemini REST API（含强制 IPv4）

为了保持 1 GB VPS 极简部署，后端没有安装庞大的第三方 SDK，而是直接通过 Python 标准库 `http.client.HTTPSConnection` 请求 [Google Gemini REST SSE 接口](https://aistudio.google.com/docs/get-started)：

```text
POST https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse
Header: x-goog-api-key: <GEMINI_API_KEY>
```

两个实战打磨出来的关键处理：
1. **自定义 `_IPv4HTTPSConnection` 强制 `socket.AF_INET`**：绕开部分海外 VPS 上 IPv6 路由黑洞导致 Python 默认连接卡死 60 秒的问题。
2. **逐行解析 `resp.readline()` 并过滤 `thought` 字段**：每读到一行 `data: {...}` 立刻 `json.loads` 取出 `candidates[0].content.parts[].text` 并 `yield` 出去，同时跳过带有 `part.get('thought') == True` 的内部思考片段，确保只把最终回答流式推给用户。

### 5. 为什么引入 AG-UI 协议，而不是直接裸推纯文本 SSE？

传统的裸 SSE 往往只推 `data: {"text": "你好"}`，一旦你的聊天框想升级成 **Agent**（展示“正在检索站内文章 → 命中了哪几篇 → 更新剩余额度 → 开始流式回答 → 遇到错误优雅降级”），前后端就不得不各自发明一堆临时字段。

[AG-UI（Agent–User Interaction Protocol）](https://docs.ag-ui.com/introduction) 把 Agent 与前端之间的流式交互标准化成了**带类型的事件流**（[AG-UI Events 规范](https://docs.ag-ui.com/concepts/events)）。用前端的视角类比，它就像把服务端推送变成了标准的 **Redux Action Stream**：

| 阶段 | AG-UI 事件类型 | 后端推送的核心内容 | 前端收到后的动作 |
| :--- | :--- | :--- | :--- |
| **启动** | `RUN_STARTED` | `threadId`, `runId` | 记录会话 ID，标记运行开始 |
| **状态同步** | `STATE_SNAPSHOT` | `{ quota: { used, limit, remaining }, model }` | 立刻刷新顶部 `今日剩余 X/50` 徽章 |
| **工具调用** | `STEP_STARTED` / `TOOL_CALL_START` / `ARGS` / `END` / `RESULT` / `STEP_FINISHED` | 工具名 `search_blog_articles`、查询词、命中的文章标题列表 | 在消息上方展示「🔍 已检索站内笔记：命中 N 篇」胶囊 |
| **流式文本** | `TEXT_MESSAGE_START` / `TEXT_MESSAGE_CONTENT` / `TEXT_MESSAGE_END` | `messageId`, `delta`（每次吐出的增量文本） | 累加 `delta` 并实时调用 `renderMarkdown()` 渲染 |
| **结束/异常** | `RUN_FINISHED` / `RUN_ERROR` | 正常结束或具体报错信息 | 恢复发送按钮，或优雅展示错误提示 |

在 Flask 端，只需要用 `@stream_with_context` 包装生成器，返回 `Response(generate(), mimetype='text/event-stream; charset=utf-8')`，并在响应头加上 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`（**切记不要加 `Connection: keep-alive`**，否则会与 Cloudflare HTTP/2 协议冲突）。

---

## 三、前端核心设计原理（`frontend/index.html`）

### 1. 为什么不用浏览器原生的 `EventSource`？

浏览器自带的 `new EventSource('/api/chat')` 有两个硬伤：
1. **只支持 `GET` 请求**，不适合传包含多轮对话历史的大 JSON Body；
2. **不支持自定义 `Authorization` 请求头**，无法直接携带 JWT `Bearer <token>`。

因此前端采用现代标准方案：**`fetch(POST)` + `response.body.getReader()` + `TextDecoder`**。

### 2. 手写 SSE 拆帧缓冲区（防止粘包/半包）

网络传输的 `Uint8Array` 分片并不会严格按 `\n\n` 边界切分——一个 JSON 事件可能被拆成两次 `reader.read()` 送达。标准处理模式是维护一个字符串 `buffer`：

```javascript
const reader = res.body.getReader();
const decoder = new TextDecoder('utf-8');
let buffer = '';

while (true) {
  const { value, done } = await reader.read();
  if (done) break;
  buffer += decoder.decode(value, { stream: true });

  const blocks = buffer.split('\n\n');
  buffer = blocks.pop() || ''; // 最后一段可能是不完整的半包，留到下一次拼接

  for (const block of blocks) {
    const line = block.split('\n').find(l => l.startsWith('data:'));
    if (!line) continue;
    const evt = JSON.parse(line.slice(5).trim());
    // 按 evt.type 分发处理 AG-UI 事件...
  }
}
```

### 3. 中断生成与协议可观测性

- **一键停止生成**：发起请求前创建 `new AbortController()` 并传入 `fetch(..., { signal })`，点击「停止」时调用 `abort()`，浏览器立即断开流，后端生成器触发 `finally` 清理连接。
- **内置 AG-UI 事件流调试面板**：勾选「显示 AG-UI 事件流」后，每收到一帧事件都会实时追加到底部日志窗，非常适合边用边学习 AG-UI 协议帧格式。

---

## 四、单元测试策略（`tests/test_chat.py`）

后端接口最忌讳在单元测试里真的发请求去调外部 LLM（又慢又花钱还不稳定）。通过 `pytest` 的 `monkeypatch` 替换掉 `chat_routes.stream_gemini_sse`，即可在 1.5 秒内完整验证 4 个核心契约：

1. 未携带 JWT 请求 `/api/chat/quota` 与 `/api/chat` 均返回 `401`。
2. 额度查询接口返回 `limit=50`、`remaining=50`。
3. 注入一篇测试文章后调用 `/api/chat`，校验响应 MIME 为 `text/event-stream`、`X-Accel-Buffering: no`，校验站内文章已注入 System Prompt，校验 AG-UI 完整事件序列与额度扣减（`50 -> 49`）。
4. 构造已用 50 次的 `ChatUsage` 记录，验证第 51 次请求被服务端拦截并返回 `429`。
