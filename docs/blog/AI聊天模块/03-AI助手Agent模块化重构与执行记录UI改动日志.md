# 个人全栈博客实战（八）：AI 助手 Agent 模块化重构与执行记录 UI 改动日志

> 更新日期：2026-12-01  
> 变更范围：后端 `app/agent/` 模块化重构、`app/routes/chat.py` 流式路由精简、前端双栏「执行记录」UI 改造及单元测试升级。

## 一、改动背景与目标

此前博客 AI 助手将提示词拼接、博客检索和 Gemini REST 流式请求全部耦合在 `app/routes/chat.py` 单文件中，存在三个局限：

1. **缺乏多轮决策状态机**：无法像标准 Agent 那样由模型自主决定何时查模块、何时搜文章、何时读正文，也缺少步数预算与发布校验门控。
2. **缺少跨轮持久化检索偏好**：用户无法记住“以后默认只看某个专栏模块”。
3. **侧边栏执行过程不够直观**：前端仅平铺原始 AG-UI 事件文本，难以像 `chat_agent_learning` 那样按步骤编号折叠查看每一步的输入/输出完整 JSON。

本次重构全面对齐 `chat_agent_learning` 的 **Memory + Graph + Tools + Harness** 架构，并将前端聊天抽屉升级为左右双栏「执行记录」面板。

---

## 二、核心改动清单

| 模块 / 文件 | 改动类型 | 核心变更说明 |
| :--- | :--- | :--- |
| `app/agent/types.py` | 新增 | 定义统一数据结构：`Preference`、`ToolCall`、`AssistantReply`、`TraceStep`、`TurnResult` |
| `app/agent/memory.py` | 新增 | 新增 SQLite `agent_preferences` 表与 `BlogMemory` 类（按 `user_id` 隔离，冲突原地覆盖） |
| `app/agent/prompt.py` | 新增 | 静态行为规范与动态 `defaultScope` 偏好分离组装，利于 Prompt Cache |
| `app/agent/tools.py` | 新增 | 注册 4 个博客工具（`list_modules`、`search_blog_articles`、`read_article`、`remember_preference`），带参数白名单安检与 `f1/f2...` 证据编号 |
| `app/agent/model.py` | 新增 | 实现 `GeminiModel` 原生 Function Calling 适配器（强制 IPv4，过滤 `thought` 片段，零第三方 SDK 依赖） |
| `app/agent/harness.py` | 新增 | 实现步数预算上限（`MAX_MODEL_STEPS = 5`）、工具批处理回填及 `publish_reply` 发布门控（自动汇总 `cited_articles`） |
| `app/agent/graph.py` | 新增 | 实现 `iter_turn` 流式状态机与 `run_turn` 同步封装，按 `memory → model → tools → publish → done/stop` 实时产出 `TraceStep` |
| `app/models/__init__.py` | 修改 | 导出 `AgentPreference` 模型，确保 Flask 启动时自动建表 |
| `app/routes/chat.py` | 重构 | 精简为 SSE 路由层：保留 `@jwt_required` 鉴权、每日 50 次限额与 `SSE_START / TTFT / SSE_END` 日志，实时推送 `TRACE_STEP`、`STATE_SNAPSHOT` 和分块回复 |
| `frontend/index.html` | 升级 | 聊天抽屉升级为双栏布局：左侧对话 + 底部「SQLite 中的偏好」状态栏；右侧「执行记录」面板按 `1 · memory`、`2 · model`、`3 · tools`、`4 · publish`、`5 · done` 折叠展示完整 JSON，支持多轮下拉切换与一键展开/折叠 |
| `tests/test_chat.py` & `tests/test_logs.py` | 更新 | 适配 `_create_model` 工厂注入假模型，新增 Agent 轨迹节点序列、工具调用引用及 SQLite 偏好持久化断言 |

---

## 三、Agent 执行链路与前端展示对照

重构后，一次带站内检索的提问会依次经历以下状态节点，并实时推送到前端右侧「执行记录」面板：

```text
1 · memory   读取默认检索偏好（SQLite agent_preferences）
2 · model    第 1 次模型决策（决定调用 search_blog_articles）
3 · tools    search_blog_articles（命中站内相关笔记，返回 f1 证据）
4 · model    第 2 次模型决策（结合证据生成最终回答）
5 · publish  回复通过校验（提取 cited_articles）
6 · done     返回给用户（同步更新 SQLite 记忆与模型调用次数）
```

点击任意步骤即可展开深色 JSON 面板查看当步完整请求、工具返回与上下文快照；勾选/取消顶部的「显示执行记录」可随时收起或展开右侧面板。

---

## 四、测试与部署验证

- **本地单元测试**：`tests/test_chat.py`、`tests/test_logs.py`、`tests/test_sync.py` 共 **12 passed**。
- **自动建表与兼容性**：`agent_preferences` 表通过 `db.create_all()` 在服务启动后自动创建，无需手动执行数据库迁移脚本；`/api/chat/quota` 在保留原字段基础上新增返回 `memory` 字段，向后兼容。
