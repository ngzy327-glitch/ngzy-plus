#!/usr/bin/env python3
"""音频验证码打码（faster-whisper 识别 6 位数字，模型常驻版）。

原版每次调用都重新 WhisperModel(tiny)，实测加载 1.25s。
改为进程级单例：启动时 warmup_audio() 预热，之后转录只剩 ~1.1s。
"""
import os
import re
import threading

_MODEL = None
_MODEL_SIZE = None
_LOCK = threading.Lock()

_CN = {"零": "0", "一": "1", "二": "2", "两": "2", "三": "3", "四": "4",
       "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}


def warmup_audio(model_size="tiny"):
    """预加载模型，返回模型对象；重复调用不会重复加载。"""
    global _MODEL, _MODEL_SIZE
    with _LOCK:
        if _MODEL is not None and _MODEL_SIZE == model_size:
            return _MODEL
        from faster_whisper import WhisperModel
        _MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
        _MODEL_SIZE = model_size
        return _MODEL


def _get_model(model_size="tiny"):
    if _MODEL is not None and _MODEL_SIZE == model_size:
        return _MODEL
    return warmup_audio(model_size)


def solve_audio(audio_path, model_size="tiny"):
    """识别音频中的 6 位数字，返回字符串。失败返回 None。"""
    try:
        model = _get_model(model_size)
    except ImportError:
        print("[!] 未安装 faster-whisper，请 pip install faster-whisper")
        return None

    segments, _ = model.transcribe(audio_path, language="zh", beam_size=5)
    text = "".join(s.text for s in segments)

    digits = re.sub(r"[^0-9]", "", text)
    if not digits:
        digits = "".join(_CN.get(c, "") for c in text)

    if len(digits) >= 6:
        digits = digits[-6:]
    return digits if len(digits) == 6 else None


def solve_audio_from_bytes(audio_bytes, model_size="tiny", tmp=None):
    """从音频 bytes 直接识别。tmp 默认按线程隔离，避免多账号并发串号。"""
    if not tmp:
        tmp = f"/tmp/kk7_audio_{threading.get_ident()}_{os.getpid()}.mp3"
    with open(tmp, "wb") as f:
        f.write(audio_bytes)
    return solve_audio(tmp, model_size)
