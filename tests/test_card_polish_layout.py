"""Regression tests for panel placement/width, card width mode and panel-off decoupling."""

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401  (sets up core import paths / stubs)

from hermes_feishu_card2.config import (  # noqa: E402
    normalize_card_width_mode,
    normalize_panel_width,
    normalize_panels_position,
    resolve_behavior_settings,
)
from hermes_feishu_card2.card_builder import (  # noqa: E402
    EL_PANEL_WRAP,
    build_approval_resolved_card,
    build_clarify_resolved_card,
    build_clarify_retired_card,
    build_picker_resolved_card,
    build_settings_payload,
    build_slash_confirm_resolved_card,
    build_static_card,
    build_streaming_card,
    build_thinking_panel_element,
    build_update_prompt_resolved_card,
    build_vault_code_resolved_card,
    wrap_auto_width_panel,
)
from hermes_feishu_card2.card_stream import CardStreamManager, CardStreamSession, StreamState  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402


class _DummyTransport:
    async def request_json(self, *a, **kw):
        raise AssertionError("unexpected transport call")


class _RecordingTransport:
    def __init__(self):
        self.calls: list[tuple[str, str, dict, dict]] = []

    async def request_json(self, method, path, body=None, paths=None, **kw):
        self.calls.append((method, path, body or {}, paths or {}))
        return FeishuApiResult(ok=True, code=0, msg="ok", data={})


def _find_tags(node, tag: str) -> list[dict]:
    out = []
    if isinstance(node, dict):
        if node.get("tag") == tag:
            out.append(node)
        for v in node.values():
            out.extend(_find_tags(v, tag))
    elif isinstance(node, list):
        for item in node:
            out.extend(_find_tags(item, tag))
    return out


class TestConfigNormalization(unittest.TestCase):
    def test_panels_position_off_aliases(self):
        for v in ("off", "OFF", "hidden", "none", "disabled"):
            self.assertEqual(normalize_panels_position(v), "off")
        self.assertEqual(normalize_panels_position("bottom"), "bottom")
        self.assertEqual(normalize_panels_position("garbage"), "top")

    def test_panel_width_and_card_width_mode(self):
        self.assertEqual(normalize_panel_width("auto"), "auto")
        self.assertEqual(normalize_panel_width("bogus"), "full")
        self.assertEqual(normalize_card_width_mode("compact"), "compact")
        self.assertEqual(normalize_card_width_mode("default"), "default")
        self.assertEqual(normalize_card_width_mode("bogus"), "fill")

    def test_resolve_behavior_settings_reads_new_keys(self):
        s = resolve_behavior_settings(
            lambda k, d=None: {"panels_position": "off", "panel_width": "auto", "card_width_mode": "default"}.get(k, d)
        )
        self.assertEqual(s.panels_position, "off")
        self.assertEqual(s.panel_width, "auto")
        self.assertEqual(s.card_width_mode, "default")

    def test_plugin_yaml_declares_new_choices(self):
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn('choices: ["top", "bottom", "off"]', text)
        self.assertIn("panel_width:", text)
        self.assertIn("card_width_mode:", text)


