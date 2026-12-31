"""RED/GREEN: cached, low-permission sender display-name resolution on inbound messages."""
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adapter_e2e_mock as _e2e  # noqa: E402

from gateway.config import PlatformConfig  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402

"""RED/GREEN: cached, low-permission sender display-name resolution on inbound messages."""

sys.path.insert(0, str(Path(__file__).resolve().parent))

MockE2ETransport = _e2e.MockE2ETransport

clear_hermes_session_env = _e2e.clear_hermes_session_env

class _TransportWithNames(MockE2ETransport):
    def __init__(self, members=None, fail=False):
        super().__init__()
        self.members = members or []
        self.fail = fail
        self.member_calls = 0
        self.user_calls = 0

    async def get_chat_members(self, chat_id: str) -> FeishuApiResult:
        self.member_calls += 1
        if self.fail:
            return FeishuApiResult(ok=False, code=99991672, msg="no scope")
        return FeishuApiResult(ok=True, code=0, data={"items": list(self.members)})

    async def get_user_info(self, open_id: str) -> FeishuApiResult:
        self.user_calls += 1
        if self.fail:
            return FeishuApiResult(ok=False, code=99991672, msg="no scope")
        return FeishuApiResult(ok=True, code=0, data={"user": {"name": "接口姓名"}})

def _inbound(chat_id: str, sender_id: str, msg_id: str, text: str, mentions=None):
    return types.SimpleNamespace(
        event=types.SimpleNamespace(
            sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id=sender_id)),
            message=types.SimpleNamespace(
                message_id=msg_id,
                chat_id=chat_id,
                chat_type="group",
                message_type="text",
                content=text,
                mentions=[_bot_mention(), *(mentions or [])],
                root_id=None,
                parent_id=None,
            ),
        )
    )

BOT_ID = "ou_bot_e2e"

def _mention(open_id: str, name: str, key: str = "@_user_1"):
    return types.SimpleNamespace(key=key, name=name, id=types.SimpleNamespace(open_id=open_id))

def _bot_mention():
    return _mention(BOT_ID, "HermesE2E", key="@_user_1")

