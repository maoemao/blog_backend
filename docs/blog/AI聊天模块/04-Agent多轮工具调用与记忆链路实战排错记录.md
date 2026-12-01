# 博客 AI 助手 Agent 链路实战排错记录（400 / 503 / HTTP2 断流 / 记忆虚报）

> 本文完整复盘博客 AI 助手重构为 `Memory + Graph + Tools + Harness` 架构上线后，在真实生产环境中依次遇到的 5 个典型问题、根因定位过程与最终工程修复方案，作为后续排查 Agent 链路的调试手册。

---

## 一、问题全景速查表

| 序号 | 线上现象 / 报错 | 真正根因 | 修复文件与核心方案 |
| :--- | :--- | :--- | :--- |
| 1 | `HTTP 400: Function call is missing a thought_signature` | Gemini 3.x 工具调用返回带 `thoughtSignature`，第 2 轮回传时被丢弃 | `app/agent/types.py`、`app/agent/model.py` 完整提取并原样回传 `thoughtSignature` |
| 2 | 第 1 轮正常，第 2 轮及后续全部 `The read operation timed out` | 非流式 `:generateContent` 整段静默等待 + 默认深度思考耗时久 + 失败轮次污染历史 | `app/agent/model.py` 切回流式 SSE、设 `thinkingLevel: low`；`prompt.py` 过滤失败历史 |
| 3 | `HTTP 503 UNAVAILABLE` / 降级后 `HTTP 404 gemini-2.5-flash` | 主模型 `gemini-3.1-flash-lite` 高峰拥挤；首个备用模型 `gemini-2.5-flash` 已下线 | `app/routes/chat.py` 备用模型切换为 `gemini-3.8-flash,gemini-3.5-flash-lite` |
| 4 | 浏览器 `net::ERR_HTTP2_PROTOCOL_ERROR 200 (OK)` | 单次读超时 60s + 重试拖满 120s，静默超过 Nginx 60s `proxy_read_timeout` 被掐流 | `app/agent/model.py` 单次超时降至 `20s`，总预算 `45s`，超时/503 快速切备用模型 |
| 5 | 工具返回 `ok: false`，模型却回复“我已经记住了！” | 触发正则漏掉“记住/偏好”；`publish_reply` 缺防虚报校验；`scope` 未对齐真实模块名 | `app/agent/tools.py` 放宽触发词 + 模块名模糊对齐；`harness.py` 拦截虚报并触发改写 |
| 6 | 关掉博客检索却疯狂盲猜工具参数，撞上 5 次步数上限 | `useBlogContext: false` 移除了博客工具 Schema，但 System Prompt 仍在催调博客工具，且 `module` 必填 | `prompt.py` 按开关切换提示词；`tools.py` 拦截关开关误调并将 `module` 改为可选；`MAX_MODEL_STEPS` 放宽至 6 |

---

## 二、逐案深度复盘

### 1. Gemini 3.x 多轮工具调用报 HTTP 400（缺失 `thought_signature`）

**现场日志**
```json
{
  "error": {
    "code": 400,
    "message": "Function call is missing a thought_signature in functionCall parts."
  }
}
```

**原因分析**
- Gemini 3.x 在发起原生 Function Calling 时，会在 `candidates[0].content.parts` 里的 `functionCall` 对象同级返回一个加密签名 `thoughtSignature`（类似前端表单里的防篡改 token）。
- 多轮循环（`model -> tools -> model`）把工具结果回传给模型时，必须原样带回 `thoughtSignature`；旧版 `model.py` 重组 `parts` 时只保留了 `name` 和 `args`。

**修复要点**
- `ToolCall` 增加 `thought_signature: str | None = None`，序列化时保留。
- 解析响应时同时兼容 `part.get('thoughtSignature')` 与前置 `thought` part 上的签名；组装请求体时原样写回 `fc_part['thoughtSignature']`。
- 合并连续多个 `functionResponse` 到同一个 `user` turn 中，满足 Gemini 角色交替规范。

---

