"""Tests for background subagent badge integrated into ``footer_stats`` (stdlib unittest)."""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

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

from hermes_feishu_card2.card_builder import EL_FOOTER_NOTE  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamSession, StreamState  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402


class _FakeTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.card_counter = 0
        self.msg_counter = 0

    def ensure_client(self):
        return MagicMock()

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths})
        if uri == "/open-apis/cardkit/v1/cards" and method == "POST":
            self.card_counter += 1
            return FeishuApiResult(ok=True, code=0, data={"card_id": f"7300_{self.card_counter}"})
        return FeishuApiResult(ok=True, code=0)

    async def send_message(self, receive_id: str, msg_type: str, content: str, *, receive_id_type: str = "chat_id", req_uuid=None) -> FeishuApiResult:
        self.msg_counter += 1
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_sent_{self.msg_counter}"})

    async def reply_message(self, message_id: str, msg_type: str, content: str, *, reply_in_thread: bool = False, req_uuid=None) -> FeishuApiResult:
        self.msg_counter += 1
        return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_reply_{self.msg_counter}"})


def _footer_inserts(tr: _FakeTransport) -> list[str]:
    out = []
    for c in tr.calls:
        if c.get("method") == "POST" and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements":
            for el in json.loads((c.get("body") or {}).get("elements", "[]")):
                if el.get("element_id") == EL_FOOTER_NOTE:
                    out.append(el.get("content", ""))
    return out


def _footer_patches(tr: _FakeTransport) -> list[str]:
    out = []
    for c in tr.calls:
        if (
            c.get("method") == "PATCH"
            and c.get("uri") == "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id"
            and (c.get("paths") or {}).get("element_id") == EL_FOOTER_NOTE
        ):
            out.append(json.loads(c["body"]["partial_element"])["content"])
    return out


class BackgroundSubagentBadgeTest(unittest.IsolatedAsyncioTestCase):
    def _make_session(self, tr: _FakeTransport, **kwargs) -> CardStreamSession:
        return CardStreamSession(
            transport=tr,
            chat_id="oc_bg",
            throttle_ms=0,
            thinking_throttle_ms=0,
            qps_limit=1000.0,
            **kwargs,
        )

    async def test_normal_turn_without_subagents_keeps_footer_unchanged(self):
        tr = _FakeTransport()
        s = self._make_session(tr)
        await s.handle_frame("Plain answer.", finalize=False)
        await s.record_tool_start("read_file", {"path": "a.py"})
        await s.record_tool_end("read_file")
        self.assertTrue(await s.handle_frame("Done.", finalize=True))
        self.assertEqual(s.state, StreamState.CLOSED)
        self.assertFalse(s._had_background_subagent)
        self.assertEqual(s._footer_note, "Tools #1")
        self.assertEqual(len(_footer_inserts(tr)), 1)
        self.assertEqual(_footer_patches(tr), [])

    async def test_en_badge_lifecycle_and_single_patch_per_transition(self):
        tr = _FakeTransport()
        s = self._make_session(tr, language="en")
        await s.handle_frame("Delegating...", finalize=False)
        await s.record_subagent_start(role="researcher", goal="topic A", child_id="c1")
        await s.record_subagent_start(role="researcher", goal="topic B", child_id="c2")
        self.assertTrue(await s.handle_frame("Initial summary.", finalize=True))
        self.assertEqual(s.state, StreamState.CLOSED)
        self.assertTrue(s._had_background_subagent)
        self.assertIn("🔄 2 background", s._footer_note)
        self.assertEqual(len(_footer_inserts(tr)), 1, "badge rides the single footer_stats write at close")
        self.assertEqual(_footer_patches(tr), [], "finalize must not issue an extra footer PATCH")

        tr.calls.clear()
        await s.record_subagent_stop(role="researcher", child_id="c1")
        patches = _footer_patches(tr)
        self.assertEqual(len(patches), 1, "one subagent completion must trigger at most one footer PATCH")
        self.assertIn("🔄 1 background", patches[0])
        self.assertNotIn("background done", patches[0])

        tr.calls.clear()
        await s.record_subagent_stop(role="researcher", child_id="c2")
        patches = _footer_patches(tr)
        self.assertEqual(len(patches), 1)
        self.assertIn("✓ background done", patches[0])
        self.assertNotIn("🔄", patches[0])

        # Idempotency: unchanged combined footer produces zero further PATCH calls.
        tr.calls.clear()
        async with s._card_lock:
            await s._write_footer_note_locked()
        self.assertEqual(_footer_patches(tr), [])

    async def test_zh_badge_labels(self):
        tr = _FakeTransport()
        s = self._make_session(tr, language="zh")
        await s.handle_frame("开始调研", finalize=False)
        await s.record_subagent_start(role="调研员", goal="主题", child_id="c1")
        self.assertTrue(await s.handle_frame("初步结果", finalize=True))
        self.assertIn("🔄 1 个后台任务运行中", s._footer_note)
        tr.calls.clear()
        await s.record_subagent_stop(role="调研员", child_id="c1")
        patches = _footer_patches(tr)
        self.assertEqual(len(patches), 1)
        self.assertIn("✓ 后台任务已完成", patches[0])

    async def test_footer_stats_false_disables_badge_and_footer_writes(self):
        tr = _FakeTransport()
        s = self._make_session(tr, footer_stats=False, language="en")
        await s.handle_frame("Working", finalize=False)
        await s.record_subagent_start(role="researcher", goal="A", child_id="c1")
        self.assertTrue(await s.handle_frame("Done", finalize=True))
        tr.calls.clear()
        await s.record_subagent_stop(role="researcher", child_id="c1")
        self.assertEqual(_footer_inserts(tr), [])
        self.assertEqual(_footer_patches(tr), [])
        self.assertEqual(s._footer_note, "")

    async def test_sync_subagent_finished_before_close_omits_background_badge(self):
        tr = _FakeTransport()
        s = self._make_session(tr, language="en")
        await s.handle_frame("Delegating synchronously...", finalize=False)
        await s.record_subagent_start(role="researcher", goal="sync task", child_id="c_sync")
        await s.record_subagent_stop(role="researcher", child_id="c_sync")
        self.assertTrue(await s.handle_frame("All done synchronously.", finalize=True))
        self.assertEqual(s.state, StreamState.CLOSED)
        self.assertFalse(s._had_background_subagent)
        self.assertNotIn("background", s._footer_note)
        self.assertEqual(s._footer_note, "Tools #1")

    def test_no_new_config_key_added(self):
        yaml_text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertNotIn("background_badge", yaml_text)
        cfg_src = (ROOT / "config.py").read_text(encoding="utf-8")
        self.assertNotIn("background_badge", cfg_src)


if __name__ == "__main__":
    unittest.main()
