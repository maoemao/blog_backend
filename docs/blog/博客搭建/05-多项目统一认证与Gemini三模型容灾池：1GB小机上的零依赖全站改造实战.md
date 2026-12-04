# 个人全栈运维实战：1 GB 小机上的多项目共享登录（SSO）与 Gemini 三模型容灾池改造

> 当一台 1 GB 内存的个人 VPS 上陆续跑起 `tonyzou.biz`（AI 50 期实战教程）、`blog.tonyzou.biz`（Flask 博客）、`github.tonyzou.biz`（GitHub 仓库 RAG 资料库）和 `grab_popcorn`（Next.js 应用）四个异构项目时，两个工程痛点立刻浮出水面：**每个子域名都要单独登录**，以及 **Google Gemini 的 API Key 与模型名散落各处、单模型遇到 429/503 就直接报错**。本文记录如何不引入任何额外数据库或认证服务，用一套零依赖方案一次性解决全站免登、游客只读防护与三模型自动降级重试。

---

## 一、架构选型：为什么放弃企业级 Portal / OAuth2？

一开始考虑过把之前写好的 `my_portal`（Next.js 15 + Ant Design 5 + PostgreSQL 16 + Prisma + qiankun + OAuth 2.0）部署上来做统一认证中心，但在 1 GB 内存的小机上权衡后，直接放弃了重型方案：

| 对比维度 | 企业级 Portal（OAuth 2.0 + Postgres） | 同根域共享签名 Cookie（`Domain=.tonyzou.biz`） |
| :--- | :--- | :--- |
| **常驻内存开销** | 500 MB ~ 800 MB（Next.js + PostgreSQL） | **0 MB 额外进程、0 数据库** |
| **子项目改造成本** | 建 Client、写 `/callback` 换 Token、维护刷新链路 | 每个项目 ~30 行无状态 HMAC 验签 |
| **单点故障风险** | Portal 挂掉全站无法登录 | **无单点依赖**，各站点本地验签 |
| **跨栈兼容性** | 需对接 OAuth HTTP 接口 | Node.js / Next.js / Python Flask 字节级互通 |

**核心洞察**：四个项目全部部署在同一根域名 `*.tonyzou.biz` 下，浏览器原生支持通过 `Domain=.tonyzou.biz` 在所有子域名间共享同一个 `HttpOnly` Cookie。只要各项目共享同一份 `SSO_SECRET`，在任意站点登录一次，全站即可无缝免登。

---

## 二、全站统一认证协议设计（`tony_sso`）

```text
                       ┌──────────────────────────┐
                       │ /etc/tonyzou-shared.env  │
                       │  SSO_USER / SSO_PASS     │
                       │  SSO_SECRET              │
                       │  SSO_COOKIE_DOMAIN       │
                       │  GEMINI_API_KEY          │
                       │  GEMINI_MODEL            │
                       │  GEMINI_FALLBACK_MODELS  │
                       └────────────┬─────────────┘
                                    │ EnvironmentFile=-/etc/tonyzou-shared.env
        ┌───────────────────────────┼───────────────────────────┐
        ▼                           ▼                           ▼
 [tonyzou.biz]             [blog.tonyzou.biz]         [github.tonyzou.biz]
  Node 22 + SQLite          Python Flask + SQLite      Node 22 + SQLite
  教程与练习室               个人博客 + AI 助手          仓库分类 + Hybrid RAG
        │                           │                           │
        └───────────────────────────┴───────────────────────────┘
                 共享 HttpOnly Cookie: tony_sso (Domain=.tonyzou.biz)
```

### 1. 跨语言 Token 格式（Node / Python 通用）

为了避免引入第三方 JWT 库依赖差异，直接采用极简的 `payload.signature` 格式：

```text
<base64url({"u":"tony","exp":1798848000})>.<base64url(HMAC-SHA256(payload, SSO_SECRET))>
```

关键约定：
- **`exp` 统一使用 Unix 秒级时间戳**（有效期 30 天），Node.js 与 Python 计算完全一致。
- **签名比对使用常量时间比较**（Node `crypto.timingSafeEqual` / Python `hmac.compare_digest`），防止时序攻击。
- **Cookie 属性**：`HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000; Domain=.tonyzou.biz; Secure`（本地 `localhost` / `127.0.0.1` 自动省略 `Domain` 和 `Secure`，保证本地开发零障碍）。
- **防爆破限流**：登录接口内置内存级 IP 限流（同一 IP 每分钟最多 10 次失败尝试，超限返回 `429`）。

### 2. 四个异构项目的差异化接入

1. **AI-50-learning-kit（`tonyzou.biz`，Node 22 原生 TS）**
   - 新增 `tutorial/auth.ts`，提供 `/api/auth/me`、`/api/auth/login`、`/api/auth/logout` 及云端进度接口 `GET/PUT /api/progress`（持久化到 `agent_learning/data/progress.sqlite`，换设备不丢学习进度）。
   - **游客只读**：未登录可完整浏览 50 课理论与离线手册；点击「运行本条练习」、在练习室 `/lab/` 发消息、答题勾选完课时后端拦截返回 `401`，前端自动弹出登录框。
2. **blog_backend（`blog.tonyzou.biz`，Python Flask）**
   - 保留原有 `Authorization: Bearer <jwt>` 鉴权，100% 兼容现有单元测试与 API 调用方。
   - `@jwt_required` 在未携带 Bearer Token 时自动回退校验 `tony_sso` Cookie；前端启动时调用 `GET /api/auth/sso-session` 无感换取本地会话，退出时同步 `POST /api/auth/logout` 清除全站 Cookie。
