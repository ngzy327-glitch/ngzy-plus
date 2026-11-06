# VBiPay 领取流程与验证

领取器仍使用 `VbipayClaimer.claim(start_param, tm, bot_username)` 接口，账号白名单、模块开关及 runner 热重载接口保持兼容。

- 检测器将 startapp 的 claim/detail payload 转成 rp_/rpl_；领取器先走直签 WebView 快路径。
- 快路径未点击且未得到终态时，才回退到 /start 获取 bot 的网页按钮；支持新消息与编辑消息，按红包 no 参数匹配，避免串包。不使用无单号的私聊通知证明本次到账。
- 网页失效/版本提醒优先关闭 X（支持弹窗内与下方的 X），不点版本提醒的刷新。
- 登录失效重新请求 Telegram 签名并导航，最多两次；不重复加载旧 initData。
- 看到完整、可见的滑块才进入验证；没有验证的页面不再等待固定五秒。验证后重新查找「開／抢红包／领取红包」等实际按钮。
- 保留滑块形状/模板匹配和闭环校正，增加透明通道检查、按原始图尺寸换算、网络取图线程化和超时。移除不可达亮度算法、未使用的拖动算法及全局信号量私有状态重置。
- 仅明确「领取成功／已存入」等回执认定成功。只有点击、详情页名单或金额不能证明到账；未知结果以失败/未确认返回。
- 每次 claim 包含排队总时限；页面并发槽及所有浏览器/RPC 操作设有超时，关闭 context 和释放并发槽在 finally 执行。
- 图标顺序验证尚无真实 SDK/页面样本：识别后明确返回不支持，停止点击。不能宣称支持未来未知题型。

## 依赖与离线测试

Python 3.11+；`playwright>=1.51`；`numpy`、`opencv-python-headless` 已加入 requirements。

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

测试使用本机 `/usr/bin/chromium` 和拦截的离线网页，不连接 Telegram 或 VBiPay；覆盖入口参数、弹窗、重新签名、验证后领取、未知验证、误报成功、取消清理及合成拼图定位。这些测试不证明 VBiPay 当前真实页面的 DOM、风控或 SDK 拖动映射一定兼容。

## 生产更新

先安装新增依赖，再替换 claimer；项目 runner 每两秒热重载 `core/claimers/*.py`，不需要为该文件修改重启全部账号。不要复用生产账号 session 在另一台机器登录。不要在日志输出签名 WebView URL、Telegram initData、密码或 session。

真实验收应在持有原会话的服务器上，用已授权测试账号确认：发现红包 → 正确关闭提示/刷新登录 → 验证 → 点击领取 → 明确到账回执。还需取得最新滑块页面和图标题型的脱敏 DOM/截图，确认选择器和映射。不能用离线测试替代真实领取验收。

## 单账号实测入口与策略补充

新增管理员接口 `POST /api/reclaim/vbipay`，请求示例：

```json
{"account_id":1,"url":"https://t.me/VbiPayBot/vpay?startapp=<红包payload>"}
```

这是实际领取操作，不是模拟。复用指定账号在服务器中的 client/browser，只调用这一个账号；不扫描最近消息、不清除全局去重、不广播给其他账号、不自动启停账号、不修改白名单。不在白名单、未连接或未启动 VBiPay 的账号返回冲突说明。

返回 `ok`、`amount`、`reason`、`step`、`trace`，同时写入已有网页日志。阶段包括：账号排队、解析机器人、领取链接、关注前置、网页签名、浏览器排队、页面导航、弹窗关闭、刷新登录、滑块、提交、等待确认、成功/终态/超时。日志不保存签名 URL 或 initData。请求超时不能当成未提交，不要自动重试；先查网页日志确认结果。

自动监听仍经过原有过滤和分发，不调用该实测接口。识别器现在同时支持 Telegram startapp 链接及底层 `https://mobile.vbipay.com/activity/tg-red-packet/(claim|detail)?no=...` WebView URL。这样无需依赖用户手动复制 Telegram 链接。

`core/grabber.py` 已将 VBiPay 结果接入网页日志；失败或超时时保存最后阶段。它与现有 WebApp 相同地使用 `on_webapp_log`，避免“网页日志为空便无法定位”的问题。

本次单账号接口和检测器的修改涉及非热重载文件：仅替换 `core/claimers/vbipay.py` 不会激活接口。必须安排后端进程重新加载这些文件。请按项目运维约束选择时机，保留原有账号会话；不要为了测试把 session 复制到开发机。

验证状态：离线浏览器与接口测试可验证路由限制、选择器及结果判定；不代表已经完成真实钱包领取。在线实例若尚无该路由会返回 404/405。应部署新版本后，使用单个获准账号和仍有效的新红包实测，依据 trace 修正真实 SDK 的选择器/拖动映射。图标顺序验证当前仍不支持。
