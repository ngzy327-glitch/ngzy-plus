"""图标顺序点击验证：DOM 去重/编号、AI 结果解析、截图标注、端到端求解与叠加。"""
import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from core.claimers import vbipay_icon as vi


def icon(cx, cy, w=40, h=40, tag="img", src=""):
    return {"x": cx - w // 2, "y": cy - h // 2, "w": w, "h": h,
            "cx": cx, "cy": cy, "tag": tag, "cls": "", "src": src,
            "bg": "", "alt": "", "txt": ""}


class Detect(unittest.TestCase):
    def test_challenge(self):
        for t in ("请依次点击：", "請依次點擊：", "按顺序点击图标", "图标验证",
                  "點選驗證", "click in the correct order", "顺序点击"):
            self.assertTrue(vi.ICON_CHALLENGE_RE.search(t), t)

    def test_normal_page_not_matched(self):
        for t in ("拼手气红包", "点击开启", "恭喜发财，大吉大利", "2 / 2",
                  "领取成功 1.00 USDT", "拖动滑块出现完整的 后就松开"):
            self.assertFalse(vi.ICON_CHALLENGE_RE.search(t), t)

    def test_fail_words(self):
        for t in ("验证失败，请重试", "顺序错误", "驗證失敗"):
            self.assertTrue(vi.ICON_FAIL_RE.search(t), t)


class Dedupe(unittest.TestCase):
    def test_nested_removed(self):
        # div 包 img：中心点相同，只保留面积小的内层 img
        outer = icon(100, 100, 80, 80, "div")
        inner = icon(100, 100, 40, 40, "img")
        self.assertEqual(vi.dedupe_icons([outer, inner]), [inner])

    def test_sorted_by_position(self):
        rows = [icon(300, 200), icon(100, 200), icon(100, 100)]
        out = vi.dedupe_icons(rows)
        self.assertEqual([i["cx"] for i in out], [100, 100, 300])
        self.assertEqual([i["cy"] for i in out], [100, 200, 200])

    def test_nearby_kept(self):
        # 相距 20px 的两个图标不应合并
        self.assertEqual(len(vi.dedupe_icons([icon(100, 100), icon(122, 100)])), 2)


class ParseOrder(unittest.TestCase):
    def test_normal(self):
        self.assertEqual(vi.parse_order({"order": [3, 1, 2]}, 3), [3, 1, 2])

    def test_string_form(self):
        self.assertEqual(vi.parse_order({"order": "[2, 1]"}, 3), [2, 1])

    def test_alt_keys(self):
        self.assertEqual(vi.parse_order({"orders": [1, 2]}, 3), [1, 2])
        self.assertEqual(vi.parse_order({"seq": [2]}, 3), [2])

    def test_invalid_filtered(self):
        self.assertEqual(vi.parse_order({"order": [0, 9, "x", 2, 2, 1.7]}, 3), [2, 1])

    def test_empty(self):
        for d in (None, {}, {"order": []}, {"order": "abc"}, "bad"):
            self.assertEqual(vi.parse_order(d, 3), [])


class Annotate(unittest.TestCase):
    def test_png(self):
        from PIL import Image
        import io
        src = io.BytesIO()
        Image.new("RGB", (200, 120), "white").save(src, "PNG")
        out = vi.annotate(src.getvalue(), [icon(50, 50), icon(150, 50)])
        self.assertTrue(out[:8] == b"\x89PNG\r\n\x1a\n")
        self.assertEqual(Image.open(io.BytesIO(out)).size, (200, 120))


class FakePage:
    """最小 Playwright page 模拟：evaluate 返回采集结果，记录所有点击。"""
    def __init__(self, icons, texts, collect=None):
        self.icons = icons
        self.texts = list(texts)
        self.clicks = []
        self.collect_result = collect
        self.confirm_clicks = 0

    async def evaluate(self, js, *a):
        # 观测用的是短箭头函数；采集 JS 里也含 body.innerText，先判采集
        if "body.innerText" in js and "querySelectorAll" not in js:
            return self.texts.pop(0) if self.texts else ""
        if self.collect_result is not None:
            return self.collect_result
        return json.dumps({"icons": self.icons, "w": 420, "h": 780,
                           "body": "请依次点击： 确定"})

    async def screenshot(self):
        from PIL import Image
        import io
        b = io.BytesIO()
        Image.new("RGB", (420, 780), "white").save(b, "PNG")
        return b.getvalue()

    @property
    def mouse(self):
        page = self
        class M:
            async def click(self, x, y):
                page.clicks.append((round(x), round(y)))
        return M()

    def get_by_text(self, pattern):
        page = self
        class Btn:
            @property
            def first(self):
                return self
            def filter(self, **kw):
                return self
            async def count(self):
                return 1
            async def click(self, **kw):
                page.confirm_clicks += 1
        return Btn()


