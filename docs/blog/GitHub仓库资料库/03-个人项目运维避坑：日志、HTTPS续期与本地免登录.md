# 个人项目从本地到 VPS 上线：日志、HTTPS 自动续期与开发体验避坑指南

> 💡 阅读提示：文中带链接的专业名词均可点击直接跳转至 [《技术名词速查手册》](./00-技术名词速查手册.md) 查看大白话解释。

自己写的小工具一旦部署到 VPS 上长期运行，就会遇到各种“本地没见过、线上天天遇”的工程问题：接口莫名报错不知道原因、面板 HTTPS 突然变红不安全、本地开发每次都要输密码登录、改一行代码就要重启……

这篇笔记总结了我们在实战中解决这 4 类问题的最简方案。

---

## 一、接口总报错怎么定位？加一套 3 天自动清理的脱敏日志

以前遇到失败，前端只显示一句笼统的「请求失败」，后端也没落盘日志，排障全靠猜。

### 轻量零依赖方案
* **按天写 [JSONL](./00-技术名词速查手册.md#jsonl) 文件**：每天一个 `data/logs/YYYY-MM-DD.jsonl`（权限 `0600`），每条记录包含 `time`、`scope`、`url`、`model`、`status`、`durationMs`、`detail`；
* **同时输出到 [`stderr`](./00-技术名词速查手册.md#process-managers)**：这样无论是 [`systemd`](./00-技术名词速查手册.md#process-managers)（`journalctl -u 服务名 -f`）还是 [`PM2`](./00-技术名词速查手册.md#process-managers)（`pm2 logs`）都能实时看到；
* **强制密钥脱敏**：写入前用正则把 `Bearer ...`、`AIza...`、`sk-...`、`ghp_...`、`api_key=...` 全部替换为 `[REDACTED]`，绝不把密钥写进日志；
* **3 天自动清理**：服务启动、跨天写入以及每 6 小时定时检查一次，自动删除超过 3 天的 `.jsonl` 文件，小硬盘 VPS 也不会被日志撑爆。

> **小技巧**：查看 VPS 日志前先确认服务是用谁托管的——`ps aux | grep server.mjs` 查进程，`pm2 list` 看 PM2，`systemctl list-units --type=service` 看 systemd，别对着 systemd 托管的服务敲 `pm2 logs`。

---

## 二、VPS 面板为什么突然提示「不安全的 HTTPS」？

昨天还是正常绿锁，今天登录 3X-UI 面板突然变红提示“连接不是私密连接”。用一条命令就能 3 秒看清真相：
```bash
echo | openssl s_client -connect 你的IP:端口 2>/dev/null | openssl x509 -noout -issuer -dates -ext subjectAltName
```

我们查到的结果是：
* 签发的是一张 **[Let's Encrypt 短期 IP 证书](./00-技术名词速查手册.md#letsencrypt-dns01)（有效期只有 6~7 天）**；
* 续期走的是 80 端口验证，但 VPS 上 Nginx 占着 80 端口，导致到期自动续签失败。

### 一劳永逸的解决办法（90 天域名证书 + [DNS-01 验证](./00-技术名词速查手册.md#letsencrypt-dns01)）
1. 在 Cloudflare 给面板加一条子域名 A 记录（如 `panel.example.com → VPS IP`），**务必把[代理状态（小黄云）关掉变成灰色「仅 DNS」](./00-技术名词速查手册.md#cloudflare-proxy)**——否则非标准端口（如 `23456`）经过 Cloudflare 代理会直接 `ERR_TIMED_OUT`；
2. 用 **Cloudflare API Token（权限仅限 `DNS Write`）** 走 [`DNS-01` 验证](./00-技术名词速查手册.md#letsencrypt-dns01) 签发 90 天证书，完全不需要 80 端口，也不影响 Nginx；
3. 签发后记得把新证书路径绑定给面板并重启（如 `x-ui cert -webCert ... -webCertKey ... && systemctl restart x-ui`），否则面板还会继续返回旧的过期证书。

> **顺手避坑**：不要为了单个灰色云朵（仅 DNS）的子域名去改动 Cloudflare 全局的「完全（严格）HTTPS」设置，以免影响其他开了小黄云的站点。

---

## 三、本地开发体验：免登录、热重启与本地/线上双配置切换

1. **本机直连免登录，线上严格鉴权**
   * 只有当请求的 `Host` 是 `127.0.0.1` / `localhost`、来源 socket 是回环地址、且**不含** [`X-Forwarded-For`](./00-技术名词速查手册.md#reverse-proxy) / `CF-Connecting-IP` 等[反代](./00-技术名词速查手册.md#reverse-proxy)头时，才自动免登录；
   * 一旦部署在公网域名或经由 Nginx/Cloudflare 反向代理，自动要求登录，兼顾本地便利与线上安全。
2. **零依赖热重启**
   * Node.js 22 原生内置 [`--watch`](./00-技术名词速查手册.md#node-watch)，在 `package.json` 加一条：
     ```json
     "dev": "node --watch --env-file-if-exists=.env server.mjs"
     ```
     本地开发跑 `npm run dev`，改完代码自动秒级重启，不需要装 `nodemon`。
3. **本地/线上双模型配置独立保存**
   * 把 `cloud`（线上 Base URL、模型、Key）和 `local`（本机自动探测到的 Ollama/LM Studio 大模型与向量模型）分开持久化，切回线上时原来的 Key 和地址都在，不用反复重写。

---

## 四、Git 急救小贴士：不小心在用户主目录 `~` 执行了 `git init` 怎么办？

推送新项目时如果忘了先 `cd` 进项目目录，在 `~`（`/Users/你的用户名`）下执行了 `git init && git add .`，终端会疯狂刷屏 macOS 系统目录的 `Operation not permitted` 警告。

* **第一时间按 `Ctrl+C` 中断**；
* 执行 `rm -rf ~/.git` 删掉误建在主目录的 Git 元数据（只删 `.git`，不会删个人文件）；
* `cd` 进入真正的项目目录，再重新 `git init` → `git status` 确认文件无误后再提交推送。
