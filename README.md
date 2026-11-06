# 红包系统 · Web 控制台

Telegram 多账号红包自动领取系统 + Web 管理面板。

## 目录结构

```
backend/          FastAPI 后端（账号/模块/群组/屏蔽/记录/配置/用户管理）
  app.py          入口
  runner.py       多账号调度（每号一个 asyncio 任务，红包并发分发）
  settings_store.py  DB 配置 → RunConfig 组装
  routers/        各业务路由
  models.py       SQLAlchemy 模型
  db.py           数据库连接
core/             红包核心逻辑
  grabber.py      监听调度（检测 → 分流 → 去重重试 → 报表）
  detector.py     红包类型识别（direct/captcha/webapp/dm_captcha/fulilai/locked）
  claimers/       五种领取器
    direct.py     关键词领取（点 callback 按钮，最快）
    captcha.py    窗口算式验证码（答案跨账号共享）
    webapp.py     网页验证（AI 多模型并发解图片验证码）
    dm_captcha.py 私信验证码
    fulilai.py    福利来（hCaptcha token 池 + HTTP）
  filters.py      领取策略过滤（关键词/币种/金额/条件/钱包）
  emoji_decoder.py Custom Emoji → 字符（缩略图 MD5 缓存）
  dispatcher.py   red 快路径 vs AI 思考路径分流
  ai_solver.py    AI 决策执行
  vision/solver.py 验证码视觉识别
  config.py       全局配置（.env）
  cache.py        Redis 封装
  buttons.py      按钮解析
  charset.py      字符归一化与算式求解
  reporter.py     领取报表
  notifier.py     通知（私聊 + 频道广播）
  browser.py      Playwright / cloak 浏览器启动
  crypto.py       session AES-256-GCM 加解密
frontend/         Vue 3 + Element Plus 管理面板
deploy/           nginx 配置脚本
```

## 快速开始

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium   # webapp 网页验证码需要（不需要该模块可跳过）
cp .env.example .env      # 填 API_ID / API_HASH / DATABASE_URL / REDIS_URL 等

# 构建前端（后端直接托管 frontend/dist，不构建则 http://localhost:8000 只有 404）
cd frontend && npm ci && npm run build && cd ..

.venv/bin/python -m uvicorn backend.app:app --host 0.0.0.0 --port 8000
```

打开 `http://localhost:8000`。首次启动且 `web_users` 为空时会创建管理员：
配置了 `ADMIN_PASSWORD` 就用它，未配置则生成随机密码并打印一次到启动日志。

可选系统依赖：`ffmpeg`（WebM 动画贴纸提帧，缺失时退化为缩略图识别）；SQLite 模式需
`aiosqlite`（已列入 requirements）。

## 必改项

```bash
cp .env.example .env
# 必填: API_ID / API_HASH / DATABASE_URL / REDIS_URL
# 可选: NOTIFY_BOT_TOKEN / BROADCAST_CHANNEL / VISION_API_KEY / CAPMONSTER_KEY
```

## 模块说明

| 模块 | 领取方式 | 跨账号共享 |
|---|---|---|
| direct | 点群内 callback 按钮 | callback data 固定，所有号共用 |
| captcha | 解算式后点对应按钮（含 tcqb Emoji 题） | 答案存 Redis 共享 |
| kpay | KPay 自定义 Emoji 验证 | 答案存 Redis 共享 |
| webapp | /start 取 WebView → AI 解图验证码 | 仅 start_param 共享，验证码各解各的 |
| dm_captcha | 私聊 bot 解算式 | start_param 共享 |
| fulilai | hCaptcha token + HTTP | 一 token 一号 |

## 部署架构（生产）

双机分工（同一套代码，systemd 服务 `hongbao.service`）：

| 角色 | 职责 |
|---|---|
| 香港节点 | 领取主力（50+ 账号）+ 营销 bot + Stars 收款监听（唯一实例） |
| 美国节点 | 纯领取（Stars 监听与营销 bot 关闭，避免双实例冲突） |

- 数据库：SQLite `hongbao.db`（含账号 session_string，**严禁入库/外发**）
- 控制台：FastAPI 直接托管 `frontend/dist`

## 关键运行时机制

### 热重载（免重启）
`backend/runner.py` 监视 `core/claimers/*.py` 的 mtime，变更约 2 秒内自动重建对应 Claimer（日志关键字 `♻️ 热重载`）。**改 `core/claimers/` 不需要重启**；改 `core/detector.py`、`core/grabber.py`、`backend/*` 必须重启。

### 全局共享 Playwright driver
`core/browser.py` 的 `_shared_pw()` 持有全局唯一 Playwright driver；各账号仍各自起 Chromium 进程（指纹/profile 隔离），但不再每号一个 driver —— 59 账号常驻内存从 ~4.9GB 降到 ~1.4GB。

### 页面并发槽 PAGE_SEMAPHORE
`BROWSER_PAGE_CONCURRENCY`（默认 5）限制全局同时打开的 Chromium 页面数。防护层（2026-11 槽位泄漏事故后加固）：
- 获取槽位 150s 超时（超时报错，不再无声等待）
- 临界区总超时（vbipay 120s / webapp 开页 15s），超时 cancel 强制释放
- 热重载自愈：重载 claimer 模块时检测到满员泄漏则自动重置信号量

### Telegram RPC 超时
claimer 内所有 RPC（`get_entity` / `JoinChannel` / `RequestWebViewRequest` 等）均带 15-20s `asyncio.wait_for` —— 无超时 RPC 挂起曾导致 claimer 锁被永久持有、领取无声堵死。

### VBiPay 白名单
`settings.vbipay_accounts`（逗号分隔账号 id）控制启用 VBiPay 的账号；非白名单不启动其 VbipayClaimer。

### 通知机器人防重复 /start
`core/notifier.py` 绑定前先 `getChat` 探测已有会话，已有则跳过 `/start`。

## 运维速查

```bash
systemctl restart hongbao.service     # 仅改了非热重载文件时需要
journalctl -u hongbao.service -f      # 实时日志
```

日志关键字：`♻️ 热重载`（热更新生效）、`🧩`（VBiPay 滑块诊断）、`🧧 捕获/检测到红包`、`💰 领取成功`。

## 合规说明

本项目用于管理你自己拥有的 Telegram 账号。多账号自动化请遵守 Telegram 服务条款。
