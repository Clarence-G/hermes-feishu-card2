"""Unflagged Hermes runtime footer capture (pre-flag cores, ``footer_capture_unflagged``)."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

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

from gateway.config import PlatformConfig
from hermes_feishu_card2.adapter import FeishuCard2Adapter, _looks_like_runtime_footer
from hermes_feishu_card2.card_builder import EL_FOOTER_NOTE
from hermes_feishu_card2.card_stream import RECENT_FOOTER_WINDOW_S, CardStreamManager
from hermes_feishu_card2.config import resolve_behavior_settings
from hermes_feishu_card2.transport import FeishuApiResult

FOOTER = "glm-5.4 · 23% · 1m11s"

GRAMMAR_POSITIVES = [
    FOOTER,
    "glm-5.4 · 37% · 2m43s",
    "gpt-5 → gpt-5-2026 · 41% · <1s",
    "glm-5.4 · ~/src/hermes-feishu-card2",
    "glm-5.4 · 12% · ↑1.2k ↓300 💭0 · $0.0012 · 3 calls · 5s",
    "kimi-k2 · /Users/someone/work/dir",
    "glm-5.4 · 59s",
    "  glm-5.4 · 23% · 1m11s  ",
]

GRAMMAR_NEGATIVES = [
    "",
    "好的",
    "step 1 · step 2",
    "a · b",
    "glm-5.4",
    "今天天气不错·适合散步 · 23%",
    "glm-5.4 · 23%\n1m11s",
    "23% · glm-5.4",
    "glm-5.4 · 23% · 5s · 1% · 2% · 3% · 4%",  # 7 segments
    "a" * 115 + " · 23% · 5s",  # > 120 chars though otherwise well-formed
]


class FakeCardKitTransport:
    """In-memory mock transport recording every CardKit/IM API call and payload."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.card_counter = 0
        self.msg_counter = 0

    def ensure_client(self):
        from unittest.mock import MagicMock

        return MagicMock()

    async def probe_bot_info_raw(self):
        return {"open_id": "ou_bot_1", "app_name": "Hermes"}

    def start_ws(self, *_args, **_kwargs):
        pass

    def stop_ws(self):
        pass

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths, "queries": queries})
        if uri == "/open-apis/cardkit/v1/cards" and method == "POST":
            self.card_counter += 1
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"7400_{self.card_counter}"})
        return FeishuApiResult(ok=True, code=0)

    async def send_message(self, receive_id: str, msg_type: str, content: str, *, receive_id_type: str = "chat_id", req_uuid=None) -> FeishuApiResult:
        self.msg_counter += 1
        self.calls.append({"method": "IM_SEND", "receive_id": receive_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_sent_{self.msg_counter}"})

    async def reply_message(self, message_id: str, msg_type: str, content: str, *, reply_in_thread: bool = False, req_uuid=None) -> FeishuApiResult:
        self.msg_counter += 1
        self.calls.append({"method": "IM_REPLY", "reply_to": message_id, "reply_in_thread": reply_in_thread, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_reply_{self.msg_counter}"})


def _make_adapter(transport: FakeCardKitTransport, *, capture_unflagged: bool | None = None) -> FeishuCard2Adapter:
    def _reader(key: str, default: Any = None) -> Any:
        if key == "footer_capture_unflagged" and capture_unflagged is not None:
            return capture_unflagged
        return default

    cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_cap", "app_secret": "sec_cap"})
    return FeishuCard2Adapter(cfg, get_plugin_config=_reader, transport=transport)


def _im_sends(calls: list[dict]) -> list[dict]:
    return [c for c in calls if c.get("method") in {"IM_SEND", "IM_REPLY"}]


def _footer_element_writes(tr: FakeCardKitTransport) -> list[str]:
    """Grey footer_note contents written via CardKit element insert/patch."""
    out = []
    for c in tr.calls:
        if c.get("method") == "POST" and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements":
            for el in json.loads((c.get("body") or {}).get("elements", "[]")):
                if el.get("element_id") == EL_FOOTER_NOTE:
                    out.append(el["content"])
        if (
            c.get("method") == "PATCH"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("element_id") == EL_FOOTER_NOTE
        ):
            out.append(json.loads(c["body"]["partial_element"])["content"])
    return out


def _grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


class TestRuntimeFooterGrammar(unittest.TestCase):
    def test_positive_lines(self) -> None:
        for line in GRAMMAR_POSITIVES:
            with self.subTest(line=line):
                self.assertTrue(_looks_like_runtime_footer(line))

    def test_negative_lines(self) -> None:
        for line in GRAMMAR_NEGATIVES:
            with self.subTest(line=line):
                self.assertFalse(_looks_like_runtime_footer(line))

    def test_non_string_input(self) -> None:
        self.assertFalse(_looks_like_runtime_footer(None))


class TestUnflaggedFooterCapture(unittest.IsolatedAsyncioTestCase):
    async def _finalize_stream_card(self, adapter: FeishuCard2Adapter, chat_id: str = "oc_cap"):
        """Stream one card to completion through the manager so it lands in the capture window."""
        manager: CardStreamManager = adapter._stream_manager
        self.assertTrue(await manager.handle_stream_frame("Working on it...", chat_id=chat_id))
        self.assertTrue(await manager.handle_stream_frame("Answer body.", finalize=True, chat_id=chat_id))
        entry = manager._recent_final_cards.get((chat_id, ""))
        self.assertIsNotNone(entry)
        assert entry is not None
        return entry[0]

    async def test_default_on_captures_into_recently_finalized_card(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)  # default settings: capture on
        session = await self._finalize_stream_card(adapter)
        sends_before = len(_im_sends(tr.calls))

        res = await adapter.send("oc_cap", FOOTER)

        self.assertTrue(res.success)
        self.assertEqual(res.message_id, session.card_message_id)
        self.assertEqual(len(_im_sends(tr.calls)), sends_before)  # no new card
        self.assertEqual(_footer_element_writes(tr), [_grey(FOOTER)])
        self.assertTrue(session._unflagged_footer_captured)

    async def test_capture_after_adopted_final_send_merges_with_stats(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)
        manager: CardStreamManager = adapter._stream_manager
        self.assertTrue(await manager.handle_stream_frame("", chat_id="oc_adopt"))
        session = manager._sessions[("oc_adopt", "")]
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        session._created_at = time.monotonic() - 163.2
        # Park the stream card, then deliver the final send un-adopted (plain, pre-flag core).
        self.assertTrue(await manager.handle_stream_frame("✅", finalize=True, chat_id="oc_adopt"))
        self.assertTrue((await adapter.send("oc_adopt", "Final answer.")).success)
        self.assertEqual(session._footer_note, "2m43s · Tools #1")

        res = await adapter.send("oc_adopt", FOOTER)

        self.assertTrue(res.success)
        self.assertEqual(res.message_id, session.card_message_id)
        self.assertEqual(_footer_element_writes(tr)[-1], _grey(f"{FOOTER} · Tools #1"))
        self.assertNotIn("2m43s", session._footer_note)

    async def test_stale_finalized_card_falls_back_to_normal_send(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)
        session = await self._finalize_stream_card(adapter)
        key = ("oc_cap", "")
        manager: CardStreamManager = adapter._stream_manager
        manager._recent_final_cards[key] = (session, time.monotonic() - (RECENT_FOOTER_WINDOW_S + 1))
        sends_before = len(_im_sends(tr.calls))

        res = await adapter.send("oc_cap", FOOTER)

        self.assertTrue(res.success)
        self.assertNotEqual(res.message_id, session.card_message_id)
        self.assertEqual(len(_im_sends(tr.calls)), sends_before + 1)
        self.assertEqual(_footer_element_writes(tr), [])  # footer not stolen into old card

    async def test_second_matching_send_inside_window_falls_through(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)
        await self._finalize_stream_card(adapter)
        first = await adapter.send("oc_cap", FOOTER)
        self.assertTrue(first.success)
        sends_after_first = len(_im_sends(tr.calls))

        second = await adapter.send("oc_cap", FOOTER)

        self.assertTrue(second.success)
        self.assertEqual(len(_im_sends(tr.calls)), sends_after_first + 1)

    async def test_disabled_via_config_falls_back_to_normal_send(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr, capture_unflagged=False)
        session = await self._finalize_stream_card(adapter)
        sends_before = len(_im_sends(tr.calls))

        res = await adapter.send("oc_cap", FOOTER)

        self.assertTrue(res.success)
        self.assertNotEqual(res.message_id, session.card_message_id)
        self.assertEqual(len(_im_sends(tr.calls)), sends_before + 1)

    async def test_non_matching_text_right_after_finalize_sends_normally(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)
        await self._finalize_stream_card(adapter)
        sends_before = len(_im_sends(tr.calls))

        res = await adapter.send("oc_cap", "好的，这一步完成了。")

        self.assertTrue(res.success)
        self.assertEqual(len(_im_sends(tr.calls)), sends_before + 1)

    async def test_set_footer_note_raising_falls_back_to_normal_send(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)
        session = await self._finalize_stream_card(adapter)
        session.set_footer_note = AsyncMock(side_effect=RuntimeError("cardkit down"))
        sends_before = len(_im_sends(tr.calls))

        res = await adapter.send("oc_cap", FOOTER)

        self.assertTrue(res.success)
        self.assertNotEqual(res.message_id, session.card_message_id)
        self.assertEqual(len(_im_sends(tr.calls)), sends_before + 1)

    async def test_flagged_footer_keeps_precedence_over_capture(self) -> None:
        tr = FakeCardKitTransport()
        adapter = _make_adapter(tr)
        manager: CardStreamManager = adapter._stream_manager
        manager.has_active_session = lambda *_a, **_k: True
        manager.set_footer_note = AsyncMock(return_value=True)
        await self._finalize_stream_card(adapter)
        sends_before = len(_im_sends(tr.calls))

        res = await adapter.send("oc_cap", FOOTER, metadata={"_runtime_footer": True})

        self.assertTrue(res.success)
        manager.set_footer_note.assert_awaited_once()
        self.assertEqual(len(_im_sends(tr.calls)), sends_before)


class TestUnflaggedFooterCaptureConfig(unittest.TestCase):
    def test_default_is_on(self) -> None:
        self.assertTrue(resolve_behavior_settings().footer_capture_unflagged)

    def test_explicit_false_opt_out(self) -> None:
        settings = resolve_behavior_settings(lambda k, d=None: False if k == "footer_capture_unflagged" else d)
        self.assertFalse(settings.footer_capture_unflagged)

    def test_falsy_string_opt_out(self) -> None:
        settings = resolve_behavior_settings(lambda k, d=None: "false" if k == "footer_capture_unflagged" else d)
        self.assertFalse(settings.footer_capture_unflagged)

    def test_plugin_yaml_declares_footer_capture_unflagged(self) -> None:
        text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("footer_capture_unflagged:", text)
        after = text.split("footer_capture_unflagged:", 1)[1]
        self.assertTrue(after.lstrip().startswith("type: bool"))
        self.assertIn("default: true", after.split("label:", 1)[0])


if __name__ == "__main__":
    unittest.main()
