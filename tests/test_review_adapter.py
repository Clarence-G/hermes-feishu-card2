"""Review fixes for inbound admission, connect lifecycle and config parsing (stdlib unittest)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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

from gateway.config import PlatformConfig
from hermes_feishu_card2 import config as cfg_mod
from hermes_feishu_card2.adapter import FeishuCard2Adapter
from hermes_feishu_card2.transport import FeishuApiResult
from test_card_stream import FakeCardKitTransport

BOT = "ou_bot_1"


def _ws(*, sender="ou_stranger", chat_id="oc_A", chat_type="group", mid="om_1", mentions=None, text="hi"):
    msg = types.SimpleNamespace(
        message_id=mid, chat_id=chat_id, chat_type=chat_type, message_type="text",
        content=json.dumps({"text": text}), root_id=None, parent_id=None, thread_id=None,
        mentions=mentions if mentions is not None else [],
    )
    snd = types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id=sender))
    return types.SimpleNamespace(event=types.SimpleNamespace(message=msg, sender=snd))


def _bot_mention(open_id=BOT):
    return [types.SimpleNamespace(key="@_user_1", name="Hermes", id=types.SimpleNamespace(open_id=open_id))]


def _adapter(extra=None, settings=None, transport=None):
    cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_review", "app_secret": "sec", **(extra or {})})
    s = dict(settings or {})
    a = FeishuCard2Adapter(cfg, get_plugin_config=lambda k, d=None: s.get(k, d),
                           transport=transport or FakeCardKitTransport())
    a._bot_open_id = BOT
    a.handle_message = AsyncMock()
    return a


class _EnvCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._home = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith("FEISHU_CARD2_") and not k.startswith("GATEWAY_ALLOW")}
        clean["HERMES_HOME"] = self._home.name
        self._env = patch.dict(os.environ, clean, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._home.cleanup()


class AllowAllOnlyCoversDmTest(_EnvCase):
    """P0: allow_all_users must not bypass group_allowed_chats / allowed_users."""

    def _make(self):
        os.environ["FEISHU_CARD2_ALLOW_ALL_USERS"] = "true"
        os.environ["FEISHU_CARD2_GROUP_ALLOWED_CHATS"] = "oc_A"
        a = _adapter()
        # Core _is_user_authorized returns True for everyone once allow_all_env is truthy.
        a.set_authorization_check(lambda *args, **kw: True)
        return a

    async def test_allow_all_does_not_admit_stranger_in_unlisted_group(self):
        a = self._make()
        await a._on_ws_message(_ws(chat_id="oc_B", mentions=_bot_mention()))
        a.handle_message.assert_not_awaited()
        self.assertFalse(a._is_inbound_fetch_authorized(
            sender_open_id="ou_stranger", chat_type="group", chat_id="oc_B"))

    async def test_allow_all_admits_listed_group_and_dm_stranger(self):
        a = self._make()
        await a._on_ws_message(_ws(chat_id="oc_A", mentions=_bot_mention(), mid="om_g"))
        self.assertEqual(a.handle_message.await_count, 1)
        await a._on_ws_message(_ws(chat_id="oc_dm", chat_type="p2p", mid="om_d"))
        self.assertEqual(a.handle_message.await_count, 2)

    async def test_allow_all_group_admits_allowlisted_user_only(self):
        os.environ["FEISHU_CARD2_ALLOW_ALL_USERS"] = "true"
        os.environ["FEISHU_CARD2_ALLOWED_USERS"] = "ou_alice"
        a = _adapter()
        a.set_authorization_check(lambda *args, **kw: True)
        await a._on_ws_message(_ws(chat_id="oc_B", mentions=_bot_mention(), mid="om_s"))
        a.handle_message.assert_not_awaited()
        await a._on_ws_message(_ws(sender="ou_alice", chat_id="oc_B", mentions=_bot_mention(), mid="om_a"))
        a.handle_message.assert_awaited_once()


class AdmissionBoolParsingTest(_EnvCase):
    """P5: admission booleans use the core truthy set (true/1/yes only)."""

    def test_on_is_not_truthy_for_allow_all(self):
        os.environ["FEISHU_CARD2_ALLOW_ALL_USERS"] = "on"
        self.assertFalse(cfg_mod.resolve_credentials(PlatformConfig(enabled=True, extra={})).allow_all_users)
        self.assertFalse(cfg_mod.env_enablement().get("allow_all_users", False))
        for token in ("true", "1", "YES"):
            os.environ["FEISHU_CARD2_ALLOW_ALL_USERS"] = token
            self.assertTrue(cfg_mod.resolve_credentials(PlatformConfig(enabled=True, extra={})).allow_all_users)

    def test_non_admission_bools_keep_on_semantics(self):
        self.assertTrue(cfg_mod.parse_bool("on"))


class ForumCacheLookupFailureTest(unittest.IsolatedAsyncioTestCase):
    """P1: a failed chat lookup must not cache the chat as a non-forum group."""

    async def test_failed_lookup_not_cached_then_topic_detected(self):
        tr = FakeCardKitTransport()
        tr.get_chat_info = AsyncMock(side_effect=[
            FeishuApiResult(ok=False, code=99991400, msg="rate limited"),
            FeishuApiResult(ok=True, code=0, data={"chat_mode": "topic", "name": "T"}),
        ])
        a = _adapter(transport=tr)
        first = await a._canonical_forum_thread_id("oc_T", None, "", "om_root1", True)
        self.assertIsNone(first)
        self.assertNotIn("oc_T", a._forum_chat_cache)
        second = await a._canonical_forum_thread_id("oc_T", None, "", "om_root2", True)
        self.assertEqual(second, "om_root2")
        self.assertTrue(a._forum_chat_cache.get("oc_T"))

    async def test_public_get_chat_info_still_falls_back(self):
        tr = FakeCardKitTransport()
        tr.get_chat_info = AsyncMock(return_value=FeishuApiResult(ok=False, code=1, msg="x"))
        a = _adapter(transport=tr)
        self.assertEqual((await a.get_chat_info("oc_X"))["type"], "group")


class _ProbeTransport(FakeCardKitTransport):
    def __init__(self, results):
        super().__init__()
        self._results = list(results)
        self.probe_calls = 0

    async def probe_bot_info_raw(self):
        self.probe_calls += 1
        return self._results.pop(0) if self._results else None


class BotIdentityLazyRetryTest(_EnvCase):
    """P2: a failed connect-time bot identity probe is retried lazily on inbound."""

    async def test_inbound_reprobe_recovers_mentions(self):
        os.environ["FEISHU_CARD2_GROUP_ALLOWED_CHATS"] = "oc_A"
        tr = _ProbeTransport([None, {"open_id": BOT, "app_name": "Hermes"}])
        a = _adapter(transport=tr)
        a._bot_open_id = ""
        a._acquire_platform_lock = lambda *x: True
        a._release_platform_lock = lambda: None
        self.assertTrue(await a.connect())
        self.assertEqual(a.bot_open_id, "")
        await a._on_ws_message(_ws(chat_id="oc_A", mentions=_bot_mention()))
        self.assertEqual(a.bot_open_id, BOT)
        a.handle_message.assert_awaited_once()
        await a.disconnect()

    async def test_reprobe_is_rate_limited(self):
        os.environ["FEISHU_CARD2_GROUP_ALLOWED_CHATS"] = "oc_A"
        tr = _ProbeTransport([None, None, None])
        a = _adapter(transport=tr)
        a._bot_open_id = ""
        a._acquire_platform_lock = lambda *x: True
        a._release_platform_lock = lambda: None
        await a.connect()
        await a._on_ws_message(_ws(chat_id="oc_A", mentions=_bot_mention(), mid="om_r1"))
        await a._on_ws_message(_ws(chat_id="oc_A", mentions=_bot_mention(), mid="om_r2"))
        self.assertEqual(tr.probe_calls, 2)  # connect + one inbound retry, then backoff
        a.handle_message.assert_not_awaited()
        await a.disconnect()


class InterruptCallsBaseTest(unittest.IsolatedAsyncioTestCase):
    """P2: interrupt_session_activity must set the base interrupt guard."""

    async def test_has_pending_interrupt_after_interrupt(self):
        a = _adapter()
        a._active_sessions["sk"] = asyncio.Event()
        a._stream_manager.interrupt_for_chat = AsyncMock()
        await a.interrupt_session_activity("sk", "oc_x", metadata={"thread_id": "om_t"})
        self.assertTrue(a.has_pending_interrupt("sk"))
        kw = a._stream_manager.interrupt_for_chat.await_args.kwargs
        self.assertEqual(kw["thread_id"], "om_t")

    async def test_stream_interrupt_failure_still_sets_guard(self):
        a = _adapter()
        a._active_sessions["sk"] = asyncio.Event()
        a._stream_manager.interrupt_for_chat = AsyncMock(side_effect=RuntimeError("boom"))
        await a.interrupt_session_activity("sk", "oc_x")
        self.assertTrue(a.has_pending_interrupt("sk"))


class ConnectCancelCleanupTest(unittest.IsolatedAsyncioTestCase):
    """P2: a cancelled connect() releases the transport and the platform lock."""

    async def test_cancel_during_probe_cleans_up(self):
        tr = MagicMock()
        tr.ensure_client = MagicMock()

        async def hang():
            await asyncio.sleep(3600)

        tr.probe_bot_info_raw = AsyncMock(side_effect=hang)
        tr.aclose = AsyncMock()
        tr.stop_ws = MagicMock()
        a = _adapter(transport=tr)
        released = []
        a._acquire_platform_lock = lambda *x: True
        a._release_platform_lock = lambda: released.append(1)
        task = asyncio.ensure_future(a.connect())
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        tr.aclose.assert_awaited()
        self.assertEqual(released, [1])
        self.assertFalse(a._lock_acquired)
        self.assertIsNone(a.transport)


class ClarifyReplyMentionExemptTest(_EnvCase):
    """P2: the clarify requester's plain-text reply bypasses the group @mention gate."""

    async def test_requester_exempt_others_not(self):
        from approval import clarify_gateway as cg

        os.environ["FEISHU_CARD2_GROUP_ALLOWED_CHATS"] = "oc_A"
        a = _adapter()
        src = a.build_source(chat_id="oc_A", chat_type="group", user_id="ou_alice")
        sk = a._source_session_key(src)
        cg.register("clr_review_1", sk, "Q?", ["x", "y"],
                    authority={"requester_id": "ou_alice", "requester_name": "", "chat_type": "group",
                               "approvers": ["*"]})
        self.addCleanup(cg.clear_session, sk)
        cg.mark_awaiting_text("clr_review_1")

        await a._on_ws_message(_ws(sender="ou_bob", chat_id="oc_A", mid="om_b", text="my answer"))
        a.handle_message.assert_not_awaited()
        await a._on_ws_message(_ws(sender="ou_alice", chat_id="oc_A", mid="om_a", text="my answer"))
        a.handle_message.assert_awaited_once()

    async def test_no_pending_clarify_keeps_gate(self):
        os.environ["FEISHU_CARD2_GROUP_ALLOWED_CHATS"] = "oc_A"
        a = _adapter()
        await a._on_ws_message(_ws(sender="ou_alice", chat_id="oc_A", mid="om_n"))
        a.handle_message.assert_not_awaited()


class EventIdDedupTest(_EnvCase):
    """P2: a redelivered event (same header.event_id) is dropped even without a message_id match."""

    async def test_same_event_id_dropped(self):
        a = _adapter()
        first = _ws(chat_id="oc_dm", chat_type="p2p", mid="om_e1")
        first.header = types.SimpleNamespace(event_id="evt_1")
        again = _ws(chat_id="oc_dm", chat_type="p2p", mid="")
        again.header = types.SimpleNamespace(event_id="evt_1")
        a.set_authorization_check(lambda *args, **kw: True)
        await a._on_ws_message(first)
        await a._on_ws_message(again)
        a.handle_message.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
