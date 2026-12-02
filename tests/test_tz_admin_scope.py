"""天子 TZ「只给管理员账户开放领取」账号硬门槛回归测试。

覆盖：管理员账户判定（admin 名下 / 无人属 / 子账户 / 字段异常）、
配置热读（account_ids 收窄、enabled 回滚、坏数据兜底、DB 不可用回退）、
以及 grabber 两层分发（claim_remote 快路径 + 兜底分支）确实拦住非管理员账号。
"""
import inspect
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import admin_scope, grabber

LINK = "https://t.me/TZ0597HBbot/tzfl?startapp=eyJpc3N1ZU51bWJlciI6IjIwMjYxMjAyMTA1NTQ4In0="


def _run(*, owner_id=1, settings_owner_id=None, account_id=1,
         claim_enabled=True, modules=None):
    """构造一个最小 RunConfig 替代品。"""
    return SimpleNamespace(
        owner_id=owner_id,
        settings_owner_id=settings_owner_id,
        account_id=account_id,
        claim_enabled=claim_enabled,
        modules=modules if modules is not None else {"tz": True},
        max_attempts=3,
    )


class _ScopeMixin:
    """独立临时配置 + 临时 sqlite，避免用例间缓存/文件互相污染。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "admin_scope.json"
        self.db_path = Path(self.tmp.name) / "hongbao.db"
        con = sqlite3.connect(self.db_path)
        con.execute("CREATE TABLE web_users (id INTEGER, is_admin INTEGER)")
        con.executemany("INSERT INTO web_users VALUES (?, ?)",
                        [(1, 1), (2, 0), (5, 0)])
        con.commit()
        con.close()
        self._write({})
        p1 = patch.object(admin_scope, "CONFIG_PATH", str(self.cfg_path))
        p2 = patch.object(admin_scope, "DB_PATH", self.db_path)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
        admin_scope.invalidate_cache()

    def _write(self, data):
        cfg = {"enabled": True, "admin_owner_ids": [1], "account_ids": []}
        cfg.update(data)
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        admin_scope.invalidate_cache()


class TestAdminAccountAllowed(_ScopeMixin, unittest.TestCase):

    def test_admin_owner_allowed(self):
        """admin 名下账号（owner_id=1, 全局策略）→ 放行。"""
        self.assertTrue(admin_scope.account_allowed(_run()))

    def test_unowned_allowed(self):
        """owner_id 为空（无人属，管理员全局）→ 放行。"""
        self.assertTrue(admin_scope.account_allowed(_run(owner_id=0)))

    def test_sub_account_blocked(self):
        """子账户名下账号（owner_id=5, settings_owner_id=5）→ 拦住。"""
        self.assertFalse(admin_scope.account_allowed(
            _run(owner_id=5, settings_owner_id=5, account_id=42)))

    def test_sub_account_with_null_settings_still_blocked(self):
        """字段异常：子账户 settings_owner_id 意外为 None，仍按 owner_id 拦住。"""
        self.assertFalse(admin_scope.account_allowed(
            _run(owner_id=5, settings_owner_id=None, account_id=42)))

    def test_admin_owner_with_scoped_settings_blocked(self):
        """双重硬门槛：策略归属是 int 时，即便 owner 是 admin 也不放行。"""
        self.assertFalse(admin_scope.account_allowed(
            _run(owner_id=1, settings_owner_id=1)))

    def test_claim_disabled_blocked(self):
        self.assertFalse(admin_scope.account_allowed(_run(claim_enabled=False)))

    def test_account_ids_narrow_to_four_members(self):
        """配置 account_ids=[1,8,9,68] → 只留 4 个 TG 会员号。"""
        self._write({"account_ids": [1, 8, 9, 68]})
        for aid in (1, 8, 9, 68):
            self.assertTrue(admin_scope.account_allowed(
                _run(account_id=aid)), f"会员号 {aid} 应放行")
        for aid in (7, 11, 42):
            self.assertFalse(admin_scope.account_allowed(
                _run(account_id=aid)), f"非会员号 {aid} 应拦截")

    def test_account_ids_bad_values_block_all(self):
        """白名单全是非数字 → 一个都不放行（fail-closed）。"""
        self._write({"account_ids": ["abc", None]})
        self.assertFalse(admin_scope.account_allowed(_run()))

    def test_enabled_false_rolls_back(self):
        """总开关关掉 = 不再按账号过滤，回到旧行为（回滚用）。"""
        self._write({"enabled": False})
        self.assertTrue(admin_scope.account_allowed(
            _run(owner_id=5, settings_owner_id=5, account_id=42)))

    def test_bad_config_falls_back_to_defaults(self):
        self.cfg_path.write_text("{not json", encoding="utf-8")
        admin_scope.invalidate_cache()
        self.assertTrue(admin_scope.account_allowed(_run()))
        self.assertFalse(admin_scope.account_allowed(
            _run(owner_id=5, settings_owner_id=5)))

    def test_db_unavailable_falls_back_to_config(self):
        """DB 读不到时用 admin_owner_ids 兜底，不会把子账户放行。"""
        with patch.object(admin_scope, "DB_PATH",
                          Path(self.tmp.name) / "missing.db"):
            admin_scope.invalidate_cache()
            self.assertTrue(admin_scope.account_allowed(_run()))
            self.assertFalse(admin_scope.account_allowed(
                _run(owner_id=5, settings_owner_id=5)))

    def test_new_admin_in_db_picked_up(self):
        """DB 里新增 is_admin=1 的用户后，其名下账号自动放行。"""
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO web_users VALUES (?, ?)", (9, 1))
        con.commit()
        con.close()
        admin_scope.invalidate_cache()
        self.assertTrue(admin_scope.account_allowed(
            _run(owner_id=9, settings_owner_id=None, account_id=77)))


class TestGrabberGate(_ScopeMixin, unittest.IsolatedAsyncioTestCase):
    """真正调用 claim_remote，确认非管理员账号不会进入 TZ 领取链路。"""

    async def _call(self, run):
        g = grabber.OKPayGrabber.__new__(grabber.OKPayGrabber)
        g.run = run
        g.me = SimpleNamespace(id=999001)
        g._done = set()
        g._inflight = set()
        g._attempts = {}
        g._tz = None
        g._run_tz_direct = AsyncMock(return_value=None)
        rp = SimpleNamespace(kind="tz", webview_url=LINK)
        with patch("core.cache.get", new=AsyncMock(return_value=None)):
            result = await g.claim_remote(-1001234567890, 77, rp, "测试群")
        return result, g._run_tz_direct, g._inflight

    async def test_admin_account_enters_tz(self):
        result, direct, inflight = await self._call(_run())
        self.assertIsNone(result)
        direct.assert_awaited_once()
        self.assertEqual(inflight, set(), "_inflight 必须被清理")

    async def test_sub_account_never_enters_tz(self):
        result, direct, inflight = await self._call(
            _run(owner_id=5, settings_owner_id=5, account_id=42))
        self.assertIsNone(result)
        direct.assert_not_awaited()
        self.assertEqual(inflight, set())

    async def test_module_switch_still_wins(self):
        """模块开关关掉时，管理员账号也不领。"""
        result, direct, _ = await self._call(_run(modules={"tz": False}))
        self.assertIsNone(result)
        direct.assert_not_awaited()

    def test_both_dispatch_paths_have_gate(self):
        """静态兜底：快路径 + 本地兜底分支都要过管理员门槛。"""
        src = inspect.getsource(grabber.OKPayGrabber)
        self.assertGreaterEqual(
            src.count("admin_scope.account_allowed(self.run)"), 2,
            "claim_remote 与本地兜底分支都必须调用账号门槛")


if __name__ == "__main__":
    unittest.main()
