"""Hermes runtime footer rendered into the card ``footer_note`` slot."""

from __future__ import annotations

import importlib.util
import json
import sys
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

from gateway.config import PlatformConfig  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.card_builder import EL_FOOTER_NOTE, EL_MD_BODY  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402

FOOTER = "glm-5.3-flash · 12% · ~/quant"


class FooterMockTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.msg_seq = 0

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths})
        return FeishuApiResult(ok=True, code=0, data={})

    async def send_message(self, receive_id: str, msg_type: str, content: str, *, receive_id_type: str = "chat_id", req_uuid=None) -> FeishuApiResult:
        self.msg_seq += 1
        self.calls.append({"method": "IM_SEND", "receive_id": receive_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_send_{self.msg_seq}"})

    async def reply_message(self, message_id: str, msg_type: str, content: str, *, reply_in_thread: bool = False, req_uuid=None) -> FeishuApiResult:
        self.msg_seq += 1
        self.calls.append({"method": "IM_REPLY", "reply_to": message_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_reply_{self.msg_seq}"})


class _Footered(str):
    """Local stand-in for ``gateway.runtime_footer.FooteredReply`` (str subclass + attr)."""

    runtime_footer: str

    def __new__(cls, text: str, footer: str):
        instance = super().__new__(cls, f"{text}\n\n{footer}")
        instance.runtime_footer = footer
        return instance


def _make_adapter(transport: FooterMockTransport) -> FeishuCard2Adapter:
    cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_footer", "app_secret": "sec_footer"})
    return FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=transport)


def _card_sends(calls: list[dict]) -> list[dict[str, Any]]:
    """Return parsed card JSON payloads of interactive-card sends."""
    out = []
    for c in calls:
        if c.get("method") in {"IM_SEND", "IM_REPLY"} and c.get("msg_type") == "interactive":
            out.append(json.loads(c["content"]))
    return out


def _element(card: dict[str, Any], element_id: str) -> dict[str, Any] | None:
    for el in card.get("body", {}).get("elements", []):
        if el.get("element_id") == element_id:
            return el
    return None


class TestRuntimeFooterNote(unittest.IsolatedAsyncioTestCase):
    async def test_footered_reply_footer_moves_to_footer_note(self) -> None:
        tr = FooterMockTransport()
        adapter = _make_adapter(tr)
        res = await adapter.send("oc_e2e", _Footered("The deploy is done.", FOOTER))
        self.assertTrue(res.success)
        cards = _card_sends(tr.calls)
        self.assertEqual(len(cards), 1)
        body = _element(cards[0], EL_MD_BODY)
        note = _element(cards[0], EL_FOOTER_NOTE)
        assert body is not None and note is not None
        self.assertEqual(body["content"], "The deploy is done.")
        self.assertNotIn(FOOTER, body["content"])
        self.assertEqual(note["content"], f"<font color='grey'>{FOOTER}</font>")

    async def test_footer_only_on_last_chunk_of_multi_card_body(self) -> None:
        tr = FooterMockTransport()
        adapter = _make_adapter(tr)
        big_body = ("word " * 9000).strip() + "\n"  # ~36 KB -> forced card split
        res = await adapter.send("oc_e2e", _Footered(big_body, FOOTER))
        self.assertTrue(res.success)
        cards = _card_sends(tr.calls)
        self.assertGreaterEqual(len(cards), 2)
        for card in cards[:-1]:
            self.assertIsNone(_element(card, EL_FOOTER_NOTE))
        note = _element(cards[-1], EL_FOOTER_NOTE)
        self.assertIsNotNone(note)
        assert note is not None
        self.assertIn(FOOTER, note["content"])
        # Footer stripped from the carried body: no chunk contains the raw footer text.
        for card in cards:
            body = _element(card, EL_MD_BODY)
            assert body is not None
            self.assertNotIn(FOOTER, body["content"])

    async def test_trailing_footer_flag_without_active_stream_sends_minimal_card(self) -> None:
        tr = FooterMockTransport()
        adapter = _make_adapter(tr)
        res = await adapter.send("oc_e2e", FOOTER, metadata={"_runtime_footer": True})
        self.assertTrue(res.success)
        cards = _card_sends(tr.calls)
        self.assertEqual(len(cards), 1)
        body = _element(cards[0], EL_MD_BODY)
        note = _element(cards[0], EL_FOOTER_NOTE)
        assert body is not None and note is not None
        self.assertEqual(body["content"].strip(), "")
        self.assertEqual(note["content"], f"<font color='grey'>{FOOTER}</font>")

    async def test_trailing_footer_flag_with_active_stream_attaches_without_new_card(self) -> None:
        tr = FooterMockTransport()
        adapter = _make_adapter(tr)
        adapter._stream_manager.has_active_session = lambda *_a, **_k: True
        adapter._stream_manager.set_footer_note = AsyncMock(return_value=True)
        res = await adapter.send("oc_e2e", FOOTER, metadata={"_runtime_footer": True, "thread_id": "omt_1"})
        self.assertTrue(res.success)
        self.assertEqual(res.message_id, "")
        adapter._stream_manager.set_footer_note.assert_awaited_once()
        args = adapter._stream_manager.set_footer_note.await_args
        self.assertEqual(args.args, ("oc_e2e", FOOTER))
        self.assertEqual(args.kwargs.get("thread_id"), "omt_1")
        self.assertEqual(_card_sends(tr.calls), [])

    async def test_plain_send_without_footer_keeps_card_shape(self) -> None:
        tr = FooterMockTransport()
        adapter = _make_adapter(tr)
        res = await adapter.send("oc_e2e", "Ordinary reply body.")
        self.assertTrue(res.success)
        cards = _card_sends(tr.calls)
        self.assertEqual(len(cards), 1)
        self.assertIsNone(_element(cards[0], EL_FOOTER_NOTE))
        body = _element(cards[0], EL_MD_BODY)
        assert body is not None
        self.assertEqual(body["content"], "Ordinary reply body.")

    async def test_footered_reply_adopted_into_stream_card_keeps_footer(self) -> None:
        """When the final send is adopted into a parked stream card, the footer rides along."""
        from hermes_feishu_card2.card_stream import CardStreamManager

        tr = FooterMockTransport()
        adapter = _make_adapter(tr)
        manager: CardStreamManager = adapter._stream_manager

        class _FakeSession:
            card_id = "7400_adopt"
            card_message_id = "om_adopt_1"
            state = "STREAMING"
            awaiting_approval_resume = False
            _approval_notice_active = False

            async def flush_panel_now(self) -> None:
                return None

            def _clear_approval_notice_if_active(self) -> None:
                return None

            async def handle_frame(self, text: str, *, finalize: bool = False) -> bool:
                return True

            async def set_footer_note(self, text: str) -> bool:
                self.footer_text = text
                return True

        fake = _FakeSession()
        manager._pending_final_cards[("oc_e2e", "")] = fake  # type: ignore[assignment]
        res = await adapter.send("oc_e2e", _Footered("Adopted answer.", FOOTER))
        self.assertTrue(res.success)
        self.assertEqual(fake.footer_text, FOOTER)
        self.assertEqual(_card_sends(tr.calls), [])


if __name__ == "__main__":
    unittest.main()
