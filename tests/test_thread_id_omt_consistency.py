"""Tests for canonical omt_ thread_id resolution in topic groups."""
from __future__ import annotations

import asyncio
import collections
import importlib.util
import sys
import threading
import types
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


def _make_adapter(chat_type_by_id: dict[str, str], api_thread_id: str = "omt_thread_A"):
    adapter = FeishuCard2Adapter.__new__(FeishuCard2Adapter)
    adapter._cache_lock = threading.RLock()
    adapter._message_omt = collections.OrderedDict()
    adapter._forum_chat_cache = collections.OrderedDict()
    adapter._chat_types = collections.OrderedDict()

    async def get_chat_info(chat_id: str):
        return {"type": chat_type_by_id.get(chat_id, "group")}

    adapter.get_chat_info = get_chat_info

    async def get_message(mid: str):
        return SimpleNamespace(ok=True, data={"items": [{"thread_id": api_thread_id}]})

    transport = SimpleNamespace(get_message=AsyncMock(side_effect=get_message))
    adapter.transport = transport
    return adapter, transport


async def test_reply_with_native_thread_id_does_not_use_root_id():
    adapter, transport = _make_adapter({"oc_forum": "forum"})
    msg = SimpleNamespace(message_id="om_reply", thread_id="omt_abc", root_id="om_root")
    tid = await adapter._resolve_omt_thread_id(msg, chat_id="oc_forum", message_id="om_reply", is_group=True)
    assert tid == "omt_abc"
    transport.get_message.assert_not_called()


async def test_topic_root_without_ws_thread_id_fetches_omt_and_caches():
    adapter, transport = _make_adapter({"oc_forum": "forum"}, api_thread_id="omt_root_topic")
    msg = SimpleNamespace(message_id="om_root1", thread_id=None, root_id=None)
    t1 = await adapter._resolve_omt_thread_id(msg, chat_id="oc_forum", message_id="om_root1", is_group=True)
    assert t1 == "omt_root_topic"
    # Second lookup served from cache
    t2 = await adapter._resolve_omt_thread_id(msg, chat_id="oc_forum", message_id="om_root1", is_group=True)
    assert t2 == "omt_root_topic"
    assert transport.get_message.await_count == 1


async def test_plain_group_fallback_unchanged():
    adapter, transport = _make_adapter({"oc_plain": "group"})
    # Fake SimpleNamespace without thread_id attribute mirrors non-thread quote reply
    msg = SimpleNamespace(message_id="om_q", root_id="om_root_77", parent_id=None)
    tid = await adapter._resolve_omt_thread_id(msg, chat_id="oc_plain", message_id="om_q", is_group=True)
    assert tid == "om_root_77"
    transport.get_message.assert_not_called()


async def test_dm_returns_none():
    adapter, _ = _make_adapter({})
    msg = SimpleNamespace(message_id="om_dm", thread_id="omt_x", root_id=None)
    assert await adapter._resolve_omt_thread_id(msg, chat_id="oc_dm", message_id="om_dm", is_group=False) is None
