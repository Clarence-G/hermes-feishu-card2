"""``footer_stats``: local elapsed/tool-count stats rendered into the card ``footer_note`` slot."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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
from hermes_feishu_card2.card_builder import EL_FOOTER_NOTE  # noqa: E402
from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamSession,
    StreamState,
    _format_stats_duration,
)
from hermes_feishu_card2.config import resolve_behavior_settings  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402

GATEWAY_FOOTER = "glm-5.4 · 12% · ~/quant · 3.4s"


class FakeCardKitTransport:
    """In-memory mock transport recording every CardKit/IM API call and payload."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.card_counter = 0
        self.msg_counter = 0

    def ensure_client(self):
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
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"7300_{self.card_counter}"})
        return FeishuApiResult(ok=True, code=0)

    async def send_message(self, receive_id: str, msg_type: str, content: str, *, receive_id_type: str = "chat_id", req_uuid=None) -> FeishuApiResult:
        self.msg_counter += 1
        self.calls.append({"method": "IM_SEND", "receive_id": receive_id, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_sent_{self.msg_counter}"})

    async def reply_message(self, message_id: str, msg_type: str, content: str, *, reply_in_thread: bool = False, req_uuid=None) -> FeishuApiResult:
        self.msg_counter += 1
        self.calls.append({"method": "IM_REPLY", "reply_to": message_id, "reply_in_thread": reply_in_thread, "msg_type": msg_type, "content": content})
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_reply_{self.msg_counter}"})


class _Footered(str):
    """Local stand-in for ``gateway.runtime_footer.FooteredReply`` (str subclass + attr)."""

    runtime_footer: str

    def __new__(cls, text: str, footer: str):
        instance = super().__new__(cls, f"{text}\n\n{footer}")
        instance.runtime_footer = footer
        return instance


def _footer_inserts(tr: FakeCardKitTransport) -> list[dict]:
    out = []
    for c in tr.calls:
        if c.get("method") == "POST" and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements":
            for el in json.loads((c.get("body") or {}).get("elements", "[]")):
                if el.get("element_id") == EL_FOOTER_NOTE:
                    out.append(el)
    return out


def _footer_patches(tr: FakeCardKitTransport) -> list[str]:
    out = []
    for c in tr.calls:
        if (
            c.get("method") == "PATCH"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("element_id") == EL_FOOTER_NOTE
        ):
            out.append(json.loads(c["body"]["partial_element"])["content"])
    return out


def _grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


class TestFooterStatsSession(unittest.IsolatedAsyncioTestCase):
    def _make_session(self, tr: FakeCardKitTransport, **kwargs) -> CardStreamSession:
        return CardStreamSession(
            transport=tr,
            chat_id="oc_fs",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            **kwargs,
        )

    async def test_default_on_finalize_writes_elapsed_and_tools(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr)
        self.assertTrue(session.footer_stats)
        await session.handle_frame("Working...", finalize=False)
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        await session.record_tool_start("terminal", {"command": "ls"})
        await session.record_tool_end("terminal")
        session._created_at = time.monotonic() - 163.2  # 2m43s
        self.assertTrue(await session.handle_frame("All done.", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(session._footer_note, "2m43s · Tools #2")
        self.assertEqual(_footer_inserts(tr), [{"tag": "markdown", "element_id": EL_FOOTER_NOTE, "content": _grey("2m43s · Tools #2")}])
        self.assertEqual(_footer_patches(tr), [])

    async def test_footer_stats_disabled_writes_no_footer(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr, footer_stats=False)
        self.assertFalse(session.footer_stats)
        await session.handle_frame("Working...", finalize=False)
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        session._created_at = time.monotonic() - 163.2
        self.assertTrue(await session.handle_frame("All done.", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(session._footer_note, "")
        self.assertEqual(_footer_inserts(tr), [])
        self.assertEqual(_footer_patches(tr), [])

    async def test_zero_tools_footer_has_no_tools_segment(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr)
        await session.handle_frame("Plain answer.", finalize=False)
        session._created_at = time.monotonic() - 65.2  # 1m5s
        self.assertTrue(await session.handle_frame("Plain answer.", finalize=True))
        self.assertEqual(session._footer_note, "1m5s")
        self.assertNotIn("Tools", session._footer_note)
        self.assertEqual(_footer_inserts(tr), [{"tag": "markdown", "element_id": EL_FOOTER_NOTE, "content": _grey("1m5s")}])

    async def test_fast_toolless_turn_writes_no_footer_at_all(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr)
        await session.handle_frame("Quick answer.", finalize=False)
        self.assertTrue(await session.handle_frame("Quick answer.", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(session._footer_note, "")
        self.assertEqual(_footer_inserts(tr), [])
        self.assertEqual(_footer_patches(tr), [])

    async def test_gateway_footer_merges_with_tools_segment_only(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr)
        await session.handle_frame("Working...", finalize=False)
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        session._created_at = time.monotonic() - 163.2
        self.assertTrue(await session.handle_frame("All done.", finalize=True))
        self.assertEqual(session._footer_note, "2m43s · Tools #1")

        self.assertTrue(await session.set_footer_note(GATEWAY_FOOTER))
        combined = f"{GATEWAY_FOOTER} · Tools #1"
        self.assertEqual(session._footer_note, combined)
        # Exactly one latency-ish token (the gateway's), no local elapsed, no empty parts.
        self.assertNotIn("2m43s", session._footer_note)
        self.assertEqual(session._footer_note.count(" · "), GATEWAY_FOOTER.count(" · ") + 1)
        self.assertEqual(_footer_patches(tr), [_grey(combined)])

    async def test_gateway_footer_before_finalize_drops_local_elapsed(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr)
        await session.handle_frame("Working...", finalize=False)
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        session._created_at = time.monotonic() - 163.2
        self.assertTrue(await session.set_footer_note(GATEWAY_FOOTER))
        self.assertEqual(session._footer_note, GATEWAY_FOOTER)
        self.assertTrue(await session.handle_frame("All done.", finalize=True))
        self.assertEqual(session._footer_note, f"{GATEWAY_FOOTER} · Tools #1")
        self.assertNotIn("2m43s", session._footer_note)

    async def test_stats_builder_exception_keeps_finalize_alive(self) -> None:
        tr = FakeCardKitTransport()
        session = self._make_session(tr)
        await session.handle_frame("Working...", finalize=False)
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        with patch.object(CardStreamSession, "_format_footer_stats", side_effect=RuntimeError("boom")):
            self.assertTrue(await session.handle_frame("All done.", finalize=True))
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(session._footer_note, "")
        self.assertEqual(_footer_inserts(tr), [])

    def test_format_stats_duration_matches_hfc(self) -> None:
        self.assertEqual(_format_stats_duration(0.8), "1s")
        self.assertEqual(_format_stats_duration(59.4), "59s")
        self.assertEqual(_format_stats_duration(163.0), "2m43s")
        self.assertEqual(_format_stats_duration(3723.0), "1h2m3s")


class TestFooterStatsAdoptPath(unittest.IsolatedAsyncioTestCase):
    async def test_adopted_final_send_merges_gateway_footer_with_stats(self) -> None:
        """Parked stream card + ``FooteredReply`` final send: one grey line, gateway elapsed only."""
        tr = FakeCardKitTransport()
        cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_fs", "app_secret": "sec_fs"})
        adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=tr)
        manager = adapter._stream_manager

        self.assertTrue(await manager.handle_stream_frame("", chat_id="oc_adopt"))
        session = manager._sessions[("oc_adopt", "")]
        self.assertTrue(session.footer_stats)  # default on via behavior settings
        await session.record_tool_start("read_file", {"path": "README.md"})
        await session.record_tool_end("read_file")
        await session.record_tool_start("terminal", {"command": "ls"})
        await session.record_tool_end("terminal")
        session._created_at = time.monotonic() - 163.2

        # Park the stream card: empty body + ✅ finalize with tool activity.
        self.assertTrue(await manager.handle_stream_frame("✅", finalize=True, chat_id="oc_adopt"))
        self.assertIn(session, manager._pending_final_cards.values())

        res = await adapter.send("oc_adopt", _Footered("Final answer.", GATEWAY_FOOTER))
        self.assertTrue(res.success)
        self.assertEqual(session.state, StreamState.CLOSED)
        self.assertEqual(session._footer_note, f"{GATEWAY_FOOTER} · Tools #2")
        self.assertNotIn("2m43s", session._footer_note)
        self.assertEqual(_footer_patches(tr), [_grey(f"{GATEWAY_FOOTER} · Tools #2")])
        # Adopted into the existing card: the reply body carries no gateway footer text.
        self.assertNotIn(GATEWAY_FOOTER, session.full_text)


class TestFooterStatsConfig(unittest.TestCase):
    def test_default_is_on(self) -> None:
        self.assertTrue(resolve_behavior_settings().footer_stats)

    def test_explicit_false_opt_out(self) -> None:
        settings = resolve_behavior_settings(lambda k, d=None: False if k == "footer_stats" else d)
        self.assertFalse(settings.footer_stats)

    def test_falsy_string_opt_out(self) -> None:
        settings = resolve_behavior_settings(lambda k, d=None: "false" if k == "footer_stats" else d)
        self.assertFalse(settings.footer_stats)

    def test_plugin_yaml_declares_footer_stats(self) -> None:
        text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("footer_stats:", text)
        after = text.split("footer_stats:", 1)[1]
        self.assertTrue(after.lstrip().startswith("type: bool"))
        self.assertIn("default: true", after.split("label:", 1)[0])


if __name__ == "__main__":
    unittest.main()
