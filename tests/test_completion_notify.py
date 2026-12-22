"""Tests for optional post-card completion push notification (stdlib unittest)."""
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
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.card_stream import CardStreamSession  # noqa: E402
from hermes_feishu_card2.config import resolve_behavior_settings  # noqa: E402


def _make_session(transport, *, notify=True, min_seconds=0, lang="zh"):
    sess = CardStreamSession.__new__(CardStreamSession)
    sess.transport = transport
    sess.chat_id = "oc_chat1"
    sess.reply_to = "om_user_msg"
    sess.thread_id = "om_topic_root"
    sess.card_message_id = "om_card_msg"
    sess.card_id = "card_123"
    sess.full_text = "hello"
    sess.language = lang
    sess.initiator_id = "ou_requester"
    sess._interrupted = False
    sess.completion_notify = notify
    sess.completion_notify_min_seconds = min_seconds
    sess._created_at = time.monotonic() - 65.0
    sess._bg_tasks = set()
    sess.loop = asyncio.get_running_loop()
    return sess


def _transport(ok=True):
    tr = SimpleNamespace()
    if isinstance(ok, Exception):
        tr.reply_message = AsyncMock(side_effect=ok)
        tr.send_message = AsyncMock(side_effect=ok)
    else:
        res = SimpleNamespace(ok=ok, code=0 if ok else 500)
        tr.reply_message = AsyncMock(return_value=res)
        tr.send_message = AsyncMock(return_value=res)
    return tr


class CompletionNotifySettingsTest(unittest.TestCase):
    def test_defaults_disabled(self):
        with patch.dict("os.environ", {}, clear=False):
            s = resolve_behavior_settings(lambda key, default=None: default)
        self.assertFalse(s.completion_notify)
        self.assertEqual(s.completion_notify_min_seconds, 0)


class CompletionNotifySendTest(unittest.IsolatedAsyncioTestCase):
    async def test_sends_zh_in_thread_with_mention_and_duration(self):
        tr = _transport()
        sess = _make_session(tr, notify=True, lang="zh")
        sess._schedule_completion_notify()
        await asyncio.gather(*list(sess._bg_tasks))
        tr.reply_message.assert_awaited_once()
        mid, msg_type, content = tr.reply_message.await_args.args[:3]
        kw = tr.reply_message.await_args.kwargs
        text = json.loads(content)["text"]
        self.assertEqual(mid, "om_user_msg")
        self.assertEqual(msg_type, "text")
        self.assertTrue(kw.get("reply_in_thread") is True)
        self.assertIn('<at user_id="ou_requester"></at>', text)
        self.assertIn("✅ 本轮回复结束（用时 1m5s）", text)
        tr.send_message.assert_not_called()

    async def test_sends_en_localized(self):
        tr = _transport()
        sess = _make_session(tr, notify=True, lang="en")
        sess._schedule_completion_notify()
        await asyncio.gather(*list(sess._bg_tasks))
        content = tr.reply_message.await_args.args[2]
        self.assertIn("✅ Reply completed (took 1m5s)", json.loads(content)["text"])

    async def test_falls_back_to_thread_id_anchor_when_reply_to_missing(self):
        tr = _transport()
        sess = _make_session(tr)
        sess.reply_to = None
        sess.thread_id = "om_topic_root"
        sess._schedule_completion_notify()
        await asyncio.gather(*list(sess._bg_tasks))
        self.assertEqual(tr.reply_message.await_args.args[0], "om_topic_root")
        tr.send_message.assert_not_called()

    async def test_skips_interrupted_filtered_or_disabled_turns(self):
        for kw in ({"notify": False}, {"min_seconds": 120}, {"interrupted": True}):
            tr = _transport()
            sess = _make_session(tr, notify=kw.get("notify", True), min_seconds=kw.get("min_seconds", 0))
            if kw.get("interrupted"):
                sess._interrupted = True
            sess._schedule_completion_notify()
            await asyncio.sleep(0.02)
            self.assertEqual(len(sess._bg_tasks), 0)
            tr.reply_message.assert_not_called()
            tr.send_message.assert_not_called()

    async def test_transport_errors_never_propagate(self):
        for result in (_transport(ok=False), _transport(ok=RuntimeError("network down"))):
            sess = _make_session(result)
            sess._schedule_completion_notify()
            await asyncio.gather(*list(sess._bg_tasks))


if __name__ == "__main__":
    unittest.main()
