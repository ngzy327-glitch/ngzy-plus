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
