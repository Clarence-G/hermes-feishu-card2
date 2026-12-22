"""Review fixes for card_stream: idle prune, approval boundary, fallback dup, CardKit retries (stdlib unittest)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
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

from hermes_feishu_card2.card_stream import CardStreamManager, CardStreamSession, StreamState
from hermes_feishu_card2.transport import FeishuApiResult
from test_card_stream import FakeCardKitTransport

CHAT = "oc_review"
CONTENT_URI = "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content"
ELEMENTS_URI = "/open-apis/cardkit/v1/cards/:card_id/elements"
SETTINGS_URI = "/open-apis/cardkit/v1/cards/:card_id/settings"


async def _no_sleep(_delay: float) -> None:
    return None


def _settings():
    return SimpleNamespace(
        show_thinking=True, show_tool_timeline=True, footer_stats=False, show_stop_button=True,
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
    return CardStreamManager(adapter, registry), adapter


def _calls_for(tr, method, uri, card_id=None):
    return [
        c for c in tr.calls
        if c["method"] == method and c["uri"] == uri
        and (card_id is None or (c.get("paths") or {}).get("card_id") == card_id)
    ]


def _session(tr, **kw):
    kw.setdefault("throttle_ms", 0)
    kw.setdefault("thinking_throttle_ms", 0)
    kw.setdefault("qps_limit", 1000.0)
    return CardStreamSession(transport=tr, chat_id=CHAT, **kw)


class _ScriptedTransport(FakeCardKitTransport):
    """FakeCardKitTransport with per-(method, uri) scripted error codes."""

    def __init__(self) -> None:
        super().__init__()
        self.scripted: dict[tuple[str, str], list[int]] = {}

    async def request_json(self, method, uri, *, body=None, paths=None, queries=None):
        queue = self.scripted.get((method, uri))
        if queue:
            code = queue.pop(0)
            if code:
                self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths, "queries": queries})
                return FeishuApiResult(ok=False, code=code, msg=f"scripted {code}")
        return await super().request_json(method, uri, body=body, paths=paths, queries=queries)


class IdlePruneTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tr = FakeCardKitTransport()
        self.mgr, _ = _manager(self.tr)

    async def _long_tool_session(self):
        await self.mgr.handle_stream_frame("starting a long build", chat_id=CHAT, reply_to="om_a", turn_id="turnA")
        a = self.mgr._turn_sessions["turnA"]
        await a.record_tool_start("terminal", {"command": "make build"})
        return a

    async def test_heartbeat_status_notice_refreshes_activity(self):
        a = await self._long_tool_session()
        a._last_activity_at = time.monotonic() - 31 * 60
        await self.mgr.update_status_notice(CHAT, "⏳ Working... 31m")
        self.assertGreater(a._last_activity_at, time.monotonic() - 5)

    async def test_running_tool_or_approval_session_is_not_pruned(self):
        a = await self._long_tool_session()
        a._last_activity_at = time.monotonic() - 31 * 60
        self.mgr._prune_stale_sessions()
        self.assertEqual(a.state, StreamState.STREAMING)
        self.assertIs(self.mgr._turn_sessions.get("turnA"), a)

        await a.record_tool_end("terminal", result="ok")
        a.awaiting_approval_resume = True
        a._last_activity_at = time.monotonic() - 31 * 60
        self.mgr._prune_stale_sessions()
        self.assertEqual(a.state, StreamState.STREAMING)
        self.assertIs(self.mgr._turn_sessions.get("turnA"), a)

        await self.mgr.handle_stream_frame("build done", chat_id=CHAT, reply_to="om_a", turn_id="turnA")
        self.assertEqual(self.tr.card_counter, 1)

    async def test_stale_prune_really_closes_the_card(self):
        a = await self._long_tool_session()
        await a.record_tool_end("terminal", result="ok")
        self.assertTrue(a._stop_bar_present)
        a._last_activity_at = time.monotonic() - 31 * 60
        self.mgr._prune_stale_sessions()
        self.assertNotIn("turnA", self.mgr._turn_sessions)
        for _ in range(3):
            if a._bg_tasks:
                await asyncio.gather(*list(a._bg_tasks), return_exceptions=True)
        self.assertEqual(a.state, StreamState.CLOSED)
        closes = [
            c for c in _calls_for(self.tr, "PATCH", SETTINGS_URI, a.card_id)
            if json.loads(c["body"]["settings"])["config"]["streaming_mode"] is False
        ]
        self.assertEqual(len(closes), 1)
        self.assertFalse(a._stop_bar_present)


class ApprovalBoundaryTextTest(unittest.IsolatedAsyncioTestCase):
    async def test_answer_mentioning_approval_is_delivered_not_parked(self):
        tr = FakeCardKitTransport()
        mgr, adapter = _manager(tr)
        text = "目前没有等待审批的命令，一切正常。"
        self.assertTrue(await mgr.handle_stream_frame(text, finalize=True, chat_id=CHAT, reply_to="om_a", turn_id="t1"))
        sess = mgr._turn_sessions.get("t1") or mgr._sessions.get((CHAT, ""))
        self.assertIsNone(sess)
        delivered = [c.args[1] for c in adapter.send.await_args_list]
        self.assertTrue(any(text in d for d in delivered), delivered)

    async def test_exact_core_placeholder_still_keeps_card_open(self):
        tr = FakeCardKitTransport()
        mgr, _ = _manager(tr)
        await mgr.handle_stream_frame("", chat_id=CHAT, reply_to="om_a", turn_id="t1")
        sess = mgr._turn_sessions["t1"]
        await sess.record_tool_start("terminal", {"command": "rm -rf build"})
        self.assertTrue(await mgr.handle_stream_frame("⏸ 等待审批中...", finalize=True, chat_id=CHAT, reply_to="om_a", turn_id="t1"))
        self.assertEqual(sess.state, StreamState.STREAMING)
        self.assertTrue(sess.awaiting_approval_resume)


class FallbackNoDuplicateTest(unittest.IsolatedAsyncioTestCase):
    async def test_midstream_fallback_returns_true_and_sends_only_uncommitted_tail(self):
        tr = FakeCardKitTransport()
        sent: list[str] = []

        async def _fallback(cid, chunk, rep, card_json):
            sent.append(chunk)
            return True

        s = _session(tr, fallback_send_fn=_fallback)
        with patch("hermes_feishu_card2.card_stream.asyncio.sleep", side_effect=_no_sleep):
            self.assertTrue(await s.handle_frame("第一段已经流式显示的内容。", finalize=False))
            tr.next_put_codes = [200810, 200810]
            self.assertTrue(await s.handle_frame("第一段已经流式显示的内容。第二段", finalize=False))
            self.assertEqual(s.state, StreamState.FALLBACK_STATIC)
            self.assertTrue(await s.handle_frame("第一段已经流式显示的内容。第二段。完。", finalize=True))
        self.assertEqual(sent, ["第二段。完。"])

    async def test_fallback_resends_everything_when_final_text_diverges(self):
        tr = FakeCardKitTransport()
        sent: list[str] = []

        async def _fallback(cid, chunk, rep, card_json):
            sent.append(chunk)
            return True

        s = _session(tr, fallback_send_fn=_fallback)
        with patch("hermes_feishu_card2.card_stream.asyncio.sleep", side_effect=_no_sleep):
            await s.handle_frame("Draft answer that", finalize=False)
            tr.next_put_codes = [200810, 200810]
            await s.handle_frame("Draft answer that grows", finalize=False)
            await s.handle_frame("Rewritten final.", finalize=True)
        self.assertEqual(sent, ["Rewritten final."])


class CardKitRetryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tr = _ScriptedTransport()
        self.s = _session(self.tr)
        self.sleep_patch = patch("hermes_feishu_card2.card_stream.asyncio.sleep", side_effect=_no_sleep)
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)
        await self.s.handle_frame("body", finalize=False)
        self.tr.calls.clear()

    async def test_post_is_not_retried_on_5xx(self):
        self.tr.scripted[("POST", ELEMENTS_URI)] = [502]
        res = await self.s._post_elements_safe(target_element_id="md_body", elements=[{"tag": "markdown", "content": "x"}])
        self.assertFalse(res.ok)
        self.assertEqual(len(_calls_for(self.tr, "POST", ELEMENTS_URI)), 1)

    async def test_put_5xx_retry_reuses_uuid_with_increasing_sequence(self):
        self.tr.scripted[("PUT", CONTENT_URI)] = [503, 504]
        res = await self.s._put_content_simple("md_body", "body more")
        self.assertTrue(res.ok)
        bodies = [c["body"] for c in _calls_for(self.tr, "PUT", CONTENT_URI)]
        self.assertEqual(len(bodies), 3)
        self.assertEqual(len({b["uuid"] for b in bodies}), 1)
        seqs = [b["sequence"] for b in bodies]
        self.assertEqual(seqs, sorted(set(seqs)))

    async def test_rate_limited_post_is_retried_with_same_uuid(self):
        for code in (429, 99991400):
            self.tr.calls.clear()
            self.tr.scripted[("POST", ELEMENTS_URI)] = [code]
            res = await self.s._post_elements_safe(target_element_id="md_body", elements=[{"tag": "markdown", "content": "x"}])
            self.assertTrue(res.ok, code)
            bodies = [c["body"] for c in _calls_for(self.tr, "POST", ELEMENTS_URI)]
            self.assertEqual(len(bodies), 2, code)
            self.assertEqual(bodies[0]["uuid"], bodies[1]["uuid"])

    async def test_sequence_conflict_replay_keeps_uuid(self):
        self.tr.scripted[("PUT", CONTENT_URI)] = [300317]
        res = await self.s._put_content_simple("md_body", "body more")
        self.assertTrue(res.ok)
        bodies = [c["body"] for c in _calls_for(self.tr, "PUT", CONTENT_URI)]
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]["uuid"], bodies[1]["uuid"])
        self.assertGreater(bodies[1]["sequence"], bodies[0]["sequence"] + 1)


class RateLimitStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limited_midstream_put_skips_tick_instead_of_fallback(self):
        tr = FakeCardKitTransport()
        s = _session(tr)
        with patch("hermes_feishu_card2.card_stream.asyncio.sleep", side_effect=_no_sleep):
            self.assertTrue(await s.handle_frame("part one", finalize=False))
            tr.next_put_codes = [99991400, 99991400, 99991400]
            self.assertTrue(await s.handle_frame("part one two", finalize=False))
            self.assertEqual(s.state, StreamState.STREAMING)
            self.assertFalse(s._used_fallback_static)
            self.assertTrue(await s.handle_frame("part one two three", finalize=True))
        self.assertEqual(s.state, StreamState.CLOSED)
        self.assertFalse(s._used_fallback_static)
        puts = [c["body"]["content"] for c in tr.calls if c["method"] == "PUT" and c["uri"] == CONTENT_URI]
        self.assertEqual(puts[-1], "part one two three")
        self.assertEqual(len(puts), 5)  # 1 ok + 3 rate-limited attempts + final

    async def test_rate_limited_finalize_still_degrades(self):
        tr = FakeCardKitTransport()
        sent: list[str] = []

        async def _fallback(cid, chunk, rep, card_json):
            sent.append(chunk)
            return True

        s = _session(tr, fallback_send_fn=_fallback)
        with patch("hermes_feishu_card2.card_stream.asyncio.sleep", side_effect=_no_sleep):
            await s.handle_frame("part one", finalize=False)
            tr.next_put_codes = [99991400, 99991400, 99991400]
            await s.handle_frame("part one two", finalize=True)
        self.assertTrue(s._used_fallback_static)
        self.assertEqual(sent, [" two"])


if __name__ == "__main__":
    unittest.main()
