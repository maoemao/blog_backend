# Eval 驱动开发实战教程：以「搜索 UI 设计稿」为例，手把手教你写 Eval、看指标与调优 RAG

> 💡 阅读提示：本文是 [《Agent Harness 实战》](./04-Agent-Harness实战：小模型RAG踩坑、防幻觉与白盒排障.md) 的续篇；文中专业名词均可点击跳转至 [《技术名词速查手册》](./00-技术名词速查手册.md)。

做 AI / [RAG](./00-技术名词速查手册.md#rag) 项目最容易掉进一个陷阱：**凭感觉调参**——今天改一句提示词觉得好像变好了，明天换个模型又觉得好像变差了，到底变好还是变坏，谁也说不清。

解决这个问题的唯一工程方法，就是 **Eval（自动化评测）驱动开发**。本文直接拿你项目里真实发生的「搜索 **UI设计稿**」作为完整案例，手把手讲清楚：
1. **怎么写 Eval**（怎么定标准答案、怎么算分）
2. **怎么跑 Eval**（怎么对比历史记录）
3. **怎么看懂 Eval 报告**（每个指标亮红灯说明哪里坏了）
4. **怎么根据 Eval 报告反推代码修改，形成闭环**

---

## 一、为什么一定要先写 Eval？

把 RAG 搜索想象成一场考试：
* **不写 Eval**：每次改代码就像闭着眼睛改作业，靠肉眼扫两眼判断“这次好像顺眼一点”，很容易**修了 A 题、弄坏了 B 题**。
* **写了 Eval**：给系统出好一张「固定试卷 + 标准答案 + 自动阅卷机」。以后你每次改切块策略、改向量模型、改提示词，跑一次命令，**30 秒就能拿到精确到小数点的分数和错题本**。

---

## 二、如何写 Eval？（核心分 2 步：定标准答案 + 写打分公式）

### 第 1 步：写出“分级标准答案”（`scripts/live-rag-eval-cases.json`）

不要只写一个冷冰冰的 `expected: ["xxx"]` 列表。真实搜索结果有「核心必中」「相关加分」「绝对噪声」之分，最实用的结构是 **三梯队标注法**：

```json
[
  {
    "id": "ui-design-draft",
    "query": "UI设计稿",
    "description": "查找用于制作、参考或导出 UI 界面设计稿与设计规范的核心仓库",
    "tier1": [
      "openpencil",
      "screenbench",
      "ai-design-skills",
      "open-artifact",
      "-app-design-style",
      "awesome-design-md"
    ],
    "tier2": [
      "stitch-skills",
      "ui_skills",
      "apple-design-skill",
      "material-design-3-ui-skill",
      "astryx"
    ],
    "noise": [
      "gstack",
      "papermorph",
      "ai-agent-skill-architectural-concept-design",
      "system-design-notes"
    ]
  }
]
```

**为什么这样设计？**
* **`tier1`（必答送分题）**：最直接解决用户问题的核心仓库，漏一个就明显扣分。
* **`tier2`（相关加分项）**：确实相关、选上来不扣精准率，但不强求全部挤进 Top 8。
* **`noise`（典型干扰项 / 错题本）**：**把你每次搜索踩过的坑都记进这里！** 比如「建筑 CAD 图纸」「综合研发工作流」「后端系统设计笔记」。只要它们以后再冒出来，Eval 会立刻报警扣分。

> 💡 **日常扩充技巧**：以后你每搜一个新词（比如「Mac 效率工具」「短视频工作流」「Agent 记忆」），只要发现结果不如意，就把这道题按 `tier1 / tier2 / noise` 追加进 `scripts/live-rag-eval-cases.json`，你的评测集就会越滚越强。

---

### 第 2 步：设计直观的打分公式（`scripts/eval-live-rag.mjs`）

为了让每次改动都能一眼看出涨分还是跌分，我们把多个指标合成一个 **0 ~ 100 综合分**：

```text
综合得分 (100 分) =
    Tier1 召回率 × 50 分        （核心仓库有没有找全？）
  + AI 精准率    × 30 分        （AI 选出的里面，真正相关的占比高不高？）
  + 零噪声分     × 20 分        （每混入 1 个 noise 扣 7 分，最低扣到 0）
```

同时，脚本在每次跑完后会自动做两件事：
1. 把本次的**时间、模型、向量覆盖率、耗时、各项指标与综合分**追加写入 `data/eval-history.jsonl`；
2. 自动对比**上一次同题得分**，直接打印涨跌幅（例如 `较上次 +28.4`）。

---

## 三、如何运行 Eval？

在项目根目录执行：

```bash
# 按当前页面配置（本地或云端）跑端到端评测
npm run eval:live

# 强制用本地 Ollama 模型评测
npm run eval:live -- --mode=local

# 强制用云端模型评测（横向对比 4B 本地模型 vs 云端大模型差距）
npm run eval:live -- --mode=cloud
```

如果你只想在 1 秒内测纯 SQLite 全文召回（不调大模型、不花 Token），可以跑离线版：

```bash
npm run eval
```

---

## 四、Eval 跑出了结果，应该怎么看？（逐行解读真实报告）

下面就是你刚刚在 100% 向量覆盖下，用 `qwen3.5:4b` + `bge-m3:latest` 跑出来的**第一份真实基准报告**：

```text
=== Live RAG Eval ===
模式: local | 模型: qwen3.5:4b | 向量: bge-m3:latest
数据: 129 仓库 / 5457 切片 | 向量覆盖: 5457/5457 (100.0%)

[ui-design-draft] 查询: "UI设计稿" | 耗时 69.9s | 引擎: rag
  综合得分     : 56.8 / 100
  Tier1 召回率 : 3/6 (50.0%)
    ✓ 命中     : ai-design-skills, open-artifact, -app-design-style
    ✗ 漏选     : openpencil, screenbench, awesome-design-md
  Tier2 命中   : apple-design-skill, material-design-3-ui-skill
  AI 精准率    : 62.5% (AI 选中 8 个: -app-design-style, diagram-design, design-playful-app-icons, apple-design-skill, material-design-3-ui-skill, open-artifact, ai-agent-skill-architectural-concept-design, ai-design-skills)
  噪声混入     : 1 个 (ai-agent-skill-architectural-concept-design)
  轨迹诊断     : 重排=done · 生成尝试=1 次
```

**拿到这份报告后，按顺序看 5 个关键信号：**

| 看什么 | 本次数值 | 怎么解读 |
| :--- | :--- | :--- |
| **1. 向量覆盖率** | `5457/5457 (100%)` | 先排除了“向量没建完”这个低级原因。 |
| **2. 轨迹诊断** | `重排=done · 生成尝试=1 次` | 说明 JSON 格式、护栏引用都没翻车，**流程是通的，问题出在“找得不够准”**。 |
| **3. Tier1 漏选名单** | 漏了 `openpencil`、`screenbench`、`awesome-design-md` | **最核心的线索**！接下来要查：它们是根本没进候选池（召回层问题），还是进了候选池却被模型踢了（重排层问题）？ |
| **4. 精准率 + AI 选中名单** | `62.5%`（8 个里只有 5 个相关） | 多出来的 3 个是 `diagram-design`（图解）、`design-playful-app-icons`（图标）、`architectural-concept-design`（建筑 CAD）。说明模型把“非 UI 领域的广义设计”混进来了。 |
| **5. 噪声混入** | `1 个`（建筑 CAD） | 对比之前 `gstack` 和 `papermorph` 已经消失，说明全量向量有效；但建筑 CAD 因为分类标着 `UI 设计与可视化` 漏网了。 |

---

## 五、怎么利用 Eval 结果一步步改进搜索？（标准 4 步诊断闭环）

RAG 检索不理想，**永远只可能坏在 4 个环节之一**。拿到 Eval 报告后，按下面这个顺序排查，绝不盲改：

```text
数据层（切片/向量/分类） → 召回层（Step 3 全文 + Step 4 向量） → 重排层（Step 6 Rerank） → 生成层（Step 7 问答）
```

### 第 1 步：先查「召回层」——漏选的仓库进候选池了吗？
拿到漏选名单 `openpencil`、`screenbench`、`awesome-design-md` 后，我们立刻查了第 4 步向量召回的 Top 40 切片，结果发现了**一个肉眼根本看不出来的隐藏 Bug**：

* **实测数据**：Top 40 向量切片，**一共只覆盖了 7 个仓库**！
* **原因**：没有限制单个仓库最多占几条切片。长文档仓库（如 `diagram-design`、`material-design-3-ui-skill`）一个仓库就占了 5~10 个名额，把同样 0.60+ 高分的 `ai-design-skills`（#75）、`-app-design-style`（#130）、`open-artifact`（#263）全部挤出了向量路！
* **对症改法**：第 4 步向量召回（及第 3 步全文召回）增加 **单仓库最多占 2 条切片** 的上限，让 Top 40 切片至少覆盖 **20+ 个不同仓库**。

### 第 2 步：再查「重排层」——进了候选池为什么还是被 4B 模型踢了？
我们发现 `openpencil`、`screenbench`、`awesome-design-md` 其实都在向量 Top 40 里，却依然被第 6 步淘汰了，反而是 `建筑 CAD`、`图标`、`图解` 占了 3 个坑位。
* **原因**：
  1. 重排提示词只说「最多选 8 个」，小模型习惯把 8 个坑位填满；
  2. 4B 模型容易被字面词“设计”带偏，分不清「建筑概念设计」「信息图解」和「UI 界面设计稿」的领域边界。
* **对症改法**：在第 6 步提示词里加入 **「宁缺毋滥，不要凑满 8 个」** 和 **「严格区分领域，找 UI/界面设计时必须淘汰建筑 CAD、纯图表、图标制作、后端系统设计」**。

### 第 3 步：再查「数据层」——是不是源数据标签错了？
* `ai-agent-skill-architectural-concept-design` 明明是建筑 CAD 工具，当初自动分类却被贴上了 `UI 设计与可视化`，导致它在筛选和重排里一直占便宜。
* **对症改法**：直接在界面点开该仓库「详情与备注」，修正它的分类标签。

### 第 4 步：改完立刻重跑 `npm run eval:live`，用分数说话！
* **记住铁律：每次只改 1~2 个点，改完立刻跑一次 `npm run eval:live`**。
* 盯着终端里的 `较上次 +X.X`：
  * 分数从 `56.8` 涨到 `85+`，且 `Tier1 召回` 升到 `5/6` 或 `6/6`、`噪声 = 0` → **保留改动，提交代码**；
  * 分数没涨甚至跌了 → **立刻回滚**，继续看漏选名单和白盒轨迹找下一个真凶。

---

## 六、一张速查表：以后看到什么 Eval 现象，就改哪里

| Eval 报告里的现象 | 大概率病根 | 优先改动方向 |
| :--- | :--- | :--- |
| **漏选仓库根本没进 RRF Top 24** | 召回层不足 | 检查向量覆盖率、单仓库切片上限、中文分词/同义词扩展 |
| **进了 RRF Top 24，但第 6 步没选上** | 重排层误杀 | 检查第 6 步 `inputCatalog` 摘要是否被截断、提示词是否明确区分领域 |
| **噪声多、精准率低** | 凑数倾向 / 源分类不准 | 提示词加「宁缺毋滥」、提高 `minSimilarity` 阈值、修正错误分类标签 |
| **重排=fallback 或 生成尝试=2** | 格式/护栏翻车 | 检查 JSON Schema 受限解码、解析自愈规则、错因回喂提示词 |
| **本地 4B 分数低，但 `--mode=cloud` 满分** | 模型智力上限 | 换更强本地模型（如 7B/8B/14B），或把更多判断前移到规则/代码层 |
