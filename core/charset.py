"""字符归一化库：花式 Unicode → ASCII 字母/数字。

覆盖 1682 种 Unicode 数字字符（100%）+ 全部字母变体，
兼容 60+ 种书写系统，供验证码解题、按钮匹配等场景复用。

归一化优先级（从高到低）：
1. ASCII 快路径
2. 手动映射（Emoji 块、NFKC 覆盖不到的范围）
3. unicodedata.numeric()（全球数字系统万能兜底）
4. NFKC 归一化（数学/花式字母变体）
5. unicodedata.name() 名称推断

运算符归一化：全角 ＋－＊／＝？ → 半角
"""
import re
import unicodedata

# ── 运算符 ──

OPERATORS = {
    "+": lambda a, b: a + b,
    "-": lambda a, b: a - b,
    "−": lambda a, b: a - b,   # U+2212 MINUS SIGN
    "*": lambda a, b: a * b,
    "×": lambda a, b: a * b,
    "✖": lambda a, b: a * b,
    "/": lambda a, b: a / b,
    "÷": lambda a, b: a / b,
}

FULLWIDTH_OP = {
    "＋": "+", "－": "-", "＊": "*", "／": "/",
    "＝": "=", "？": "?",
}

# 运算符字符类（正则用）
OP_CHARS = r"+\-−×✖*/÷＋－＊／"

# 操作数字符类：排除空白、运算符和等式结尾，避免 \S+ 与运算符重叠
# 造成灾难性回溯（长消息会让事件循环 100% CPU 卡死）。
_OPERAND = rf"[^\s{OP_CHARS}=＝?？]+"

# 算式正则（支持半角/全角运算符和等号）
EXPR_RE = re.compile(rf"({_OPERAND})\s*([{OP_CHARS}])\s*({_OPERAND})")
# 链式算式：≥2 个操作数（S + 2 + 0 + 0 = ?），整行一次匹配，
# 避免二元正则只截到尾部两个操作数（旧版把 S+2+0+0 截成 0+0）
MATH_RE = re.compile(rf"(?>({_OPERAND}(?:\s*[{OP_CHARS}]\s*{_OPERAND})+))\s*[=＝]\s*[?？]")


# ── 字符归一化 ──

def normalize_char(ch: str) -> str:
    """单个字符 → ASCII 字母/数字。

    覆盖 Unicode 全部数字字符（1682/1682 = 100%）及所有字母变体。
    """
    # 1) ASCII 快路径
    if ch.isascii() and ch.isalnum():
        return ch.upper()

    cp = ord(ch)

    # 2) 手动映射：Emoji 块字母（NFKC 和 numeric() 都不覆盖）

    # Negative Squared Latin Capital: 🅰(U+1F170)..🅩(U+1F189) → A..Z
    if 0x1F170 <= cp <= 0x1F189:
        return chr(ord("A") + cp - 0x1F170)

    # Negative Circled Latin Capital: 🅐(U+1F150)..🅩(U+1F169) → A..Z
    if 0x1F150 <= cp <= 0x1F169:
        return chr(ord("A") + cp - 0x1F150)

    # Regional Indicator: 🇦(U+1F1E6)..🇿(U+1F1FF) → A..Z
    if 0x1F1E6 <= cp <= 0x1F1FF:
        return chr(ord("A") + cp - 0x1F1E6)

    # 🔟 KEYCAP TEN (U+1F51F)：emoji 块，无 numeric() 值，单独映射 → 10
    # （0️⃣-9️⃣ 是「数字+FE0F+20E3」序列，靠首字符 ASCII 数字命中，无需单独处理）
    if cp == 0x1F51F:
        return "10"

    # 3) 全角运算符 → 半角
    if ch in FULLWIDTH_OP:
        return FULLWIDTH_OP[ch]

    # 4) unicodedata.numeric()：全球 60+ 种书写系统数字万能兜底
    #    阿拉伯 ٠-٩ / 天城文 ०-९ / 泰文 ๐-๙ / CJK 一二三…十百 /
    #    罗马 Ⅰ-Ⅻ / 楔形文字 / 希腊 / 埃塞 / 高棉 / 藏文 / 蒙古 …
    #    放在 NFKC 之前：数值语义优先于字形分解（Ⅲ→3 而非 III）
    nv = unicodedata.numeric(ch, None)
    if nv is not None and nv == int(nv) and 0 <= nv <= 100:
        return str(int(nv))

    # 5) NFKC 归一化（数学粗体/斜体/双线/无衬线/等宽/方框等字母变体）
    nfkc = unicodedata.normalize("NFKC", ch)
    if nfkc != ch:
        result = "".join(c for c in nfkc if c.isascii() and c.isalnum())
        if result:
            return result.upper()

    # 6) unicodedata.name 推断：LATIN CAPITAL LETTER X → X
    try:
        name = unicodedata.name(ch, "")
        for prefix in ("LATIN CAPITAL LETTER ", "LATIN SMALL LETTER ", "DIGIT "):
            if name.startswith(prefix):
                suffix = name[len(prefix):]
                if len(suffix) == 1 and suffix.isalnum():
                    return suffix.upper()
    except ValueError:
        pass

    return ""


