# 独立 HTTP 协议实验

此实现按用户任务书封装 HMAC-SHA256、AES-256-ECB/PKCS7、RSA/PKCS1 v1.5，
密钥从服务器私有 JSON 配置载入，不提交仓库。请求先签名明文，再加密。
TLS 校验保持开启；传输错误、解密错误和未知结果不自动重复提交。

安装可选依赖：

```bash
.venv/bin/python -m pip install -r requirements-vbipay-protocol.txt
```

入口 `tools/vbipay_direct_probe.py` 接受服务器本地的 WebView URL 文件，或
initData 文件加 fingerprint 文件。不要把这些文件发到聊天、Git或日志。
`--action login` 仅验证登录；默认 action 为 detail；`--action claim` 才提交领取。
`--profile provided` 使用任务书提供的 `/redPacket/detail`、`/redPacket/claim`
及 `redPacketId`；`--profile tg` 才使用先前实测的 TG 专用接口与 `redPacketNo`。
同一次领取不会自动切换 profile 或通过别的入口重试。

```bash
.venv/bin/python tools/vbipay_direct_probe.py \
  --protocol-file /opt/ngzy-plus-config/vbipay-protocol.json \
  --webview-url-file /path/to/private-webview-url.txt \
  --redno RP_EXAMPLE --action login
```

示例 RP_EXAMPLE 须替换为实际编号。协议 JSON 字段为 `sign_key_b64`、
`rsa_public`（PEM）、`rsa_private`（PEM）；文件权限必须为 0600。
工具不会从数据库复制 Telethon session，也不会打印 token/cookie/captcha参数。

遇到业务码100004时，仅保留 sceneId/prefix/region/scene/challengeMethod。
阿里云 SDK 在同一页面和客户端上下文中初始化，配置先于 SDK 加载，成功参数
只在内存中立即用于一次验证码续交。可复用现有浏览器滑块求解器。
未知验证、Turnstile、SDK失败或超时停止，不伪造验证通过或无限重复提交。
金额成功须由本人正数 `myClaimedAmount` 回执确认。

## 当前实测边界

提供的32字节签名密钥与两把2048位RSA密钥均能导入，请求加密本地通过；
独立往返测试、状态机和防重复测试通过。一次服务器小蒲只登录实测得到：
真实浏览器指纹存在、无cf_clearance Cookie、直接登录HTTP403、领取调用0次。
公开 API 入口亦为 Cloudflare 服务的 HTML403。未取得 access_token，
未进入 claim/100004，未得到验证码参数，不能宣称线上链路已闭环。
临时单账号登录探针已移除，原策略保持运行。
