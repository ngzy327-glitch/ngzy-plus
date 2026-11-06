# AGENTS.md — 给 AI 维护者的项目手册

> 读这一个文件即可建立完整上下文，安全高效地修改本项目。
> **安全红线**：`.env`、`hongbao.db`（含账号 session_string）、任何密码 / 手机号 / 服务器 IP，绝不写入代码、文档、git 历史或对外输出。

## 1. 项目是什么

Telegram 多账号红包自动领取系统。监听数十个账号加入的群消息，识别各类钱包（KKPay / VBiPay / OKPay / 福利来等）发出的红包，在数秒内自动领取。附带 FastAPI + Vue3 Web 控制台管理账号、策略与记录。

技术栈：Python 3.11 · Telethon（MTProto 监听）· Playwright/Chromium（网页类领取）· FastAPI + SQLite · Redis（答案共享/缓存）· Vue3 + Element Plus（前端）。

## 2. 部署形态

- **双机部署**：香港节点（主力，50+ 账号 + 营销 bot + Stars 收款监听）、美国节点（纯领取，3 账号）。同一套代码，systemd 服务 `hongbao.service`，代码目录 `/opt/deepseek-bot`。
- **单进程多账号**：每账号一个 asyncio 任务跑独立 Telethon client；浏览器侧共享全局 Playwright driver（每账号仍各自 Chromium 进程做指纹隔离）。
- **用户强烈厌恶重启**：优先使用热重载发布（见 §4），只有改非热重载文件才允许 `systemctl restart`。
- 数据库 `hongbao.db` 是**唯一**状态源（账号、配置、记录），不在 git 中，两机各自独立。

## 3. 代码地图（想改 X 去哪个文件）

| 需求 | 文件 | 热重载？ |
|---|---|---|
| 新增/调整红包类型识别 | `core/detector.py`（`classify()`） | ❌ 需重启 |
| 消息分发/去重/重试/报表 | `core/grabber.py`（`_handle_message` / `_dispatch`） | ❌ 需重启 |
| VBiPay 领取全流程 | `core/claimers/vbipay.py` | ✅ |
| 阿里云滑块求解 | `core/claimers/vbipay.py`（`_solve_slider` / `_find_slider_gap` / `_human_drag`） | ✅ |
| 网页 AI 验证码 | `core/claimers/webapp.py` + `core/vision/solver.py` | ✅（solver ❌） |
| 关键词直领 | `core/claimers/direct.py` | ✅ |
| 窗口算式验证码 | `core/claimers/captcha.py` | ✅ |
| 账号调度/Stars 监听/热重载监视 | `backend/runner.py` | ❌ |
| 浏览器启动/共享 driver/并发槽 | `core/browser.py` | ❌ |
| 通知 bot 绑定 | `core/notifier.py` | ❌ |
| 领取策略过滤（黑名单/金额下限等） | `core/filters.py` | ❌ |

## 4. 关键机制（改代码前必读）