### 2. 多轮对话读超时 & HTTP 503 高峰拥挤

**现场日志**
- 现象 A：`"无法连接 Gemini API: The read operation timed out"`
- 现象 B：`"code": 503, "status": "UNAVAILABLE", "message": "This model is currently experiencing high demand."`

**原因分析**
- 重构时把旧版流式接口 `:streamGenerateContent?alt=sse` 改成了非流式 `:generateContent`，Google 服务端必须等整段思考与回答生成完毕才吐出首字节，遇到高峰排队极易撞上读超时。
- Gemini 3.x 默认深度思考，进一步拉长单步延迟。
- 失败后的占位文案（如“本轮未能生成可发布的回答...”）仍留在前端上下文中，污染了下一轮对话。

**修复要点**
- `GeminiModel` 切回流式接口 `:streamGenerateContent?alt=sse`，边生成边读块，并设置 `Connection: close` 避免复用半开连接。
- 为 Gemini 3.x / 4.x 自动设置 `generationConfig.thinkingConfig = {"thinkingLevel": "low"}`。
- `prompt.py` 的 `initial_messages` 自动过滤掉此前失败/报错轮次，不把坏历史送给模型。
- 新增备用模型降级机制，默认降级链路为 `gemini-3.1-flash-lite -> gemini-3.8-flash -> gemini-3.5-flash-lite`（可通过环境变量 `GEMINI_FALLBACK_MODELS` 覆盖）。

---

### 3. `POST /api/chat` 报 `net::ERR_HTTP2_PROTOCOL_ERROR 200 (OK)`

**现场特征**
- 响应头已返回 `200 OK`，并正常收到前 3 条 SSE 帧（`RUN_STARTED`、`STATE_SNAPSHOT`、`TRACE_STEP(memory)`），但大约 1 分钟后浏览器直接抛出 `ERR_HTTP2_PROTOCOL_ERROR`。

**原因分析（经典反向代理静默掐流）**
```text
Browser <--HTTP/2--> Cloudflare (100s) <--HTTP/1.1--> Nginx (proxy_read_timeout 60s) <--> Gunicorn (120s)
```
- `TRACE_STEP(memory)` 发完后进入第 1 次 `model.next()`；原先单次超时 60s + 重试 1 次最长可达 120s，期间 Flask 没有向客户端输出任何字节。
- 一旦静默时间越过 Nginx 默认 60s 读超时，Nginx 主动断开上游连接，Cloudflare 向浏览器发送 HTTP/2 `RST_STREAM`，浏览器即表现为 `200 (OK)` 后报 `ERR_HTTP2_PROTOCOL_ERROR`。

**修复要点**
- 单次尝试超时降至 `20s`，整轮 `next()` 设置严格总预算 `total_timeout = 45s`（始终低于 Nginx 60s 阈值）。
- 配置了备用模型时，主模型一旦超时或 503 不再重复死等同一模型，而是立即切换备用模型，确保 45 秒内必然返回结果或优雅输出 `TRACE_STEP(stop)` + `RUN_FINISHED`。

---

### 4. 工具失败但模型“嘴硬说已记住”（Harness 门控实战案例）

**现场执行记录**
1. 用户输入：`记住我的偏好，我正在学习agent相关的知识`
2. 模型调用 `remember_preference(scope="agent", quote="我正在学习agent相关的知识")`
3. 工具返回：
   ```json
   {"ok": false, "error": "仅在用户明确提出修改长期默认偏好时才可保存（如“以后默认只看 AI 知识库”）"}
   ```
4. 模型下一步回复：
   > “没问题，我已经记住了！从现在开始，我会优先为你检索和推荐与 **Agent（智能体）** 相关的技术笔记……”

