"""Tests for Batch 2 #3: subagent, compaction, approval, and stop lifecycle hooks."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if "hermes_feishu_card2" not in sys.modules:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2",
        REPO_ROOT / "__init__.py",
        submodule_search_locations=[str(REPO_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.card_stream import CardStreamSession, StreamState
from hermes_feishu_card2.transport import FeishuApiResult
from hermes_feishu_card2.turn_registry import TurnContextRegistry


def _make_transport() -> MagicMock:
    tr = MagicMock()
    tr.request_json = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"card_id": "card_hk_1"}))
    tr.send_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_hk_1"}))
    tr.reply_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_hk_1"}))
    return tr


class TestLifecycleHooksV2(unittest.IsolatedAsyncioTestCase):
    async def test_subagent_start_and_stop_update_panel_entries(self) -> None:
        reg = TurnContextRegistry()
        tr = _make_transport()
        loop = asyncio.get_running_loop()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_sa",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=loop,
        )
        reg.register_stream(sess, chat_id="oc_sa", turn_id="turn_parent_1")
        reg.bind_session_id("sess_parent_1", sess)

        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
            reg.dispatch_hook(
                "subagent_start",
                {
                    "parent_session_id": "sess_parent_1",
                    "parent_turn_id": "turn_parent_1",
                    "child_session_id": "sess_child_1",
                    "child_role": "researcher",
                    "child_goal": "Audit gateway hooks",
                },
            )
            await asyncio.sleep(0.05)
            self.assertEqual(len(sess._tool_entries), 1)
            self.assertEqual(sess._tool_entries[0]["tool"], "🤖 researcher")
            self.assertEqual(sess._tool_entries[0]["status"], "running")

            reg.dispatch_hook(
                "subagent_stop",
                {
                    "parent_session_id": "sess_parent_1",
                    "parent_turn_id": "turn_parent_1",
                    "child_session_id": "sess_child_1",
                    "child_role": "researcher",
                    "child_status": "completed",
                    "duration_ms": 12400,
                },
            )
            await asyncio.sleep(0.05)

        self.assertEqual(sess._tool_entries[0]["status"], "done")
        self.assertIn("12s", sess._tool_entries[0]["preview"])

    async def test_post_compaction_rebinds_new_session_id_and_shows_notice(self) -> None:
        reg = TurnContextRegistry()
        tr = _make_transport()
        loop = asyncio.get_running_loop()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_cmp",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=loop,
        )
        reg.register_stream(sess, chat_id="oc_cmp")
        reg.bind_session_id("sess_old", sess)

        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
            reg.dispatch_hook(
                "post_compaction",
                {"session_id": "sess_new", "old_session_id": "sess_old", "kind": "auto"},
            )
            await asyncio.sleep(0.05)
            self.assertIn("Context compacted", sess._status_notice)
            # New session_id must now resolve to the same active stream session.
            self.assertIs(reg.lookup_for_hook({"session_id": "sess_new"}), sess)

    async def test_pre_and_post_approval_hooks_toggle_waiting_state(self) -> None:
        reg = TurnContextRegistry()
        tr = _make_transport()
        loop = asyncio.get_running_loop()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_apr",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=loop,
        )
        reg.register_stream(sess, chat_id="oc_apr", turn_id="turn_apr")

        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
            reg.dispatch_hook("pre_approval_request", {"turn_id": "turn_apr", "command": "rm -rf /tmp/x"})
            await asyncio.sleep(0.05)
            self.assertTrue(sess.awaiting_approval_resume)
            self.assertIn("approval", sess._status_notice.lower())

            reg.dispatch_hook("post_approval_response", {"turn_id": "turn_apr", "decision": "once"})
            await asyncio.sleep(0.05)
            self.assertFalse(sess.awaiting_approval_resume)
            self.assertEqual(sess._status_notice, "")

    async def test_agent_loop_stopped_interrupts_matching_feishu_session_only(self) -> None:
        reg = TurnContextRegistry()
        tr = _make_transport()
        loop = asyncio.get_running_loop()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_stop",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=loop,
        )
        await sess.handle_frame("Working on it...", finalize=False)
        reg.register_stream(sess, chat_id="oc_stop", session_key="sk_stop_1")

        # Event for another platform must NOT touch feishu_card2 session.
        reg.dispatch_hook("agent_loop_stopped", {"session_key": "sk_stop_1", "platform": "telegram", "reason": "stop"})
        await asyncio.sleep(0.05)
        self.assertEqual(sess.state, StreamState.STREAMING)

        # Matching platform interrupts and closes cleanly.
        reg.dispatch_hook("agent_loop_stopped", {"session_key": "sk_stop_1", "platform": "feishu_card2", "reason": "stop"})
        await asyncio.sleep(0.05)
        self.assertEqual(sess.state, StreamState.CLOSED)


if __name__ == "__main__":
    unittest.main()
