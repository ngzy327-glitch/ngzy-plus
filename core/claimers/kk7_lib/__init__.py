"""7C(PC7C) 红包领取内核（自包含，不依赖 tools/ 目录）。

从 tools/kk7_redpacket 已实盘验证的代码移植：
  - miniapp  : requestMainWebView 拿手机环境 initData
  - api      : kk7ch.top bootstrap / API 封装
  - audio    : faster-whisper 常驻音频验证码打码
  - turnstile: 页面状态机驱动（代答音频 → Turnstile → 点 🧧 #open-button → claim）
"""
from .api import KK7API
from .audio import warmup_audio, solve_audio_from_bytes
from .miniapp import (get_initdata, get_initdata_cached, make_bot_peers,
                      get_packet_token_from_url)
from .turnstile import MiniAppRunner, TurnstileRunner, drive_miniapp

__all__ = [
    "KK7API", "warmup_audio", "solve_audio_from_bytes",
    "get_initdata", "get_initdata_cached", "make_bot_peers",
    "get_packet_token_from_url", "MiniAppRunner", "TurnstileRunner",
    "drive_miniapp",
]
