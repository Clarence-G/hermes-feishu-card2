"""Tests: completed interim assistant commentary folds into live md_body and is replaced at finalize."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adapter_e2e_mock as _e2e  # noqa: E402  (registers hermes_feishu_card2 in sys.modules)

from gateway.config import PlatformConfig  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402

MockE2ETransport = _e2e.MockE2ETransport
clear_hermes_session_env = _e2e.clear_hermes_session_env


def _md_body_writes(tr: MockE2ETransport) -> list[str]:
    out = []
    for c in tr.calls:
        if c.get("method") == "PUT" and str(c.get("uri", "")).endswith("/elements/:element_id/content"):
            if (c.get("paths") or {}).get("element_id") == "md_body":
                out.append(c["body"]["content"])
    return out


def _im_sends(tr: MockE2ETransport) -> list[dict]:
    return [c for c in tr.calls if c.get("method") in ("IM_SEND", "IM_REPLY")]


async def _wait_until(pred, timeout_s: float = 1.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


class TestInterimBody(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_hermes_session_env(self)

    def _make_adapter(self, chat_id: str):
        tr = MockE2ETransport()
        cfg = PlatformConfig(
            enabled=True,
            extra={
                "app_id": "cli_ib",
                "app_secret": "sec_ib",
                "allowed_users": ["ou_owner"],
                "group_allowed_chats": [chat_id],
            },
        )
        adapter = FeishuCard2Adapter(
            cfg,
            get_plugin_config=lambda _k, d=None: {"throttle_ms": 0}.get(_k, d),
            transport=tr,
        )
        adapter._acquire_platform_lock = MagicMock(return_value=True)
        adapter._release_platform_lock = MagicMock()
        adapter.handle_message = AsyncMock()
        return adapter, tr

    async def test_interim_commentary_appends_to_live_body_and_final_replaces(self) -> None:
        adapter, tr = self._make_adapter("oc_ib")
        await adapter.connect()
        try:
            self.assertTrue(
                await adapter.send_stream_frame("先看日志", finalize=False, chat_id="oc_ib", reply_to="om_ib_1")
            )
            baseline_im = len(_im_sends(tr))

            r1 = await adapter.send("oc_ib", "我查到原因是 X", metadata={"_interim_send": True})
            self.assertTrue(r1.success)
            self.assertEqual(len(_im_sends(tr)), baseline_im, "interim prose must not create a standalone card")
            self.assertTrue(await _wait_until(lambda: any("我查到原因是 X" in w for w in _md_body_writes(tr))))

            r2 = await adapter.send("oc_ib", "接着验证 Y", metadata={"_interim_send": True})
            self.assertTrue(r2.success)
            self.assertTrue(await adapter.send_stream_frame("继续排查中", finalize=False, chat_id="oc_ib"))
            await _wait_until(lambda: any("继续排查中" in w and "接着验证 Y" in w for w in _md_body_writes(tr)))
            writes = _md_body_writes(tr)
            self.assertTrue(writes)
            latest = writes[-1]
            self.assertIn("我查到原因是 X", latest)
            self.assertIn("接着验证 Y", latest)
            self.assertIn("继续排查中", latest)
            self.assertLess(latest.index("我查到原因是 X"), latest.index("接着验证 Y"))

            self.assertTrue(
                await adapter.send_stream_frame("最终结论：已修复", finalize=True, chat_id="oc_ib")
            )
            final_writes = _md_body_writes(tr)
            self.assertEqual(final_writes[-1].strip(), "最终结论：已修复")
            self.assertEqual(len(_im_sends(tr)), baseline_im, "no standalone cards for interim prose")
        finally:
            await adapter.disconnect()

    async def test_interim_commentary_without_active_session_falls_back(self) -> None:
        adapter, tr = self._make_adapter("oc_ib2")
        await adapter.connect()
        try:
            r = await adapter.send("oc_ib2", "独立过程说明", metadata={"_interim_send": True})
            self.assertTrue(r.success)
            sends = _im_sends(tr)
            self.assertTrue(any("独立过程说明" in json.dumps(s.get("content", ""), ensure_ascii=False) for s in sends))
        finally:
            await adapter.disconnect()

    async def test_interim_commentary_dedupes_existing_stream_text(self) -> None:
        adapter, tr = self._make_adapter("oc_ib3")
        await adapter.connect()
        try:
            self.assertTrue(
                await adapter.send_stream_frame("重复的一句话", finalize=False, chat_id="oc_ib3", reply_to="om_ib_3")
            )
            r = await adapter.send("oc_ib3", "重复的一句话", metadata={"_interim_send": True})
            self.assertTrue(r.success)
            latest = _md_body_writes(tr)[-1]
            self.assertEqual(latest.count("重复的一句话"), 1)
        finally:
            await adapter.disconnect()


if __name__ == "__main__":
    unittest.main()
