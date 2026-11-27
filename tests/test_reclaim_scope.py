"""人工重领的账号范围：只分发给指定账号（默认登录的账号），不碰子账户账号。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from backend import runner as R


def fake_task():
    t = MagicMock()
    t.done.return_value = False
    return t


def fake_grabber(aid):
    g = SimpleNamespace(
        run=SimpleNamespace(claim_enabled=True, direct_keywords=[],
                            wallet_whitelist=None),
        client=SimpleNamespace(is_connected=lambda: True),
        me=SimpleNamespace(first_name=f"账号{aid}"),
    )
    g.is_member = AsyncMock(return_value=True)
    g.claim_remote = AsyncMock(return_value=SimpleNamespace(
        ok=True, amount="1 USDT", error_reason=None, winner=None, total_s=None))
    g.forget_claim = MagicMock()
    return g


def fake_rp():
    return SimpleNamespace(kind="plain", captcha_expr="", captcha_buttons=[],
                           conditions=[], wallet=None, needs_emoji_decode=False)


class DispatchScope(unittest.IsolatedAsyncioTestCase):
    def _runner(self, ids):
        r = R.Runner()
        r._runs = {i: {"grabber": fake_grabber(i), "task": fake_task()}
                   for i in ids}
        return r

    async def test_on_redpacket_only_selected_accounts(self):
        r = self._runner([1, 2])
        with patch.object(R.cache, "delete", new=AsyncMock()), \
             patch.object(R.cache, "set", new=AsyncMock()), \
             patch.object(R.config, "redpacket_broadcast_channel", 0):
            summary = await r._on_redpacket(
                1, -100123, 999, fake_rp(), "测试群", SimpleNamespace(id=999),
                force=True, account_ids={1})
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0][0], "账号1")
        r._runs[1]["grabber"].claim_remote.assert_awaited_once()
        r._runs[2]["grabber"].claim_remote.assert_not_awaited()

    async def test_on_redpacket_without_scope_dispatches_all(self):
        """正常监控流程不传 account_ids，仍分发全部账号。"""
        r = self._runner([1, 2])
        with patch.object(R.cache, "delete", new=AsyncMock()), \
             patch.object(R.cache, "set", new=AsyncMock()), \
             patch.object(R.config, "redpacket_broadcast_channel", 0):
            summary = await r._on_redpacket(
                1, -100123, 999, fake_rp(), "测试群", SimpleNamespace(id=999),
                force=True)
        self.assertEqual(len(summary), 2)
        r._runs[1]["grabber"].claim_remote.assert_awaited_once()
        r._runs[2]["grabber"].claim_remote.assert_awaited_once()

    async def test_reclaim_latest_limits_scan_and_dispatch(self):
        r = self._runner([1, 2])
        det = r._runs[1]["grabber"]
        det.client.get_entity = AsyncMock(
            return_value=SimpleNamespace(title="测试群"))
        det.client.get_messages = AsyncMock(
            return_value=[SimpleNamespace(id=999)])
        res = SimpleNamespace(ok=True, amount=None, error_reason=None,
                              winner=None, total_s=1.0)
        with patch.object(R, "classify", return_value=fake_rp()), \
             patch.object(R.cache, "delete", new=AsyncMock()), \
             patch.object(R.cache, "get", new=AsyncMock(return_value=None)), \
             patch.object(R.Runner, "_on_redpacket",
                          new=AsyncMock(return_value=[("账号1", res)])) as on_rp, \
             patch.object(R.config, "redpacket_broadcast_channel", 0):
            out = await r.reclaim_latest(-100123, limit=40, max_packets=1,
                                         account_ids={1})
        self.assertEqual(len(out), 1)
        self.assertEqual(on_rp.call_args.kwargs.get("account_ids"), {1})
        det.forget_claim.assert_called_once()
        r._runs[2]["grabber"].forget_claim.assert_not_called()

    async def test_reclaim_latest_no_running_selected_account(self):
        r = self._runner([1, 2])
        with self.assertRaises(RuntimeError) as ctx:
            await r.reclaim_latest(-100123, account_ids={9})
        self.assertIn("没有正在运行的所选账号", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
