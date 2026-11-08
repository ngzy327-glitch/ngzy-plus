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

### 网页领取器初始化策略

浏览器/网页领取器初始化先于可选通知绑定执行，通知 RPC 带 12 秒时限。`_ensure_browser` 同时负责首次创建和断线恢复，并通过账号级锁避免并发创建浏览器；VBiPay 消息和单账号试领均可按需触发初始化。这样账号显示“已连接”时，不会因为通知初始化未完成就永久缺少领取器。白名单和模块开关仍然生效。

### 服务器实测后的领取策略

- 使用 Telegram `GetBotApp` + `RequestAppWebView` 解析 `vpay` 注册入口，携带原红包路径编码的 start_param；缓存 App 元数据，登录失效时重新签名。
- 不依赖通知机器人绑定完成；网页领取器可按需初始化。
- VBiPay 使用共享 Playwright driver，但每次领取创建并关闭一个受全局并发槽约束的浏览器，避免 `--single-process` 下独立 context 反复创建/销毁导致挂起。
- 只轮询可见按钮与验证，滑块通过后留短暂退场窗口；验证元素在等待几何数据时消失，返回页面观察，不误报验证失败。
- 验证通过后继续查找「開／点击开启／抢红包／领取红包」，再等待明确到账回执；不能把滑块通过、点击按钮或详情页金额当成领取成功。
- 未知图标验证仍返回明确的不支持状态，不能承诺兼容未验证题型。

服务器 DNS 是独立前提：实测时默认解析器对普通域名和钱包域名都超时，而指定阿里公共 DNS 正常。修复 DNS 后钱包 HTTPS 返回 200。Tailscale 接入需避免其 DNS 接管或 CGNAT 地址路由影响服务器原 DNS；任何解析器调整应先备份并验证，不要关闭 TLS 校验。

实测验收（2026-11-07，北京时间）：仅使用账号“小蒲”，页面保存了“07:25 / 0.500 USDT / 成功领取 / 已存入余额”。该次到账早于旧滑块残影引起的失败报告；后续复核确认余额回执后停止试领。新增最终回执校正：收到明确成功回执时，不因旧验证码状态误报失败，也不再次进入私聊回退。金额异步渲染时最多补等 400ms。

DNS 已在服务器 NetworkManager 默认网络连接中配置阿里公共 DNS，并关闭接受 Tailscale DNS；备份位于服务器 `/opt/ngzy-plus-backups/`。没有重启网络接口。现有 VBiPay 白名单 1、10 保持不变。

## 接口模式原型（未接入默认领取流程）

`core/claimers/vbipay_api.py` 提供 `VbipayApiBridge`。它调用当前钱包页面已使用的官方请求模块，而不是复制用户 initData、Bearer token、验证码凭据或请求签名密钥到 Python。官方客户端负责登录态、随机数、时间戳、签名、加密与必要验证。

确认的服务路径为 `/member/v2/auth/tgMiniApp/login`、`/asset/v2/redPacket/tg/info`、`/asset/v2/redPacket/tg/claim`、`/asset/v2/redPacket/tg/detail`；红包请求参数为 `redPacketNo`。这些路径由正常页面请求和公开前端模块核对，不是猜测。直接发送未封装的 JSON 不等价于官方调用。

该原型要求已有相同账号的已登录页面，使用 `info` 的 `activeStatus` / `myClaimedStatus` 检查是否可领。`detail.myClaimedAmount` 只用于读取已领取回执和提交后的确认，不作为未领取红包的前置条件；币种读取 `currencyCode`。已领取、不明确的前置状态、过期登录不会再提交；调用后必须查询本人正数金额确认。未知提交结果或超时返回 `unconfirmed`，不能换一个入口再次提交。验证仍由官方客户端和既有浏览器验证处理器完成。

这是“接口调用优先、浏览器保留鉴权与验证”的实现，不是完全脱离浏览器的 HTTP 客户端。当前仅通过离线浏览器与单元测试，一次获准的生产试运行停在旧版前置检查（未调用领取），修复后仍未完成真实领取验收，也未接入默认领取器；上线时应仅对指定账号、指定未领红包单次试运行，再决定是否启用。不要宣称已经验证接口领取耗时。


前置检查错误现在区分 `wrong_origin`、`module_not_ready`、`module_load_failed`、
`exports_changed`、`info_schema_changed`、`login_expired`、`membership_required`、
`official_client_rejected`；已关闭红包区分 `expired` 和 `finished`。
`preflight()` 最多等待 10 秒，仅重试资源未就绪，不重复提交领取。
调用 `claim()` 仍在同一页面中重新检查 info 状态，最多发起一次领取流程；
官方客户端可能按其验证规则续发请求。未知结果禁止切回页面再次领取。
