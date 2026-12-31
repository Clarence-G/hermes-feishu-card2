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
from hermes_feishu_card2.transport import FeishuApiResult, FeishuTransport  # noqa: E402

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


class TestPR31Rework(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_hermes_session_env(self)

    def _adapter(self, tr=None, extra=None, plugin_cfg=None, connect=False):
        base = {
            "app_id": "cli_nm",
            "app_secret": "sec_nm",
            "allowed_users": ["ou_owner", "ou_alice"],
            "group_allowed_chats": ["oc_a", "oc_b"],
        }
        base.update(extra or {})
        cfg = {"throttle_ms": 0, **(plugin_cfg or {})}
        adapter = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra=base),
            get_plugin_config=lambda k, d=None: cfg.get(k, d),
            transport=tr if tr is not None else _TransportWithNames(),
        )
        adapter._acquire_platform_lock = MagicMock(return_value=True)
        adapter._release_platform_lock = MagicMock()
        adapter.handle_message = AsyncMock()
        return adapter

    async def test_allow_all_users_does_not_bypass_harvest_authz(self):
        """allow_all_users is DM-only: unauthorized groups/senders must not poison caches."""
        tr = _TransportWithNames()
        adapter = self._adapter(
            tr,
            extra={
                "allow_all_users": True,
                "allowed_users": ["ou_alice"],
                "group_allowed_chats": ["oc_a"],
                "require_mention_in_group": False,
            },
        )
        await adapter.connect()
        try:
            for cid, sender in (("oc_unlisted", "ou_alice"), ("oc_a", "ou_stranger"), ("oc_unlisted", "ou_stranger")):
                msg = _inbound(cid, sender, f"om_e_{cid}_{sender}", '{"text":"hi"}',
                               mentions=[_mention("ou_fakeboss", "FakeBoss", key="@_user_2")])
                await adapter._on_ws_message(msg)
            self.assertIsNone(adapter.open_id_for_name("FakeBoss"))
            self.assertIsNone(adapter.mention_snapshot("oc_unlisted")("FakeBoss"))
            self.assertNotIn("ou_fakeboss", adapter._user_names)
            self.assertEqual(tr.member_calls, 0)
            # An authorized sender in an allowed group still harvests before mention gating.
            msg = _inbound("oc_a", "ou_alice", "om_ok", '{"text":"hi"}',
                           mentions=[_mention("ou_real", "RealUser", key="@_user_2")])
            msg.event.message.mentions = [_mention("ou_real", "RealUser", key="@_user_2")]
            await adapter._on_ws_message(msg)
            self.assertEqual(adapter.mention_snapshot("oc_a")("RealUser"), "ou_real")
        finally:
            await adapter.disconnect()

    async def test_chat_scoped_snapshot_isolation_dm_and_unknown(self):
        tr = _TransportWithNames(members=[
            {"member_id": "ou_alice", "name": "Alice"},
            {"member_id": "ou_zhanga", "name": "张三"},
            {"member_id": "ou_zhangb", "name": "张三"},
            {"member_id": "ou_dup1", "name": "Lily"},
            {"member_id": "ou_dup2", "name": "Lily"},
        ])
        adapter = self._adapter(tr)
        # Chat A learns Alice + zhanga; chat B learns zhangb (different people, same name).
        adapter.remember_user_name("ou_alice", "Alice", chat_id="oc_a")
        adapter.remember_user_name("ou_zhanga", "张三", chat_id="oc_a")
        adapter.remember_user_name("ou_zhangb", "张三", chat_id="oc_b")
        # Cross-chat isolation
        snap_a = adapter.mention_snapshot("oc_a")
        snap_b = adapter.mention_snapshot("oc_b")
        self.assertEqual(snap_a("Alice"), "ou_alice")
        self.assertIsNone(snap_b("Alice"), "chat A member must not leak into chat B")
        self.assertIsNone(adapter.mention_snapshot("oc_unknown")("Alice"), "no global fallback")
        self.assertIsNone(adapter.mention_snapshot("")("Alice"))
        # Cross-chat same name resolves per chat
        self.assertEqual(snap_a("张三"), "ou_zhanga")
        self.assertEqual(snap_b("张三"), "ou_zhangb")
        # Same-chat collision is skipped (chat B), other chats unaffected
        adapter.remember_user_name("ou_dup1", "Lily", chat_id="oc_b")
        adapter.remember_user_name("ou_dup2", "Lily", chat_id="oc_b")
        adapter.remember_user_name("ou_lilya", "Lily", chat_id="oc_a")
        self.assertIsNone(adapter.mention_snapshot("oc_b")("Lily"))
        self.assertEqual(adapter.mention_snapshot("oc_a")("Lily"), "ou_lilya")
        # DM exclusion: ou_ targets and cached dm chat_ids resolve to empty
        self.assertIsNone(adapter.mention_snapshot("ou_alice")("Alice"))
        adapter.remember_chat_type("oc_dm", "p2p")
        adapter._chat_member_ids["oc_dm"] = {"ou_alice"}
        self.assertIsNone(adapter.mention_snapshot("oc_dm")("Alice"))
        # Legacy global snapshot (chat_id=None) would see 张三/Lily as ambiguous; per-chat resolves
        self.assertIsNone(adapter.mention_snapshot(None)("张三"))
        # Static config override only applies to members of that chat
        adapter._get_plugin_config = lambda k, d=None: {"throttle_ms": 0, "user_names": {"ou_outsider": "Boss", "ou_alice": "AlicePro"}}.get(k, d)
        self.assertEqual(adapter.mention_snapshot("oc_a")("AlicePro"), "ou_alice")
        self.assertIsNone(adapter.mention_snapshot("oc_a")("Boss"))

    async def test_roster_and_inbound_sender_populate_membership(self):
        tr = _TransportWithNames(members=[{"member_id": "ou_bob", "name": "Bob"}])
        adapter = self._adapter(tr)
        await adapter.connect()
        try:
            await adapter._on_ws_message(_inbound("oc_a", "ou_alice", "om_m1", '{"text":"hi"}'))
            self.assertEqual(adapter.mention_snapshot("oc_a")("Bob"), "ou_bob")
            self.assertIsNone(adapter.mention_snapshot("oc_b")("Bob"))
            # Inbound authorized sender is recorded as a member even when their name came from roster
            self.assertIn("ou_alice", adapter._chat_member_ids["oc_a"])
            # DM senders are never recorded into membership
            dm = _inbound("oc_dm_x", "ou_alice", "om_dm", '{"text":"hi"}')
            dm.event.message.chat_type = "p2p"
            dm.event.message.mentions = []
            await adapter._on_ws_message(dm)
            self.assertNotIn("oc_dm_x", adapter._chat_member_ids)
        finally:
            await adapter.disconnect()

    def test_membership_bounded_eviction(self):
        adapter = self._adapter()
        adapter._max_user_name_cache = 3
        for i in range(5):
            adapter.remember_user_name(f"ou_u{i}", f"U{i}", chat_id=f"oc_{i}")
        self.assertEqual(list(adapter._chat_member_ids.keys()), ["oc_2", "oc_3", "oc_4"])
        self.assertIsNone(adapter.mention_snapshot("oc_0")("U0"))
        self.assertEqual(adapter.mention_snapshot("oc_4")("U4"), "ou_u4")
        # Per-chat cap
        adapter._max_chat_members_per_chat = 2
        for i in range(4):
            adapter.remember_user_name(f"ou_c{i}", f"C{i}", chat_id="oc_cap")
        self.assertEqual(len(adapter._chat_member_ids["oc_cap"]), 2)
        adapter.remember_user_name("ou_c0", "C0", chat_id="oc_cap")  # already present -> kept
        self.assertEqual(adapter.mention_snapshot("oc_cap")("C0"), "ou_c0")

    async def test_cooldown_codes_treat_token_error_as_transient(self):
        for code, expected in ((99991672, 1800.0), (99991679, 1800.0), (99991663, 120.0), (500, 120.0)):
            tr = _TransportWithNames()
            tr.get_chat_members = AsyncMock(return_value=FeishuApiResult(ok=False, code=code, msg="err"))
            adapter = self._adapter(tr)
            await adapter._fetch_roster("oc_a")
            self.assertEqual(adapter._chat_members_failed["oc_a"][1], expected, code)

    async def test_inflight_done_callback_does_not_drop_newer_task(self):
        import asyncio as _aio

        adapter = self._adapter()
        gate = _aio.Event()
        calls = []

        async def _slow(cid):
            calls.append(cid)
            await gate.wait()

        adapter._fetch_roster = _slow
        t = _aio.ensure_future(adapter._fetch_roster_once("oc_a"))
        await _aio.sleep(0)
        # Simulate reconnect/clear + a newer inflight task registered for the same chat
        adapter._chat_members_inflight.clear()
        newer = _aio.ensure_future(adapter._fetch_roster("oc_a"))
        adapter._chat_members_inflight["oc_a"] = newer
        gate.set()
        await t
        await newer
        await _aio.sleep(0)
        self.assertIs(adapter._chat_members_inflight.get("oc_a"), newer)
        adapter._chat_members_inflight.clear()

    async def test_transport_get_chat_members_pagination_and_truncation(self):
        tr = FeishuTransport("cli_t", "sec_t")
        pages = [
            FeishuApiResult(ok=True, code=0, data={"items": [{"member_id": "ou_1", "name": "A"}], "has_more": True, "page_token": "p2"}),
            FeishuApiResult(ok=True, code=0, data={"items": [{"member_id": "ou_2", "name": "B"}, "bad"], "has_more": False}),
        ]
        seen = []

        async def _req(method, path, *, paths=None, queries=None, **kw):
            seen.append(dict(queries or ()))
            return pages[len(seen) - 1]

        tr.request_json = _req
        res = await tr.get_chat_members("oc_g", max_pages=3)
        self.assertTrue(res.ok)
        self.assertEqual([x["member_id"] for x in res.data["items"]], ["ou_1", "ou_2"])
        self.assertFalse(res.data["truncated"])
        self.assertNotIn("page_token", seen[0])
        self.assertEqual(seen[1]["page_token"], "p2")

        # Truncated when max_pages is exhausted while has_more stays true
        tr2 = FeishuTransport("cli_t2", "sec_t2")
        tr2.request_json = AsyncMock(return_value=FeishuApiResult(
            ok=True, code=0, data={"items": [{"member_id": "ou_x", "name": "X"}], "has_more": True, "page_token": "n"}
        ))
        res2 = await tr2.get_chat_members("oc_g", max_pages=2)
        self.assertEqual(len(res2.data["items"]), 2)
        self.assertTrue(res2.data["truncated"])

        # Error result is propagated
        tr3 = FeishuTransport("cli_t3", "sec_t3")
        tr3.request_json = AsyncMock(return_value=FeishuApiResult(ok=False, code=99991672, msg="no scope"))
        res3 = await tr3.get_chat_members("oc_g")
        self.assertFalse(res3.ok)
        self.assertEqual(res3.code, 99991672)


