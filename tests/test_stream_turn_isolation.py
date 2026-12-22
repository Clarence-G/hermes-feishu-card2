"""Tests for turn_id-based concurrent stream session isolation (stdlib unittest)."""
from __future__ import annotations

import importlib.util
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2 import card_stream as cs_mod  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamManager, StreamState  # noqa: E402


def _settings():
    return SimpleNamespace(
        show_thinking=True,
        show_tool_timeline=True,
        footer_stats=True,
        show_stop_button=True,
        throttle_ms=200,
        panel_throttle_ms=500,
        language="en",
        tool_preview_chars=80,
        tool_preview_max_params=2,
        tool_timeline_max_entries=0,
        thinking_max_chars=0,
        panel_streaming_mode="fixed-window",
        thinking_preview_lines=2,
        completion_notify=False,
        completion_notify_min_seconds=0,
    )


class TurnStreamIsolationTest(unittest.IsolatedAsyncioTestCase):
    def _make_manager(self):
        adapter = SimpleNamespace(
            transport=SimpleNamespace(),
            behavior_settings=_settings(),
            lookup_thread_for_reply=lambda reply_to, explicit_thread_id=None: explicit_thread_id,
            remember_message_thread=lambda *a, **kw: None,
        )
        registry = SimpleNamespace(
            register_stream=lambda *a, **kw: None,
            unregister_stream=lambda *a, **kw: None,
            touch_stream=lambda *a, **kw: None,
            pop_subagent_reply_anchor=lambda *a, **kw: None,
        )
        return CardStreamManager(adapter, registry)

    async def _run_frame(self, mgr, text, *, turn_id=None, thread_id=None, chat_id="oc_1", finalize=False):
        outer_turn = turn_id

        class TrackedSession(cs_mod.CardStreamSession):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.card_id = "card_" + str(outer_turn or "anon")
                self.state = StreamState.STREAMING
                self._handles = []

            async def handle_frame(self, txt, finalize=False):
                self._handles.append((txt, finalize))
                self.full_text = (self.full_text or "") + txt
                if finalize:
                    self.state = StreamState.CLOSED
                return True

        with patch.object(cs_mod, "CardStreamSession", TrackedSession):
            ok = await mgr.handle_stream_frame(
                text, finalize=finalize, chat_id=chat_id, thread_id=thread_id, turn_id=turn_id
            )
        self.assertTrue(ok)

    async def test_concurrent_turns_without_thread_id_do_not_share_card(self):
        mgr = self._make_manager()
        await self._run_frame(mgr, "turn-A first", turn_id="turn-A")
        await self._run_frame(mgr, "turn-B first", turn_id="turn-B")

        sa = mgr._turn_sessions.get("turn-A")
        sb = mgr._turn_sessions.get("turn-B")
        self.assertIsNotNone(sa)
        self.assertIsNotNone(sb)
        self.assertIsNot(sa, sb)
        self.assertEqual(sa._handles, [("turn-A first", False)])
        self.assertEqual(sb._handles, [("turn-B first", False)])

        await self._run_frame(mgr, "turn-B final", turn_id="turn-B", finalize=True)
        self.assertNotIn("turn-B", mgr._turn_sessions)
        self.assertIs(mgr._turn_sessions.get("turn-A"), sa)
        self.assertEqual(sa._handles, [("turn-A first", False)])

        await self._run_frame(mgr, "turn-A more", turn_id="turn-A")
        self.assertEqual(sa._handles, [("turn-A first", False), ("turn-A more", False)])

    async def test_claim_refuses_other_active_owner_but_allows_approval_resume(self):
        mgr = self._make_manager()
        s = SimpleNamespace(state=StreamState.STREAMING, awaiting_approval_resume=False, _owner_turn_id="turn-A")
        self.assertIsNone(mgr._claim_session_for_turn(s, "turn-B"))
        self.assertIs(mgr._claim_session_for_turn(s, "turn-A"), s)
        self.assertIs(mgr._claim_session_for_turn(s, None), s)

        parked = SimpleNamespace(state=StreamState.STREAMING, awaiting_approval_resume=True, _owner_turn_id="turn-old")
        self.assertIs(mgr._claim_session_for_turn(parked, "turn-resume"), parked)
        self.assertEqual(parked._owner_turn_id, "turn-resume")

    async def test_separate_threads_keep_independent_sessions(self):
        mgr = self._make_manager()
        await self._run_frame(mgr, "t1", turn_id="ta", thread_id="om_thread_1")
        await self._run_frame(mgr, "t2", turn_id="tb", thread_id="om_thread_2")
        sa, sb = mgr._turn_sessions["ta"], mgr._turn_sessions["tb"]
        self.assertIsNot(sa, sb)
        self.assertEqual(sa.thread_id, "om_thread_1")
        self.assertEqual(sb.thread_id, "om_thread_2")


