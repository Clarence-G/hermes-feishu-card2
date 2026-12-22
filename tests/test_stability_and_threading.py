"""Regression tests for Batch 2 (CR-03..CR-07): WS isolation, error guards, panel budget/rollover, threads, and cleanup."""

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
from gateway.platforms.base import ExecApprovalPrompt  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.card_budget import measure_card_envelope_bytes  # noqa: E402
from hermes_feishu_card2.card_builder import build_streaming_card, build_thinking_panel_element  # noqa: E402
from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamManager,
    CardStreamSession,
    ERR_BODY_TOO_LARGE,
    StreamState,
)
from hermes_feishu_card2.config import MAX_CARD_BYTES  # noqa: E402
from hermes_feishu_card2.standalone import standalone_send  # noqa: E402
from hermes_feishu_card2.transport import (  # noqa: E402
    DEFAULT_WS_ENDPOINT_TIMEOUT,
    FeishuApiResult,
    FeishuTransport,
    _build_isolated_ws_client,
)
from hermes_feishu_card2.turn_registry import TurnContextRegistry  # noqa: E402


class _RecordingCardKitTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.card_seq = 0
        self.msg_seq = 0
        self.fail_first_put_exc: Exception | None = None
        self.fail_first_panel_finalize_200860 = False
        self._panel_200860_fired = False

    def ensure_client(self):
        return MagicMock()

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths, "queries": queries})
        if uri == "/open-apis/cardkit/v1/cards" and method == "POST":
            self.card_seq += 1
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"c_{self.card_seq}"})
        if uri == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content" and method == "PUT":
            if self.fail_first_put_exc is not None:
                exc = self.fail_first_put_exc
                self.fail_first_put_exc = None
                raise exc
        if (
            self.fail_first_panel_finalize_200860
            and not self._panel_200860_fired
            and method == "PUT"
            and uri == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (paths or {}).get("element_id") == "thinking_panel"
        ):
            self._panel_200860_fired = True
            return FeishuApiResult(ok=False, code=ERR_BODY_TOO_LARGE, msg="card body too large")
        return FeishuApiResult(ok=True, code=0, data={})

    async def send_message(self, receive_id: str, msg_type: str, content: str, *, receive_id_type: str = "chat_id", req_uuid=None) -> FeishuApiResult:
        self.msg_seq += 1
        self.calls.append({"method": "IM_SEND", "receive_id": receive_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_send_{self.msg_seq}"})

    async def reply_message(self, message_id: str, msg_type: str, content: str, *, reply_in_thread: bool = False, req_uuid=None) -> FeishuApiResult:
        self.msg_seq += 1
        self.calls.append(
            {
                "method": "IM_REPLY",
                "reply_to": message_id,
                "reply_in_thread": reply_in_thread,
                "msg_type": msg_type,
                "content": content,
            }
        )
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_reply_{self.msg_seq}"})

    async def patch_message(self, message_id: str, content: str) -> FeishuApiResult:
        self.calls.append({"method": "IM_PATCH", "message_id": message_id, "content": content})
        return FeishuApiResult(ok=True, code=0, data={})


class TestCR03WsIsolationAndTimeout(unittest.IsolatedAsyncioTestCase):
    def test_isolated_ws_client_uses_per_instance_loop_without_global_rebinding(self) -> None:
        import lark_oapi as lark
        import lark_oapi.ws.client as ws_mod

        orig_mod_loop = ws_mod.loop
        orig_mod_requests = ws_mod.requests

        handler = lark.EventDispatcherHandler.builder("", "").build()
        c1 = _build_isolated_ws_client(
            lark,
            app_id="cli_iso_1",
            app_secret="sec_iso_1",
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
            domain=lark.FEISHU_DOMAIN,
        )
        c2 = _build_isolated_ws_client(
            lark,
            app_id="cli_iso_2",
            app_secret="sec_iso_2",
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
            domain=lark.FEISHU_DOMAIN,
        )

        # Must NEVER rebind lark_oapi.ws.client globals or write WS shim keys into sys.__dict__
        self.assertIs(ws_mod.loop, orig_mod_loop)
        self.assertIs(ws_mod.requests, orig_mod_requests)
        self.assertNotIn("_hermes_feishu_card2_ws_shim_lock", sys.__dict__)
        self.assertNotIn("_hermes_feishu_card2_ws_thread_local", sys.__dict__)

        seen_loops: dict[str, asyncio.AbstractEventLoop] = {}
        loop1 = asyncio.new_event_loop()
        loop2 = asyncio.new_event_loop()
        c1.bind_loop(loop1)
        c2.bind_loop(loop2)

        async def _fake_connect(tag: str) -> None:
            seen_loops[tag] = asyncio.get_running_loop()

        async def _fake_ping() -> None:
            return None

        async def _fake_idle() -> None:
            return None

        c1._connect = lambda: _fake_connect("c1")
        c1._ping_loop = _fake_ping
        c1._idle_forever = _fake_idle
        c2._connect = lambda: _fake_connect("c2")
        c2._ping_loop = _fake_ping
        c2._idle_forever = _fake_idle

        try:
            t1 = threading.Thread(target=c1.start)
            t2 = threading.Thread(target=c2.start)
            t1.start()
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
        finally:
            loop1.close()
            loop2.close()

        self.assertIs(seen_loops["c1"], loop1)
        self.assertIs(seen_loops["c2"], loop2)
        self.assertIsNot(seen_loops["c1"], seen_loops["c2"])
        self.assertIs(ws_mod.loop, orig_mod_loop)

    def test_isolated_ws_client_get_conn_url_passes_explicit_timeout(self) -> None:
        import lark_oapi as lark
        import lark_oapi.ws.client as ws_mod

        orig_mod_requests = ws_mod.requests
        handler = lark.EventDispatcherHandler.builder("", "").build()
        client = _build_isolated_ws_client(
            lark,
            app_id="cli_to",
            app_secret="sec_to",
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
            domain=lark.FEISHU_DOMAIN,
        )

        captured: list[dict] = []

        class _FakeResp:
            status_code = 200
            content = json.dumps(
                {"code": 0, "msg": "ok", "data": {"URL": "wss://open.feishu.cn/ws?device_id=d1&service_id=1"}}
            ).encode("utf-8")

        def _fake_post(url, **kwargs):
            captured.append({"url": url, **kwargs})
            return _FakeResp()

        with patch("requests.post", side_effect=_fake_post):
            url = client._get_conn_url()

        self.assertIn("wss://open.feishu.cn/ws", url)
        self.assertEqual(captured[0]["timeout"], DEFAULT_WS_ENDPOINT_TIMEOUT)
        self.assertIs(ws_mod.requests, orig_mod_requests)

    def test_stop_ws_waits_for_disconnect_before_stopping_loop(self) -> None:
        tr = FeishuTransport("cli_ws", "sec_ws")
        events: list[str] = []
        ws_loop = asyncio.new_event_loop()
        ready = threading.Event()

        class _FakeWsClient:
            _auto_reconnect = True

            async def _disconnect(self):
                await asyncio.sleep(0.05)
                events.append("disconnected")

        orig_stop = ws_loop.stop

        def _tracked_stop():
            events.append("loop_stop")
            orig_stop()

        ws_loop.stop = _tracked_stop  # type: ignore[method-assign]

        def _run_loop() -> None:
            asyncio.set_event_loop(ws_loop)
            ready.set()
            ws_loop.run_forever()
            ws_loop.close()

        thread = threading.Thread(target=_run_loop, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(timeout=2.0))

        tr._ws_client = _FakeWsClient()
        tr._ws_loop = ws_loop
        tr._ws_thread = thread
        tr.stop_ws()

        self.assertEqual(events, ["disconnected", "loop_stop"])


class TestCR04CardKitExceptionAndZombieCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_transient_put_timeout_recovers_in_same_card(self) -> None:
        tr = _RecordingCardKitTransport()
        tr.fail_first_put_exc = TimeoutError("socket read timeout")
        session = CardStreamSession(transport=tr, chat_id="oc_timeout", throttle_ms=0, qps_limit=1000.0)

        orig_sleep = asyncio.sleep
        async def _fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = _fast_sleep
        try:
            await session.handle_frame("Part 1", finalize=False)
            self.assertEqual(session.state, StreamState.STREAMING)
            ok = await session.handle_frame("Part 1 Final Answer", finalize=True)
        finally:
            asyncio.sleep = orig_sleep
        self.assertTrue(ok)
        self.assertEqual(session.state, StreamState.CLOSED)

        im_sends = [c for c in tr.calls if c["method"] in ("IM_SEND", "IM_REPLY")]
        self.assertEqual(len(im_sends), 1)  # same card only — no static fallback card spawned

    async def test_persistent_put_failure_degrades_smoothly_to_fallback_static(self) -> None:
        class _PersistentFailTransport(_RecordingCardKitTransport):
            async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None):
                if uri == "/open-apis/cardkit/v1/cards" and method == "POST":
                    return await super().request_json(method, uri, body=body, paths=paths, queries=queries)
                raise TimeoutError("socket read timeout")

        tr = _PersistentFailTransport()
        session = CardStreamSession(transport=tr, chat_id="oc_timeout", throttle_ms=0, qps_limit=1000.0)

        orig_sleep = asyncio.sleep
        async def _fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = _fast_sleep
        try:
            await session.handle_frame("Part 1", finalize=False)
            self.assertEqual(session.state, StreamState.FALLBACK_STATIC)
            ok = await session.handle_frame("Part 1 Final Answer", finalize=True)
        finally:
            asyncio.sleep = orig_sleep
        self.assertTrue(ok)
        self.assertEqual(session.state, StreamState.CLOSED)
        im_msgs = [c for c in tr.calls if c["method"] in ("IM_SEND", "IM_REPLY", "IM_PATCH")]
        self.assertTrue(im_msgs)
        self.assertTrue(any("Part 1 Final Answer" in str(c.get("content", "")) for c in im_msgs))

    async def test_finalize_exception_cleans_up_manager_and_registry_without_zombie(self) -> None:
        tr = _RecordingCardKitTransport()
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_z", "app_secret": "sec_z"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: {"throttle_ms": 0}.get(_k, d), transport=tr)
        registry = TurnContextRegistry()
        mgr = CardStreamManager(adapter, registry)

        await mgr.handle_stream_frame("Hello", finalize=False, chat_id="oc_z", reply_to="om_in_1")
        key = ("oc_z", "")
        sess1 = mgr._sessions[key]
        self.assertEqual(sess1.state, StreamState.STREAMING)

        # Force an unexpected exception during finalize=True AFTER state transitions to FINALIZING
        async def _boom(*_a, **_kw):
            sess1.state = StreamState.FINALIZING
            raise RuntimeError("boom during finalize")

        with patch.object(sess1, "handle_frame", side_effect=_boom):
            with self.assertRaises(RuntimeError):
                await mgr.handle_stream_frame("Final", finalize=True, chat_id="oc_z", reply_to="om_in_1")

        self.assertNotIn(key, mgr._sessions)
        self.assertEqual(sess1.state, StreamState.CLOSED)
        self.assertIsNone(registry.get_by_route("oc_z"))

        # Next turn cleanly creates a brand-new CardStreamSession
        ok = await mgr.handle_stream_frame("Turn 2", finalize=True, chat_id="oc_z", reply_to="om_in_2")
        self.assertTrue(ok)


class TestCR05BudgetProbeAndRolloverPanelDedup(unittest.IsolatedAsyncioTestCase):
    async def test_budget_probe_accounts_for_panel_and_rollover_does_not_duplicate_panel(self) -> None:
        tr = _RecordingCardKitTransport()
        session = CardStreamSession(
            transport=tr,
            chat_id="oc_budget",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            max_card_bytes=MAX_CARD_BYTES,
        )
        # 10 KB thinking + 22 KB body -> total > 28 KB, MUST roll over to Card 2
        thinking_10k = "T" * 10_000
        body_22k = "\n\n".join(f"Paragraph {i}: " + ("B" * 400) for i in range(52))
        await session.handle_frame("", finalize=False)
        await session.append_thinking_delta(thinking_10k)
        await session.record_tool_start("terminal", {"command": "echo card1"})
        await session.record_tool_end("terminal", result="ok")
        await session.handle_frame(body_22k, finalize=True)

        creates = [c for c in tr.calls if c.get("uri") == "/open-apis/cardkit/v1/cards"]
        self.assertGreaterEqual(len(creates), 2, "10KB panel + 22KB body must trigger rollover")

        # Verify Card 1 body + Card 1 finalized panel fit within MAX_CARD_BYTES (28 KB)
        c1_puts = [
            c["body"]["content"]
            for c in tr.calls
            if c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content"
            and (c.get("paths") or {}).get("card_id") == "c_1"
            and (c.get("paths") or {}).get("element_id") == "md_body"
        ]
        c1_panel_puts = [
            json.loads(c["body"]["element"])
            for c in tr.calls
            if c.get("method") == "PUT"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("card_id") == "c_1"
            and (c.get("paths") or {}).get("element_id") == "thinking_panel"
        ]
        self.assertTrue(c1_puts and c1_panel_puts)
        combined = build_streaming_card(body_text=c1_puts[-1])
        combined["body"]["elements"].insert(0, c1_panel_puts[-1])
        self.assertLessEqual(measure_card_envelope_bytes(combined), MAX_CARD_BYTES)

        # Card 2 must NOT re-insert Card 1's already-archived thinking/tools
        c2_panel_writes = [
            c
            for c in tr.calls
            if (c.get("paths") or {}).get("card_id") == "c_2"
            and (
                (
                    c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements"
                    and c.get("method") == "POST"
                    and "thinking_panel" in str((c.get("body") or {}).get("elements") or "")
                )
                or (
                    c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
                    and (c.get("paths") or {}).get("element_id") == "thinking_panel"
                )
            )
        ]
        self.assertEqual(c2_panel_writes, [], "Card 2 must not duplicate Card 1 archived panel")

    async def test_finalize_panel_200860_retries_with_reduced_budget(self) -> None:
        tr = _RecordingCardKitTransport()
        tr.fail_first_panel_finalize_200860 = True
        session = CardStreamSession(
            transport=tr,
            chat_id="oc_200860",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
        )
        await session.handle_frame("", finalize=False)
        await session.append_thinking_delta("R" * 9_000)
        await session.handle_frame("Done.", finalize=True)

        panel_puts = [
            c
            for c in tr.calls
            if c.get("method") == "PUT"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("element_id") == "thinking_panel"
        ]
        self.assertEqual(len(panel_puts), 2)
        first_size = len(panel_puts[0]["body"]["element"].encode("utf-8"))
        second_size = len(panel_puts[1]["body"]["element"].encode("utf-8"))
        self.assertLess(second_size, first_size)
        self.assertLessEqual(second_size, 5200)


class TestCR06AndCR07ThreadAnchorsAndStandaloneCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_thread_anchors_preserved_for_interactive_splits_and_standalone(self) -> None:
        tr = _RecordingCardKitTransport()
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_t", "app_secret": "sec_t"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=tr)

        # 1. Approval card in thread
        prompt = ExecApprovalPrompt(
            chat_id="oc_grp_t",
            session_key="sk_t",
            text="Approve?",
            actions=[],
            command="echo ok",
            description="desc",
            smart_denied=False,
            request_id="req_t",
            metadata={"thread_id": "om_root_1"},
        )
        await adapter._send_exec_approval_prompt(prompt)

        # 2. Clarify card in thread
        await adapter.send_clarify("oc_grp_t", "Pick?", ["A", "B"], "clr_t", "sk_t", metadata={"thread_id": "om_root_1"})

        # 3. Model picker in thread
        await adapter.send_model_picker(
            "oc_grp_t",
            [{"slug": "openai", "label": "OpenAI", "models": [{"id": "gpt-4", "label": "GPT-4"}]}],
            "gpt-4",
            "openai",
            "sk_t",
            lambda *_a: None,
            metadata={"thread_id": "om_root_1"},
        )

        # 4. Multi-card split via adapter.send() in thread (2+ chunks)
        long_text = "\n\n".join(f"Section {i}: " + ("X" * 600) for i in range(60))
        await adapter.send("oc_grp_t", long_text, reply_to="om_msg_1", metadata={"thread_id": "om_root_1"})

        # 5. standalone_send with 2+ cards + 1 attachment in thread
        with tempfile.TemporaryDirectory() as td:
            att = Path(td) / "report.txt"
            att.write_text("hello attachment", encoding="utf-8")
            with patch("hermes_feishu_card2.standalone.upload_file_bytes", AsyncMock(return_value="file_key_t")):
                res = await standalone_send(
                    cfg,
                    "oc_grp_t",
                    long_text,
                    thread_id="om_root_1",
                    media_files=[str(att)],
                    transport=tr,
                )
                self.assertTrue(res.get("message_id"))

        im_sends = [c for c in tr.calls if c["method"] == "IM_SEND"]
        im_replies = [c for c in tr.calls if c["method"] == "IM_REPLY"]
        self.assertEqual(im_sends, [], f"Expected zero IM_SEND leaks to main group, got {len(im_sends)}")
        self.assertGreaterEqual(len(im_replies), 7)
        for rep in im_replies:
            self.assertTrue(rep["reply_in_thread"])
            self.assertIn(rep["reply_to"], {"om_root_1", "om_msg_1"})

    async def test_standalone_send_closes_owned_transport_on_success_and_error(self) -> None:
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_s", "app_secret": "sec_s"})

        # 1. Owned transport closed on success
        owned_ok = MagicMock()
        owned_ok.ensure_client = MagicMock()
        owned_ok.send_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_1"}))
        owned_ok.aclose = AsyncMock()
        with patch("hermes_feishu_card2.standalone.FeishuTransport", return_value=owned_ok):
            out = await standalone_send(cfg, "oc_1", "Hello")
            self.assertEqual(out["message_id"], "om_1")
            owned_ok.aclose.assert_awaited_once()

        # 2. Owned transport closed on error
        owned_err = MagicMock()
        owned_err.ensure_client = MagicMock()
        owned_err.send_message = AsyncMock(side_effect=RuntimeError("network down"))
        owned_err.aclose = AsyncMock()
        with patch("hermes_feishu_card2.standalone.FeishuTransport", return_value=owned_err):
            out = await standalone_send(cfg, "oc_1", "Hello")
            self.assertIn("error", out)
            owned_err.aclose.assert_awaited_once()

        # 3. External transport is NOT closed
        ext = MagicMock()
        ext.ensure_client = MagicMock()
        ext.send_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_2"}))
        ext.aclose = AsyncMock()
        out = await standalone_send(cfg, "oc_1", "Hello", transport=ext)
        self.assertEqual(out["message_id"], "om_2")
        ext.aclose.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
