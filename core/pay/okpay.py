"""OkPay 商户支付骨架。

密钥通过环境变量注入（OKPAY_MCH_ID / OKPAY_MCH_KEY），避免硬编码进仓库。
密钥未配置时返回模拟链接 + 验签直接放行，便于骨架联调；正式接入时按
OkPay 商户文档实现 create_order 的签名请求与 verify_callback 的验签逻辑。
"""
import logging
import os

log = logging.getLogger("pay.okpay")

OKPAY_MCH_ID = os.getenv("OKPAY_MCH_ID", "").strip()
OKPAY_MCH_KEY = os.getenv("OKPAY_MCH_KEY", "").strip()


async def create_order(amount: float, order_no: str,
                       subject: str = "控制台子账号") -> dict:
    """发起下单，返回 {pay_url, pay_order_no}。"""
    if not OKPAY_MCH_ID or not OKPAY_MCH_KEY:
        log.warning("OKPAY_MCH_ID/KEY 未配置，返回模拟支付链接（仅骨架联调用）")
        return {"pay_url": f"https://pay.example.com/okpay/mock/{order_no}",
                "pay_order_no": f"okpay_mock_{order_no}"}
    # TODO: 按 OkPay 商户 API 文档组装参数 + 签名 + POST 下单
    raise NotImplementedError("OkPay 商户下单接口待接入：请在 create_order 中实现签名请求")


def verify_callback(payload: dict) -> bool:
    """校验支付回调签名。"""
    if not OKPAY_MCH_KEY:
        return True  # 未配置密钥时放行（骨架）
    # TODO: 按 OkPay 文档验签
    return True
