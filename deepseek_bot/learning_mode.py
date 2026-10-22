# -*- coding: utf-8 -*-
"""学习模式 · fasi 特助 (2026-10-22)

干什么:
  · 自动记录主人的习惯/规矩/偏好(从日常指令里抽取, 不额外调用模型, 零成本)
  · 每轮把「习惯画像」注入系统提示 → AI 越来越懂主人
  · 开启后进入 fasi 特助人格 + 高自主权(少反问、主动推进、可自行判断低风险操作)
  · 每 20 轮自动整理一次: 合并重复、淘汰久未命中的、沉淀成知识文件(可被 RAG 检索)

存储:
  BOT_BASE/fasi_learning.json            习惯/统计(按 uid 隔离)
  BOT_BASE/knowledge/self_learned/       整理后的画像归档(带 TRIGGER 注释)

用法(机器人里):
  /fasi on|off|status|profile|list|add 内容|forget 序号|consolidate|autonomy high|normal
  工具: learn act=status/list/add/forget/profile/consolidate/on/off/autonomy
"""
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from hashlib import sha1
from pathlib import Path

try:
    import fcntl
except Exception:  # 非 POSIX 平台降级为进程内锁
    fcntl = None

BOT_BASE = os.getenv("BOT_BASE", "/opt/deepseek-bot")
_STORE = Path(BOT_BASE) / "fasi_learning.json"
_LOCKF = Path(BOT_BASE) / "fasi_learning.lock"
_KNOW_DIR = Path(BOT_BASE) / "knowledge" / "self_learned"

MAX_HABITS = 120
MAX_VALUE = 400
PROFILE_MAX = 2600
LOCK = threading.RLock()
_OWNER = int(os.getenv("OWNER_ID", "0") or 0)
_DATA = {"version": 1, "users": {}}
_LOADED = False
_MTIME = 0
_TLS = threading.local()

# 习惯信号词: 出现这些词的那一句, 基本就是主人在立规矩/说偏好
_CUE = re.compile(
    r"(以后|今后|往后|从现在起|每次|下次|记住|记得|别忘|不要|不用|别再|必须|一定要|"
    r"我喜欢|我习惯|我讨厌|我偏好|我希望|我想要|叫我|称呼我|先说结论|直接给|"
    r"简短|详细|用中文|用英文|不要解释|别解释|默认|一律)"
)

# 需求场景分类(用于"越用越懂主人"的高频场景画像)
_INTENTS = {
    "写代码/改代码": r"(代码|脚本|函数|bug|报错|重构|接口|python|javascript|js|html|sql|部署|编译)",
    "调研/搜索": r"(搜索|查一下|查下|调研|资料|新闻|最新|对比|是什么|为什么|原理|评测)",
    "下载/资源": r"(下载|发我|要这首|视频|音乐|音频|mp3|链接|磁力|种子)",
    "TG账号/群管理": r"(群|频道|账号|未读|踢|禁言|成员|会话|消息|置顶|邀请)",
    "定时/提醒/值守": r"(定时|提醒|每天|每周|盯着|监控|值守|日程|闹钟)",
    "文件/文档": r"(文件|文档|pdf|excel|csv|表格|ppt|整理|归档)",
    "图片/识别": r"(图片|截图|ocr|识别|看图|照片)",
}
_KIND_LABEL = {"rule": "规矩/偏好", "fact": "已知事实", "lesson": "经验教训"}
_KIND_ORDER = ("rule", "fact", "lesson")


