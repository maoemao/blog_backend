# 从 SQLite 关键词检索到轻量 Hybrid RAG：博客 AI 助手搜索架构演进实战

> 本文完整记录个人博客 AI 助手（运行在 1 GB 内存 RackNerd VPS 上）从第一代 **SQLite `ILIKE` 关键词模糊检索**，演进到第二代 **零重型依赖的 SQLite 轻量 Hybrid RAG（向量语义检索 + 关键词精确匹配 + RRF 融合排序 + 站内直达链接）** 的全部思考、架构取舍、核心算法与源码精读路线。

---

## 一、为什么要升级搜索？先看第一代方案的真实瓶颈

博客 AI 助手最初的搜索实现非常轻巧：收到用户提问后，大模型调用 `search_blog_articles`，后端在 SQLite 里用 `ILIKE '%关键词%'` 匹配文章标题和正文，再按 `updated_at` 倒序取前几篇返回摘要；如果需要技术细节，大模型再调一次 `read_article(article_id)` 读取前 2000 字。

用前端工程师熟悉的类比，第一代方案就像**在数组里做 `filter(item => item.content.includes(keyword))`**：

- **优点很明显**：零内存开销、毫秒级响应、对 `harness` / `ERR_HTTP2` / `Nginx` 这类精确技术名词 100% 命中。
- **但在真实使用中很快暴露出 4 个硬伤**：
  1. **语义盲区（搜近义词失效）**：问“怎么防止大模型胡说八道”，如果文章里写的是“输出护栏（Output Guardrail）”和“幻觉拦截”，纯字面匹配直接颗粒无收。
  2. **计数失真**：最初 `limit(5)` 只查前 5 篇，问“仓库里一共有多少篇跟 harness 相关的文章”，模型只能数出 5 篇，无法给出全站准确篇数。
  3. **长文后半段盲区**：只能按整篇文章检索，再截取前 2000 字；如果核心结论写在文章第 4 节，大模型根本看不到。
  4. **缺少可点击跳转**：只返回纯文本标题，用户在侧边栏看完回答还得手动回首页翻找对应文章。

---

## 二、为什么不直接上 Milvus / Chroma，也不删掉关键词搜索？

很多 RAG 教程一上来就装向量数据库 + 本地 BGE 模型，但在 **1 GB 内存的小 VPS + 80~500 篇个人博客** 的真实场景下，这属于典型的过度设计，甚至会直接把服务器内存撑爆（OOM）。

我们做了两笔非常务实的架构取舍：

