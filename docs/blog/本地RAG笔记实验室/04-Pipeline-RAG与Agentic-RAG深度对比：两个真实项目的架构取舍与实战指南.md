# Pipeline RAG 与 Agentic RAG 深度对比：两个真实项目的架构取舍与实战指南

> 学完基础 RAG 之后，很多初学者打开不同的 AI 项目会发现一个奇怪的现象：为什么有的项目问一个问题只调用 **1 次**大模型，有的项目却要调用 **2~3 次**？为什么有的执行记录里写着 `ToolCall 0 次`，有的却显式出现了 `search_blog_articles` 工具调用？
>
> 本文基于我手上正在运行的两个真实项目——**本地+云端双引擎笔记实验室（`my_note`）**与**个人全栈博客 AI 助手（`blog_backend`）**——带你彻底搞懂 **Pipeline RAG（固定流水线）** 与 **Agentic RAG（智能体工具调用）** 的核心差异、优缺点和选型心法。

---

## 一、先看一眼真实执行记录：为什么长得完全不一样？

把两个项目针对相似问题的 **Execution Trace（执行记录）** 摆在一起，差异立刻一目了然：

### 1. `my_note`（Pipeline RAG）：固定 6 步流水线
```text
模型调用 2 次 (Embed 1 + LLM 1) · ToolCall 2 次 (检索工具 2 · LLM 自主 0)

1 · embed   Embedding 模型调用 (bge-m3)              → 输出 1024 维向量
2 · tool    工具调用 · 向量相似度检索 (vector_search)   → 扫描 65 切片 → 命中 15 条
3 · tool    工具调用 · FTS5 关键词检索 (fts5_search)    → 命中 2 篇笔记
4 · fusion  RRF 倒数排名融合 & 同文限流                 → Top 5 切片（同文放宽至 4）
5 · prompt  组装 RAG 上下文 Prompt                     → system + user (注入 5 块)
6 · model   LLM 生成回答 (qwen3.5:4b / gemini)         → 输入 1533 → 输出 435 tok
```

### 2. `blog_backend`（Agentic RAG）：大模型自主决策闭环
```text
模型调用 2 次 · ToolCall 1 次

1 · memory  读取默认检索偏好
2 · model   第 1 次模型决策        → 模型自己判断需要查博客，发起 Tool Call: search_blog_articles("鉴权接口")
3 · tools   search_blog_articles  → 内部执行 Hybrid RAG（向量 + 关键词 + RRF），返回摘要和切片
4 · model   第 2 次模型决策        → 模型拿到检索结果，确认足够回答，组织最终答案
5 · publish 回复通过校验           → Harness 护栏校验站内 #article/<id> 链接是否真实存在
```

---

## 二、用流程图彻底看懂两种范式的本质差异

### Pipeline RAG（固定流水线）

```mermaid
flowchart LR
    U["用户提问"] --> E["Embedding 转向量"]
    E --> R["代码固定执行\n向量检索 + FTS5 + RRF"]
    R --> P["强制把 Top-K 切片\n拼进 Prompt"]
    P --> L["LLM 调用 (仅 1 次)\n生成回答"]
    L --> O["返回用户"]
```

- **控制权在「后端代码」手里**：不管用户问什么（哪怕只发一句“你好”），后端代码都严格按 `检索 → 拼 Prompt → 调 LLM` 的固定轨道跑一遍。
- **LLM 只负责最后一棒（写答案）**：全程只有 **1 次 LLM 调用**，**0 次 LLM 自主 Tool Call**。

### Agentic RAG（ReAct 智能体闭环）

```mermaid
flowchart LR
    U["用户提问"] --> M["读取长期记忆"]
    M --> L1["LLM 决策 #1\n要不要查库？搜什么词？"]
    L1 -- "闲聊/无需查库" --> PUB["Output Guardrail\n护栏校验"]
    L1 -- "发起 Tool Call" --> T["执行工具\nsearch_blog_articles / read_article"]
    T --> L2["LLM 决策 #2\n信息够了吗？"]
    L2 -- "不够，换词重搜或读全文" --> T
    L2 -- "够了，生成回答" --> PUB
    PUB --> O["返回用户"]
```

- **控制权在「大模型」手里**：后端只把「搜索博客」「读全文」「记偏好」注册成工具（Function Calling），由大模型自己决定**要不要查、查什么词、查完不够要不要继续追查**。
- **LLM 既是大脑又是笔杆子**：至少 **2 次 LLM 调用**（第 1 次决策调工具 + 第 2 次读结果写答案），复杂问题可能循环 3~4 次。

---