3. **grab_popcorn（Next.js App Router）**
   - `lib/auth.ts` 优先校验 `tony_sso`（同时向后兼容旧版 `popcorn_admin_session` 毫秒级时间戳）；登录与退出接口统一写入/清理 `.tonyzou.biz` 域下的 `tony_sso`。
4. **github_sort_out（`github.tonyzou.biz`，Node ESM + SQLite）**
   - 新增 `auth.mjs` 接入 `tony_sso`，并建立**严格的游客只读边界**：
     - 游客允许：浏览列表、分类筛选、查看详情、**本地 SQLite 搜索**（未登录时服务端自动剥离 `apiKey`，不消耗一分钱 Gemini 额度）。
     - 游客禁止：`PUT /api/config`、`PUT /api/repositories/:id`、`POST /api/organize`、`POST /api/enrich`、`POST /api/index`、`POST /api/ask` 全部返回 `401`，前端禁用对应更新与配置按钮。

---

## 三、统一配置与 Gemini 三模型容灾重试池

### 1. 单文件统一管理 VPS 敏感配置

所有站点共享同一个权限为 `600` 的环境文件 `/etc/tonyzou-shared.env`：

```dotenv
# 全站共享 SSO
SSO_USER=tony
SSO_PASS=你的强密码
SSO_SECRET=64位随机十六进制密钥
SSO_COOKIE_DOMAIN=.tonyzou.biz

# 全站统一 Gemini 配置
GEMINI_API_KEY=你的Gemini_API_Key
GEMINI_MODEL=gemini-3.8-flash
GEMINI_FALLBACK_MODELS=gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite
GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
```

各 `systemd` 服务只需在 `[Service]` 段加一行 `EnvironmentFile=-/etc/tonyzou-shared.env`，换 Key 或换模型改一处即可全站生效；同时保留「项目专属变量（如 `LLM_MODEL` / `MODEL_NAME`）优先于共享变量」的回退层级。

### 2. 三模型自动降级与「记住健康模型」机制

Gemini 免费/预览模型偶尔会遇到高峰期 `HTTP 503`、`HTTP 429` 限流或模型下线 `HTTP 404`。此前只有 `grab_popcorn` 实现了三模型容灾池，本次将其推广到 `blog_backend`、`github_sort_out` 和 `AI-50-learning-kit`：

```text
候选池排序规则（每次调用动态生成）：
  ① 上次调用成功的模型 (preferredModel)   ──▶ 命中即直接返回，零额外试错
  ② 其余未报错的健康模型 (healthy)         ──▶ 主模型挂掉时秒级切换
  ③ 曾报错的模型 (failedModels)           ──▶ 全部健康模型都挂时仍做最后兜底重试
```

- 一旦某个模型报 `429 / 500 / 502 / 503 / 404` 或超时断连，立即记入 `failed` 集合并切换下一个候选模型；下次请求直接跳过坏模型，避免每次都重复撞墙浪费时间或触发 Nginx 60s 超时。
- 在 `AI-50-learning-kit` 中特别保留了兼容逻辑：仅当目标地址是 Gemini 或显式配置了 `GEMINI_FALLBACK_MODELS` 时启用多模型池，避免破坏原有单模型教学实验（如 `lab:retry` 精确统计 HTTP 429 重试次数的用例）。

---

## 四、改造与上线过程中的 3 个真实踩坑记录

1. **HTTPS 反向代理下的 `Origin` 校验 403**
   - 原教学项目 `tutorial/server.ts`、`agent_learning/server.ts` 和 `github_sort_out/server.mjs` 里都写死了 `req.headers.origin !== 'http://' + req.headers.host`。套上 Nginx HTTPS（`https://tonyzou.biz`）后，所有 POST 请求都会直接吃 `403`。
   - **修复**：改为解析 `new URL(origin).host === req.headers.host`，同时支持 `http://` 与 `https://`。
2. **`github_sort_out` 的本机 `Host` 硬限制**
   - 原代码只放行 `127.0.0.1` 和 `localhost`，部署到 `github.tonyzou.biz` 时会被拦截。
   - **修复**：抽象 `isAllowedHost(host)`，放行本机、`tonyzou.biz`、`*.tonyzou.biz` 及 `ALLOWED_HOSTS` 环境变量白名单。
3. **GitHub Actions 首次发布时 `systemd` 服务尚未注册**
   - `rsync` 同步代码成功后，执行 `systemctl restart github-sort-out` 报 `Unit github-sort-out.service not found`（退出码 5）。
   - **经验**：首次上线新站点时，先在 VPS 上注册并 `enable` systemd 单元文件与 Nginx 配置，再触发 Actions 自动发布。

---

## 五、总结

这次改造没有增加任何新的中间件、容器或数据库进程，依然稳稳跑在 1 GB 内存的小机上，换来了三个直接的长期收益：
- **体验统一**：在 `tonyzou.biz`、`blog.tonyzou.biz`、`github.tonyzou.biz` 和 `grab_popcorn` 任意一处登录/退出，全站同步生效；未登录游客可安全浏览，不会误改数据或消耗 API 额度。
- **运维减负**：密码、签名密钥、Gemini Key 与三模型列表收敛到 `/etc/tonyzou-shared.env` 单文件维护。
- **稳定性提升**：四个 AI 应用全部具备三模型自动降级与健康模型记忆能力，不再因为单个 Gemini 模型偶发 429/503 导致功能不可用。