class TestPanelsOff(unittest.TestCase):
    def _session(self) -> CardStreamSession:
        s = CardStreamSession(transport=_DummyTransport(), chat_id="oc_t", panels_position="off")
        s.thinking_text = "reasoning"
        s._tool_entries.append({"tool": "Bash", "status": "done"})
        s._status_notice = "some notice"
        return s

    def test_no_live_activity_even_with_notice(self):
        s = self._session()
        self.assertFalse(s._has_live_panel_activity())
        self.assertEqual(s._prepare_panel_sections(), ("", ""))

    def test_budget_probe_has_no_panel(self):
        s = self._session()
        probe = s._build_card_budget_probe("hello")
        self.assertEqual(_find_tags(probe, "collapsible_panel"), [])

    def test_finalize_skips_panel_and_deletes_status(self):
        calls: list[tuple] = []

        class _T:
            async def request_json(self, method, path, **kw):
                calls.append((method, path, kw))
                return FeishuApiResult(ok=True, code=0, msg="ok", data={})

        s = CardStreamSession(transport=_T(), chat_id="oc_t", panels_position="off")
        s.card_id = "card_1"
        s.thinking_text = "reasoning"
        s._tool_entries.append({"tool": "Bash", "status": "done"})
        asyncio.run(s._finalize_panel_after_close_locked())
        self.assertFalse(s._panel_inserted)
        self.assertTrue(s._status_deleted)
        self.assertFalse(any("elements" in p and m == "POST" for m, p, _ in calls))

    def test_fixed_window_off_never_posts_panel(self):
        tr = _RecordingTransport()
        s = CardStreamSession(transport=tr, chat_id="oc_t", panels_position="off")
        s.state = StreamState.STREAMING
        s.card_id = "c1"
        s.thinking_text = "reasoning"
        s._tool_entries.append({"tool": "Bash", "status": "running"})
        s._status_notice = "notice"
        asyncio.run(s._flush_panel_locked())
        self.assertFalse(s._panel_inserted)
        self.assertEqual(tr.calls, [])

    def test_finalize_defensively_removes_stray_panel(self):
        tr = _RecordingTransport()
        s = CardStreamSession(transport=tr, chat_id="oc_t", panels_position="off")
        s.card_id = "c1"
        s._panel_inserted = True
        asyncio.run(s._finalize_panel_after_close_locked())
        self.assertFalse(s._panel_inserted)
        deletes = [p.get("element_id") for m, _, _, p in tr.calls if m == "DELETE"]
        self.assertIn("thinking_panel", deletes)

    def test_off_declines_status_notices(self):
        s = CardStreamSession(transport=_RecordingTransport(), chat_id="oc_t", panels_position="off")
        s.state = StreamState.STREAMING
        s.card_id = "c1"
        self.assertFalse(s.can_accept_status_notice())
        self.assertFalse(asyncio.run(s.set_status_notice("heartbeat")))


class TestAutoWidthPanel(unittest.TestCase):
    def test_wrap_shape(self):
        panel = build_thinking_panel_element(title="t", thinking_text="x")
        wrapped = wrap_auto_width_panel(panel)
        self.assertEqual(wrapped["tag"], "column_set")
        col = wrapped["columns"][0]
        self.assertEqual(col["width"], "auto")
        self.assertEqual(col["elements"], [panel])

    def test_probe_wraps_only_in_auto_mode(self):
        for mode, expect_wrap in (("auto", True), ("full", False)):
            s = CardStreamSession(transport=_DummyTransport(), chat_id="oc_t", panel_width=mode)
            s.thinking_text = "reasoning"
            probe = s._build_card_budget_probe("body")
            elems = probe["body"]["elements"]
            has_colset = any(e.get("tag") == "column_set" for e in elems)
            self.assertEqual(has_colset, expect_wrap, f"mode={mode}")
            self.assertEqual(len(_find_tags(probe, "collapsible_panel")), 1)

    def test_footer_targets_wrapper_in_auto_bottom_mode(self):
        tr = _RecordingTransport()
        s = CardStreamSession(
            transport=tr, chat_id="oc_t", panels_position="bottom", panel_width="auto", footer_stats=True
        )
        s.card_id = "c1"
        s._panel_inserted = True
        s._stats_elapsed = "3s"
        asyncio.run(s._write_footer_note_locked())
        post = [c for c in tr.calls if c[0] == "POST" and c[1].endswith("/elements")][-1]
        self.assertEqual(post[2]["target_element_id"], EL_PANEL_WRAP)

    def test_delete_targets_wrapper_in_auto_mode(self):
        tr = _RecordingTransport()
        s = CardStreamSession(transport=tr, chat_id="oc_t", panel_width="auto")
        s.card_id = "c1"
        s._panel_inserted = True
        asyncio.run(s._finalize_panel_after_close_locked())
        deletes = [p.get("element_id") for m, _, _, p in tr.calls if m == "DELETE"]
        self.assertIn(EL_PANEL_WRAP, deletes)
        self.assertNotIn("thinking_panel", deletes)


