"""Tests ensuring omt_ thread_ids resolve to om_ reply anchors instead of new flat topics."""
from __future__ import annotations

import collections
import importlib.util
import sys
import threading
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

from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamManager, CardStreamSession, StreamState  # noqa: E402


def _ok(data=None):
    return SimpleNamespace(ok=True, data=data or {"message_id": "om_out1", "card_id": "c1"}, code=0, msg="")


def _make_adapter():
    adp = FeishuCard2Adapter.__new__(FeishuCard2Adapter)
    adp._cache_lock = threading.RLock()
    adp._max_thread_cache = 2048
    adp._message_threads = collections.OrderedDict()
    adp._thread_reply_anchors = collections.OrderedDict()
    tr = SimpleNamespace(
        reply_message=AsyncMock(return_value=_ok()),
        send_message=AsyncMock(return_value=_ok()),
        request_json=AsyncMock(return_value=_ok({"card_id": "c1"})),
    )
    adp.transport = tr
    return adp, tr


async def test_card_reference_uses_thread_anchor_not_flat_send():
    adp, tr = _make_adapter()
    adp.remember_thread_reply_anchor("omt_abc", "om_root_abc")
    sess = CardStreamSession.__new__(CardStreamSession)
    sess.transport = tr
    sess.reply_to = None
    sess.thread_id = "omt_abc"
    sess.thread_anchor = adp.get_thread_reply_anchor("omt_abc")
    res = await sess._send_card_reference("{}")
    assert res.ok
    tr.reply_message.assert_awaited_once()
    assert tr.reply_message.await_args.args[0] == "om_root_abc"
    assert tr.reply_message.await_args.kwargs["reply_in_thread"] is True
    tr.send_message.assert_not_called()


async def test_dispatch_outbound_uses_thread_reply_anchor_for_omt():
    adp, tr = _make_adapter()
    adp.remember_thread_reply_anchor("omt_xyz", "om_msg_in_xyz")
    res = await adp._dispatch_outbound(
        chat_id="oc_1",
        msg_type="text",
        content='{"text":"hi"}',
        reply_to=None,
        reply_in_thread=False,
        thread_id="omt_xyz",
    )
    assert res.ok
    tr.reply_message.assert_awaited_once()
    assert tr.reply_message.await_args.args[0] == "om_msg_in_xyz"
    assert tr.reply_message.await_args.kwargs["reply_in_thread"] is True
    tr.send_message.assert_not_called()


def test_get_thread_reply_anchor_reverse_lookup_and_legacy():
    adp, _ = _make_adapter()
    adp.remember_message_thread("om_inbound_1", "omt_rev")
    assert adp.get_thread_reply_anchor("omt_rev") == "om_inbound_1"
    assert adp.get_thread_reply_anchor("om_legacy_root") == "om_legacy_root"
    assert adp.get_thread_reply_anchor(None) is None


async def test_handle_stream_frame_binds_by_turn_id_when_thread_omitted():
    existing = CardStreamSession.__new__(CardStreamSession)
    existing.chat_id = "oc_1"
    existing.thread_id = "omt_A"
    existing.state = StreamState.STREAMING
    existing.reply_to = None
    existing.thread_anchor = "om_anc_A"
    existing.awaiting_approval_resume = False
    handled = []

    async def fake_hf(text, finalize=False):
        handled.append((text, finalize))
        return True

    existing.handle_frame = fake_hf
    mgr = CardStreamManager.__new__(CardStreamManager)
    mgr._adapter = SimpleNamespace(transport=SimpleNamespace(), behavior_settings=SimpleNamespace(language="zh"),
                                   get_thread_reply_anchor=lambda _t: "om_anc_A")
    mgr._sessions = {("oc_1", "omt_A"): existing}
    mgr._turn_sessions = {"turn-1": existing}
    mgr._registry = SimpleNamespace(_by_turn_id={"turn-1": existing}, _lock=threading.Lock(), touch_stream=lambda _s: None, unregister_stream=lambda _s: None)
    mgr._prune_stale_sessions = lambda: None
    mgr._touch_registry_session = lambda _s: None
    mgr._pending_final_cards = {}

    async def _noop_flush(_k):
        return None

    mgr._flush_stale_pending_final = _noop_flush
    mgr._cancel_pending_final_timer = lambda _k: None
    ok = await mgr.handle_stream_frame("hi", finalize=False, chat_id="oc_1", thread_id=None, reply_to=None, turn_id="turn-1")
    assert ok is True
    assert handled == [("hi", False)]
    assert ("oc_1", "") not in mgr._sessions
