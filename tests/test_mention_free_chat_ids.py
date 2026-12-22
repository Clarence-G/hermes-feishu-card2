"""Tests for mention_free_chat_ids per-group exemption from global require_mention_in_group."""
from __future__ import annotations

import importlib.util
import sys
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[1]
if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.adapter import FeishuCard2Adapter, MessageType  # noqa: E402
from hermes_feishu_card2.config import resolve_behavior_settings  # noqa: E402


def _ws_data(mid, chat_id="oc_target"):
    msg = SimpleNamespace(
        message_id=mid, chat_id=chat_id, chat_type="group",
        message_type="text", content='{"text":"hi"}',
        root_id=None, parent_id=None, thread_id=None,
        mentions=[],
    )
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_sender"))
    return SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender))


class MentionFreeChatIdsTest(unittest.IsolatedAsyncioTestCase):
    def _adapter(self, settings_map, bot_mentioned=False):
        adp = FeishuCard2Adapter.__new__(FeishuCard2Adapter)
        adp._dedup = SimpleNamespace(is_duplicate=lambda _mid: False)
        adp._bot_open_id = "ou_bot"
        adp._cache_lock = threading.Lock()
        adp._allowed_users = set()
        adp._allowed_chats = set()
        adp.transport = SimpleNamespace(get_message=AsyncMock(), get_chat_info=AsyncMock())
        adp._forum_chat_cache = {}
        adp._message_threads = OrderedDict()
        adp._max_thread_cache = 2048
        adp._chat_types = OrderedDict()
        adp._max_chat_type_cache = 2048
        adp._message_senders = OrderedDict()
        adp._max_sender_cache = 2048
        adp._bot_mentioned = MagicMock(return_value=bot_mentioned)
        adp._is_inbound_fetch_authorized = MagicMock(return_value=True)
        adp.get_chat_info = AsyncMock(return_value={"type": "group"})
        adp._extract_inbound_text = MagicMock(return_value=("hi", MessageType.TEXT, []))
        adp._collect_inbound_media = AsyncMock(return_value=([], [], []))
        adp._fetch_quoted_message_context = AsyncMock(return_value=("", "", False))
        adp.build_source = MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw))
        adp.handle_message = AsyncMock()

        s_obj = resolve_behavior_settings(lambda k, d=None: settings_map.get(k, d))
        cls = type("_MentionFreeAdp", (FeishuCard2Adapter,), {"behavior_settings": property(lambda self: s_obj)})
        adp.__class__ = cls
        return adp

    async def test_global_true_with_exempt_list(self):
        s_map = {
            "require_mention_in_group": True,
            "mention_free_chat_ids": "oc_free1, oc_free2",
        }
        # Exempt chat replies without mention
        adp1 = self._adapter(s_map, bot_mentioned=False)
        await adp1._on_ws_message(_ws_data("om_1", "oc_free1"))
        self.assertIsNotNone(adp1.handle_message.await_args)

        # Non-exempt chat ignored without mention
        adp2 = self._adapter(s_map, bot_mentioned=False)
        await adp2._on_ws_message(_ws_data("om_2", "oc_new_group"))
        self.assertIsNone(adp2.handle_message.await_args)

        # Non-exempt chat accepted WITH mention
        adp3 = self._adapter(s_map, bot_mentioned=True)
        await adp3._on_ws_message(_ws_data("om_3", "oc_new_group"))
        self.assertIsNotNone(adp3.handle_message.await_args)

    async def test_yaml_list_setting_and_global_false_unchanged(self):
        s_map = {"require_mention_in_group": False, "mention_free_chat_ids": ["oc_a", "oc_b"]}
        s_obj = resolve_behavior_settings(lambda k, d=None: s_map.get(k, d))
        self.assertEqual(s_obj.mention_free_chat_ids, "oc_a,oc_b")

        # Global false: non-listed group still auto-replies
        adp = self._adapter(s_map, bot_mentioned=False)
        await adp._on_ws_message(_ws_data("om_4", "oc_any_other"))
        self.assertIsNotNone(adp.handle_message.await_args)


if __name__ == "__main__":
    unittest.main()