class TestSenderNameResolution(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_hermes_session_env(self)

    def _make_adapter(self, tr, extra=None, plugin_cfg=None):
        base = {
            "app_id": "cli_nm",
            "app_secret": "sec_nm",
            "allowed_users": ["ou_owner", "ou_alice", "ou_bob", "ou_botnm"],
            "group_allowed_chats": ["oc_nm"],
            "require_mention_in_group": False,
        }
        base.update(extra or {})
        adapter = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra=base),
            get_plugin_config=lambda _k, d=None: {"throttle_ms": 0, **(plugin_cfg or {})}.get(_k, d),
            transport=tr,
        )
        adapter._acquire_platform_lock = MagicMock(return_value=True)
        adapter._release_platform_lock = MagicMock()
        adapter.handle_message = AsyncMock()
        return adapter

    async def test_static_user_names_map_resolves_without_api(self):
        tr = _TransportWithNames()
        adapter = self._make_adapter(tr, plugin_cfg={"user_names": {"ou_alice": "闫熠光"}})
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_1", '{"text":"hi"}'))
            evt = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt.source.user_name, "闫熠光")
            self.assertEqual(tr.member_calls, 0)
            self.assertEqual(tr.user_calls, 0)
        finally:
            await adapter.disconnect()

    async def test_mentions_harvest_populates_cache_without_api(self):
        tr = _TransportWithNames()
        adapter = self._make_adapter(tr)
        await adapter.connect()
        try:
            # Alice mentions Bob: we learn Bob's name for free from the event payload.
            await adapter._on_ws_message(
                _inbound("oc_nm", "ou_alice", "om_2", '{"text":"@_user_1 hi"}', mentions=[_mention("ou_bob", "张三", key="@_user_2")])
            )
            calls_after_first = tr.member_calls
            await adapter._on_ws_message(_inbound("oc_nm", "ou_bob", "om_3", '{"text":"hello"}'))
            evt = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt.source.user_name, "张三")
            self.assertEqual(tr.member_calls, calls_after_first, "cached name must not trigger another API call")
        finally:
            await adapter.disconnect()

    async def test_chat_members_fetched_once_and_cached_for_whole_group(self):
        tr = _TransportWithNames(
            members=[
                {"member_id": "ou_alice", "name": "闫熠光"},
                {"member_id": "ou_bob", "name": "张三"},
            ]
        )
        adapter = self._make_adapter(tr)
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_4", '{"text":"a"}'))
            evt1 = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt1.source.user_name, "闫熠光")
            self.assertEqual(tr.member_calls, 1)

            await adapter._on_ws_message(_inbound("oc_nm", "ou_bob", "om_5", '{"text":"b"}'))
            evt2 = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt2.source.user_name, "张三")
            self.assertEqual(tr.member_calls, 1, "second member must be served from the cached group roster")
        finally:
            await adapter.disconnect()

    async def test_lookup_skipped_for_unauthorized_sender(self):
        tr = _TransportWithNames(members=[{"member_id": "ou_stranger", "name": "陌生人"}])
        adapter = self._make_adapter(tr)
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_stranger", "om_6", '{"text":"hi"}'))
            self.assertEqual(tr.member_calls, 0, "must never call Feishu before gating/auth passes")
            self.assertEqual(tr.user_calls, 0)
        finally:
            await adapter.disconnect()

    async def test_lookup_failure_is_negative_cached_and_fail_open(self):
        tr = _TransportWithNames(fail=True)
        adapter = self._make_adapter(tr)
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_7", '{"text":"a"}'))
            evt = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt.source.user_name, "unknown:_alice")
            calls = tr.member_calls + tr.user_calls
            self.assertGreaterEqual(calls, 1)

            await adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_8", '{"text":"b"}'))
            self.assertEqual(tr.member_calls + tr.user_calls, calls, "negative cache must prevent hammering")
        finally:
            await adapter.disconnect()

    async def test_sender_absent_from_roster_never_falls_back_to_contact_api(self):
        """Regression: an open_id missing from the chat roster must get a truthful non-human
        label (never a human name) and must never trigger a contact API lookup."""
        tr = _TransportWithNames(members=[{"member_id": "ou_alice", "name": "闫熠光"}])
        adapter = self._make_adapter(
            tr, {"allowed_users": ["ou_owner", "ou_alice", "ou_bob", "ou_cocobot", "ou_botnm"]}
        )
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_cocobot", "om_9", '{"text":"hi"}'))
            evt = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt.source.user_name, "unknown:ocobot", "bot sender must get a truthful non-human label, never a human name")
            self.assertEqual(tr.user_calls, 0, "must never query contact API for a sender missing from the roster")
        finally:
            await adapter.disconnect()

    async def test_bot_name_learned_from_mention_upgrades_label(self):
        """Once anyone @s a bot, its real name (e.g. CoCo) replaces the fallback label."""
        tr = _TransportWithNames(members=[{"member_id": "ou_alice", "name": "闫熠光"}])
        adapter = self._make_adapter(
            tr, {"allowed_users": ["ou_owner", "ou_alice", "ou_bob", "ou_cocobot", "ou_botnm"]}
        )
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_cocobot", "om_10", '{"text":"hi"}'))
            self.assertEqual(adapter.handle_message.await_args.args[0].source.user_name, "unknown:ocobot")
            # Alice @s CoCo -> free name harvest
            await adapter._on_ws_message(
                _inbound("oc_nm", "ou_alice", "om_11", '{"text":"@_user_2 在吗"}', mentions=[_mention("ou_cocobot", "CoCo", key="@_user_2")])
            )
            await adapter._on_ws_message(_inbound("oc_nm", "ou_cocobot", "om_12", '{"text":"在"}'))
            self.assertEqual(adapter.handle_message.await_args.args[0].source.user_name, "CoCo")
        finally:
            await adapter.disconnect()

    async def test_mention_harvest_works_even_when_message_does_not_at_bot(self):
        """A group message that @s CoCo without @-ing this bot is dropped by mention gating,
        yet must still teach us CoCo's name (zero-API in-memory harvest before gating)."""
        tr = _TransportWithNames(members=[{"member_id": "ou_alice", "name": "闫熠光"}])
        adapter = self._make_adapter(
            tr, {"allowed_users": ["ou_owner", "ou_alice", "ou_bob", "ou_cocobot", "ou_botnm"]}
        )
        await adapter.connect()
        try:
            # Message @s ONLY CoCo (no bot mention) -> dropped by require_mention_in_group
            msg = _inbound("oc_nm", "ou_alice", "om_20", '{"text":"@_user_2 再试试"}',
                           mentions=[_mention("ou_cocobot", "CoCo", key="@_user_2")])
            msg.event.message.mentions = [_mention("ou_cocobot", "CoCo", key="@_user_2")]  # no bot mention
            await adapter._on_ws_message(msg)
            self.assertEqual(adapter.handle_message.await_count, 0, "non-mention group msg must still be dropped")
            # Now CoCo speaks (mentioning the bot) -> should already resolve to CoCo
            await adapter._on_ws_message(_inbound("oc_nm", "ou_cocobot", "om_21", '{"text":"hi"}'))
            self.assertEqual(adapter.handle_message.await_args.args[0].source.user_name, "CoCo")
        finally:
            await adapter.disconnect()

    async def test_failure_backoff_is_per_chat_not_per_sender(self):
        """HIGH#2: when roster fetch fails (e.g. missing scope), N distinct senders in the same
        chat must trigger only ONE Feishu call during the cooldown window."""
        tr = _TransportWithNames(fail=True)
        users = [f"ou_u{i:03d}" for i in range(10)]
        adapter = self._make_adapter(tr, {"allowed_users": ["ou_bot_e2e", *users]})
        await adapter.connect()
        try:
            for i, uid in enumerate(users):
                await adapter._on_ws_message(_inbound("oc_nm", uid, f"om_f{i}", '{"text":"hi"}'))
            self.assertEqual(tr.member_calls, 1, "per-chat failure cooldown must prevent N-sender amplification")
        finally:
            await adapter.disconnect()

    async def test_concurrent_messages_share_single_roster_fetch(self):
        """HIGH#3: concurrent messages in an uncached chat must share one roster call (no stampede)."""
        import asyncio as _aio

        class _SlowTransport(_TransportWithNames):
            async def get_chat_members(self, chat_id: str):
                self.member_calls += 1
                await _aio.sleep(0.05)
                return FeishuApiResult(ok=True, code=0, data={"items": list(self.members)})

        tr = _SlowTransport(members=[{"member_id": "ou_alice", "name": "闫熠光"},
                                     {"member_id": "ou_bob", "name": "张三"}])
        adapter = self._make_adapter(tr)
        await adapter.connect()
        try:
            await _aio.gather(
                adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_c1", '{"text":"a"}')),
                adapter._on_ws_message(_inbound("oc_nm", "ou_bob", "om_c2", '{"text":"b"}')),
            )
            self.assertEqual(tr.member_calls, 1, "single-flight must dedupe concurrent roster fetches")
        finally:
            await adapter.disconnect()

    async def test_failure_in_one_chat_does_not_poison_other_chat(self):
        """MEDIUM#4: a roster failure in chat A must not stop chat B from resolving names."""
        class _PerChatTransport(_TransportWithNames):
            async def get_chat_members(self, chat_id: str):
                self.member_calls += 1
                if chat_id == "oc_bad":
                    return FeishuApiResult(ok=False, code=99991672, msg="no scope")
                return FeishuApiResult(ok=True, code=0, data={"items": [{"member_id": "ou_alice", "name": "闫熠光"}]})

        tr = _PerChatTransport()
        adapter = self._make_adapter(
            tr, {"group_allowed_chats": ["oc_nm", "oc_bad"], "allowed_users": ["ou_alice", "ou_bot_e2e"]}
        )
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_bad", "ou_alice", "om_x1", '{"text":"a"}'))
            self.assertEqual(adapter.handle_message.await_args.args[0].source.user_name, "unknown:_alice")
            await adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_x2", '{"text":"b"}'))
            self.assertEqual(adapter.handle_message.await_args.args[0].source.user_name, "闫熠光")
        finally:
            await adapter.disconnect()

    async def test_dm_never_calls_roster_api(self):
        """MEDIUM#5: 1:1 DM chats must not fetch the chat member roster."""
        tr = _TransportWithNames(members=[{"member_id": "ou_alice", "name": "闫熠光"}])
        adapter = self._make_adapter(tr)
        await adapter.connect()
        try:
            msg = _inbound("oc_dm", "ou_alice", "om_dm1", '{"text":"hi"}')
            msg.event.message.chat_type = "p2p"
            msg.event.message.mentions = []
            await adapter._on_ws_message(msg)
            self.assertEqual(tr.member_calls, 0, "DM must not call get_chat_members")
            self.assertIsNone(adapter.handle_message.await_args.args[0].source.user_name,
                              "unknown DM sender must stay None so core keeps **User ID:**")
        finally:
            await adapter.disconnect()

    async def test_resolve_user_names_disabled_skips_everything(self):
        tr = _TransportWithNames(members=[{"member_id": "ou_alice", "name": "闫熠光"}])
        adapter = self._make_adapter(tr, plugin_cfg={"resolve_user_names": False})
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_nm", "ou_alice", "om_off1", '{"text":"hi"}'))
            self.assertIsNone(adapter.handle_message.await_args.args[0].source.user_name)
            self.assertEqual(tr.member_calls, 0)
        finally:
            await adapter.disconnect()

    async def test_open_id_for_name_unique_reverse_lookup(self):
        tr = _TransportWithNames()
        adapter = self._make_adapter(tr)
        adapter.remember_user_name("ou_alice", "陈逸洋")
        self.assertEqual(adapter.open_id_for_name("陈逸洋"), "ou_alice")
        adapter.remember_user_name("ou_dup", "陈逸洋")
        self.assertIsNone(adapter.open_id_for_name("陈逸洋"), "ambiguous names must not guess")

    def test_parse_str_map_formats(self):
        from hermes_feishu_card2.config import parse_str_map
        self.assertEqual(parse_str_map("ou_a=Alice,ou_b=张三"), {"ou_a": "Alice", "ou_b": "张三"})
        self.assertEqual(parse_str_map('{"ou_a": "Alice"}'), {"ou_a": "Alice"})
        self.assertEqual(parse_str_map({"ou_a": "Alice"}), {"ou_a": "Alice"})
        self.assertEqual(parse_str_map(""), {})