class TestCardWidthMode(unittest.TestCase):
    def test_builders_respect_width_mode(self):
        self.assertEqual(build_streaming_card(width_mode="default")["config"]["width_mode"], "default")
        self.assertEqual(build_static_card("hi", width_mode="compact")["config"]["width_mode"], "compact")
        self.assertEqual(build_static_card("hi")["config"]["width_mode"], "fill")

    def test_short_resolved_and_retired_cards_are_narrow(self):
        narrow = [
            build_clarify_retired_card("expired"),
            build_picker_resolved_card(title="t", chosen_label="a", actor_id="ou_x"),
            build_vault_code_resolved_card(site="example.com", accepted=True),
            build_update_prompt_resolved_card(answer="y", actor_id="ou_x"),
        ]
        for c in narrow:
            self.assertEqual(c["config"]["width_mode"], "default", c.get("header"))
        # Long-content resolved cards keep "fill" so clicking a button never shrinks wide commands/tables.
        wide = [
            build_clarify_resolved_card(question="q", answer_text="a", actor_id="ou_x"),
            build_slash_confirm_resolved_card(title="t", decision_label="ok", actor_id="ou_x"),
            build_approval_resolved_card(command="ls", decision_label="Allowed", actor_id="ou_x"),
        ]
        for c in wide:
            self.assertEqual(c["config"]["width_mode"], "fill", c.get("header"))

    def test_settings_payload_carries_width_mode(self):
        cfg = json.loads(build_settings_payload(streaming_mode=False, summary="done", width_mode="compact"))
        self.assertEqual(cfg["config"]["width_mode"], "compact")

    def test_patch_settings_uses_session_width_mode(self):
        tr = _RecordingTransport()
        s = CardStreamSession(transport=tr, chat_id="oc_t", card_width_mode="default")
        s.card_id = "c1"
        asyncio.run(s._patch_settings_safe(streaming_mode=False, summary="done"))
        settings = json.loads(tr.calls[-1][2]["settings"])
        self.assertEqual(settings["config"]["width_mode"], "default")


class TestPanelVisibilityDecoupling(unittest.TestCase):
    def test_tools_recorded_for_footer_stats_even_with_timeline_hidden(self):
        s = CardStreamSession(
            transport=_DummyTransport(), chat_id="oc_t",
            panels_position="off", show_tool_timeline=False, footer_stats=True,
        )
        s.state = StreamState.STREAMING
        asyncio.run(s.record_tool_start("Read", {"path": "f.py"}))
        asyncio.run(s.record_tool_end("Read", result="ok"))
        self.assertEqual(len(s._tool_entries), 1)
        self.assertEqual(s._tool_entries[0]["status"], "done")

    def test_terminal_session_tracked_even_when_recording_disabled(self):
        s = CardStreamSession(
            transport=_DummyTransport(), chat_id="oc_t",
            show_tool_timeline=False, footer_stats=False,
        )
        s.state = StreamState.STREAMING
        asyncio.run(s.record_tool_start("terminal", {"command": "ls"}))
        self.assertTrue(s._seen_terminal_tool)
        self.assertEqual(s._tool_entries, [])

    def test_has_active_session_is_state_only(self):
        mgr = CardStreamManager(adapter=None, registry=None)
        s = CardStreamSession(
            transport=_DummyTransport(), chat_id="oc_g", show_thinking=False, show_tool_timeline=False
        )
        s.state = StreamState.STREAMING
        mgr._sessions[mgr._key("oc_g", None)] = s
        self.assertFalse(s.can_accept_status_notice())
        self.assertTrue(mgr.has_active_session("oc_g"))
        self.assertFalse(mgr.has_active_terminal_session("oc_g"))
        asyncio.run(s.record_tool_start("terminal", {"command": "ls"}))
        self.assertTrue(mgr.has_active_terminal_session("oc_g"))


if __name__ == "__main__":
    unittest.main()