### 4.1 热重载边界
`backend/runner.py` 每 2 秒轮询 `core/claimers/*.py` 的 mtime，变更即 reload 模块并重建对应 Claimer 实例。**新实例意味着新锁、新状态**——这是修复"锁被挂起任务永久持有"的官方手段。其他文件（detector/grabber/backend/*）不在监视范围，改动必须重启。

### 4.2 VBiPay 红包（核心模块）
- **红包格式**：旧版 `t.me/VbiPayBot?start=rp_<单号>`（领取）/ `rpl_<单号>`（详情）；新版 `startapp=<base64url>`，payload 解码为 `/activity/tg-red-packet/(claim|detail)?no=RP...`，`detector._vb_startapp_to_param()` 统一转成旧版参数。
- **白名单**：`settings.vbipay_accounts`（如 `"1,10"`）——只有列出的账号 id 会启动 VbipayClaimer（`core/grabber.py` 初始化处）。识别归识别（所有账号都识别），领取归白名单。
- **领取流程**（`vbipay.py`）：直签 WebView URL（免私聊 /start）→ `_ensure_follow()`（确保关注 @vbqb_hub）→ `RequestWebViewRequest` 签名 → 全局并发槽 → 开移动 UA 页面 → 点「点击开启」→ 可能出滑块 → 成功读金额 / bot 私聊回执兜底。
- **滑块（阿里云 2.0 拼图）**：`#aliyunCaptcha-img`（背景）、`#aliyunCaptcha-puzzle`（拼图）、`#aliyunCaptcha-sliding-slider`（手柄）。缺口检测：主算法 `cv2.matchShapes` 形状匹配（阈值 d<0.2），兜底 `cv2.matchTemplate` 模板匹配（拼图边缘 vs 背景边缘，阈值 0.25）。最多 5 轮，失败换题。拖动轨迹：`_human_drag` 非线性映射 + 闭环微调。
- **滑块残影陷阱**：滑块通过后旧验证 DOM 可能残留。`_SLIDER_VISIBLE_JS` 必须检查 `e.complete && e.naturalWidth > 0`，只认图片真正加载完成的滑块；且流程上**先处理「点击开启」再判滑块**，防止残影误导回炉。

### 4.3 页面并发槽与防挂起（2026-11 事故后加固）
`core/browser.py` 的 `PAGE_SEMAPHORE`（`BROWSER_PAGE_CONCURRENCY`，默认 5）限流 Chromium 页面。
**教训**：playwright transport 断开时部分调用会**永久挂起**（不抛异常）。曾经 5 槽全漏 + RPC 挂起，导致全机网页领取 8 小时无声瘫痪。现有防护：
- 所有 Telegram RPC 带 15-20s `asyncio.wait_for`
- 信号量获取 150s 超时、临界区总超时（vbipay 120s / webapp 开页 15s）
- 开页前 `browser.is_connected()` 探活；关页 5s 超时
- 热重载自愈：claimer 模块重载时若信号量满员且有排队者，重置为新实例
**新增任何 await（RPC 或 playwright）时必须带超时**，不许裸 await。

### 4.4 全局共享 Playwright driver
`_shared_pw()` 全局唯一 driver（省 ~4.5GB 内存/59 账号）。`_ensure_browser()`（`core/grabber.py`）检测 `browser.is_connected()`，断开则自动重启 Chromium 并重接到各 claimer。

### 4.5 去重与幂等
领取 key = `(chat_id, msg_id)`；`self._done` / `_inflight` / `_attempts` 控制已完成、进行中、重试次数。同一红包被多个监控群转发会产生不同 key（不同 chat_id），属正常现象，服务端幂等处理重复领取。

### 4.6 通知机器人防重复 /start
`core/notifier.py`：绑定前 `getChat` 探测，已有会话跳过 `/start`。改通知逻辑时注意保留该预判。

## 5. 踩坑记录（不要再犯）

| 坑 | 根因 | 修复 |
|---|---|---|
| 领取无声卡死、无日志无记录（2026-11-06，8 小时） | 无超时 RPC 挂起 + 页面并发槽泄漏 | §4.3 全部加超时 + 自愈重置 |
| "检测到红包"后再次无声（2026-11-07） | `_ensure_browser` 里 `_browser_close()` 裸 await：Chromium 崩溃后 transport 断开，close 永久挂起（`launch_browser` 的 30s 超时没包住它） | close 全部包 `wait_for(5s)`（grabber `_ensure_browser`/`stop`、vbipay `ctx.close()`） |
| 滑块过了却报"未抢到" | 旧滑块 DOM 残影被误判为新滑块，跳过「点击开启」 | `_SLIDER_VISIBLE_JS` 加图片完整性检查，先点开启再判滑块 |
| 启动时通知 bot 刷 `/start` | 绑定前未检查已有会话 | `getChat` 预判 |
| 内存爆到 4.9GB | 每账号独立 Playwright driver | 全局共享 driver（§4.4） |
| session 双 IP 作废 | 独立 client 与 runner 同 session 双连接 | 复用 runner client（最长等 300s） |
| 滑块形状匹配失败率高 | Canny 把凹槽打碎成多段轮廓 | 增加模板匹配兜底 |
| 营销 bot / Stars 监听双机冲突 | 两机各起实例 | 仅港机运行，美机配置关闭 |

## 6. 验证方式（改完怎么确认没坏）

1. **热重载确认**：改 `core/claimers/*.py` 后 2-10 秒内日志出现 `♻️ 热重载 core.claimers.<模块>`
2. **领取链路**：等真实红包，观察 `🧧 检测到红包` → （VBiPay 看 `🧩` 前缀滑块诊断）→ `💰 领取成功` / `❌ 领取失败（带原因）`。**绝不接受"检测到后无下文"**——那是堵死征兆。
3. **语法自检**：`.venv/bin/python -m py_compile <改动文件>`
4. **双机同步**：改完港机后同步美机（两机代码保持一致），两机都会热重载。
5. **数据库记录**：`grab_records` 表持续有新行即链路活着。

## 7. 常用命令

```bash
# 实时日志
journalctl -u hongbao.service -f
# 按模块过滤（例：VBiPay）
journalctl -u hongbao.service --since '1 hour ago' | grep -iE 'vbipay|🧩'
# 重启（仅改非热重载文件后）
systemctl restart hongbao.service
```
