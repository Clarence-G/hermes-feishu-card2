"""Regression tests for Round-2 review fixes (R2-01 through R2-08)."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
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
from gateway.platforms.base import ExecApprovalPrompt  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamSession,
    ERR_CARD_INTERACTING,
    ERR_CARD_STREAMING_CLOSED,
    StreamState,
)
from hermes_feishu_card2.config import MAX_CARD_BYTES  # noqa: E402
from hermes_feishu_card2.transport import (  # noqa: E402
    FeishuApiResult,
    _WS_THREAD_LOCAL,
    _install_ws_shims,
)


def _make_card_trigger(
    *,
    clicker_id: str = "ou_owner_1",
    chat_id: str = "oc_group_1",
    open_message_id: str = "om_card_msg_1",
    action_value: dict | None = None,
    form_value: dict | None = None,
    action_tag: str = "button",
):
    operator = types.SimpleNamespace(open_id=clicker_id)
    context = types.SimpleNamespace(open_chat_id=chat_id, open_message_id=open_message_id)
    action = types.SimpleNamespace(tag=action_tag, value=action_value or {}, form_value=form_value, name="")
    return types.SimpleNamespace(event=types.SimpleNamespace(operator=operator, context=context, action=action))


class _R2CardKitTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.card_seq = 0
        self.msg_seq = 0
        self.scripted_responses: dict[tuple[str, str], list[FeishuApiResult]] = {}

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths})
        if uri == "/open-apis/cardkit/v1/cards" and method == "POST":
            self.card_seq += 1
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"r2_{self.card_seq}"})
        queue = self.scripted_responses.get((method, uri))
        if queue:
            return queue.pop(0)
        return FeishuApiResult(ok=True, code=0, data={})

    async def send_message(self, receive_id: str, msg_type: str, content: str, *, receive_id_type: str = "chat_id", req_uuid=None) -> FeishuApiResult:
        self.msg_seq += 1
        self.calls.append({"method": "IM_SEND", "receive_id": receive_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_r2_{self.msg_seq}"})

    async def reply_message(self, message_id: str, msg_type: str, content: str, *, reply_in_thread: bool = False, req_uuid=None) -> FeishuApiResult:
        self.msg_seq += 1
        self.calls.append({"method": "IM_REPLY", "reply_to": message_id, "reply_in_thread": reply_in_thread, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_r2r_{self.msg_seq}"})


class TestR2DisconnectAndWsLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_r2_01_disconnect_offloads_blocking_stop_ws_to_thread(self) -> None:
        tr = MagicMock()
        tr.stop_ws = MagicMock(side_effect=lambda: time.sleep(0.15))
        tr.aclose = AsyncMock()
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_r2_1", "app_secret": "sec_r2_1"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=tr)

        ticks = 0

        async def _ticker() -> None:
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks += 1

        disconnect_task = asyncio.create_task(adapter.disconnect())
        ticker_task = asyncio.create_task(_ticker())
        await asyncio.gather(disconnect_task, ticker_task)

        tr.stop_ws.assert_called_once()
        tr.aclose.assert_awaited_once()
        # Ticker ran concurrently while stop_ws slept 0.15s in worker thread
        self.assertEqual(ticks, 5)

    async def test_r2_02_on_ws_unexpected_exit_ignored_when_not_running(self) -> None:
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_r2_2", "app_secret": "sec_r2_2"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=MagicMock())
        adapter._running = False
        adapter._set_fatal_error = MagicMock()
        adapter._notify_fatal_error = AsyncMock()

        await adapter._on_ws_unexpected_exit(RuntimeError("boom"))

        adapter._set_fatal_error.assert_not_called()
        adapter._notify_fatal_error.assert_not_awaited()

        # When running, unexpected exit still reports fatal error for GatewayRunner reconnect
        adapter._running = True
        await adapter._on_ws_unexpected_exit(RuntimeError("boom"))
        adapter._set_fatal_error.assert_called_once()
        adapter._notify_fatal_error.assert_awaited_once()

    def test_r2_03_install_ws_shims_survives_module_reload_without_double_wrapping(self) -> None:
        fake_mod = types.SimpleNamespace(
            loop=types.SimpleNamespace(tag="fallback"),
            requests=types.SimpleNamespace(post=lambda *a, **kw: (a, kw)),
        )
        _install_ws_shims(fake_mod)
        first_loop_proxy = fake_mod.loop
        first_req_proxy = fake_mod.requests

        # Simulate plugin hot reload by loading a fresh copy of transport.py under a new module name
        mod_name = "hermes_feishu_card2._reloaded_transport_test"
        spec = importlib.util.spec_from_file_location(
            mod_name,
            ROOT / "transport.py",
        )
        assert spec is not None and spec.loader is not None
        reloaded = importlib.util.module_from_spec(spec)
        reloaded.__package__ = "hermes_feishu_card2"
        sys.modules[mod_name] = reloaded
        try:
            spec.loader.exec_module(reloaded)
        finally:
            sys.modules.pop(mod_name, None)

        # Shared threading.local survives reload
        self.assertIs(reloaded._WS_THREAD_LOCAL, _WS_THREAD_LOCAL)

        # Re-installing shims from reloaded module must NOT wrap proxies a second time
        reloaded._install_ws_shims(fake_mod)
        self.assertIs(fake_mod.loop, first_loop_proxy)
        self.assertIs(fake_mod.requests, first_req_proxy)

        # Threads writing to reloaded._WS_THREAD_LOCAL still resolve through the original proxy
        seen: dict[str, str] = {}
        barrier = threading.Barrier(2)

        def _worker(tag: str, tl: threading.local) -> None:
            tl.loop = types.SimpleNamespace(tag=tag)
            try:
                barrier.wait(timeout=2.0)
                seen[tag] = fake_mod.loop.tag
            finally:
                tl.loop = None

        t1 = threading.Thread(target=_worker, args=("old_mod_thread", _WS_THREAD_LOCAL))
        t2 = threading.Thread(target=_worker, args=("new_mod_thread", reloaded._WS_THREAD_LOCAL))
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        self.assertEqual(seen, {"old_mod_thread": "old_mod_thread", "new_mod_thread": "new_mod_thread"})


class TestR2RolloverFallbackAndRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_r2_04_rollover_clears_status_notice_before_archiving_card1_panel(self) -> None:
        tr = _R2CardKitTransport()
        session = CardStreamSession(
            transport=tr,
            chat_id="oc_r2_rollover",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            max_card_bytes=MAX_CARD_BYTES,
        )
        await session.handle_frame("", finalize=False)
        await session.append_thinking_delta("Analyzing rollout logs carefully. " * 120)
        await session.set_status_notice("⏳ Working — 3 min")

        body_big = "\n\n".join(f"Paragraph {i}: " + ("Z" * 500) for i in range(60))
        await session.handle_frame(body_big, finalize=True)

        c1_panel_puts = [
            json.loads(c["body"]["element"])
            for c in tr.calls
            if c.get("method") == "PUT"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("card_id") == "r2_1"
            and (c.get("paths") or {}).get("element_id") == "thinking_panel"
        ]
        self.assertTrue(c1_panel_puts, "Card 1 must finalize its collapsible panel before rollover")
        final_c1_panel_json = json.dumps(c1_panel_puts[-1], ensure_ascii=False)
        self.assertNotIn("Working — 3 min", final_c1_panel_json)
        self.assertIn("Analyzing rollout logs carefully.", final_c1_panel_json)

    async def test_r2_06_outbound_send_edit_and_fallback_catch_transport_exceptions(self) -> None:
        tr = MagicMock()
        tr.send_message = AsyncMock(side_effect=TimeoutError("send timed out"))
        tr.reply_message = AsyncMock(side_effect=TimeoutError("reply timed out"))
        tr.patch_message = AsyncMock(side_effect=TimeoutError("patch timed out"))
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_r2_6", "app_secret": "sec_r2_6"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=tr)

        send_res = await adapter.send("oc_grp_6", "Hello world")
        self.assertFalse(send_res.success)
        self.assertIn("timed out", send_res.error or "")

        edit_res = await adapter.edit_message("oc_grp_6", "om_msg_6", "Updated text")
        self.assertFalse(edit_res.success)
        self.assertIn("timed out", edit_res.error or "")

        # Fallback static send must catch TimeoutError, return False, and converge to CLOSED
        session = CardStreamSession(transport=tr, chat_id="oc_grp_6", throttle_ms=0, qps_limit=1000.0)
        session.full_text = "Fallback content"
        session.state = StreamState.FALLBACK_STATIC
        ok = await session._flush_fallback_static()
        self.assertFalse(ok)
        self.assertEqual(session.state, StreamState.CLOSED)

    async def test_r2_08_200810_retry_hitting_300309_recovers_via_inplace_patch(self) -> None:
        tr = _R2CardKitTransport()
        put_uri = "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content"
        settings_uri = "/open-apis/cardkit/v1/cards/:card_id/settings"
        # First PUT hits 200810 (interacting), 0.3s retry hits 300309 (streaming closed),
        # PATCH settings reopen fails -> must fall into in-place PATCH instead of static fallback!
        tr.scripted_responses[("PUT", put_uri)] = [
            FeishuApiResult(ok=False, code=ERR_CARD_INTERACTING, msg="card is interacting"),
            FeishuApiResult(ok=False, code=ERR_CARD_STREAMING_CLOSED, msg="streaming mode is closed"),
        ]
        tr.scripted_responses[("PATCH", settings_uri)] = [
            FeishuApiResult(ok=False, code=ERR_CARD_STREAMING_CLOSED, msg="cannot reopen"),
        ]

        session = CardStreamSession(transport=tr, chat_id="oc_r2_8", throttle_ms=0, qps_limit=1000.0)
        with patch("hermes_feishu_card2.card_stream.asyncio.sleep", AsyncMock()) as mock_sleep:
            ok = await session.handle_frame("Recovered in place", finalize=False)

        self.assertTrue(ok)
        mock_sleep.assert_awaited_once_with(0.3)
        self.assertEqual(session.state, StreamState.STREAMING)
        self.assertTrue(session._streaming_closed_by_server)

        # Verify in-place PATCH element content succeeded and no second static card was sent
        patch_calls = [
            c
            for c in tr.calls
            if c.get("method") == "PATCH"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("element_id") == "md_body"
        ]
        self.assertEqual(len(patch_calls), 1)
        self.assertIn("Recovered in place", patch_calls[0]["body"]["partial_element"])
        im_sends = [c for c in tr.calls if c.get("method") == "IM_SEND"]
        self.assertEqual(len(im_sends), 1, "Must not send a duplicate static fallback card")


class TestR2ColdStartAndApprovalAuthz(unittest.IsolatedAsyncioTestCase):
    def _build_adapter(self, *, language: str = "en") -> tuple[FeishuCard2Adapter, MagicMock]:
        tr = MagicMock()
        tr.send_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_r2_card"}))
        tr.reply_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_r2_reply"}))
        tr.patch_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={}))

        cfg = PlatformConfig(
            enabled=True,
            extra={
                "app_id": "cli_r2_auth",
                "app_secret": "sec_r2_auth",
                "allowed_users": ["ou_owner_1"],
                "group_allowed_chats": ["oc_group_1"],
            },
        )
        adapter = FeishuCard2Adapter(
            cfg,
            get_plugin_config=lambda k, d=None: language if k == "language" else d,
            transport=tr,
        )
        adapter.handle_message = AsyncMock()
        return adapter, tr

    async def test_r2_05_cold_start_custom_card_resolves_dm_chat_type_via_get_chat_info(self) -> None:
        adapter, _tr = self._build_adapter()
        adapter._main_loop = asyncio.get_running_loop()
        adapter.get_chat_info = AsyncMock(return_value={"name": "DM", "type": "dm"})
        self.assertFalse(adapter.has_cached_chat_type("oc_dm_cold"))

        resp = adapter._on_card_action(
            _make_card_trigger(
                clicker_id="ou_owner_1",
                chat_id="oc_dm_cold",
                action_value={"btn": "confirm"},
                form_value={"note": "hello"},
            )
        )
        self.assertIsNotNone(resp.toast)
        # Allow the scheduled task on the running loop to complete
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        adapter.get_chat_info.assert_awaited_once_with("oc_dm_cold")
        adapter.handle_message.assert_awaited_once()
        evt = adapter.handle_message.await_args.args[0]
        self.assertEqual(evt.source.chat_type, "dm")
        self.assertEqual(adapter.lookup_chat_type("oc_dm_cold"), "dm")

    async def test_r2_07_independent_approver_not_short_circuited_and_zh_unauthorized_toast(self) -> None:
        adapter, _tr = self._build_adapter(language="zh")
        prompt = ExecApprovalPrompt(
            chat_id="oc_group_1",
            session_key="sess_r2_7",
            text="Approve?",
            actions=[],
            command="git status",
            description="check",
            smart_denied=False,
            request_id="req_r2_7",
        )
        await adapter._send_exec_approval_prompt(prompt)

        # 1. Independent approver (admitted=False) allowed by approval_refusal -> resolves cleanly
        with (
            patch("hermes_feishu_card2.card_actions.approval_refusal", return_value=None) as mock_ref,
            patch("hermes_feishu_card2.card_actions.resolve_gateway_approval_card", return_value=1) as mock_res,
        ):
            resp = adapter._on_card_action(
                _make_card_trigger(
                    clicker_id="ou_explicit_approver",
                    chat_id="oc_group_1",
                    action_value={
                        "hermes_route": "approval",
                        "request_id": "req_r2_7",
                        "session_key": "sess_r2_7",
                        "choice": "once",
                    },
                )
            )
            self.assertFalse(mock_ref.call_args.kwargs["admitted"])
            self.assertFalse(mock_res.call_args.kwargs["admitted"])
            self.assertIsNotNone(resp.card)

        # Re-register approval to test refusal & silent list_only paths for unadmitted user
        await adapter._send_exec_approval_prompt(prompt)

        # 2. Unadmitted non-approver refused by approval_refusal -> blocked; silent when list_only=True
        with (
            patch("hermes_feishu_card2.card_actions.approval_refusal", return_value="Alice") as mock_ref,
            patch("hermes_feishu_card2.card_actions.approval_is_list_only", return_value=True),
            patch("hermes_feishu_card2.card_actions.resolve_gateway_approval_card") as mock_res,
        ):
            resp = adapter._on_card_action(
                _make_card_trigger(
                    clicker_id="ou_stranger_x",
                    chat_id="oc_group_1",
                    action_value={
                        "hermes_route": "approval",
                        "request_id": "req_r2_7",
                        "session_key": "sess_r2_7",
                        "choice": "once",
                    },
                )
            )
            self.assertFalse(mock_ref.call_args.kwargs["admitted"])
            self.assertIsNone(resp.toast)
            self.assertIsNone(resp.card)
            mock_res.assert_not_called()

        # 3. Unadmitted stranger clicking an expired approval (resolved_count=0) must NOT mutate the card
        with (
            patch("hermes_feishu_card2.card_actions.approval_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.approval_is_list_only", return_value=False),
            patch("hermes_feishu_card2.card_actions.resolve_gateway_approval_card", return_value=0),
        ):
            resp = adapter._on_card_action(
                _make_card_trigger(
                    clicker_id="ou_stranger_x",
                    chat_id="oc_group_1",
                    action_value={
                        "hermes_route": "approval",
                        "request_id": "req_r2_7",
                        "session_key": "sess_r2_7",
                        "choice": "once",
                    },
                )
            )
            self.assertIsNone(resp.card)
            self.assertIsNotNone(resp.toast)
            self.assertIn("无权", resp.toast.content)
            self.assertNotIn("not authorized", resp.toast.content.lower())

        # 4. Cross-chat unauthorized click in zh mode returns localized Chinese toast
        with patch("hermes_feishu_card2.card_actions.approval_is_list_only", return_value=False):
            resp = adapter._on_card_action(
                _make_card_trigger(
                    clicker_id="ou_owner_1",
                    chat_id="oc_other_group",
                    action_value={
                        "hermes_route": "approval",
                        "request_id": "req_r2_7",
                        "session_key": "sess_r2_7",
                        "choice": "once",
                    },
                )
            )
            self.assertIsNone(resp.card)
            self.assertIsNotNone(resp.toast)
            self.assertEqual(resp.toast.content, "您无权执行此操作。")


if __name__ == "__main__":
    unittest.main()
