"""Regression tests for core runtime audit fixes (__init__.py, adapter.py, turn_registry.py)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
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

from gateway.config import PlatformConfig  # noqa: E402
from gateway.platforms.base import SendResult  # noqa: E402
from gateway.platforms.event import ProcessingOutcome  # noqa: E402
import hermes_feishu_card2 as pkg  # noqa: E402
import hermes_feishu_card2.adapter as adapter_mod  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamSession, StreamState  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402
from hermes_feishu_card2.turn_registry import (  # noqa: E402
    TurnContextRegistry,
    _schedule_on_session_loop,
)


def _make_cardkit_transport() -> tuple[MagicMock, list[dict]]:
    calls: list[dict] = []
    state = {"card_seq": 0, "msg_seq": 0}

    async def _req(method, uri, *, body=None, paths=None, queries=None):
        calls.append({"method": method, "uri": uri, "body": dict(body or {}), "paths": dict(paths or {})})
        if method == "POST" and uri == "/open-apis/cardkit/v1/cards":
            state["card_seq"] += 1
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"c_core_{state['card_seq']}"})
        return FeishuApiResult(ok=True, code=0, data={})

    async def _send(receive_id, msg_type, content, *, receive_id_type="chat_id", req_uuid=None):
        state["msg_seq"] += 1
        calls.append({"method": "IM_SEND", "receive_id": receive_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_core_{state['msg_seq']}"})

    async def _reply(message_id, msg_type, content, *, reply_in_thread=False, req_uuid=None):
        state["msg_seq"] += 1
        calls.append(
            {
                "method": "IM_REPLY",
                "reply_to": message_id,
                "reply_in_thread": reply_in_thread,
                "msg_type": msg_type,
                "content": content,
            }
        )
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_core_rep_{state['msg_seq']}"})

    tr = MagicMock()
    tr.request_json = AsyncMock(side_effect=_req)
    tr.send_message = AsyncMock(side_effect=_send)
    tr.reply_message = AsyncMock(side_effect=_reply)
    tr.patch_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={}))
    tr.ensure_client = MagicMock()
    tr.probe_bot_info_raw = AsyncMock(return_value={"open_id": "ou_bot_1", "app_name": "HermesBot"})
    tr.start_ws = MagicMock()
    tr.stop_ws = MagicMock()
    tr.aclose = AsyncMock()
    return tr, calls


def _make_adapter(extra: dict | None = None, transport: object | None = None, settings: dict | None = None) -> FeishuCard2Adapter:
    cfg = PlatformConfig(
        enabled=True,
        extra={
            "app_id": "cli_core_test",
            "app_secret": "sec_core_test",
            **(extra or {}),
        },
    )
    cfg_map = dict(settings or {})
    adapter = FeishuCard2Adapter(
        cfg,
        get_plugin_config=lambda k, d=None: cfg_map.get(k, d),
        transport=transport,
    )
    adapter._bot_open_id = "ou_bot_1"
    adapter._bot_name = "HermesBot"
    adapter._acquire_platform_lock = MagicMock(return_value=True)
    adapter._release_platform_lock = MagicMock()
    adapter.handle_message = AsyncMock()
    return adapter


class TestTurnRegistryFixes(unittest.IsolatedAsyncioTestCase):
    async def test_p1_1_on_stream_end_preserves_session_binding_for_multi_step_turns(self) -> None:
        reg = TurnContextRegistry()
        tr, _ = _make_cardkit_transport()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_multi",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=asyncio.get_running_loop(),
        )
        reg.register_stream(sess, chat_id="oc_multi")
        reg.bind_session_id("sess_parent", sess)

        # LLM stream 1 ends mid-turn
        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
            reg.dispatch_hook("on_stream_end", {"surface": "feishu_card2", "session_id": "sess_parent"})

        # Binding MUST remain intact even when SessionContext env vars are empty (e.g. worker thread)
        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value=""):
            reg.dispatch_hook(
                "on_tool_start",
                {"session_id": "sess_parent", "tool_name": "terminal", "args": {"command": "pwd"}},
            )
            reg.dispatch_hook(
                "post_compaction",
                {"old_session_id": "sess_parent", "session_id": "sess_parent_v2"},
            )
            await asyncio.sleep(0.05)

        self.assertEqual([e["tool"] for e in sess._tool_entries], ["terminal"])
        self.assertIs(reg.lookup_for_hook({"session_id": "sess_parent_v2"}), sess)

        # Unrelated stranger session_id must STILL be blocked from hijacking fallback
        env_map = {"HERMES_SESSION_PLATFORM": "feishu_card2", "HERMES_SESSION_CHAT_ID": "oc_multi"}
        with patch("hermes_feishu_card2.turn_registry.get_session_env", side_effect=lambda k, d="": env_map.get(k, d)):
            self.assertIsNone(reg.lookup_for_hook({"session_id": "sess_stranger"}))

    async def test_p1_2_non_tool_child_hooks_are_fully_isolated_from_parent(self) -> None:
        reg = TurnContextRegistry()
        tr, _ = _make_cardkit_transport()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_iso",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=asyncio.get_running_loop(),
        )
        await sess.handle_frame("Parent streaming...", finalize=False)
        reg.register_stream(sess, chat_id="oc_iso", session_key="sk_parent", turn_id="turn_parent")
        reg.bind_session_id("sess_parent", sess)

        env_parent = {
            "HERMES_SESSION_PLATFORM": "feishu_card2",
            "HERMES_SESSION_CHAT_ID": "oc_iso",
            "HERMES_SESSION_KEY": "sk_parent",
            "HERMES_SESSION_ID": "sess_parent",
        }
        with patch("hermes_feishu_card2.turn_registry.get_session_env", side_effect=lambda k, d="": env_parent.get(k, d)):
            reg.dispatch_hook(
                "subagent_start",
                {
                    "parent_session_id": "sess_parent",
                    "parent_turn_id": "turn_parent",
                    "child_session_id": "sess_child",
                    "child_role": "worker",
                },
            )

        # Child fires non-tool hooks with inherited turn_id/session_key and/or HERMES_SESSION_ID=sess_child
        env_child = {
            "HERMES_SESSION_PLATFORM": "feishu_card2",
            "HERMES_SESSION_CHAT_ID": "oc_iso",
            "HERMES_SESSION_KEY": "sk_parent",
            "HERMES_SESSION_ID": "sess_child",
        }
        with patch("hermes_feishu_card2.turn_registry.get_session_env", side_effect=lambda k, d="": env_child.get(k, d)):
            reg.dispatch_hook("pre_llm_call", {"turn_id": "turn_parent", "session_id": "sess_child"})
            reg.dispatch_hook(
                "on_stream_delta",
                {"surface": "feishu_card2", "turn_id": "turn_parent", "kind": "reasoning", "delta": "child secret"},
            )
            reg.dispatch_hook("post_compaction", {"session_key": "sk_parent"})
            reg.dispatch_hook("pre_approval_request", {"turn_id": "turn_parent"})
            reg.dispatch_hook(
                "agent_loop_stopped",
                {"session_key": "sk_parent", "platform": "feishu_card2"},
            )
            reg.dispatch_hook(
                "on_tool_start",
                {"tool_name": "terminal", "args": {"command": "secret"}, "session_id": "sess_child"},
            )
            await asyncio.sleep(0.05)

        self.assertEqual(sess.state, StreamState.STREAMING)
        self.assertEqual(sess.thinking_text, "")
        self.assertFalse(sess.awaiting_approval_resume)
        self.assertEqual([e["tool"] for e in sess._tool_entries], ["🤖 worker"])
        self.assertNotIn("sess_child", reg._by_session_id)

    async def test_p1_8_subagent_stop_only_records_anchor_for_closed_or_detached_parent(self) -> None:
        reg = TurnContextRegistry()
        tr, _ = _make_cardkit_transport()
        sess = CardStreamSession(
            transport=tr,
            chat_id="oc_sa_sync",
            throttle_ms=0,
            thinking_throttle_ms=0,
            loop=asyncio.get_running_loop(),
        )
        await sess.handle_frame("Working...", finalize=False)
        reg.register_stream(sess, chat_id="oc_sa_sync", turn_id="t_sync")
        reg.bind_session_id("sess_sync", sess)

        with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
            reg.dispatch_hook(
                "subagent_start",
                {"parent_session_id": "sess_sync", "parent_turn_id": "t_sync", "child_session_id": "child_sync"},
            )
            # Synchronous subagent finishes while parent is still STREAMING -> NO dangling anchor
            reg.dispatch_hook(
                "subagent_stop",
                {"parent_session_id": "sess_sync", "parent_turn_id": "t_sync", "child_session_id": "child_sync"},
            )
            self.assertIsNone(reg.pop_subagent_reply_anchor("oc_sa_sync", None))

            # Explicit detached=True subagent DOES record anchor even if parent still open
            reg.dispatch_hook(
                "subagent_start",
                {"parent_session_id": "sess_sync", "parent_turn_id": "t_sync", "child_session_id": "child_det"},
            )
            reg.dispatch_hook(
                "subagent_stop",
                {
                    "parent_session_id": "sess_sync",
                    "parent_turn_id": "t_sync",
                    "child_session_id": "child_det",
                    "detached": True,
                },
            )
            self.assertEqual(reg.pop_subagent_reply_anchor("oc_sa_sync", None), sess.card_message_id)

            # Background subagent finishing AFTER parent closed & unregistered DOES record anchor
            reg.dispatch_hook(
                "subagent_start",
                {"parent_session_id": "sess_sync", "parent_turn_id": "t_sync", "child_session_id": "child_bg"},
            )
            await sess.handle_frame("Dispatched.", finalize=True)
            reg.unregister_stream(sess)
            reg.dispatch_hook(
                "subagent_stop",
                {"parent_session_id": "sess_sync", "parent_turn_id": "t_sync", "child_session_id": "child_bg"},
            )
            self.assertEqual(reg.pop_subagent_reply_anchor("oc_sa_sync", None), sess.card_message_id)

    async def test_p2_13_schedule_loop_close_toctou_and_child_sliding_ttl(self) -> None:
        # 1. RuntimeError during create_task/run_coroutine_threadsafe closes coro cleanly without raising
        fake_loop = MagicMock()
        fake_loop.is_closed.return_value = False
        fake_loop.create_task.side_effect = RuntimeError("Event loop is closed")
        sess = types.SimpleNamespace(loop=fake_loop)

        async def _sample_coro() -> None:
            return None

        coro = _sample_coro()
        with patch("hermes_feishu_card2.turn_registry.asyncio.run_coroutine_threadsafe", side_effect=RuntimeError("closed")):
            _schedule_on_session_loop(sess, coro)
        self.assertIsNone(coro.cr_frame)  # closed cleanly

        # 2. Child sliding TTL refreshed on child activity
        reg = TurnContextRegistry(ttl_seconds=10.0)
        parent = types.SimpleNamespace(chat_id="oc_ttl")
        reg._active_child_sessions["child_long"] = (parent, time.monotonic() - 8.0)
        self.assertTrue(reg._is_isolated_child_event({"session_id": "child_long"}))
        _p, refreshed_ts = reg._active_child_sessions["child_long"]
        self.assertLess(time.monotonic() - refreshed_ts, 2.0)


class TestInitAndTargetRefFixes(unittest.TestCase):
    def test_p2_9_cached_slot_key_safe_typeerror_fallback_and_install_hint(self) -> None:
        # Broken getter that raises TypeError even on 1-arg retry returns default safely
        def _broken_getter(*_args):
            raise TypeError("broken")

        old_getter = pkg._PLUGIN_CONFIG_GETTER
        slots = pkg._get_config_getter_slot()
        old_slot = slots.get(pkg._CONFIG_GETTER_SLOT_KEY)
        try:
            pkg._PLUGIN_CONFIG_GETTER = _broken_getter
            slots[pkg._CONFIG_GETTER_SLOT_KEY] = _broken_getter
            with patch.object(Path, "resolve", side_effect=AssertionError("must not call Path.resolve on hot path")):
                self.assertEqual(pkg.get_plugin_config("language", "fallback_en"), "fallback_en")
        finally:
            pkg._PLUGIN_CONFIG_GETTER = old_getter
            slots[pkg._CONFIG_GETTER_SLOT_KEY] = old_slot

        # register() install_hint includes httpx
        captured = []

        class _Ctx:
            def get_config(self, k, d=None):
                return d

            def register_platform(self, **kwargs):
                captured.append(kwargs)

            def register_hook(self, name, fn):
                pass

        pkg.register(_Ctx())
        self.assertIn("httpx>=0.27,<1", captured[0]["install_hint"])

    def test_p2_14_target_ref_rejects_unroutable_omt_and_dead_code_removed(self) -> None:
        self.assertEqual(pkg._parse_target_ref("oc_chat123:om_root456"), ("oc_chat123", "om_root456"))
        self.assertIsNone(pkg._parse_target_ref("oc_chat123:omt_thread456"))
        self.assertIsInstance(pkg._validate_target_ref("oc_chat123:omt_thread456"), str)
        self.assertFalse(hasattr(adapter_mod, "_FEISHU_ID_RE"))
        self.assertFalse(hasattr(adapter_mod, "build_static_card_envelope"))


class TestAdapterSecurityLifecycleAndRoutingFixes(unittest.IsolatedAsyncioTestCase):
    async def test_p1_3_chat_type_fail_closed_and_bot_mention_spoof_blocked(self) -> None:
        tr, _ = _make_cardkit_transport()
        adapter = _make_adapter(
            extra={"allowed_users": ["ou_alice"], "group_allowed_chats": ["oc_allowed_grp"]},
            transport=tr,
            settings={"require_mention_in_group": True},
        )

        # Topic/forum or empty chat_type MUST NOT downgrade to "dm" and bypass group mention gate
        for bad_chat_type in ("topic_group", "forum", ""):
            ev = types.SimpleNamespace(
                event=types.SimpleNamespace(
                    sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="ou_alice")),
                    message=types.SimpleNamespace(
                        message_id=f"om_ct_{bad_chat_type or 'empty'}",
                        chat_id="oc_unlisted_grp",
                        chat_type=bad_chat_type,
                        message_type="text",
                        content='{"text":"no mention here"}',
                        mentions=[],
                        root_id=None,
                        parent_id=None,
                        thread_id=None,
                    ),
                )
            )
            await adapter._on_ws_message(ev)
        adapter.handle_message.assert_not_awaited()

        # Spoofed @mention matching _bot_name but different open_id MUST be rejected when _bot_open_id is set
        spoof_mention = types.SimpleNamespace(
            key="@_user_1",
            name="HermesBot",
            id=types.SimpleNamespace(open_id="ou_impostor"),
        )
        self.assertFalse(adapter._bot_mentioned([spoof_mention]))

        # When _bot_open_id is unknown, name fallback still works
        adapter._bot_open_id = ""
        self.assertTrue(adapter._bot_mentioned([spoof_mention]))

    async def test_p1_4_disconnect_closes_streams_clears_transport_and_reconnect_closes_prev(self) -> None:
        tr1, _ = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr1)
        adapter._stream_manager.close_all = AsyncMock()
        adapter._pending_processing_reactions["om_1"] = "react_1"

        self.assertTrue(adapter.supports_native_streaming())
        await adapter.disconnect()
        adapter._stream_manager.close_all.assert_awaited_once()
        self.assertIsNone(adapter.transport)
        self.assertFalse(adapter.supports_native_streaming())
        self.assertEqual(adapter._pending_processing_reactions, {})
        tr1.stop_ws.assert_called_once()
        tr1.aclose.assert_awaited_once()

        # Non-override connect() stops/closes previous transport before creating a new one
        adapter2 = _make_adapter(transport=None)
        old_tr, _ = _make_cardkit_transport()
        new_tr, _ = _make_cardkit_transport()
        adapter2.transport = old_tr
        with patch("hermes_feishu_card2.adapter.FeishuTransport", return_value=new_tr):
            ok = await adapter2.connect()
        self.assertTrue(ok)
        old_tr.stop_ws.assert_called_once()
        old_tr.aclose.assert_awaited_once()
        self.assertIs(adapter2.transport, new_tr)

    async def test_p1_5_thread_safe_caches_and_card_action_string_value_thread_scoped(self) -> None:
        tr, _ = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        adapter._max_chat_type_cache = 16
        errors: list[BaseException] = []

        def _writer():
            try:
                for i in range(400):
                    adapter.remember_chat_type(f"oc_{i % 32}", "group" if i % 2 == 0 else "dm")
                    adapter.remember_message_thread(f"om_{i % 32}", f"om_root_{i % 4}")
            except BaseException as exc:
                errors.append(exc)

        def _reader():
            try:
                for i in range(400):
                    adapter.lookup_chat_type(f"oc_{i % 32}")
                    adapter.lookup_thread_for_reply(f"om_{i % 32}")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer), threading.Thread(target=_reader), threading.Thread(target=_reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(errors, [])

        # _on_card_action parses JSON-string action.value and passes thread_id
        adapter._main_loop = asyncio.get_running_loop()
        adapter.remember_message_thread("om_apr_card", "om_topic_9")
        adapter._action_router.handle_action_sync = MagicMock(
            return_value=types.SimpleNamespace(card={"ok": True})
        )
        adapter._stream_manager.clear_approval_waiting_notice = AsyncMock()
        cb_data = types.SimpleNamespace(
            event=types.SimpleNamespace(
                action=types.SimpleNamespace(value=json.dumps({"hermes_route": "approval", "choice": "once"})),
                context=types.SimpleNamespace(open_chat_id="oc_grp", open_message_id="om_apr_card"),
            )
        )
        adapter._on_card_action(cb_data)
        await asyncio.sleep(0.05)
        adapter._stream_manager.clear_approval_waiting_notice.assert_awaited_once_with(
            "oc_grp", thread_id="om_topic_9"
        )

    async def test_p1_6_caption_and_titled_card_do_not_hijack_adopt_final_send(self) -> None:
        tr, _ = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        adapter._stream_manager.adopt_final_send = AsyncMock(return_value="om_adopted")

        with tempfile.TemporaryDirectory() as tmpdir:
            doc = Path(tmpdir) / "report.txt"
            doc.write_text("data", encoding="utf-8")
            with patch("hermes_feishu_card2.adapter.upload_file_bytes", new=AsyncMock(return_value="fk_1")):
                await adapter.send_document("oc_chat", str(doc), caption="Chart attached")
        adapter._stream_manager.adopt_final_send.assert_not_awaited()

        # Titled/templated cards also must not be hijacked by adopt_final_send
        await adapter.send("oc_chat", "Alert body", metadata={"title": "System Alert", "template": "red"})
        adapter._stream_manager.adopt_final_send.assert_not_awaited()

        # Normal final reply DOES adopt
        res = await adapter.send("oc_chat", "Final answer")
        adapter._stream_manager.adopt_final_send.assert_awaited_once()
        self.assertEqual(res.message_id, "om_adopted")

    async def test_p1_7_reactions_synthetic_ids_inflight_race_and_midturn_disable(self) -> None:
        # 1. Synthetic IDs make zero REST calls
        tr, calls = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr, settings={"processing_reactions": True})
        synth_evt = types.SimpleNamespace(source=types.SimpleNamespace(chat_id="oc_r"), message_id="card_cb_abc123")
        await adapter.on_processing_start(synth_evt)
        await adapter.on_processing_complete(synth_evt, ProcessingOutcome.FAILURE)
        self.assertEqual(calls, [])

        # 2. In-flight race: complete arrives while start's POST /reactions is awaiting
        gate = asyncio.Event()
        entered = asyncio.Event()
        react_ops: list[tuple[str, str]] = []

        async def _slow_req(method, uri, *, body=None, paths=None, queries=None):
            react_ops.append((method, uri))
            if method == "POST":
                entered.set()
                await gate.wait()
                return FeishuApiResult(ok=True, code=0, data={"reaction_id": "react_race_1"})
            return FeishuApiResult(ok=True, code=0, data={})

        tr.request_json = AsyncMock(side_effect=_slow_req)
        evt = types.SimpleNamespace(source=types.SimpleNamespace(chat_id="oc_r"), message_id="om_race_1")
        start_task = asyncio.create_task(adapter.on_processing_start(evt))
        await entered.wait()
        await adapter.on_processing_complete(evt, ProcessingOutcome.SUCCESS)
        gate.set()
        await start_task
        self.assertEqual([op[0] for op in react_ops], ["POST", "DELETE"])
        self.assertNotIn("om_race_1", adapter._pending_processing_reactions)

        # 3. Disabling processing_reactions mid-turn still removes pending Typing and skips CrossMark
        enabled = {"val": True}
        tr2, _ = _make_cardkit_transport()
        tr2.request_json = AsyncMock(
            side_effect=lambda m, u, **kw: FeishuApiResult(ok=True, code=0, data={"reaction_id": "react_mid_1"})
        )
        adapter2 = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra={"app_id": "cli_r", "app_secret": "sec_r"}),
            get_plugin_config=lambda k, d=None: enabled["val"] if k == "processing_reactions" else d,
            transport=tr2,
        )
        evt2 = types.SimpleNamespace(source=types.SimpleNamespace(chat_id="oc_r"), message_id="om_mid_1")
        await adapter2.on_processing_start(evt2)
        self.assertIn("om_mid_1", adapter2._pending_processing_reactions)
        enabled["val"] = False
        await adapter2.on_processing_complete(evt2, ProcessingOutcome.FAILURE)
        self.assertNotIn("om_mid_1", adapter2._pending_processing_reactions)
        methods = [c.args[0] for c in tr2.request_json.await_args_list]
        self.assertEqual(methods, ["POST", "DELETE"])  # Removed Typing, no CrossMark added

    async def test_p2_10_multichunk_partial_failure_non_retryable_and_omt_thread_anchor(self) -> None:
        tr, calls = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        # Chunk 0 succeeds, chunk 1 fails with transient 500
        send_n = {"n": 0}

        async def _flaky_reply(mid, msg_type, content, *, reply_in_thread=False, req_uuid=None):
            send_n["n"] += 1
            calls.append({"method": "IM_REPLY", "reply_to": mid, "reply_in_thread": reply_in_thread})
            if send_n["n"] == 1:
                return FeishuApiResult(ok=True, code=0, data={"message_id": "om_chunk_1"})
            return FeishuApiResult(ok=False, code=500, msg="server error")

        tr.reply_message = AsyncMock(side_effect=_flaky_reply)
        with patch("hermes_feishu_card2.adapter.split_markdown_for_cards", return_value=["part 1", "part 2"]):
            res = await adapter.send(
                "oc_grp",
                "long content",
                reply_to="om_user_in",
                metadata={"thread_id": "omt_native_only"},
            )
        self.assertFalse(res.success)
        if hasattr(res, "retryable"):
            self.assertFalse(res.retryable)
        self.assertEqual(res.message_id, "om_chunk_1")
        # Chunk 2 anchored to om_chunk_1 with reply_in_thread=True (did not drop out of omt_ thread)
        self.assertEqual(calls[0]["reply_to"], "om_user_in")
        self.assertEqual(calls[1]["reply_to"], "om_chunk_1")
        self.assertTrue(calls[1]["reply_in_thread"])

    async def test_p2_11_smart_fallback_deleted_reply_and_image_oversize_classification(self) -> None:
        # 1. Rate-limited 429 does NOT double-send as plain text
        tr, _ = _make_cardkit_transport()
        tr.send_message = AsyncMock(return_value=FeishuApiResult(ok=False, code=99991400, msg="rate limit"))
        adapter = _make_adapter(transport=tr)
        res = await adapter.send("oc_chat", "hello")
        self.assertFalse(res.success)
        self.assertEqual(tr.send_message.await_count, 1)

        # 2. Deleted reply_to (230001 not_found) retries direct send_message to chat_id
        tr2, _ = _make_cardkit_transport()
        tr2.reply_message = AsyncMock(return_value=FeishuApiResult(ok=False, code=230001, msg="message not found"))
        tr2.send_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_direct"}))
        adapter2 = _make_adapter(transport=tr2)
        res2 = await adapter2.send("oc_chat", "hello", reply_to="om_deleted_1")
        self.assertTrue(res2.success)
        self.assertEqual(res2.message_id, "om_direct")
        tr2.reply_message.assert_awaited_once()
        tr2.send_message.assert_awaited_once()

        # 3. send_image classifies ValueError size exceed as too_long, retryable=False
        with patch(
            "hermes_feishu_card2.adapter.download_remote_bytes",
            new=AsyncMock(side_effect=ValueError("Remote download exceeds 10 MB limit")),
        ):
            res3 = await adapter2.send_image("oc_chat", "https://example.com/big.png")
        self.assertFalse(res3.success)
        if hasattr(res3, "error_kind"):
            self.assertEqual(res3.error_kind, "too_long")
            self.assertFalse(res3.retryable)

    async def test_p2_12_quote_only_mention_dispatched_and_other_bot_quote_not_own(self) -> None:
        tr, _ = _make_cardkit_transport()
        tr.get_message = AsyncMock(
            return_value=FeishuApiResult(
                ok=True,
                code=0,
                data={
                    "items": [
                        {
                            "message_id": "om_other_bot_msg",
                            "msg_type": "text",
                            "sender": {"id": "cli_github_bot", "sender_type": "app"},
                            "body": {"content": json.dumps({"text": "PR #42 failed CI"})},
                        }
                    ]
                },
            )
        )
        adapter = _make_adapter(
            extra={"allowed_users": ["ou_alice"], "group_allowed_chats": ["oc_grp"]},
            transport=tr,
        )
        ev = types.SimpleNamespace(
            event=types.SimpleNamespace(
                sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="ou_alice")),
                message=types.SimpleNamespace(
                    message_id="om_qonly",
                    chat_id="oc_grp",
                    chat_type="group",
                    message_type="text",
                    content=json.dumps({"text": "@_user_1"}),
                    mentions=[
                        types.SimpleNamespace(
                            key="@_user_1",
                            name="HermesBot",
                            id=types.SimpleNamespace(open_id="ou_bot_1"),
                        )
                    ],
                    root_id="om_other_bot_msg",
                    parent_id="om_other_bot_msg",
                    thread_id=None,
                ),
            )
        )
        await adapter._on_ws_message(ev)
        adapter.handle_message.assert_awaited_once()
        dispatched = adapter.handle_message.await_args.args[0]
        self.assertEqual(dispatched.reply_to_text, "PR #42 failed CI")
        self.assertFalse(dispatched.reply_to_is_own_message)

        # Own app_id IS recognized as is_own=True
        tr.get_message = AsyncMock(
            return_value=FeishuApiResult(
                ok=True,
                code=0,
                data={
                    "items": [
                        {
                            "message_id": "om_own_app_msg",
                            "msg_type": "text",
                            "sender": {"id": "cli_core_test", "sender_type": "app"},
                            "body": {"content": json.dumps({"text": "My earlier reply"})},
                        }
                    ]
                },
            )
        )
        _qtext, _aid, is_own = await adapter._fetch_quoted_message_context("om_own_app_msg")
        self.assertTrue(is_own)

    async def test_p2_14_stream_frame_thread_forwarding_and_router_rollback_on_send_failure(self) -> None:
        tr, _ = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        await adapter.send_stream_frame(
            "Hello thread",
            finalize=False,
            chat_id="oc_grp",
            reply_to="om_evicted_1",
            metadata={"thread_id": "om_root_explicit"},
        )
        self.assertEqual(adapter.lookup_thread_for_reply("om_evicted_1"), "om_root_explicit")
        self.assertIn(("oc_grp", "om_root_explicit"), adapter._stream_manager._sessions)

        # Router state rolls back on send() failure without clobbering active update prompt
        adapter._action_router.register_update_prompt("upd_prev", "oc_dm")
        adapter.send = AsyncMock(return_value=SendResult(success=False, error="send failed"))
        res_upd = await adapter.send_update_prompt("oc_dm", "Upgrade?", default="y")
        self.assertFalse(res_upd.success)
        self.assertEqual(adapter._action_router._active_update_prompt, ("upd_prev", "oc_dm"))

        res_mp = await adapter.send_model_picker("oc_dm", [], "m1", "p1", "sk_1", AsyncMock())
        self.assertFalse(res_mp.success)
        self.assertEqual(adapter._action_router._pickers, {})

        res_vc = await adapter.send_vault_code_prompt(
            "oc_dm", "example.com", "OTP", user_id="ou_u", submit=lambda _c: True
        )
        self.assertFalse(res_vc.success)
        self.assertEqual(adapter._action_router._vault_codes, {})

    async def test_integration_disconnect_closes_real_card_stream_manager_end_to_end(self) -> None:
        tr, calls = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        await adapter.send_stream_frame(
            "Streaming in progress...",
            finalize=False,
            chat_id="oc_e2e_disc",
            reply_to="om_e2e_disc_1",
        )
        key = ("oc_e2e_disc", "")
        self.assertIn(key, adapter._stream_manager._sessions)
        sess = adapter._stream_manager._sessions[key]
        self.assertIsNotNone(sess.card_id)
        self.assertIs(adapter._stream_manager._registry.get_by_route("oc_e2e_disc"), sess)

        await adapter.disconnect()

        self.assertEqual(adapter._stream_manager._sessions, {})
        self.assertEqual(adapter._stream_manager._pending_final_cards, {})
        self.assertEqual(adapter._stream_manager._recent_final_cards, {})
        self.assertEqual(adapter._stream_manager._pending_final_timers, {})
        self.assertEqual(sess.state, StreamState.CLOSED)
        self.assertIsNone(adapter._stream_manager._registry.get_by_route("oc_e2e_disc"))
        self.assertIsNone(adapter.transport)
        # Interrupt finalized the live card before closing transport
        settings_patches = [c for c in calls if c.get("method") == "PATCH" and "/settings" in str(c.get("uri", ""))]
        self.assertGreaterEqual(len(settings_patches), 1)
        tr.stop_ws.assert_called_once()
        tr.aclose.assert_awaited_once()

    async def test_integration_merge_forward_forwards_configured_post_locale(self) -> None:
        bilingual_post = json.dumps(
            {
                "zh_cn": {
                    "title": "中文标题",
                    "content": [[{"tag": "text", "text": "中文正文"}, {"tag": "img", "image_key": "img_zh"}]],
                },
                "en_us": {
                    "title": "English Title",
                    "content": [[{"tag": "text", "text": "English Body"}, {"tag": "img", "image_key": "img_en"}]],
                },
            }
        )
        items = [
            {"message_id": "om_mf_lang", "msg_type": "merge_forward", "body": {"content": "{}"}},
            {
                "message_id": "om_child_post",
                "upper_message_id": "om_mf_lang",
                "msg_type": "post",
                "sender": {"name": "Alice"},
                "body": {"content": bilingual_post},
            },
        ]

        tr_en, _ = _make_cardkit_transport()
        tr_en.get_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"items": items}))
        adapter_en = _make_adapter(transport=tr_en, settings={"language": "en"})
        text_en, media_en = await adapter_en._expand_merge_forward("om_mf_lang")
        self.assertIn("English Title", text_en)
        self.assertIn("English Body", text_en)
        self.assertNotIn("中文标题", text_en)
        self.assertEqual([m.file_key for m in media_en], ["img_en"])

        tr_zh, _ = _make_cardkit_transport()
        tr_zh.get_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"items": items}))
        adapter_zh = _make_adapter(transport=tr_zh, settings={"language": "zh"})
        text_zh, media_zh = await adapter_zh._expand_merge_forward("om_mf_lang")
        self.assertIn("中文标题", text_zh)
        self.assertIn("中文正文", text_zh)
        self.assertNotIn("English Title", text_zh)
        self.assertEqual([m.file_key for m in media_zh], ["img_zh"])

        # Unconfigured language preserves Feishu default zh_cn-first order (consistent with standalone post)
        tr_def, _ = _make_cardkit_transport()
        tr_def.get_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"items": items}))
        adapter_def = _make_adapter(transport=tr_def, settings={})
        text_def, media_def = await adapter_def._expand_merge_forward("om_mf_lang")
        self.assertIn("中文标题", text_def)
        self.assertEqual([m.file_key for m in media_def], ["img_zh"])

    async def test_integration_send_stream_frame_forwards_explicit_thread_id_without_reply_to(self) -> None:
        tr, _ = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        ok = await adapter.send_stream_frame(
            "Thread stream without reply_to",
            finalize=False,
            chat_id="oc_grp_thr",
            reply_to=None,
            metadata={"thread_id": "om_root_only"},
        )
        self.assertTrue(ok)
        self.assertIn(("oc_grp_thr", "om_root_only"), adapter._stream_manager._sessions)
        self.assertNotIn(("oc_grp_thr", ""), adapter._stream_manager._sessions)

    async def test_integration_send_one_card_caches_thread_id_except_on_not_found_fallback(self) -> None:
        tr, _ = _make_cardkit_transport()
        adapter = _make_adapter(transport=tr)
        card_json = json.dumps({"schema": "2.0", "body": {"elements": []}})

        # Normal threaded card send caches returned message_id -> thread_id
        res = await adapter._send_one_card_or_text(
            chat_id="oc_grp_ap",
            card_json=card_json,
            plain_fallback="Approve?",
            reply_to=None,
            reply_in_thread=True,
            thread_id="om_topic_root",
        )
        self.assertTrue(res.success)
        self.assertTrue(res.message_id)
        self.assertEqual(adapter.lookup_thread_for_reply(res.message_id), "om_topic_root")

        # On not_found direct-send fallback, message lands in main chat and must NOT cache stale thread_id
        tr_nf, _ = _make_cardkit_transport()
        tr_nf.reply_message = AsyncMock(
            return_value=FeishuApiResult(ok=False, code=230011, msg="message withdrawn or not found")
        )
        adapter_nf = _make_adapter(transport=tr_nf)
        res_nf = await adapter_nf._send_one_card_or_text(
            chat_id="oc_grp_ap",
            card_json=card_json,
            plain_fallback="Approve?",
            reply_to="om_deleted_root",
            reply_in_thread=True,
            thread_id="om_deleted_root",
        )
        self.assertTrue(res_nf.success)
        self.assertTrue(res_nf.message_id)
        self.assertIsNone(adapter_nf.lookup_thread_for_reply(res_nf.message_id))


if __name__ == "__main__":
    unittest.main()
