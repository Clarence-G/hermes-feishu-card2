"""Stream cards stay with the Hermes session that opened them (stdlib unittest).

Non-topic groups share one ``(chat_id, "")`` route across every user's session, so the route
key alone cannot tell two concurrent turns apart. These cases pin the owner-session checks for
approval-resume rebinding, final-send adoption, ``/stop`` and heartbeat routing.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))
if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2 import card_stream as cs_mod
from hermes_feishu_card2.card_stream import CardStreamManager, StreamState
from test_card_stream import FakeCardKitTransport

CHAT = "oc_group"


def _settings():
    return SimpleNamespace(
        show_thinking=True, show_tool_timeline=True, footer_stats=False, show_stop_button=False,
        throttle_ms=0, panel_throttle_ms=0, language="en", tool_preview_chars=80,
        tool_preview_max_params=2, tool_timeline_max_entries=0, thinking_max_chars=0,
        panel_streaming_mode="fixed-window", thinking_preview_lines=2,
        completion_notify=False, completion_notify_min_seconds=0,
    )


def _manager(tr):
    adapter = SimpleNamespace(
        transport=tr,
        behavior_settings=_settings(),
        lookup_thread_for_reply=lambda reply_to, explicit_thread_id=None: explicit_thread_id,
        remember_message_thread=lambda *a, **k: None,
        lookup_sender_for_message=lambda m: None,
        send=AsyncMock(return_value=SimpleNamespace(success=True)),
    )
    registry = SimpleNamespace(
        register_stream=lambda *a, **k: None,
        unregister_stream=lambda *a, **k: None,
        touch_stream=lambda *a, **k: None,
        pop_subagent_reply_anchor=lambda *a, **k: None,
    )
    return CardStreamManager(adapter, registry)


def _body_puts(tr, card_id):
    return [
        c["body"]["content"]
        for c in tr.calls
        if c["method"] == "PUT" and c["uri"].endswith("/content") and (c.get("paths") or {}).get("card_id") == card_id
    ]


class StreamSessionOwnershipTest(unittest.IsolatedAsyncioTestCase):
    """Each turn frame runs with the turn's ``HERMES_SESSION_KEY`` bound (contextvar)."""

    async def asyncSetUp(self):
        self.current_key = ""
        patcher = patch.object(cs_mod, "_current_session_key", lambda: self.current_key)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tr = FakeCardKitTransport()
        self.mgr = _manager(self.tr)

    async def _frame(self, session_key, turn_id, text, *, finalize=False, reply_to=None):
        self.current_key = session_key
        try:
            return await self.mgr.handle_stream_frame(
                text, finalize=finalize, chat_id=CHAT, reply_to=reply_to or f"om_{turn_id}", turn_id=turn_id,
            )
        finally:
            self.current_key = ""

    async def _a_waiting_for_approval(self):
        await self._frame("sk:alice", "turnA", "A: about to run a command")
        a = self.mgr._turn_sessions["turnA"]
        await a.mark_approval_waiting()
        return a

    async def test_other_session_cannot_take_over_approval_parked_card(self):
        a = await self._a_waiting_for_approval()

        await self._frame("sk:bob", "turnB", "B: my own answer")

        b = self.mgr._turn_sessions["turnB"]
        self.assertIsNot(b, a)
        self.assertEqual(a._owner_turn_id, "turnA")
        self.assertTrue(a.awaiting_approval_resume)
        self.assertEqual(self.tr.card_counter, 2)
        self.assertFalse(any("B: my own answer" in body for body in _body_puts(self.tr, a.card_id)))
        self.assertIs(self.mgr._sessions.get((CHAT, "")), a)

    async def test_same_session_may_resume_approval_parked_card(self):
        a = await self._a_waiting_for_approval()

        await self._frame("sk:alice", "turnA2", "A: approved, continuing")

        self.assertIs(self.mgr._turn_sessions["turnA2"], a)
        self.assertEqual(self.tr.card_counter, 1)

    async def test_unrelated_send_is_not_adopted_into_another_sessions_card(self):
        a = await self._a_waiting_for_approval()

        for caller in ("sk:bob", ""):  # another user's final send; a cron/system send with no turn bound
            self.current_key = caller
            self.assertIsNone(await self.mgr.adopt_final_send(CHAT, "unrelated message"))
        self.assertEqual(a.state, StreamState.STREAMING)
        self.assertTrue(a.awaiting_approval_resume)

        self.current_key = "sk:alice"
        self.assertTrue(await self.mgr.adopt_final_send(CHAT, "A: final answer"))
        self.assertEqual(a.state, StreamState.CLOSED)
        self.assertIn("A: final answer", _body_puts(self.tr, a.card_id)[-1])

    async def test_core_final_send_adopts_by_reply_anchor_after_context_cleared(self):
        # The core sends the turn's final from the adapter after the turn cleared its session vars,
        # with the same reply anchor the stream consumer opened the card with.
        a = await self._a_waiting_for_approval()
        self.current_key = ""
        self.assertIsNone(await self.mgr.adopt_final_send(CHAT, "bob's final", reply_to="om_turnB"))
        self.assertEqual(a.state, StreamState.STREAMING)
        self.assertTrue(await self.mgr.adopt_final_send(CHAT, "A: final answer", reply_to="om_turnA"))
        self.assertEqual(a.state, StreamState.CLOSED)

    async def test_parked_final_card_is_adopted_only_by_its_session(self):
        await self._frame("sk:alice", "turnA", "")
        a = self.mgr._turn_sessions["turnA"]
        await a.record_tool_start("terminal", {"command": "ls"})
        await a.record_tool_end("terminal", result="ok")
        await self._frame("sk:alice", "turnA", "", finalize=True)  # thinking/tool-only turn parks the card
        self.assertIs(self.mgr._pending_final_cards.get((CHAT, "")), a)

        self.current_key = "sk:bob"
        self.assertIsNone(await self.mgr.adopt_final_send(CHAT, "bob's reply"))
        self.assertIs(self.mgr._pending_final_cards.get((CHAT, "")), a)
        self.assertIn((CHAT, ""), self.mgr._pending_final_timers)

        self.current_key = "sk:alice"
        self.assertTrue(await self.mgr.adopt_final_send(CHAT, "A: the answer"))
        self.assertEqual(a.state, StreamState.CLOSED)

    async def test_stop_closes_only_the_requesting_sessions_card(self):
        await self._frame("sk:alice", "turnA", "A body")
        await self._frame("sk:bob", "turnB", "B body")
        a, b = self.mgr._turn_sessions["turnA"], self.mgr._turn_sessions["turnB"]
        self.assertIs(self.mgr._sessions.get((CHAT, "")), a)

        await self.mgr.interrupt_for_chat(CHAT, None, reason="stopped", session_key="sk:bob")

        self.assertEqual(b.state, StreamState.CLOSED)
        self.assertEqual(a.state, StreamState.STREAMING)
        self.assertIs(self.mgr._sessions.get((CHAT, "")), a)

    async def test_adapter_interrupt_forwards_session_key(self):
        from gateway.config import PlatformConfig
        from hermes_feishu_card2.adapter import FeishuCard2Adapter

        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_x", "app_secret": "sec_x"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=FakeCardKitTransport())
        adapter._stream_manager.interrupt_for_chat = AsyncMock()

        await adapter.interrupt_session_activity("sk:bob", CHAT, metadata={"thread_id": None})

        self.assertEqual(adapter._stream_manager.interrupt_for_chat.await_args.kwargs.get("session_key"), "sk:bob")

    async def test_heartbeat_and_footer_target_the_callers_card(self):
        await self._frame("sk:alice", "turnA", "A body")
        await self._frame("sk:bob", "turnB", "B body")
        a, b = self.mgr._turn_sessions["turnA"], self.mgr._turn_sessions["turnB"]

        self.current_key = "sk:bob"
        virtual_id = await self.mgr.update_status_notice(CHAT, "⏳ Working... 2m")
        self.assertTrue(virtual_id)
        self.assertEqual(b._status_notice, "⏳ Working... 2m")
        self.assertEqual(a._status_notice, "")

        self.assertEqual(virtual_id, f"{cs_mod.VIRTUAL_STATUS_MSG_PREFIX}{CHAT}|")  # wire format unchanged
        self.assertTrue(await self.mgr.update_status_notice_by_virtual_id(virtual_id, "⏳ Working... 3m"))
        self.assertEqual(b._status_notice, "⏳ Working... 3m")
        self.assertEqual(a._status_notice, "")

    async def test_unowned_sessions_keep_route_key_behaviour(self):
        await self._frame("", "turnA", "A body")
        a = self.mgr._turn_sessions["turnA"]
        await a.mark_approval_waiting()

        self.current_key = ""
        self.assertTrue(await self.mgr.adopt_final_send(CHAT, "legacy final"))
        self.assertEqual(a.state, StreamState.CLOSED)


if __name__ == "__main__":
    unittest.main()