async def no_sleep(_):
    return None


class Solve(unittest.IsolatedAsyncioTestCase):
    async def test_success(self):
        icons = [icon(100, 400), icon(220, 400), icon(340, 400)]
        # 首轮观测：点击后验证消失
        page = FakePage(icons, ["", "拼手气红包 领取成功"])
        tm = {}
        marks = []
        async def ai(png, prompt):
            self.assertIn('"order"', prompt)
            self.assertNotIn("{{", prompt)
            return {"order": [3, 1, 2]}
        with patch.object(vi.asyncio, "sleep", new=no_sleep):
            ok = await vi.solve_icon_order(page, tm, ai, lambda t, s: marks.append(s))
        self.assertTrue(ok)
        self.assertEqual(len(page.clicks), 3)
        self.assertEqual(page.confirm_clicks, 1)
        self.assertIn("icon_challenge", marks)
        self.assertIn("icon_verified", marks)
        # 顺序：3号(340) → 1号(100) → 2号(220)
        self.assertEqual([c[0] for c in page.clicks][0] // 100, 3)

    async def test_no_order_retries(self):
        icons = [icon(100, 400), icon(220, 400)]
        page = FakePage(icons, [])
        async def ai(png, prompt):
            return {"order": []}
        with patch.object(vi.asyncio, "sleep", new=no_sleep):
            ok = await vi.solve_icon_order(page, tm={}, ai_ask=ai,
                                           mark=lambda t, s: None, rounds=2)
        self.assertFalse(ok)
        self.assertEqual(page.clicks, [])  # 识别不出来绝不瞎点

    async def test_fail_then_success(self):
        icons = [icon(100, 400), icon(220, 400)]
        # 第一轮点完仍显示验证+失败文案 → 换题重试 → 第二轮通过
        page = FakePage(icons, ["请依次点击： 验证失败，请重试", "", "领取成功"])
        calls = []
        async def ai(png, prompt):
            calls.append(1)
            return {"order": [2, 1]}
        with patch.object(vi.asyncio, "sleep", new=no_sleep):
            ok = await vi.solve_icon_order(page, tm={}, ai_ask=ai,
                                           mark=lambda t, s: None, rounds=2)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)

    async def test_ai_exception_retries(self):
        icons = [icon(100, 400), icon(220, 400)]
        page = FakePage(icons, [])
        async def ai(png, prompt):
            raise RuntimeError("boom")
        with patch.object(vi.asyncio, "sleep", new=no_sleep):
            ok = await vi.solve_icon_order(page, tm={}, ai_ask=ai,
                                           mark=lambda t, s: None, rounds=2)
        self.assertFalse(ok)
        self.assertEqual(page.clicks, [])

    async def test_collect_failure(self):
        page = FakePage([], [], collect="not-json")
        with patch.object(vi.asyncio, "sleep", new=no_sleep):
            ok = await vi.solve_icon_order(page, tm={}, ai_ask=AsyncMock(),
                                           mark=lambda t, s: None)
        self.assertFalse(ok)

    async def test_debug_dump_written(self):
        icons = [icon(100, 400), icon(220, 400)]
        page = FakePage(icons, [])
        async def ai(png, prompt):
            return {"order": []}
        with patch.object(vi, "DEBUG_DIR", new="/tmp/test_vbipay_icon_debug"), \
             patch.object(vi.asyncio, "sleep", new=no_sleep):
            ok = await vi.solve_icon_order(page, tm={}, ai_ask=ai,
                                           mark=lambda t, s: None, rounds=1)
        self.assertFalse(ok)
        self.assertTrue(os.path.isdir("/tmp/test_vbipay_icon_debug"))
        self.assertTrue(any(f.endswith(".png") for f in
                            os.listdir("/tmp/test_vbipay_icon_debug")))


class MainLoopIntegration(unittest.IsolatedAsyncioTestCase):
    """主循环：图标验证与滑块可叠加，检测不再直接判失败。"""
    def test_no_unsupported_challenge_left(self):
        src = open(os.path.join(os.path.dirname(vi.__file__), "vbipay.py")).read()
        self.assertNotIn("当前无已验证的处理器", src)
        self.assertIn("solve_icon_order(page, tm, _ai_ask, self._mark)", src)
        self.assertIn("连续验证超过6轮", src)


if __name__ == "__main__":
    unittest.main()
