"""red_ai_solver — fasi AI 解 captcha 红包（2026-10-23）

当 red 原生 captcha solver 解不出算式时（单 emoji / 常识题 / 多步验证），
调 DeepSeek（或任意 OpenAI 兼容端点）思考，产出 button_index。
执行仍然交给 red grabber 快路径 — 这里只产决策，不直接点按钮。

返回: {"mode":"click_button","button_index":2,"reasoning":"新中国成立于1949年"}
失败返回 None — 调用方走原始 claimer 快路径（retryable=False 跳过）
"""
import json
import logging
import os
import time
from typing import Any

import httpx

log = logging.getLogger("red.ai_solver")

DEEPSEEK_API = os.getenv("DEEPSEEK_API", "https://api.deepseek.com/v1")
DEEPSEEK_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DSB_MODEL = os.getenv("DSB_MODEL_MAIN", "deepseek-flash")

SOLVER_PROMPT = """你是 Telegram 红包验证码解题机器人。
红包会展示一个问题，下面有几个按钮（按顺序编号: 0, 1, 2, ...）。
看问题和按钮文字，选正确答案的**按钮序号**（0 开始）。

问题: {question}
按钮:
{buttons_list}

只返回 JSON: {{"button_index": 数字, "reasoning": "一句话说明"}}"""


async def solve_redpacket(
    question: str,
    buttons: list[tuple[str, bytes]],
    account_name: str = "unknown",
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """调 AI 解 captcha，返回 dict 或 None。"""
    if not DEEPSEEK_KEY:
        log.debug("🤖 AI solver 跳过: DEEPSEEK_API_KEY 未配置")
        return None
    if not buttons:
        log.debug("🤖 AI solver 跳过: 无按钮")
        return None

    btn_lines = "\n".join(f"  [{i}] {label!r}" for i, (label, _) in enumerate(buttons))
    prompt = SOLVER_PROMPT.format(question=question.strip() or "(红包无文本描述)", buttons_list=btn_lines)

    payload = {
        "model": DSB_MODEL,
        "messages": [
            {"role": "system", "content": "你是精确选按钮的红包解题机器。只输出 JSON。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
    }
    start = time.time()
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(
                f"{DEEPSEEK_API.rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {DEEPSEEK_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        if r.status_code != 200:
            log.warning(f"🤖 AI solver HTTP {r.status_code}: {r.text[:200]}")
            return None
        data = r.json()
        text = data["choices"][0]["message"]["content"].strip()
        decision = json.loads(text)
        idx = int(decision.get("button_index", -1))
        if idx < 0 or idx >= len(buttons):
            log.warning(f"🤖 AI solver 按钮序号越界: {idx} (共 {len(buttons)} 个)")
            return None
        elapsed = (time.time() - start) * 1000
        log.info(f"🤖 AI solver OK [{account_name}] → button[{idx}] in {elapsed:.0f}ms")
        return {
            "mode": "click_button",
            "button_index": idx,
            "reasoning": decision.get("reasoning", ""),
        }
    except json.JSONDecodeError as e:
        log.warning(f"🤖 AI solver JSON 解析失败: {e}, raw={text[:100] if 'text' in dir() else '?'}")
        return None
    except Exception as e:
        log.warning(f"🤖 AI solver 异常: {type(e).__name__}: {e}")
        return None


async def execute_ai_decision(
    client,  # Telethon client
    chat_id: int,
    msg_id: int,
    buttons: list[tuple[str, bytes]],
    decision: dict,
) -> bool:
    """执行 AI 决策 — 通过 Telethon client 点击按钮（red 快路径，毫秒级）。"""
    idx = decision.get("button_index", -1)
    if idx < 0 or idx >= len(buttons):
        return False
    try:
        from telethon.tl import functions
        target_data = buttons[idx][1]
        # Telethon 点击 callback 按钮：peer + msg_id + data（无 answer_callback_query 方法）
        peer = await client.get_input_entity(chat_id)
        await client(functions.messages.GetBotCallbackAnswerRequest(
            peer=peer, msg_id=msg_id, data=target_data))
        log.info(f"🤖 AI 点击按钮 [{idx}] = {buttons[idx][0]!r}")
        return True
    except Exception as e:
        log.warning(f"🤖 AI 点击按钮异常: {e}")
        return False
