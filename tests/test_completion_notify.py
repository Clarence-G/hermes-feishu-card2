"""Tests for optional post-card completion push notification."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
    sess.reply_to = "om_user_msg"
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
    else:
        tr.reply_message = AsyncMock(return_value=SimpleNamespace(ok=ok, code=0 if ok else 500))
    return tr


def test_settings_default_disabled():
    s = resolve_behavior_settings(lambda key, default=None: default)
    assert s.completion_notify is False
    assert s.completion_notify_min_seconds == 0


async def test_sends_localized_zh_with_duration():
    tr = _transport()
    sess = _make_session(tr, notify=True, lang="zh")
    sess._schedule_completion_notify()
    await asyncio.gather(*list(sess._bg_tasks))
    tr.reply_message.assert_awaited_once()
    mid, msg_type, content = tr.reply_message.await_args.args[:3]
    text = json.loads(content)["text"]
    assert mid == "om_user_msg" and msg_type == "text"
    assert '<at user_id="ou_requester"></at>' in text
    assert "本轮回复结束" in text and "（用时 1m5s）" in text


async def test_sends_localized_en_with_duration():
    tr = _transport()
    sess = _make_session(tr, notify=True, lang="en")
    sess._schedule_completion_notify()
    await asyncio.gather(*list(sess._bg_tasks))
    content = tr.reply_message.await_args.args[2]
    assert "Reply completed (took 1m5s)" in json.loads(content)["text"]


async def test_disabled_or_filtered_turns_send_nothing():
    for kwargs in ({"notify": False}, {"min_seconds": 120}, {"interrupted": True}, {"no_reply": True}):
        tr = _transport()
        sess = _make_session(tr, notify=kwargs.get("notify", True), min_seconds=kwargs.get("min_seconds", 0))
        if kwargs.get("interrupted"):
            sess._interrupted = True
        if kwargs.get("no_reply"):
            sess.reply_to = ""
        sess._schedule_completion_notify()
        await asyncio.sleep(0.02)
        assert len(sess._bg_tasks) == 0
        tr.reply_message.assert_not_called()


async def test_transport_errors_never_propagate():
    for result in (_transport(ok=False), _transport(ok=RuntimeError("network down"))):
        sess = _make_session(result)
        sess._schedule_completion_notify()
        await asyncio.gather(*list(sess._bg_tasks))