class TestRound2ReviewRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_hermes_session_env(self)


    async def test_non_allowlisted_chat_cannot_poison_name_cache(self):
        """MEDIUM regression: messages from a non-allowlisted group must not write _user_names."""
        tr = _TransportWithNames()
        adapter = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra={
                "app_id": "cli_nm", "app_secret": "sec_nm",
                "allowed_users": ["ou_alice", "ou_bot_e2e"],
                "group_allowed_chats": ["oc_legit"],
            }),
            get_plugin_config=lambda _k, d=None: {"throttle_ms": 0}.get(_k, d),
            transport=tr,
        )
        adapter._acquire_platform_lock = MagicMock(return_value=True)
        adapter._release_platform_lock = MagicMock()
        adapter.handle_message = AsyncMock()
        await adapter.connect()
        try:
            evil = _inbound("oc_evil", "ou_alice", "om_e1", '{"text":"@_user_2 hi"}',
                            mentions=[_mention("ou_evilbot", "FakeBoss", key="@_user_2")])
            evil.event.message.mentions = [_mention("ou_evilbot", "FakeBoss", key="@_user_2")]
            await adapter._on_ws_message(evil)
            self.assertIsNone(adapter.open_id_for_name("FakeBoss"),
                              "non-allowlisted chat must not poison the shared name cache")
        finally:
            await adapter.disconnect()

    def test_truncated_roster_ttl_never_exceeds_base_ttl(self):
        tr = _TransportWithNames()
        adapter = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra={"app_id": "a", "app_secret": "b"}),
            get_plugin_config=lambda k, d=None: {"user_names_ttl_seconds": 60}.get(k, d),
            transport=tr,
        )
        adapter._mark_roster_ok("oc_x", truncated=True)
        fresh, _ = adapter._roster_state("oc_x")
        self.assertTrue(fresh)
        exp = adapter._chat_members_fetched["oc_x"]
        import time as _t
        self.assertLessEqual(exp - _t.monotonic(), 60.5, "truncated TTL must not exceed base TTL")

    def test_sanitize_strips_zero_width_bidi_and_angle_brackets(self):
        self.assertEqual(
            FeishuCard2Adapter._sanitize_display_name("张三\u200b\u202e<at>"),
            "张三at",
        )

if __name__ == "__main__":
    unittest.main()

