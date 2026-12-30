"""Regression tests for interim commentary folding: rollover, non-commentary gate, IDLE race, panels-off, finalize, dedupe."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adapter_e2e_mock as _e2e  # noqa: E402

from gateway.config import PlatformConfig  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.card_stream import (  # noqa: E402
    StreamState,
    VIRTUAL_INTERIM_MSG_PREFIX,
    VIRTUAL_PROGRESS_MSG_PREFIX,
)

MockE2ETransport = _e2e.MockE2ETransport
clear_hermes_session_env = _e2e.clear_hermes_session_env


def _md_body_writes(tr):
    return [
        c["body"]["content"]
        for c in tr.calls
        if c.get("method") == "PUT"
        and str(c.get("uri", "")).endswith("/elements/:element_id/content")
        and (c.get("paths") or {}).get("element_id") == "md_body"
    ]


def _im_sends(tr):
    return [c for c in tr.calls if c.get("method") in ("IM_SEND", "IM_REPLY")]


def _card_creates(tr):
    return [c for c in tr.calls if c.get("method") == "POST" and c.get("uri") == "/open-apis/cardkit/v1/cards"]


async def _wait_until(pred, timeout_s: float = 1.5) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


class TestInterimReviewRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_hermes_session_env(self)

    def _make_adapter(self, chat_id: str, extra_cfg: dict | None = None):
        tr = MockE2ETransport()
        cfg = PlatformConfig(
            enabled=True,
            extra={"app_id": "cli_rg", "app_secret": "sec_rg", "allowed_users": ["ou_owner"], "group_allowed_chats": [chat_id]},
        )
        overrides = {"throttle_ms": 0, **(extra_cfg or {})}
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: overrides.get(_k, d), transport=tr)
        adapter._acquire_platform_lock = MagicMock(return_value=True)
        adapter._release_platform_lock = MagicMock()
        adapter.handle_message = AsyncMock()
        return adapter, tr

    async def test_must1_interim_after_rollover_falls_back_not_dropped(self):
        adapter, tr = self._make_adapter("oc_r1")
        await adapter.connect()
        try:
            long_text = "A" * 30000
            await adapter.send_stream_frame(long_text, finalize=False, chat_id="oc_r1", reply_to="om_r1")
            sess = adapter._stream_manager._find_active_session("oc_r1", None)
            self.assertIsNotNone(sess)
            self.assertGreater(sess.segment_start_offset, 0, "fixture must have rolled over")
            before = len(_im_sends(tr))
            r = await adapter.send("oc_r1", "rollover 后的口述", metadata={"_interim_send": True})
            self.assertTrue(r.success)
            self.assertFalse(str(r.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            self.assertGreater(len(_im_sends(tr)), before, "must deliver as standalone, never silently drop")
            self.assertEqual(sess._interim_body_parts, [])
        finally:
            await adapter.disconnect()

    async def test_must1_interim_then_rollover_keeps_prefix_accounting(self):
        adapter, tr = self._make_adapter("oc_r2")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("开头", finalize=False, chat_id="oc_r2", reply_to="om_r2")
            await adapter.send("oc_r2", "中间口述一段", metadata={"_interim_send": True})
            long_text = "开头" + "B" * 30000
            await adapter.send_stream_frame(long_text, finalize=False, chat_id="oc_r2")
            await _wait_until(lambda: len(_card_creates(tr)) >= 2)
            sess = adapter._stream_manager._find_active_session("oc_r2", None)
            offset_after = sess.segment_start_offset
            self.assertGreater(offset_after, 0)
            cards_after_rollover = len(_card_creates(tr))
            # Next cumulative frame extends the pure stream text; must NOT reset offset or re-send committed text.
            await adapter.send_stream_frame(long_text + "结尾", finalize=False, chat_id="oc_r2")
            await asyncio.sleep(0.1)
            self.assertGreaterEqual(sess.segment_start_offset, offset_after)
            self.assertLessEqual(len(_card_creates(tr)), cards_after_rollover + 1)
        finally:
            await adapter.disconnect()

    async def test_must2_approval_prompt_interim_not_folded_and_delete_false(self):
        adapter, tr = self._make_adapter("oc_r3")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("执行中", finalize=False, chat_id="oc_r3", reply_to="om_r3")
            sess = adapter._stream_manager._find_active_session("oc_r3", None)
            r = await adapter.send(
                "oc_r3",
                "⚠️ **Approval required** — run `rm -rf`?",
                metadata={"_interim_send": True, "is_approval_prompt": True},
            )
            self.assertTrue(r.success)
            self.assertFalse(str(r.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            self.assertEqual(sess._interim_body_parts, [], "approval prompt must never enter md_body")

            # Ordinary commentary folds, but edit/delete on its virtual id must be honest.
            r2 = await adapter.send("oc_r3", "正常口述", metadata={"_interim_send": True})
            self.assertTrue(str(r2.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            ed = await adapter.edit_message("oc_r3", r2.message_id, "改一下")
            self.assertFalse(ed.success)
            self.assertFalse(await adapter.delete_message("oc_r3", r2.message_id))
        finally:
            await adapter.disconnect()

    async def test_must3_idle_create_race_with_finalize_never_loses_final(self):
        adapter, tr = self._make_adapter("oc_r4")
        await adapter.connect()
        try:
            # Register an IDLE session via empty seed frame.
            await adapter.send_stream_frame("", finalize=False, chat_id="oc_r4", reply_to="om_r4")
            sess = adapter._stream_manager._find_active_session("oc_r4", None)
            self.assertIsNotNone(sess)
            self.assertEqual(sess.state, StreamState.IDLE)

            entered = asyncio.Event()
            release = asyncio.Event()
            orig_create = sess._create_initial_card

            async def slow_create(*a, **kw):
                entered.set()
                await release.wait()
                return await orig_create(*a, **kw)

            sess._create_initial_card = slow_create
            t_append = asyncio.create_task(adapter.send("oc_r4", "中间口述", metadata={"_interim_send": True}))
            await entered.wait()
            t_final = asyncio.create_task(adapter.send_stream_frame("真正的终态答案", finalize=True, chat_id="oc_r4"))
            await asyncio.sleep(0.05)
            release.set()
            await asyncio.gather(t_append, t_final)
            await _wait_until(lambda: sess.state == StreamState.CLOSED)
            self.assertEqual(sess._interim_body_parts, [])
            writes = _md_body_writes(tr)
            if writes:
                self.assertEqual(writes[-1].strip(), "真正的终态答案")
        finally:
            await adapter.disconnect()

    async def test_should1_panels_disabled_still_folds_interim(self):
        adapter, tr = self._make_adapter("oc_r5", {"show_tool_timeline": False, "show_thinking": False})
        await adapter.connect()
        try:
            await adapter.send_stream_frame("开始", finalize=False, chat_id="oc_r5", reply_to="om_r5")
            before = len(_im_sends(tr))
            r = await adapter.send("oc_r5", "面板关闭时的口述", metadata={"_interim_send": True})
            self.assertTrue(str(r.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            self.assertEqual(len(_im_sends(tr)), before)
            self.assertTrue(await _wait_until(lambda: any("面板关闭时的口述" in w for w in _md_body_writes(tr))))
        finally:
            await adapter.disconnect()

    async def test_nit2_checkmark_finalize_clears_interim(self):
        adapter, tr = self._make_adapter("oc_r7")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("", finalize=False, chat_id="oc_r7", reply_to="om_r7")
            await adapter.send("oc_r7", "我先去查一下日志", metadata={"_interim_send": True})
            await adapter.send_stream_frame("✅", finalize=True, chat_id="oc_r7")
            sess = adapter._stream_manager._sessions.get(adapter._stream_manager._key("oc_r7", None))
            if sess is not None:
                self.assertEqual(sess._interim_body_parts, [])
            writes = _md_body_writes(tr)
            if writes:
                self.assertNotIn("我先去查一下日志", writes[-1])
        finally:
            await adapter.disconnect()

    async def test_new1_rollover_with_interim_preserves_all_body_tokens(self):
        """Cross-card integrity: interim prefix must not eat real body chars at rollover."""
        import re

        async def run(chat_id: str, with_interim: bool) -> int:
            adapter, tr = self._make_adapter(chat_id)
            await adapter.connect()
            try:
                await adapter.send_stream_frame("开始", finalize=False, chat_id=chat_id, reply_to=f"om_{chat_id}")
                if with_interim:
                    await adapter.send(chat_id, "中" * 200, metadata={"_interim_send": True})
                body = " ".join(f"[{i:04d}]" for i in range(700))
                await adapter.send_stream_frame("开始" + body, finalize=False, chat_id=chat_id)
                await adapter.send_stream_frame("开始" + body, finalize=True, chat_id=chat_id)
                await _wait_until(lambda: len(_card_creates(tr)) >= 2, timeout_s=3.0)
                await asyncio.sleep(0.2)
                rendered = "\n".join(_md_body_writes(tr))
                seen = set(re.findall(r"\[(\d{4})\]", rendered))
                return sum(1 for i in range(700) if f"{i:04d}" not in seen)
            finally:
                await adapter.disconnect()

        missing_control = await run("oc_n1_ctl", False)
        missing_interim = await run("oc_n1_int", True)
        self.assertLessEqual(
            missing_interim,
            missing_control + 1,
            f"interim prefix ate body tokens at rollover: interim={missing_interim} control={missing_control}",
        )

    async def test_nit3_short_prose_not_dropped_by_substring_dedupe(self):
        adapter, tr = self._make_adapter("oc_r8")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("好的，我现在开始检查日志文件", finalize=False, chat_id="oc_r8", reply_to="om_r8")
            r = await adapter.send("oc_r8", "好的", metadata={"_interim_send": True})
            self.assertTrue(r.success)
            self.assertTrue(
                await _wait_until(lambda: any(w.startswith("好的\n\n好的，我现在开始检查日志文件") for w in _md_body_writes(tr)))
            )
        finally:
            await adapter.disconnect()

    async def test_rev1_interim_progress_overlay_suppressed_not_folded(self):
        """Progress overlay with _interim_send=True must hit VIRTUAL_PROGRESS_MSG_PREFIX, not md_body."""
        adapter, tr = self._make_adapter("oc_rev1")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("正在检索", finalize=False, chat_id="oc_rev1", reply_to="om_rev1")
            sess = adapter._stream_manager._find_active_session("oc_rev1", None)
            self.assertIsNotNone(sess)
            overlay = "🔍 web_search\n```\nkimi card2\n```"
            r = await adapter.send("oc_rev1", overlay, metadata={"_interim_send": True})
            self.assertTrue(r.success)
            self.assertTrue(str(r.message_id).startswith(VIRTUAL_PROGRESS_MSG_PREFIX))
            self.assertEqual(sess._interim_body_parts, [], "progress overlay must never enter interim md_body")
        finally:
            await adapter.disconnect()

    async def test_rev2_oversized_interim_prefix_rollover_no_loop(self):
        """Interim prefix alone exceeding budget must clear parts at rollover, not loop to fallback."""
        adapter, tr = self._make_adapter("oc_rev2")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("短正文", finalize=False, chat_id="oc_rev2", reply_to="om_rev2")
            sess = adapter._stream_manager._find_active_session("oc_rev2", None)
            self.assertIsNotNone(sess)
            # Under _MAX_INTERIM_BODY_CHARS so folding accepts it, but > max_card_bytes in UTF-8.
            r = await adapter.send("oc_rev2", "中" * 20000, metadata={"_interim_send": True})
            self.assertTrue(str(r.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            self.assertEqual(sess.segment_start_offset, 0)
            self.assertTrue(await _wait_until(lambda: len(_card_creates(tr)) >= 2, timeout_s=3.0))
            await asyncio.sleep(0.2)
            self.assertEqual(sess._interim_body_parts, [], "oversized interim prefix must be cleared on rollover")
            self.assertNotEqual(sess.state, StreamState.FALLBACK_STATIC)
            self.assertLessEqual(len(_card_creates(tr)), 2)
        finally:
            await adapter.disconnect()

    async def test_rev2b_interim_cap_falls_back_to_standalone(self):
        """Once the accumulated interim cap is reached, further commentary sends standalone."""
        adapter, tr = self._make_adapter("oc_rev2b")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("执行中", finalize=False, chat_id="oc_rev2b", reply_to="om_rev2b")
            sess = adapter._stream_manager._find_active_session("oc_rev2b", None)
            self.assertIsNotNone(sess)
            r1 = await adapter.send("oc_rev2b", "第一段", metadata={"_interim_send": True})
            self.assertTrue(str(r1.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            sess._interim_body_parts = [f"part-{i}" for i in range(64)]
            before = len(_im_sends(tr))
            r2 = await adapter.send("oc_rev2b", "超出上限的口述", metadata={"_interim_send": True})
            self.assertTrue(r2.success)
            self.assertFalse(str(r2.message_id).startswith(VIRTUAL_INTERIM_MSG_PREFIX))
            self.assertGreater(len(_im_sends(tr)), before, "capped interim must deliver standalone, never drop")
            self.assertEqual(len(sess._interim_body_parts), 64)
        finally:
            await adapter.disconnect()

    async def test_rev3_empty_finalize_clears_interim(self):
        """handle_frame('', finalize=True) must clear interim parts just like '✅'."""
        adapter, tr = self._make_adapter("oc_rev3")
        await adapter.connect()
        try:
            await adapter.send_stream_frame("", finalize=False, chat_id="oc_rev3", reply_to="om_rev3")
            await adapter.send("oc_rev3", "先看一下配置", metadata={"_interim_send": True})
            sess = adapter._stream_manager._find_active_session("oc_rev3", None)
            self.assertIsNotNone(sess)
            self.assertEqual(sess._interim_body_parts, ["先看一下配置"])
            await adapter.send_stream_frame("", finalize=True, chat_id="oc_rev3")
            self.assertEqual(sess._interim_body_parts, [])
            writes = _md_body_writes(tr)
            if writes:
                self.assertNotIn("先看一下配置", writes[-1])
        finally:
            await adapter.disconnect()


if __name__ == "__main__":
    unittest.main()
