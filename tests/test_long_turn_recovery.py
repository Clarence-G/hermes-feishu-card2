"""Regression tests for long-running (>10m / >30m) CardKit streaming turns."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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

from hermes_feishu_card2.card_stream import CardStreamSession, StreamState  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402
from hermes_feishu_card2.turn_registry import TurnContextRegistry  # noqa: E402


class LongTurnTransport:
    """CardKit transport mock supporting streaming-mode-closed errors and in-place PATCH."""

    def __init__(self, *, reject_streaming_reopen: bool = False) -> None:
        self.calls: list[dict] = []
        self.reject_streaming_reopen = reject_streaming_reopen
        self.put_content_errors: list[tuple[int, str]] = []
        self.card_counter = 0
        self.msg_counter = 0

    def queue_put_content_error(self, code: int, msg: str) -> None:
        self.put_content_errors.append((code, msg))

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths, "queries": queries})

        if uri == "/open-apis/cardkit/v1/cards" and method == "POST":
            self.card_counter += 1
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"7300_{self.card_counter}"})

        if uri == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content" and method == "PUT":
            if self.put_content_errors:
                code, msg = self.put_content_errors.pop(0)
                return FeishuApiResult(ok=False, code=code, msg=msg)
            return FeishuApiResult(ok=True, code=0)

        if uri == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id" and method == "PATCH":
            return FeishuApiResult(ok=True, code=0)

        if uri == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id" and method == "PUT":
            return FeishuApiResult(ok=True, code=0)

        if uri == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id" and method == "DELETE":
            return FeishuApiResult(ok=True, code=0)

        if uri == "/open-apis/cardkit/v1/cards/:card_id/elements" and method == "POST":
            return FeishuApiResult(ok=True, code=0)

        if uri == "/open-apis/cardkit/v1/cards/:card_id/batch_update" and method == "POST":
            try:
                actions = json.loads(body["actions"])
            except Exception:
                return FeishuApiResult(ok=False, code=9499, msg="Invalid JSON actions")
            if not isinstance(actions, list):
                return FeishuApiResult(ok=False, code=9499, msg="Actions must be a JSON list")
            return FeishuApiResult(ok=True, code=0)

        if uri == "/open-apis/cardkit/v1/cards/:card_id/settings" and method == "PATCH":
            parsed = json.loads((body or {}).get("settings", "{}"))
            streaming_mode = bool((parsed.get("config") or {}).get("streaming_mode"))
            if streaming_mode and self.reject_streaming_reopen:
                return FeishuApiResult(ok=False, code=400, msg="settings reopen rejected")
            return FeishuApiResult(ok=True, code=0)

        return FeishuApiResult(ok=True, code=0)

    async def send_message(
        self,
        receive_id: str,
        msg_type: str,
        content: str,
        *,
        receive_id_type: str = "chat_id",
        req_uuid=None,
    ) -> FeishuApiResult:
        self.msg_counter += 1
        self.calls.append(
            {
                "method": "IM_SEND",
                "receive_id": receive_id,
                "msg_type": msg_type,
                "content": content,
            }
        )
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_sent_{self.msg_counter}"})

    async def reply_message(
        self,
        message_id: str,
        msg_type: str,
        content: str,
        *,
        reply_in_thread: bool = False,
        req_uuid=None,
    ) -> FeishuApiResult:
        self.msg_counter += 1
        self.calls.append(
            {
                "method": "IM_REPLY",
                "reply_to": message_id,
                "reply_in_thread": reply_in_thread,
                "msg_type": msg_type,
                "content": content,
            }
        )
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_reply_{self.msg_counter}"})


def _md_body_puts(tr: LongTurnTransport) -> list[dict]:
    return [
        c
        for c in tr.calls
        if c.get("method") == "PUT"
        and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content"
        and (c.get("paths") or {}).get("element_id") == "md_body"
    ]


def _md_body_patches(tr: LongTurnTransport) -> list[dict]:
    return [
        c
        for c in tr.calls
        if c.get("method") == "PATCH"
        and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
        and (c.get("paths") or {}).get("element_id") == "md_body"
    ]


def _patch_element_calls(tr: LongTurnTransport, element_id: str) -> list[dict]:
    return [
        c
        for c in tr.calls
        if c.get("method") == "PATCH"
        and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
        and (c.get("paths") or {}).get("element_id") == element_id
    ]


def _settings_patches(tr: LongTurnTransport) -> list[dict]:
    return [
        c
        for c in tr.calls
        if c.get("method") == "PATCH"
        and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/settings"
    ]


def _put_element_calls(tr: LongTurnTransport, element_id: str) -> list[dict]:
    return [
        c
        for c in tr.calls
        if c.get("method") == "PUT"
        and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
        and (c.get("paths") or {}).get("element_id") == element_id
    ]


def _im_message_calls(tr: LongTurnTransport) -> list[dict]:
    return [c for c in tr.calls if c.get("method") in {"IM_SEND", "IM_REPLY"}]


class TestLongTurnRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_window_300309_streaming_closed_falls_back_to_in_place_patch(self) -> None:
        tr = LongTurnTransport(reject_streaming_reopen=True)
        session = CardStreamSession(
            transport=tr,
            chat_id="oc_long_fixed",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            panel_streaming_mode="fixed-window",
        )
        await session.handle_frame("", finalize=False)
        await session.set_status_notice("⏳ Working")
        await session.append_thinking_delta("Long running analysis for fixed window.")
        self.assertEqual(session.state, StreamState.STREAMING)
        self.assertEqual(tr.card_counter, 1)

        tr.queue_put_content_error(300309, "ErrMsg: streaming mode is closed; ")
        ok = await session.handle_frame("Partial answer", finalize=False)
        self.assertTrue(ok)
        self.assertEqual(session.state, StreamState.STREAMING)
        self.assertTrue(session._streaming_closed_by_server)

        # Body landed in the original card via PATCH, no second static card was sent.
        md_patches = _md_body_patches(tr)
        self.assertEqual(len(md_patches), 1)
        self.assertEqual(json.loads(md_patches[0]["body"]["partial_element"]), {"content": "Partial answer"})
        self.assertEqual(tr.card_counter, 1)
        self.assertEqual(len(_im_message_calls(tr)), 1)
        reopen_patches = _settings_patches(tr)
        self.assertEqual(len(reopen_patches), 1)
        self.assertTrue(json.loads(reopen_patches[0]["body"]["settings"])["config"]["streaming_mode"])

        # Subsequent body updates go straight to PATCH and never hit PUT/300309 again.
        self.assertTrue(await session.handle_frame("Partial answer continued", finalize=False))
        self.assertEqual(len(_md_body_puts(tr)), 1)
        self.assertEqual(len(_md_body_patches(tr)), 2)
        self.assertTrue(await session.handle_frame("Partial answer continued final", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(len(_md_body_puts(tr)), 1)
        self.assertEqual(len(_md_body_patches(tr)), 3)
        self.assertEqual(
            json.loads(_md_body_patches(tr)[-1]["body"]["partial_element"]),
            {"content": "Partial answer continued final"},
        )

        # Status cleared and fixed-window thinking panel finalized collapsed on the same card.
        self.assertEqual(session._status_notice, "")
        delete_status = [
            c
            for c in tr.calls
            if c.get("method") == "DELETE"
            and (c.get("paths") or {}).get("element_id") == "status_placeholder"
        ]
        self.assertGreaterEqual(len(delete_status), 1)
        put_panels = _put_element_calls(tr, "thinking_panel")
        self.assertEqual(len(put_panels), 1)
        final_panel = json.loads(put_panels[0]["body"]["element"])
        self.assertFalse(final_panel["expanded"])
        serialized_panel = json.dumps(final_panel, ensure_ascii=False)
        self.assertIn("Long running analysis for fixed window.", serialized_panel)
        self.assertNotIn("Working", serialized_panel)
        collapse_patches = _patch_element_calls(tr, "thinking_panel")
        self.assertGreaterEqual(len(collapse_patches), 1)
        self.assertEqual(json.loads(collapse_patches[-1]["body"]["partial_element"]), {"expanded": False})

        self.assertEqual(tr.card_counter, 1)
        self.assertEqual(len(_im_message_calls(tr)), 1)
        final_settings = json.loads(_settings_patches(tr)[-1]["body"]["settings"])
        self.assertFalse(final_settings["config"]["streaming_mode"])

    async def test_compact_300309_streaming_closed_patches_body_and_swaps_status_via_batch_update(self) -> None:
        tr = LongTurnTransport(reject_streaming_reopen=True)
        session = CardStreamSession(
            transport=tr,
            chat_id="oc_long_compact",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            panel_streaming_mode="compact",
        )
        await session.handle_frame("", finalize=False)
        await session.append_thinking_delta("Compact long running analysis.")
        await session.set_status_notice("⏳ Working")
        self.assertEqual(tr.card_counter, 1)

        tr.queue_put_content_error(300309, "ErrMsg: streaming mode is closed; ")
        self.assertTrue(await session.handle_frame("Compact answer", finalize=False))
        self.assertTrue(session._streaming_closed_by_server)
        self.assertEqual(len(_md_body_patches(tr)), 1)
        self.assertEqual(json.loads(_md_body_patches(tr)[0]["body"]["partial_element"]), {"content": "Compact answer"})
        self.assertEqual(
            [c for c in tr.calls if c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements"],
            [],
        )

        self.assertTrue(await session.handle_frame("Compact answer final", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(len(_md_body_puts(tr)), 1)
        self.assertEqual(len(_md_body_patches(tr)), 2)
        self.assertEqual(
            json.loads(_md_body_patches(tr)[-1]["body"]["partial_element"]),
            {"content": "Compact answer final"},
        )

        batch_calls = [
            c
            for c in tr.calls
            if c.get("method") == "POST"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/batch_update"
        ]
        self.assertEqual(len(batch_calls), 1)
        actions = json.loads(batch_calls[0]["body"]["actions"])
        self.assertEqual(actions[0]["action"], "delete_elements")
        self.assertEqual(actions[0]["params"]["element_ids"], ["status_placeholder"])
        self.assertEqual(actions[1]["action"], "add_elements")
        self.assertEqual(actions[1]["params"]["target_element_id"], "md_body")
        self.assertEqual(actions[1]["params"]["type"], "insert_before")
        swapped_panel = actions[1]["params"]["elements"][0]
        self.assertEqual(swapped_panel["element_id"], "thinking_panel")
        self.assertFalse(swapped_panel["expanded"])
        self.assertEqual(swapped_panel["elements"][0]["content"], "Compact long running analysis.")
        self.assertNotIn("Working", json.dumps(swapped_panel, ensure_ascii=False))

        self.assertEqual(tr.card_counter, 1)
        self.assertEqual(len(_im_message_calls(tr)), 1)

    async def test_unrecoverable_schema_fallback_cleans_original_card_panel_and_status(self) -> None:
        tr = LongTurnTransport()
        session = CardStreamSession(
            transport=tr,
            chat_id="oc_long_schema_fallback",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            panel_streaming_mode="fixed-window",
        )
        await session.handle_frame("", finalize=False)
        await session.append_thinking_delta("Reasoning before schema failure.")
        await session.set_status_notice("⏳ Working")
        self.assertTrue(session._panel_inserted)
        self.assertEqual(session._status_notice, "⏳ Working")

        tr.queue_put_content_error(300309, "ErrMsg: invalid card schema")
        self.assertTrue(await session.handle_frame("Final body fallback", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)

        # Ordinary schema 300309 still degrades to a static fallback card, not PATCH fallback.
        self.assertFalse(session._streaming_closed_by_server)
        self.assertEqual(_md_body_patches(tr), [])
        self.assertEqual(tr.card_counter, 1)
        im_calls = _im_message_calls(tr)
        self.assertEqual(len(im_calls), 2)
        self.assertEqual(im_calls[-1]["msg_type"], "interactive")

        # Original card's Working notice cleared and panel got a best-effort finalize/collapse.
        self.assertEqual(session._status_notice, "")
        self.assertFalse(session._approval_notice_active)
        put_panels = _put_element_calls(tr, "thinking_panel")
        self.assertEqual(len(put_panels), 1)
        final_panel = json.loads(put_panels[0]["body"]["element"])
        self.assertFalse(final_panel["expanded"])
        self.assertIn(
            "Reasoning before schema failure.",
            json.dumps(final_panel, ensure_ascii=False),
        )
        self.assertNotIn("Working", json.dumps(final_panel, ensure_ascii=False))
        collapse_patches = _patch_element_calls(tr, "thinking_panel")
        self.assertGreaterEqual(len(collapse_patches), 1)
        self.assertEqual(json.loads(collapse_patches[-1]["body"]["partial_element"]), {"expanded": False})
        delete_status = [
            c
            for c in tr.calls
            if c.get("method") == "DELETE"
            and (c.get("paths") or {}).get("element_id") == "status_placeholder"
        ]
        self.assertGreaterEqual(len(delete_status), 1)

    async def test_turn_registry_sliding_ttl_survives_activity_then_expires(self) -> None:
        reg = TurnContextRegistry(ttl_seconds=0.05)
        loop = asyncio.get_running_loop()
        session = type("Session", (), {"loop": loop})()
        env_map = {
            "HERMES_SESSION_PLATFORM": "feishu_card2",
            "HERMES_SESSION_CHAT_ID": "oc_sliding",
            "HERMES_SESSION_THREAD_ID": "th_sliding",
        }
        with patch(
            "hermes_feishu_card2.turn_registry.get_session_env",
            side_effect=lambda key, default="": env_map.get(key, default),
        ):
            reg.register_stream(
                session,
                chat_id="oc_sliding",
                thread_id="th_sliding",
                reply_to="om_sliding",
            )
            reg.bind_session_id("sid_sliding", session)

            started = time.monotonic()
            for idx in range(9):
                await asyncio.sleep(0.025)
                if idx % 3 == 0:
                    self.assertIs(
                        reg.lookup_for_hook(
                            {"surface": "feishu_card2", "session_id": "sid_sliding"},
                            is_stream_hook=True,
                        ),
                        session,
                    )
                elif idx % 3 == 1:
                    reg.touch_stream(session)
                    self.assertIs(reg.get_by_route("oc_sliding", "th_sliding"), session)
                else:
                    # Fallback route match must also refresh the sliding TTL.
                    self.assertIs(
                        reg.lookup_for_hook({"surface": "feishu_card2"}, is_stream_hook=True),
                        session,
                    )
            self.assertGreater(time.monotonic() - started, 0.1)

            # Stop all activity for longer than ttl_seconds -> normal eviction.
            await asyncio.sleep(0.08)
            self.assertIsNone(reg.get_by_route("oc_sliding", "th_sliding"))
            self.assertNotIn(id(session), reg._created_at)
            self.assertNotIn("sid_sliding", reg._by_session_id)
            reg.touch_stream(session)
            self.assertNotIn(id(session), reg._created_at)


if __name__ == "__main__":
    unittest.main()