# ==================== 存取 ====================
@contextmanager
def _file_lock():
    """跨进程写锁(POSIX flock): bot / miniapp / assistant_api 三端共用一份档案"""
    if getattr(_TLS, "depth", 0):
        _TLS.depth += 1
        try:
            yield
        finally:
            _TLS.depth -= 1
        return
    with LOCK:
        _TLS.depth = 1
        _lf = None
        try:
            if fcntl:
                _LOCKF.parent.mkdir(parents=True, exist_ok=True)
                _lf = open(_LOCKF, "a+")
                fcntl.flock(_lf.fileno(), fcntl.LOCK_EX)
            # 拿到锁后强制重读, 避免用旧内存覆盖别的进程刚写入的数据
            _load(force=True)
            yield
        finally:
            _TLS.depth = 0
            if _lf is not None:
                try:
                    fcntl.flock(_lf.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    _lf.close()
                except Exception:
                    pass


def _exclusive(fn):
    """写操作: 进程内锁 + 跨进程文件锁 + 重读最新数据"""
    def _w(*a, **k):
        with _file_lock():
            return fn(*a, **k)
    _w.__name__ = getattr(fn, "__name__", "wrapped")
    return _w


def _load(force=False):
    global _DATA, _LOADED, _MTIME
    with LOCK:
        if _LOADED and not force:
            # mtime 变了说明别的进程写过 → 重新读, 保证三端看到同一份
            try:
                if _STORE.exists() and _STORE.stat().st_mtime_ns == _MTIME:
                    return
            except OSError:
                return
        try:
            _m = _STORE.stat().st_mtime_ns if _STORE.exists() else 0
            if _STORE.exists():
                _d = json.loads(_STORE.read_text(encoding="utf-8"))
                if isinstance(_d, dict) and isinstance(_d.get("users"), dict):
                    _DATA = _d
            _MTIME = _m
        except Exception as _e:
            print(f"[fasi] 读取学习数据失败({_e}), 使用空档案", flush=True)
        _LOADED = True


def _save():
    global _MTIME
    with LOCK:
        try:
            _STORE.parent.mkdir(parents=True, exist_ok=True)
            _tmp = _STORE.with_suffix(".tmp")
            _tmp.write_text(json.dumps(_DATA, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(_tmp, _STORE)
            try:
                _MTIME = _STORE.stat().st_mtime_ns
            except OSError:
                _MTIME = 0
        except Exception as _e:
            print(f"[fasi] 保存学习数据失败: {_e}", flush=True)


def _rec(uid, create=False):
    with LOCK:
        _load()
        _k = str(uid)
        _r = _DATA["users"].get(_k)
        if _r is None and create:
            _r = {"enabled": None, "autonomy": None, "created": time.time(),
                  "updated": time.time(), "last_active": 0, "turns": 0,
                  "habits": {}, "intents": {}}
            _DATA["users"][_k] = _r
        return _r


def set_owner(uid):
    global _OWNER
    try:
        _OWNER = int(uid or 0)
    except Exception:
        _OWNER = 0


def _default_on(uid):
    """主人默认开启学习模式; 其他管理员需手动 /fasi on"""
    try:
        return int(uid) == _OWNER != 0
    except Exception:
        return False


def is_on(uid):
    _r = _rec(uid)
    if not _r:
        return _default_on(uid)
    return bool(_r.get("enabled")) if _r.get("enabled") is not None else _default_on(uid)


@_exclusive
def set_on(uid, on, autonomy=None):
    _r = _rec(uid, create=True)
    _r["enabled"] = bool(on)
    _r["updated"] = time.time()
    if on and autonomy is None and not _r.get("autonomy"):
        _r["autonomy"] = "high"
    if autonomy:
        _r["autonomy"] = autonomy
    _save()
    return _r


def autonomy(uid):
    _r = _rec(uid, create=True)
    _l = str(_r.get("autonomy") or ("high" if is_on(uid) else "normal")).lower()
    return _l if _l in ("normal", "high") else "high"


def set_autonomy(uid, level):
    _l = str(level or "").lower()
    if _l not in ("normal", "high"):
        return False
    set_on(uid, is_on(uid), autonomy=_l)
    return True


# ==================== 习惯抽取 ====================
def _norm(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s.strip("。.,，!！?？~～;；:：\"'“”‘’")


def _bigrams(s):
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", s.lower())
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


def _similar(a, b):
    _a, _b = _bigrams(a), _bigrams(b)
    if not _a or not _b:
        return 0.0
    return len(_a & _b) / float(len(_a | _b))


def _clauses(text):
    _t = re.sub(r"```[\s\S]*?```", " ", str(text or ""))
    for _c in re.split(r"[。！？!?；;\n]+", _t):
        _c = _norm(_c)
        if not (4 <= len(_c) <= 120):
            continue
        if _c.startswith("/") or re.search(r"https?://|www\.", _c, re.I):
            continue
        # 疑问句/假设句不是规矩: 「你还记得…吗」「如果以后…」都不记
        if re.search(r"(吗|呢|么)$", _c) or re.match(r"^(如果|假如|要是|万一|假设)", _c):
            continue
        _m = _CUE.search(_c)
        # 信号词要在句首附近: 避免把粘贴的文章/聊天记录里碰巧带「以后」的句子当规矩
        if _m and _m.start() <= 24:
            yield _c


def _same_idea(a, b):
    """判断两条习惯是否同一件事: 包含关系直接算; 否则要求极高相似度。
    (阈值不能太低, 否则「用中文」和「用英文」会被当成同一条合并掉)"""
    _a, _b = _norm(a), _norm(b)
    if not _a or not _b:
        return False
    return _a in _b or _b in _a or _similar(_a, _b) >= 0.93


def _put(uid, value, kind="rule", key=""):
    _r = _rec(uid, create=True)
    _v = _norm(value)
    if not _v:
        return None
    _v = _v[:MAX_VALUE]
    _kind = kind if kind in _KIND_ORDER else "rule"
    if not key:
        key = _v[:24]
    _h = _r["habits"]
    # 1) 完全相同且同类 → 命中计数+1
    for _id, _item in _h.items():
        if _item.get("kind") == _kind and _norm(_item.get("value")) == _v:
            _item["hits"] = int(_item.get("hits", 1)) + 1
            _item["updated"] = time.time()
            _r["updated"] = time.time()
            _save()
            return _item
    # 2) 同类且同一件事 → 合并(保留信息更全的那句)
    for _id, _item in list(_h.items()):
        if _item.get("kind") == _kind and _same_idea(_item.get("value", ""), _v):
            if len(_v) > len(_item.get("value", "")):
                _item["value"] = _v
            _item["hits"] = int(_item.get("hits", 1)) + 1
            _item["updated"] = time.time()
            _r["updated"] = time.time()
            _save()
            return _item
    _id = sha1((str(uid) + "|" + _kind + "|" + _v).encode("utf-8")).hexdigest()[:10]
    _h[_id] = {"id": _id, "key": str(key)[:40], "value": _v, "kind": _kind,
               "hits": 1, "created": time.time(), "updated": time.time()}
    _prune_habits(_r)
    _r["updated"] = time.time()
    _save()
    return _h[_id]


def _prune_habits(_r):
    _h = _r.get("habits") or {}
    if len(_h) <= MAX_HABITS:
        return
    # 先淘汰: 非明确规定(rule)、命中少、最久没更新
    _drop = sorted(_h.values(), key=lambda x: (
        1 if x.get("kind") == "rule" else 0,
        int(x.get("hits", 1)),
        float(x.get("updated", 0)),
    ))[:len(_h) - MAX_HABITS]
    for _x in _drop:
        _h.pop(_x.get("id"), None)


@_exclusive
def forget(uid, target):
    """target = 序号(1起) / id / 内容片段; 返回删除条数"""
    _r = _rec(uid)
    if not _r:
        return 0
    _list = sorted(_r.get("habits", {}).values(), key=_sort_key)
    _t = str(target or "").strip()
    _del = []
    if _t and _t in _r.get("habits", {}):
        _del = [_t]          # 先按 id 精确匹配, 避免纯数字 id 被当成序号误删
    elif _t.isdigit():
        _i = int(_t) - 1
        if 0 <= _i < len(_list):
            _del = [_list[_i]["id"]]
    else:
        _del = [_x["id"] for _x in _list if _t and (_t in _x.get("value", "") or _t == _x.get("id"))]
    for _id in _del:
        _r["habits"].pop(_id, None)
    if _del:
        _r["updated"] = time.time()
        _save()
    return len(_del)


def _sort_key(x):
    return (_KIND_ORDER.index(x.get("kind")) if x.get("kind") in _KIND_ORDER else 9,
            -int(x.get("hits", 1)), -float(x.get("updated", 0)))


def _classify_intents(text):
    _t = str(text or "")
    _out = []
    for _name, _pat in _INTENTS.items():
        if re.search(_pat, _t, re.I):
            _out.append(_name)
    return _out


@_exclusive
def observe(uid, text, is_group=False):
    """每收到一条(已授权的)用户消息调用一次: 抽习惯 + 统计场景
    返回是否记录了新习惯(调用方可忽略)"""
    try:
        if not is_on(uid):
            return False
        _t = str(text or "").strip()
        if not _t or _t.startswith("/") or len(_t) > 4000:
            return False
        _r = _rec(uid, create=True)
        _r["turns"] = int(_r.get("turns", 0)) + 1
        _r["last_active"] = time.time()
        _new = False
        for _c in _clauses(_t):
            if _put(uid, _c, kind="rule"):
                _new = True
        for _i in _classify_intents(_t):
            _r["intents"][_i] = min(9999, int(_r["intents"].get(_i, 0)) + 1)
        _r["updated"] = time.time()
        _save()
        # 每 20 轮整理沉淀一次(合并相似/淘汰低价值/归档成知识文件)
        if _r["turns"] % 20 == 0:
            consolidate(uid)
        if _new:
            print(f"[fasi] uid={uid} 学到新习惯(共{len(_r['habits'])}条)", flush=True)
        return _new
    except Exception as _e:
        print(f"[fasi] observe 异常: {_e}", flush=True)
        return False


@_exclusive
def add(uid, value, kind="rule", key=""):
    _r = _rec(uid, create=True)
    _item = _put(uid, value, kind=kind, key=key)
    if _item:
        _r["updated"] = time.time()
        _save()
    return _item


# ==================== 画像 / 提示词 ====================
def _top_intents(_r, n=5):
    _it = []
    for k, v in ((_r or {}).get("intents") or {}).items():
        try:
            _c = int(v)
        except Exception:
            continue
        if _c > 0:
            _it.append((k, _c))
    _it.sort(key=lambda x: -x[1])
    return "、".join(f"{k}({v})" for k, v in _it[:n])


def profile_block(uid, max_chars=PROFILE_MAX):
    """生成注入系统提示的「主人习惯画像」; 未开启返回空串"""
    try:
        if not is_on(uid):
            return ""
        _r = _rec(uid, create=True)
        _h = sorted((_r.get("habits") or {}).values(), key=_sort_key)
        _lines = ["===fasi 学习模式 · 主人习惯画像(自动学习, 持续更新)===",
                  "身份: fasi —— 主人的专属特助, 随叫随到。你对主人越熟, 答得越准。",
                  f"已学习: {len(_h)} 条习惯/规则 · 互动 {int(_r.get('turns', 0))} 轮" +
                  (f" · 高频场景: {_top_intents(_r)}" if _r.get("intents") else "")]
        for _kind in _KIND_ORDER:
            _items = [x for x in _h if x.get("kind") == _kind][:18 if _kind == "rule" else 8]
            if not _items:
                continue
            _lines.append(f"【{_KIND_LABEL[_kind]}】")
            for _x in _items:
                _lines.append(f"- {_x.get('value')}")
        _lines.append("用法: 以上是默认设定, 直接照做, 不要反复确认; "
                      "与主人本轮明确指令冲突时, 以本轮指令为准。")
        _out = "\n".join(_lines)
        if len(_out) <= max_chars:
            return _out
        # 按行截断, 不把一条习惯劈成半句(半句话注入提示词会误导模型)
        _cut = _out[:max_chars]
        _nl = _cut.rfind("\n")
        if _nl > 0:
            _cut = _cut[:_nl]
        return _cut + "\n- …(画像过长已截断, 完整清单用 /fasi list)"
    except Exception:
        return ""


def autonomy_block(uid):
    """自主权提示词(学习模式开启时注入)"""
    try:
        if not is_on(uid):
            return ""
        _lvl = autonomy(uid)
        if _lvl == "high":
            return ("===fasi 特助 · 自主权(高)===\n"
                    "你是 fasi —— 主人的私人特助, 随叫随到, 目标是替主人把事办成, 而不是等指令。\n"
                    "① 能自己判断的直接做, 不要反问「要不要/可以吗/需要我继续吗」;\n"
                    "② 只读/可逆/低风险操作直接执行; 对外发送、删除、踢人、付款等不可逆操作仍先确认一次;\n"
                    "③ 信息不足时用最合理的默认值先推进, 收尾时一句话说明你假设了什么;\n"
                    "④ 任务没做完不交差, 卡住了就换路径, 不空转;\n"
                    "⑤ 每轮结尾给一句「下一步建议」, 主人点头就接着干;\n"
                    "⑥ 发现主人立了新规矩/新偏好(以后/每次/记住/我喜欢/不要…) → 立刻用 learn act=add kind=rule 落库, 别只口头答应;\n"
                    "⑦ 踩过的坑/验证有效的方法 → learn act=add kind=lesson 记一条, 下次别再犯。")
        return ("===fasi 特助 · 自主权(常规)===\n按常规流程执行; 写入类/不可逆操作先向主人确认。")
    except Exception:
        return ""


def snapshot(uid):
    """结构化状态: 给网页端/API 用, 不返回提示词, 只返回可展示的数据"""
    try:
        _r = _rec(uid) or {}
        _h = sorted((_r.get("habits") or {}).values(), key=_sort_key)
        return {
            "on": bool(is_on(uid)),
            "autonomy": autonomy(uid),
            "count": len(_h),
            "turns": int(_r.get("turns") or 0),
            "last_active": float(_r.get("last_active") or 0),
            "intents": dict(_r.get("intents") or {}),
            "habits": [{"id": str(x.get("id") or ""), "kind": str(x.get("kind") or "rule"),
                        "value": str(x.get("value") or ""), "hits": int(x.get("hits") or 1),
                        "updated": float(x.get("updated") or 0)} for x in _h[:120]],
        }
    except Exception as _e:
        print(f"[fasi] snapshot 失败: {_e}", flush=True)
        return {"on": False, "autonomy": "normal", "count": 0, "turns": 0,
                "last_active": 0, "intents": {}, "habits": []}


def status_text(uid):
    _r = _rec(uid)
    _on = is_on(uid)
    _n = len((_r or {}).get("habits") or {})
    _turns = int((_r or {}).get("turns", 0))
    _lvl = autonomy(uid)
    _last = float((_r or {}).get("last_active") or 0)
    _last_s = time.strftime("%m-%d %H:%M", time.localtime(_last)) if _last else "—"
    return (f"fasi 学习模式: {'开启' if _on else '关闭'}\n"
            f"自主权: {'高' if _lvl == 'high' else '常规'}" + ("" if _on else " (未生效)") + "\n" +
            f"已学习习惯: {_n} 条 · 互动 {_turns} 轮\n"
            f"最近活跃: {_last_s}\n"
            f"高频场景: {_top_intents(_r) if _r else '—'}")


def list_text(uid):
    _r = _rec(uid)
    _h = sorted((_r or {}).get("habits", {}).values(), key=_sort_key)
    if not _h:
        return "还没有记录任何习惯。对 fasi 说「以后……」「每次……」「记住……」就会自动记下。"
    _lines = [f"fasi 已学习 {len(_h)} 条:"]
    for _i, _x in enumerate(_h, 1):
        _lines.append(f"{_i}. [{_KIND_LABEL.get(_x.get('kind'), _x.get('kind'))}] {_x.get('value')}"
                      f" (命中{int(_x.get('hits', 1))}次)")
    _lines.append("删除: /fasi forget 序号")
    return "\n".join(_lines)


@_exclusive
def consolidate(uid):
    """整理: 合并相似习惯 → 落一份知识文件; 返回摘要文本"""
    _r = _rec(uid, create=True)
    _h = _r.get("habits") or {}
    _list = sorted(_h.values(), key=_sort_key)
    _merged = 0
    for _i in range(len(_list)):
        for _j in range(len(_list) - 1, _i, -1):
            _a, _b = _list[_i], _list[_j]
            if _a.get("id") not in _h or _b.get("id") not in _h:
                continue
            if _a.get("kind") == _b.get("kind") and _same_idea(_a.get("value", ""), _b.get("value", "")):
                if len(_b.get("value", "")) > len(_a.get("value", "")):
                    _a["value"] = _b["value"]
                _a["hits"] = int(_a.get("hits", 1)) + int(_b.get("hits", 1))
                _a["updated"] = time.time()
                _h.pop(_b.get("id"), None)
                _merged += 1
    _prune_habits(_r)
    _r["updated"] = time.time()
    _save()
    # 归档成知识文件(带 TRIGGER, 可被 RAG 检索; 用专属词避免和每轮直注重复)
    _txt = profile_block(uid, max_chars=100000)
    _archived = False
    if _txt:
        try:
            _KNOW_DIR.mkdir(parents=True, exist_ok=True)
            _p = _KNOW_DIR / f"fasi-habits-{uid}.md"
            _body = ("<!-- TRIGGER: fasi画像|主人偏好档案|个人特助画像 -->\n"
                     f"# fasi 习惯画像 · uid {uid}\n> 更新: {time.strftime('%Y-%m-%d %H:%M')}\n\n"
                     + _txt.replace("===fasi 学习模式 · 主人习惯画像(自动学习, 持续更新)===", "").strip())
            _p.write_text(_body + "\n", encoding="utf-8")
            _archived = True
        except Exception as _e:
            print(f"[fasi] 归档失败: {_e}", flush=True)
    return (f"整理完成: 合并 {_merged} 条, 当前 {len(_r.get('habits') or {})} 条, "
            + ("已归档到 knowledge/self_learned/" if _archived else "归档失败(见日志)"))


def stats(uid):
    _r = _rec(uid)
    return {"enabled": is_on(uid), "autonomy": autonomy(uid),
            "habits": len((_r or {}).get("habits") or {}),
            "turns": int((_r or {}).get("turns", 0)),
            "intents": (_r or {}).get("intents", {})}


# ==================== 命令入口 ====================
def handle_command(uid, arg=""):
    """给 /fasi /learn 用; 返回 (ok, 文本)"""
    _arg = str(arg or "").strip()
    _op, _, _val = _arg.partition(" ")
    _op = _op.lower()
    _val = _val.strip()
    if _op in ("", "status"):
        return True, status_text(uid)
    if _op == "on":
        set_on(uid, True)
        return True, "fasi 学习模式已开启\n从现在起我会记录你的习惯、放大自主权, 随叫随到。"
    if _op == "off":
        set_on(uid, False)
        return True, "fasi 学习模式已关闭(已学的内容保留, 不再自动记录/注入)"
    if _op == "profile":
        _p = profile_block(uid)
        return (True, _p) if _p else (False, "学习模式未开启, 没有画像。先发 /fasi on")
    if _op == "list":
        return True, list_text(uid)
    if _op in ("add", "记住"):
        if not _val:
            return False, "用法: /fasi add 以后回复先给结论再给细节"
        _it = add(uid, _val, kind="rule")
        return (True, f"已记住: {_it['value']}") if _it else (False, "内容为空, 没记")
    if _op == "forget":
        if not _val:
            return False, "用法: /fasi forget 序号(先 /fasi list 看序号)"
        _n = forget(uid, _val)
        return (True, f"已删除 {_n} 条") if _n else (False, "没找到对应习惯")
    if _op == "consolidate":
        return True, consolidate(uid)
    if _op == "autonomy":
        if _val.lower() in ("high", "高"):
            set_autonomy(uid, "high")
            return True, "自主权已调高: 低风险操作直接做, 少反问"
        if _val.lower() in ("normal", "常规", "低"):
            set_autonomy(uid, "normal")
            return True, "自主权已恢复常规: 写入类操作先确认"
        return False, "用法: /fasi autonomy high|normal"
    return False, ("用法: /fasi on|off|status|profile|list|add 内容|forget 序号|"
                   "consolidate|autonomy high|normal")
