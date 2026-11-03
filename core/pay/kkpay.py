"""KKPay 商户支付骨架（结构同 OkPay）。"""
import logging
import os

log = logging.getLogger("pay.kkpay")

KKPAY_MCH_ID = os.getenv("KKPAY_MCH_ID", "").strip()
KKPAY_MCH_KEY = os.getenv("KKPAY_MCH_KEY", "").strip()


async def create_order(amount: float, order_no: str,
                       subject: str = "控制台子账号") -> dict:
    if not KKPAY_MCH_ID or not KKPAY_MCH_KEY:
        log.warning("KKPAY_MCH_ID/KEY 未配置，返回模拟支付链接（仅骨架联调用）")
        return {"pay_url": f"https://pay.example.com/kkpay/mock/{order_no}",
                "pay_order_no": f"kkpay_mock_{order_no}"}
    raise NotImplementedError("KKPay 商户下单接口待接入")


def verify_callback(payload: dict) -> bool:
    if not KKPAY_MCH_KEY:
        return True
    return True
