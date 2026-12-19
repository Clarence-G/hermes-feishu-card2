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

    async def test_async_subagent_isolates_child_tools_backfills_closed_card_and_sets_reply_anchor(self) -> None:
        reg = TurnContextRegistry()
        req_log: list[tuple[str, str, dict]] = []

        async def _req(method, uri, *, body=None, paths=None, queries=None):
            req_log.append((method, uri, dict(body or {})))
            if uri.endswith("/cards"):
                return FeishuApiResult(ok=True, code=0, data={"card_id": "card_bg_1"})
            return FeishuApiResult(ok=True, code=0, data={})

        tr = MagicMock()
        tr.request_json = AsyncMock(side_effect=_req)
        tr.send_message = AsyncMock(
            return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_dispatch_card_1"})
        )
        tr.reply_message = AsyncMock(
            return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_dispatch_card_1"})
        )
        loop = asyncio.get_running_loop()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_bg",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            loop=loop,
        )
        reg.register_stream(sess, chat_id="oc_bg", turn_id="turn_bg_parent")
        reg.bind_session_id("sess_bg_parent", sess)

        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
            reg.dispatch_hook(
                "on_tool_start",
                {"tool_name": "delegate_task", "args": {"goal": "check disk"}, "session_id": "sess_bg_parent"},
            )
            reg.dispatch_hook(
                "subagent_start",
                {
                    "parent_session_id": "sess_bg_parent",
                    "parent_turn_id": "turn_bg_parent",
                    "child_session_id": "sess_bg_child",
                    "child_role": "leaf",
                    "child_goal": "Check disk usage",
                },
            )
            reg.dispatch_hook(
                "post_tool_call",
                {"tool_name": "delegate_task", "status": "ok", "session_id": "sess_bg_parent"},
            )
            # Child subagent runs internal tools -> MUST be isolated from parent card!
            reg.dispatch_hook(
                "on_tool_start",
                {"tool_name": "terminal", "args": {"command": "find /home"}, "session_id": "sess_bg_child"},
            )
            reg.dispatch_hook(
                "post_tool_call",
                {"tool_name": "terminal", "status": "ok", "session_id": "sess_bg_child"},
            )
            await asyncio.sleep(0.05)

        # Parent card only has delegate_task + 🤖 leaf (no leaked child terminal tools)
        self.assertEqual([e["tool"] for e in sess._tool_entries], ["delegate_task", "🤖 leaf"])

        # Parent card finishes and closes while child is still running in background
        await sess.handle_frame("Dispatched leaf subagent.", finalize=True)
        reg.unregister_stream(sess)
        self.assertEqual(sess.state, StreamState.CLOSED)
        self.assertEqual(sess._tool_entries[1]["status"], "background")

        put_count_before = sum(1 for m, u, _b in req_log if m == "PUT" and u.endswith("/elements/:element_id"))

        # Later, child finishes: must backfill closed parent card in-place AND record reply anchor
        reg.dispatch_hook(
            "subagent_stop",
            {
                "parent_session_id": "sess_bg_parent",
                "parent_turn_id": "turn_bg_parent",
                "child_session_id": "sess_bg_child",
                "child_role": "leaf",
                "child_status": "completed",
                "duration_ms": 133_000,
                "tool_call_history": [{"name": "terminal"}, {"name": "terminal"}],
            },
        )
        await asyncio.sleep(0.05)

        self.assertEqual(sess._tool_entries[1]["status"], "done")
        self.assertIn("2m13s · 2 tools", sess._tool_entries[1]["preview"])
        put_count_after = sum(1 for m, u, _b in req_log if m == "PUT" and u.endswith("/elements/:element_id"))
        self.assertEqual(put_count_after, put_count_before + 1)

        # Follow-up report card pops the parent dispatch card_message_id once as reply anchor
        self.assertEqual(reg.pop_subagent_reply_anchor("oc_bg", None), "om_dispatch_card_1")
        self.assertIsNone(reg.pop_subagent_reply_anchor("oc_bg", None))


if __name__ == "__main__":
    unittest.main()