## 三、全方位硬核对比：谁更适合什么场景？

很多人看完会问：“那是不是说明 `blog_backend`（Agentic RAG）比 `my_note`（Pipeline RAG）做得更好？”

**在「AI 智能上限」上确实更进阶，但在真实工程里，两者是「不同算力与场景下的最优解」**，绝不是简单的谁淘汰谁：

| 对比维度 | Pipeline RAG (`my_note`) | Agentic RAG (`blog_backend`) |
| :--- | :--- | :--- |
| **LLM 调用次数** | 固定 **1 次** | 动态 **1 ~ N 次**（查库至少 2 次） |
| **LLM 自主 Tool Call** | `0` 次（检索由代码写死触发） | `≥ 1` 次（由模型决定工具与参数） |
| **响应延迟 & Token 成本** | **极低、可预测**（省掉一轮模型往返） | 较高（多轮往返，每次都要带入历史上下文） |
| **对小模型的友好度** | **非常友好**（8G Mac 上跑 `qwen3.5:4b` 稳如老狗） | **要求高**（4B 小模型做多轮 Tool Calling 极易传错参数或死循环） |
| **处理复杂多步问题** | 弱（一次召回定生死，搜偏了没法补救） | **强**（可换词重搜、可调 `read_article` 读整篇长文、聊闲天不浪费检索） |
| **检索过程可控性** | **极高**（每步透明、容易做 A/B 对比和白盒调优） | 中等（依赖模型自己改写查询词，有时会多走弯路） |
| **防幻觉护栏设计** | 依赖 Grounding Prompt + 低温 (`temperature=0.0`) | 可在闭环末尾加 **Harness 校验节点**（如校验 `#article/<id>` 是否真实存在、虚报偏好拦截并打回重写） |

---

## 四、两个项目各自踩过的坑与互补启发

把这两个项目放在一起对照，能发现非常有趣的互补关系：

### 1. 为什么 `my_note` 绝不该硬上 Agentic RAG？
- `my_note` 的核心定位是 **8G Mac 上的本地 4B 小模型实验台**；
- 本地 `qwen3.5:4b` 单次生成就要 **20~40 秒**，如果做成 Agentic RAG 跑 2~3 轮模型决策，一个简单问题就得等 **1~2 分钟**，而且 4B 模型经常把 JSON 工具参数吐错；
- 用 Pipeline RAG 把检索逻辑牢牢握在 Python 代码里（`bge-m3` 向量 + FTS5 + RRF + 切块合并 + 动态同文限流），反而能把 4B 小模型的能力压榨到极致。

### 2. `blog_backend` 从 `my_note` 身上学到了什么？
- 最初 `blog_backend` 把整个 Hybrid RAG 打包藏在 `3 · tools search_blog_articles` 里，展开只能看到一大坨原始 JSON，很难一眼判断「到底走了向量还是降级成了纯关键词？耗时花在哪一步？」；
- 借鉴 `my_note` 的白盒设计后，我们给 `blog_backend` 的 `tools` 节点补齐了**分阶段耗时与可视化诊断卡片**（绿/黄模式徽章、Embedding 模型名、向量/关键词各自命中数与耗时、降级告警条、命中文章列表），既保留了 Agentic RAG 的智能上限，又拥有了 Pipeline RAG 的排错透明度。

---

## 五、给 AI 初学者的架构选型速查表

下次你自己动手做 AI 知识库或助手项目，可以按这 4 条直接做决定：

1. **跑本地小模型（4B / 7B / 8B）或追求极致低延迟、低成本** → 选 **Pipeline RAG**。
2. **明确就是“文档问答框”（每次输入都必然查知识库）** → 选 **Pipeline RAG**，把精力花在**切块质量、中文 Embedding（如 [BAAI/bge-m3](https://huggingface.co/BAAI/bge-m3)）和混合检索融合**上，收益远大于强上 Agent。
3. **做多轮聊天助手（既会闲聊、又要查资料、还要读全文/记偏好/调外部 API）**，且后端有稳定的云端强模型（如 [Google Gemini API](https://ai.google.dev/gemini-api/docs) 的 `gemini-3.5-flash-lite` / `gemini-3.8-flash`） → 选 **Agentic RAG**，务必配上步数上限（`MAX_MODEL_STEPS`）和输出护栏（Output Guardrail）。
4. **无论选哪一种，都一定要做两件事**：
   - 把执行过程做成**白盒 Trace**（看清模型调用次数、ToolCall 次数、检索是否降级、每步耗时）；
   - 把问答与工具调用日志**落盘成 JSONL**，用真实数据而不是直觉去调优。