def normalize_operand(s: str) -> str:
    """操作数整体归一化（多字符连接）。"""
    return "".join(normalize_char(ch) for ch in s)


# ── 纠偏（形近字符混淆矫正） ──

DIGIT_TO_ALPHA = {"0": "O", "1": "I", "2": "Z", "5": "S", "6": "G", "8": "B"}
ALPHA_TO_DIGIT = {"O": "0", "I": "1", "L": "1", "Z": "2", "S": "5", "G": "6", "B": "8", "D": "0", "Q": "0"}

CONFUSIONS: dict[str, list[str]] = {
    "0": ["O", "D", "Q"], "O": ["0", "D", "Q"],
    "1": ["I", "L", "7", "4"], "I": ["1", "L"], "L": ["1", "I"],
    "4": ["1", "A"], "7": ["1", "T"],
    "2": ["Z"], "Z": ["2"],
    "5": ["S"], "S": ["5"],
    "6": ["G", "B"], "G": ["6"], "B": ["6", "8"],
    "8": ["B", "3"], "3": ["8", "E"],
    "9": ["Q", "G"], "Q": ["9", "O"],
    "D": ["0", "O"], "T": ["7"], "E": ["3"],
}


def coerce(s: str, to_digit: bool) -> str:
    """按目标类型纠偏：to_digit=True 把字母转数字，否则把数字转字母。"""
    table = ALPHA_TO_DIGIT if to_digit else DIGIT_TO_ALPHA
    return "".join(table.get(ch, ch) if (ch.isalpha() if to_digit else ch.isdigit()) else ch for ch in s)


def buttons_are_digit(labels: list[str]) -> bool | None:
    """根据按钮选项判断答案类型：全数字 True / 全字母 False / 无法判断 None。"""
    norm = [normalize_operand(l) for l in labels]
    norm = [n for n in norm if n]
    if not norm:
        return None
    if all(n.isdigit() for n in norm):
        return True
    if all(n.isalpha() for n in norm):
        return False
    return None


# ── 算式求解 ──

def compute(a: str, op: str, b: str) -> str | None:
    """计算 a op b 的结果（数字做算术，字母做拼接）。"""
    if a.isdigit() and b.isdigit():
        fn = OPERATORS.get(op)
        if not fn:
            return None
        try:
            return str(int(fn(int(a), int(b))))
        except (ZeroDivisionError, ValueError):
            return None
    return a + b


_CHAIN_TAIL_RE = re.compile(r"^(.*?)\s*[=＝]\s*[?？]\s*$")


def _parse_chain(expr: str) -> tuple[list[str], list[str]] | None:
    """链式算式 'A + B - C = ?' → (归一化操作数列表, 运算符列表)。

    非「= ?」结尾的链式算式、或中间操作数无法归一化（未解码的 emoji
    占位符）时返回 None。首尾无法归一化的操作数视为行首/行尾装饰
    （🔐 / 💡 等原生 emoji），剥离后再判断。"""
    m = _CHAIN_TAIL_RE.match(expr or "")
    if not m:
        return None
    parts = re.split(rf"\s*([{OP_CHARS}])\s*", m.group(1).strip())
    if len(parts) < 3 or len(parts) % 2 == 0:
        return None
    ops = [normalize_operand(p) for p in parts[0::2]]
    operators = parts[1::2]
    while len(ops) > 1 and not ops[0]:
        ops.pop(0)
        operators.pop(0)
    while len(ops) > 1 and not ops[-1]:
        ops.pop()
        operators.pop()
    if len(ops) < 2 or any(not o for o in ops):
        return None
    return ops, operators


