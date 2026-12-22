"""Tests for pending-final fallback timer protection of busy / approval-paused cards."""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamManager,
    StreamState,
    _SESSION_IDLE_TTL_S,
)


def _session(*, active_tools: dict, awaiting_approval: bool = False):
    return SimpleNamespace(
        state=StreamState.STREAMING,
        _active_tools=active_tools,
        awaiting_approval_resume=awaiting_approval,
        handle_frame=AsyncMock(return_value=True),
        _cancel_timers=lambda: None,
    )


class PendingFinalFallbackGuardTest(unittest.IsolatedAsyncioTestCase):
    def _manager(self):
        mgr = CardStreamManager.__new__(CardStreamManager)
        mgr._pending_final_cards = {}
        mgr._pending_final_timers = {}
        return mgr

    async def test_running_tools_keep_card_open_past_timer(self):
        mgr = self._manager()
        s = _session(active_tools={"terminal": [3]})
        key = ("oc_1", "om_root")
        mgr._pending_final_cards[key] = s
        mgr._schedule_pending_final_fallback(key, s, delay_s=0.05)
        try:
            await asyncio.sleep(0.25)
            self.assertEqual(s.handle_frame.await_count, 0, "timer must not close card while tools are still running")
            self.assertIn(key, mgr._pending_final_cards)
        finally:
            mgr._cancel_pending_final_timer(key)

    async def test_awaiting_approval_keeps_card_open_past_timer(self):
        mgr = self._manager()
        s = _session(active_tools={}, awaiting_approval=True)
        key = ("oc_1", "om_root")
        mgr._pending_final_cards[key] = s
        mgr._schedule_pending_final_fallback(key, s, delay_s=0.05)
        try:
            await asyncio.sleep(0.25)
            self.assertEqual(s.handle_frame.await_count, 0, "timer must not close card while approval is pending")
            self.assertIn(key, mgr._pending_final_cards)
        finally:
            mgr._cancel_pending_final_timer(key)

    async def test_drained_empty_tool_queues_still_close_normally(self):
        # record_tool_end pops queue items but leaves {'terminal': []} in _active_tools;
        # dict truthiness must NOT be mistaken for running tools.
        mgr = self._manager()
        s = _session(active_tools={"terminal": []})
        key = ("oc_1", "om_root")
        mgr._pending_final_cards[key] = s
        mgr._schedule_pending_final_fallback(key, s, delay_s=0.05)
        try:
            await asyncio.sleep(0.2)
            s.handle_frame.assert_awaited_once_with("✅", finalize=True)
            self.assertNotIn(key, mgr._pending_final_cards)
            self.assertNotIn(key, mgr._pending_final_timers)
        finally:
            mgr._cancel_pending_final_timer(key)

    async def test_idle_parked_card_still_closes_normally(self):
        mgr = self._manager()
        s = _session(active_tools={})
        key = ("oc_1", "om_root")
        mgr._pending_final_cards[key] = s
        mgr._schedule_pending_final_fallback(key, s, delay_s=0.05)
        await asyncio.sleep(0.2)
        s.handle_frame.assert_awaited_once_with("✅", finalize=True)
        self.assertNotIn(key, mgr._pending_final_cards)

    async def test_idle_ttl_expired_busy_card_closes_instead_of_rescheduling_forever(self):
        mgr = self._manager()
        s = _session(active_tools={"terminal": [3]}, awaiting_approval=True)
        s._last_activity_at = time.monotonic() - (_SESSION_IDLE_TTL_S + 5.0)
        key = ("oc_1", "om_root")
        mgr._pending_final_cards[key] = s
        mgr._schedule_pending_final_fallback(key, s, delay_s=0.05)
        await asyncio.sleep(0.2)
        s.handle_frame.assert_awaited_once_with("✅", finalize=True)
        self.assertNotIn(key, mgr._pending_final_cards)
        self.assertNotIn(key, mgr._pending_final_timers)


if __name__ == "__main__":
    unittest.main()