### 取舍 1：用「SQLite + Gemini Embedding API」代替独立向量数据库
算一笔账就清楚了：
- 80 篇博客按 Markdown 标题 + ~550 字切块，全站大约 **500~800 个切片（Chunk）**。
- 调用 [Google AI Studio Embeddings API](https://aistudio.google.com/docs/embeddings) 的 `gemini-embedding-001`（支持 100+ 语言与 Matryoshka 灵活降维），指定 `outputDimensionality: 768`，每个向量占 ~3 KB，800 个切片全部存在 SQLite 新表 `article_chunks` 里总体积才 **~2.5 MB**。
- 向量存入前先做 **L2 归一化**，查询时余弦相似度退化为纯点积 `sum(a * b)`，Python 扫描 800 个向量只需十几毫秒，**零新增第三方依赖、零常驻内存开销**。

### 取舍 2：做「Hybrid RAG 混合检索」，而不是“纯向量替换关键词”
这是工业界几乎所有成熟检索系统都在用的核心思路。对比一下就能看出为什么两者互补：

| 对比维度 | 纯关键词搜索（SQLite `ILIKE`） | 纯向量搜索（Embedding Top-K） | **Hybrid RAG（双路融合）** |
| :--- | :--- | :--- | :--- |
| 模糊提问 / 近义词理解 | 弱（字面不重合就漏召回） | **强**（语义相近即召回） | **强** |
| 报错码 / 专有名词精确匹配 | **强**（100% 精准） | 弱（容易被语义相近文章干扰） | **强** |
| “一共有多少篇”精确统计 | **强**（`COUNT(*)` 精确计数） | 弱（只返回 Top-K，不知道总数） | **强**（保留 `total_matched`） |
| 长文细节定位 | 粗（只能截前 2000 字） | **细**（直接召回具体小节 Chunk） | **细**（直接返回高分 `chunks`） |
| 上游 Embedding API 抖动时 | 无影响 | 直接不可用 | **自动降级为 `keyword_fallback`** |

---

## 三、Hybrid RAG 整体架构与数据流

整套搜索系统分为 **离线建索引（Indexing）** 和 **在线混合检索（Retrieval）** 两条链路：

```text
【离线建索引链路】
Markdown 文章 ──▶ chunk_markdown (按 #/##/### 标题分节 + 550字滑窗 + 80字 overlap)
                      │
                      ▼
              SHA-256 content_hash 对比（未变则跳过，实现增量更新）
                      │
                      ▼
       Gemini batchEmbedContents (768维, taskType=RETRIEVAL_DOCUMENT)
                      │
                      ▼
           L2 归一化后写入 SQLite `article_chunks` 表

【在线混合检索链路】
用户提问 ──▶ search_blog_articles(query, module, limit)
               ├──▶ 路 1（关键词路）：SQLite ILIKE 精确匹配 ──▶ 准确计数 total_matched + 关键词排名
               └──▶ 路 2（语义向量路）：query 转向量 (RETRIEVAL_QUERY) ──▶ 点积算余弦相似度 ──▶ Top-8 高分 Chunk
                                             │
                                             ▼
                     RRF 倒数排名融合：score = 1/(60+rank_kw) + 1/(60+rank_vec)
                                             │
                                             ▼
            返回 mode + total_matched + 高分正文 chunks + 去重文章列表（均带 #article/ID 链接）
```

---

## 四、5 个核心工程细节（精读代码时重点看这些）

### 1. Markdown 标题感知切块（`chunk_markdown`）
粗暴地每 500 字硬切一刀，经常会把一个小节的标题和正文切开，或者把代码块拦腰截断。我们的切块策略做了三层处理：
- 扫描时维护 `in_code_block` 状态，避免把代码块里的 `# 注释` 误识别为 Markdown 标题。
- 遇到 `#` / `##` / `###` 标题时切分逻辑小节，并记录当前 `heading`。
- 单个小节超过 `CHUNK_SIZE = 550` 字时，再按自然段落聚合，并在相邻切片之间保留 `CHUNK_OVERLAP = 80` 字重叠（overlap），防止关键句子落在切分边界上丢失上下文。
- 送去生成向量时，拼上 `标题：... \n 章节：... \n 内容：...`，让模型知道这段话属于哪篇文章的哪个小节。

### 2. 非对称检索的 `taskType` 与 L2 归一化
在 [Gemini Embeddings 官方规范](https://aistudio.google.com/docs/embeddings) 中，文档检索属于**非对称任务**（提问短、文档长）：
- 建索引时传 `taskType: "RETRIEVAL_DOCUMENT"`；
- 提问查询时传 `taskType: "RETRIEVAL_QUERY"`。
- 当 `outputDimensionality` 设为 `768`（小于 `gemini-embedding-001` 默认的 3072 维）时，官方明确要求手动做 **L2 归一化**（向量除以自身的欧几里得范数）。归一化还有一个巨大工程好处：两个单位向量的余弦相似度等于它们的点积，检索循环里省掉了每次重复算平方根的开销。

### 3. 基于 `content_hash` 的增量索引
全站文章可能每次只改了 1 篇，如果每次重建都把 80 篇全重新调一次 Embedding API，既慢又浪费额度。
我们在 `article_chunks` 表中为每条切片存了文章的 `content_hash = sha256(title + content)` 和 `embedding_model`：
- 点击「⚡ 构建向量索引」或文章更新时，先比对哈希和模型名；
- 一致就直接 `skipped`，只对新增或改过的文章批量调用 `batchEmbedContents`（每批 32 条）；
- 删除文章时同步调用 `delete_article_chunks(article_id)` 清理孤儿切片。

### 4. RRF（Reciprocal Rank Fusion）倒数排名融合
关键词检索没有统一的相似度分数（只有是否命中和更新时间），而向量检索给的是 `0~1` 的余弦相似度，两者的分数尺度不同，不能直接相加。
**RRF** 是一个极其优雅且无需调参的融合公式：

$$\text{RRF}(d) = \frac{1}{k + \text{rank}_{\text{keyword}}(d)} + \frac{1}{k + \text{rank}_{\text{vector}}(d)} \quad (k = 60)$$

- 一篇文章如果同时被关键词路和语义路排在前面，两项相加会获得最高总分；
- 常数 `k = 60` 用来平滑头部排名差异，防止单一路径的偶然第 1 名完全压制另一路。

### 5. 优雅降级与站内链接直达
- **优雅降级**：如果服务器还没点过「⚡ 构建向量索引」，或者 Embedding API 临时波动，`_exec_search_articles` 会自动捕获异常并回退到 `mode: "keyword_fallback"`，保证 AI 助手永远可用。
- **站内直达链接**：工具为每篇文章和每条切片生成 `#article/<id>` 锚点链接；前端 Markdown 渲染器识别后绑定 `openArticleFromChat(id)`，点击链接自动关闭 AI 助手抽屉、同步浏览器地址栏 `#article/<id>` 并平滑滚动到文章顶部。

---

## 五、源码精读路线图（推荐按此顺序阅读）

为了方便精读，下面 4 个核心文件都已补充了完整的中文块级和行内注释，建议按**数据 → 引擎 → 编排 → 入口**的顺序阅读：

1. **看数据结构**：`app/models/article_chunk.py`
   - 重点看 `article_chunks` 表字段、`UniqueConstraint`、以及 `get_vector()`。
2. **看 RAG 核心引擎**：`app/agent/rag.py`
   - 依次精读 `chunk_markdown` → `normalize_vector` / `cosine_similarity` → `embed_texts` → `index_article` → `vector_search_chunks`。
3. **看混合检索与 RRF 融合**：`app/agent/tools.py`
   - 重点精读 `_exec_search_articles` 中的三阶段逻辑（关键词路、向量路、RRF 融合与输出组装）。
4. **看接口、联调与测试**：
   - 路由入口：`app/routes/chat.py`（`/api/chat/rag/status`、`/api/chat/rag/reindex`）与 `app/routes/articles.py`（增删改联动）。
   - 前端交互：`frontend/index.html` 中的 `openArticleFromChat`、`updateChatRagStatus` 与 `chatRagReindexBtn`。
   - 自动化验证：`tests/test_rag.py`（看懂用 4 维假 Embedding 测语义近义词召回的测试技巧）。

---

## 六、线上验证与观测技巧

部署后，打开 AI 助手右侧的 **「执行记录」** 面板，展开 `tools · search_blog_articles`，就能把整个 RAG 链路当透明白盒来观察：
- 看 `mode` 字段：确认当前走的是 `"hybrid"` 还是 `"keyword_fallback"`。
- 看 `chunks` 数组：观察每一条召回切片的 `heading`（所属章节）、`score`（余弦相似度，通常 `> 0.65` 相关性很强）和 `snippet`（送给大模型的实际上下文）。
- 看 `articles[].matched_by`：直观看到某篇文章是被 `["keyword", "vector"]` 双路命中，还是仅被语义路 `["vector"]` 捞回来的。