def _compute_chain(ops: list[str], operators: list[str]) -> str | None:
    """链式计算：全数字 → 从左到右算术；含字母且全加号 → 全部拼接。"""
    if all(o.isdigit() for o in ops):
        val = int(ops[0])
        for op, b in zip(operators, ops[1:]):
            fn = OPERATORS.get(FULLWIDTH_OP.get(op, op))
            if not fn:
                return None
            try:
                val = int(fn(val, int(b)))
            except (ZeroDivisionError, ValueError):
                return None
        return str(val)
    if all(FULLWIDTH_OP.get(op, op) == "+" for op in operators):
        return "".join(ops)
    return None


def solve_expr(expr: str) -> str | None:
    """解析算式字符串，返回答案（支持多操作数链式算式）。"""
    chain = _parse_chain(expr)
    if chain:
        res = _compute_chain(*chain)
        if res is not None:
            return res
    m = EXPR_RE.search(expr)
    if not m:
        return None
    raw_a, op, raw_b = m.group(1), m.group(2), m.group(3)
    op = FULLWIDTH_OP.get(op, op)
    a = normalize_operand(raw_a)
    b = normalize_operand(raw_b)
    if not a or not b:
        return None
    return compute(a, op, b)


def solve_expr_with_buttons(expr: str, button_labels: list[str]) -> tuple[str | None, dict[str, str]]:
    """解析算式 + 用按钮选项做验证/纠错。
    返回 (答案, 纠错映射 {原字符: 正确字符})。"""
    btn_set = {normalize_operand(l).upper() for l in button_labels}
    want_digit = buttons_are_digit(button_labels)

    # 链式算式（含「= ?」）：多操作数算术/拼接 + 单字符形近纠错
    chain = _parse_chain(expr)
    if chain:
        ops, operators = chain
        if want_digit is not None:
            ops = [coerce(o, want_digit) for o in ops]
        answer = _compute_chain(ops, operators)
        if answer is not None:
            if answer.upper() in btn_set:
                return answer, {}
            # 形近纠错：先单字符替换，再双字符组合（两个 emoji 同时识错，
            # 如 O+O 都需纠成 0），命中即返回纠错映射
            joined = "".join(ops)
            lens = [len(o) for o in ops]
            subs = [(i, ch, alt) for i, ch in enumerate(joined)
                    for alt in CONFUSIONS.get(ch, [])]

            def _try(items: list[tuple[int, str, str]]):
                var = list(joined)
                for i, _, alt in items:
                    var[i] = alt
                var_ops: list[str] = []
                pos = 0
                for n in lens:
                    var_ops.append("".join(var[pos:pos + n]))
                    pos += n
                ans = _compute_chain(var_ops, operators)
                if ans and ans.upper() in btn_set:
                    return ans, {ch: alt for _, ch, alt in items}
                return None

            for s1 in subs:
                hit = _try([s1])
                if hit:
                    return hit
            for i1 in range(len(subs)):
                for i2 in range(i1 + 1, len(subs)):
                    if subs[i1][0] == subs[i2][0]:
                        continue
                    hit = _try([subs[i1], subs[i2]])
                    if hit:
                        return hit
            return answer, {}

    m = EXPR_RE.search(expr)
    if not m:
        return None, {}
    raw_a, op, raw_b = m.group(1), m.group(2), m.group(3)
    op = FULLWIDTH_OP.get(op, op)
    a = normalize_operand(raw_a)
    b = normalize_operand(raw_b)
    if not a or not b:
        return None, {}

    if want_digit is not None:
        a = coerce(a, want_digit)
        b = coerce(b, want_digit)

    answer = compute(a, op, b)
    if answer and answer.upper() in btn_set:
        return answer, {}

    def _variants(s: str) -> list[str]:
        if len(s) == 1:
            return [s] + CONFUSIONS.get(s, [])
        result = [s]
        for i, ch in enumerate(s):
            for alt in CONFUSIONS.get(ch, []):
                result.append(s[:i] + alt + s[i + 1:])
        return result

    for va in _variants(a):
        for vb in _variants(b):
            ans = compute(va, op, vb)
            if ans and ans.upper() in btn_set:
                corrections: dict[str, str] = {}
                for orig, fixed in zip(a, va):
                    if orig != fixed:
                        corrections[orig] = fixed
                for orig, fixed in zip(b, vb):
                    if orig != fixed:
                        corrections[orig] = fixed
                return ans, corrections

    return answer, {}