class TurnLifecyclePruneCloseTest(unittest.IsolatedAsyncioTestCase):
    def _make_manager(self):
        adapter = SimpleNamespace(
            transport=SimpleNamespace(),
            behavior_settings=SimpleNamespace(
                show_thinking=True, show_tool_timeline=True, footer_stats=True, show_stop_button=True,
                throttle_ms=200, panel_throttle_ms=500, language="en", tool_preview_chars=80,
                tool_preview_max_params=2, tool_timeline_max_entries=0, thinking_max_chars=0,
                panel_streaming_mode="fixed-window", thinking_preview_lines=2,
                completion_notify=False, completion_notify_min_seconds=0,
            ),
            lookup_thread_for_reply=lambda reply_to, explicit_thread_id=None: explicit_thread_id,
            remember_message_thread=lambda *a, **kw: None,
        )
        self.unregistered = []
        registry = SimpleNamespace(
            register_stream=lambda *a, **kw: None,
            unregister_stream=lambda s: self.unregistered.append(s),
            touch_stream=lambda *a, **kw: None,
            pop_subagent_reply_anchor=lambda *a, **kw: None,
        )
        return CardStreamManager(adapter, registry)

    async def test_prune_stale_sessions_keeps_active_turn_only_session(self):
        mgr = self._make_manager()
        s_b = SimpleNamespace(
            state=StreamState.STREAMING,
            _last_activity_at=time.monotonic(),
            _created_at=time.monotonic(),
            _cancel_timers=lambda: None,
        )
        s_a = SimpleNamespace(
            state=StreamState.STREAMING,
            _last_activity_at=time.monotonic(),
            _created_at=time.monotonic(),
            _cancel_timers=lambda: None,
        )
        key = mgr._key("oc_1", "om_thread_1")
        mgr._sessions[key] = s_a
        mgr._turn_sessions = {"turn-A": s_a, "turn-B": s_b}

        mgr._prune_stale_sessions(ttl_s=3600)
        self.assertIn("turn-B", mgr._turn_sessions, "active turn-only Turn B must survive idle pruning")
        self.assertIs(mgr._turn_sessions["turn-B"], s_b)
        self.assertNotIn(s_b, self.unregistered)
        self.assertEqual(s_b.state, StreamState.STREAMING)

        # Also prune turn_map even when _sessions is empty
        mgr._sessions.clear()
        mgr._prune_stale_sessions(ttl_s=3600)
        self.assertIn("turn-B", mgr._turn_sessions)

    async def test_prune_stale_sessions_expires_timed_out_turn_only_session(self):
        mgr = self._make_manager()
        cancelled = []
        s_b = SimpleNamespace(
            state=StreamState.STREAMING,
            _last_activity_at=time.monotonic() - 999.0,
            _created_at=time.monotonic() - 999.0,
            _cancel_timers=lambda: cancelled.append(True),
        )
        mgr._sessions = {}
        mgr._turn_sessions = {"turn-B": s_b}
        mgr._prune_stale_sessions(ttl_s=10.0)
        self.assertNotIn("turn-B", mgr._turn_sessions)
        self.assertEqual(s_b.state, StreamState.CLOSED)
        self.assertEqual(cancelled, [True])
        self.assertIn(s_b, self.unregistered)

    async def test_close_all_closes_and_clears_turn_only_sessions(self):
        mgr = self._make_manager()
        closed_calls = []

        class _Sess:
            state = StreamState.STREAMING
            card_id = "card_B"
            _interrupted = False
            _bg_tasks = []

            def _cancel_timers(self):
                closed_calls.append("cancel_timers")

            async def interrupt(self):
                closed_calls.append("interrupt")
                self.state = StreamState.CLOSED

        sb = _Sess()
        mgr._sessions = {}
        mgr._pending_final_cards = {}
        mgr._turn_sessions = {"turn-B": sb}

        await mgr.close_all()
        self.assertEqual(mgr._turn_sessions, {}, "close_all must clear _turn_sessions")
        self.assertIn("cancel_timers", closed_calls)
        self.assertIn("interrupt", closed_calls)
        self.assertIn(sb, self.unregistered)
        self.assertEqual(sb.state, StreamState.CLOSED)


if __name__ == "__main__":
    unittest.main()