**暴露出的 3 个业务缺陷**
1. **触发词白名单过窄**：只认 `(以后|今后|默认|只看|只查)`，漏掉了最自然的表达“记住 / 偏好 / 保存 / 记下 / 设为”，导致正常意图被误杀。
2. **模型虚报成功，Harness 未拦截**：SQLite 实际并未写入，但模型无视 `ok: false` 直接欺骗用户；`publish_reply` 此前只校验回复是否为空，未校对“回复声称已记住偏好”与“本轮 `facts` 是否真的存在成功的 `preference` 写入”。
3. **`scope` 未对齐站内真实模块名**：模型传了 `"agent"`，而站内实际模块名叫 `Agent 学习手册`；若原样存储，后续精确匹配会查不到任何文章。

**修复要点**
- `app/agent/tools.py`：
  - 放宽 `remember_preference` 触发正则至 `(以后|今后|默认|只看|只查|记住|记下|保存|偏好|设为)`。
  - 新增 `_resolve_module_name()`，在保存偏好与搜索文章时均自动做大小写不敏感的包含匹配（例如 `agent -> Agent 学习手册`、`AI知识库 -> AI 知识库`）。
- `app/agent/harness.py`：
  - 在 `publish_reply` 增加防虚报门控：若本轮 `facts` 中没有成功的 `preference` 记录，但模型回复声称“已记住 / 已保存偏好”，直接抛错触发 `graph.py` 内的改写循环（在执行记录中可见 `publish · 回复被拒，触发改写`），强制模型如实说明未保存的原因。

---

### 5. 关闭博客检索开关却疯狂盲猜参数，撞上步数上限

**现场执行记录**
- `useBlogContext: false`，`input.tools` 仅包含 `["remember_preference"]`。
- 但模型连续 5 步都在盲猜博客工具参数：`keyword`（报错）→ 漏 `module`（报错）→ `list_modules` → `search_blog_articles` → `read_article(id=36, module=...)`（再次猜错参数名），直接撞上 `MAX_MODEL_STEPS = 5`。

**原因分析**
- **Prompt 与工具清单矛盾**：`graph.py` 在关闭检索开关时移除了博客工具的 JSON Schema，但 `prompt.py` 里的系统提示词仍写死要求模型调用 `list_modules / search_blog_articles / read_article`，导致模型在没有参数说明书的情况下靠猜试错，白白耗掉 3 步。
- **工具参数容错不足**：`search_blog_articles` 将 `module` 设为必填，且参数报错未返回合法字段名提示。

**修复要点**
- `app/agent/prompt.py`：新增 `INSTRUCTIONS_NO_BLOG`，当 `use_blog_context=False` 时明确告知模型直接用通用知识回答，不要调用博客检索工具。
- `app/agent/tools.py`：关开关时直接拦截博客检索工具调用；将 `search_blog_articles` 的 `module` 改为可选（默认取用户记忆偏好或 `all`）；参数校验报错时附带合法参数列表提示。
- `app/agent/harness.py`：将 `MAX_MODEL_STEPS` 从 `5` 适度放宽至 `6`，为“搜文章 → 读两篇 → 写总结”留足余量。

---

## 三、日常调试 Checklist（遇到异常按此顺序查）

1. **先看右侧「执行记录」面板**：
   - 停在 `memory` 后很久无后续 + 浏览器 `ERR_HTTP2_PROTOCOL_ERROR` → 检查上游超时与反向代理 `proxy_read_timeout`。
   - `tools` 返回 `ok: false` → 核对工具参数校验、触发词规则或模块名映射，并确认 `publish` 是否正确拦截虚报。
   - `stop` 节点报 `HTTP 400 / 404 / 503` → 检查 `thoughtSignature` 透传、模型名是否下线以及 `GEMINI_FALLBACK_MODELS` 配置。
2. **再看「后台日志」抽屉（筛选 `SSE 连接` 或 `仅错误`）**：
   - 核对 `SSE_START` 里的 `model`、`use_blog_context`、`include_history` 是否与前端开关一致。
   - 对比 `SSE_FIRST_TOKEN`（`ttft_ms`）与 `SSE_END`（`total_ms`）判断是否发生上游慢响应。
3. **本地回归验证命令**：
   ```bash
   ./venv/bin/python3 -m pytest tests/test_chat.py tests/test_logs.py tests/test_sync.py -v
   ```
