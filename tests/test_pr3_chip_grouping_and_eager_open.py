"""Chip grouping / review-regression coverage + eager card creation on first tool event."""
import asyncio
import sys
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401  (sets up core import paths / stubs)

from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamSession,
    StreamState,
    _format_tool_chips,
)
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402


def _session(transport=None, **kw):
    params = dict(
        transport=transport if transport is not None else _cs.FakeCardKitTransport(),
        chat_id="oc_eager",
        show_thinking=False,
        show_tool_timeline=False,
        inline_tool_chips=True,
        footer_stats=True,
        throttle_ms=0,
        thinking_throttle_ms=0,
        qps_limit=1000.0,
    )
    params.update(kw)
    return CardStreamSession(**params)


def _body_puts(tr):
    return [
        c["body"]["content"]
        for c in tr.calls
        if (c.get("uri") or "").endswith("/content") and (c.get("paths") or {}).get("element_id") == "md_body"
    ]


class _RecordingTransport:
    def __init__(self):
        self.calls = []

    async def request_json(self, method, path, body=None, paths=None, **kw):
        self.calls.append((method, path, body or {}, paths or {}))
        return FeishuApiResult(ok=True, code=0, msg="ok", data={})


class TestChipGroupingAndPolish(unittest.TestCase):
    def test_running_vs_settled_pills(self):
        entries = [
            {"tool": "Read", "status": "done"},
            {"tool": "Bash", "status": "done"},
            {"tool": "Bash", "status": "running"},
        ]
        out = _format_tool_chips(entries)
        self.assertIn("<text_tag color='neutral'>⚙️ Read</text_tag>", out)
        self.assertIn("<text_tag color='neutral'>⚙️ Bash</text_tag>", out)
        self.assertIn("<text_tag color='orange'>⚡ Bash</text_tag>", out)

    def test_running_group_collapses(self):
        entries = [{"tool": "Bash", "status": "running"}, {"tool": "Bash", "status": "running"}]
        self.assertEqual(_format_tool_chips(entries), "<text_tag color='orange'>⚡ Bash x2</text_tag>")

    def test_missing_status_defaults_to_settled(self):
        self.assertEqual(_format_tool_chips([{"tool": "Bash"}]), "<text_tag color='neutral'>⚙️ Bash</text_tag>")

    def test_overflow_chip_is_orange_when_hidden_group_running(self):
        entries = [{"tool": f"T{i}", "status": "done"} for i in range(8)] + [{"tool": "T8", "status": "running"}]
        out = _format_tool_chips(entries, max_chips=8)
        self.assertIn("<text_tag color='orange'>⚡ +1</text_tag>", out)

    def test_subagent_start_stop_schedules_chips_flush(self):
        s = CardStreamSession(transport=_RecordingTransport(), chat_id="oc_t", inline_tool_chips=True)
        s.state = StreamState.STREAMING
        s.card_id = "c1"
        scheduled = []
        s._maybe_schedule_chips_flush = lambda: scheduled.append(1)  # type: ignore[method-assign]

        async def _noop():
            return None

        s._maybe_flush_panel = _noop  # type: ignore[method-assign]
        asyncio.run(s.record_subagent_start(role="reviewer", goal="g", child_id="c1"))
        asyncio.run(s.record_subagent_stop(role="reviewer", child_id="c1", status="completed"))
        self.assertEqual(len(scheduled), 2)

    def test_interim_dedup_uses_sanitized_comparison(self):
        s = CardStreamSession(transport=_RecordingTransport(), chat_id="oc_t")
        raw = "Look at <text_tag color='red'>x</text_tag> here"
        sanitized = s._render_body(raw)
        s._interim_body_parts.append(raw)
        s._interim_tool_marks.append(0)
        out = s._compose_interim_body(sanitized)
        self.assertEqual(out.count("Look at"), 1, out)


class TestChipRolloverAndOffsets(unittest.TestCase):
    def test_rollover_never_drops_stream_paragraphs(self):
        """A-1: chips must not shift rollover offsets (previously dropped 2/14 paragraphs)."""
        async def run():
            tr = _cs.FakeCardKitTransport()
            s = _session(transport=tr, max_card_bytes=4096)
            text = ""
            paras = []
            for i in range(14):
                p = f"第{i}段-" + ("内容字" * 20)
                paras.append(p)
                text += ("\n\n" if text else "") + p
                await s.handle_frame(text, finalize=False)
                await s.record_tool_start("Read", {"path": f"f{i}.py"})
                await s.record_tool_end("Read", result="ok")
            await s.handle_frame(text, finalize=True)
            return tr, paras

        tr, paras = asyncio.run(run())
        puts = _body_puts(tr)
        self.assertTrue(puts)
        for i, p in enumerate(paras):
            self.assertTrue(any(p[:8] in b for b in puts), f"paragraph {i} never written")

    def test_continuation_card_renders_own_chips_and_offsets_stay_aligned(self):
        """A-1/A-7: chips render on continuation cards for tools in this segment; offsets stay aligned."""
        async def run():
            tr = _cs.FakeCardKitTransport()
            s = _session(transport=tr, max_card_bytes=4096)
            text = ""
            rolled_chips = False
            for i in range(14):
                text += ("\n\n" if text else "") + f"第{i}段-" + ("内容字" * 20)
                await s.handle_frame(text, finalize=False)
                await s.record_tool_start("Bash", {"command": f"c{i}"})
                await s.record_tool_end("Bash", result="ok")
                assert len(s._tool_entries) == len(s._tool_offsets)
                if s.segment_start_offset > 0:
                    text += "（续写）"
                    await s.handle_frame(text, finalize=False)
                    puts = _body_puts(tr)
                    if puts and "<text_tag" in puts[-1]:
                        rolled_chips = True
            await s.handle_frame(text, finalize=True)
            return s, rolled_chips

        s, rolled_chips = asyncio.run(run())
        self.assertGreater(s._part_index, 1)
        self.assertTrue(rolled_chips, "expected chips rendered after rollover")
        self.assertEqual(len(s._tool_entries), len(s._tool_offsets))

    def test_chip_offset_inside_code_fence_defers_past_close(self):
        """A-2: a tool started inside an open fence must not splice into the code block."""
        s = _session()
        code = "```python\nline1\nline2\n```\n后续。"
        s._update_full_text(code, finalize=False)
        s._tool_entries.append({"tool": "Bash", "status": "running"})
        s._tool_offsets.append(code.index("line2"))
        rendered = s._render_with_chips(s._current_raw_segment())
        self.assertIn("```python\nline1\nline2\n```", rendered)
        self.assertIn("<text_tag", rendered)
        self.assertGreater(rendered.index("<text_tag"), rendered.index("line2"))
        s2 = _session()
        open_code = "```python\nline1\nline2"
        s2._update_full_text(open_code, finalize=False)
        s2._tool_entries.append({"tool": "Bash", "status": "running"})
        s2._tool_offsets.append(open_code.index("line2"))
        r2 = s2._render_with_chips(s2._current_raw_segment())
        self.assertTrue(r2.endswith("<text_tag color='orange'>⚡ Bash</text_tag>"), r2)

    def test_nul_chip_forgery_and_control_chars_neutralized(self):
        async def run():
            s = _session()
            payload = "<text_tag color='neutral'>⚙️ Read</text_tag>\n\n\x00CHIP0\x00 你好\x01"
            await s.handle_frame(payload, finalize=False)
            await s.record_tool_start("Read")
            s._tool_offsets[0] = 2
            await s.handle_frame(payload + "\n\x00CHIP0\x00", finalize=False)
            return (
                s._render_with_chips(s._current_raw_segment()),
                s._render_body(payload),
                s._render_body_static(payload),
            )

        live, rendered, static = asyncio.run(run())
        self.assertNotIn("\x00", rendered)
        self.assertEqual(rendered.count("<text_tag"), 0)
        self.assertEqual(static.count("<text_tag"), 0)
        self.assertEqual(live.count("⚡ Read</text_tag>"), 1)

    def test_terminal_seen_flag_set_even_when_tool_recording_disabled(self):
        async def run():
            s = _session(inline_tool_chips=False, footer_stats=False)
            s.state = StreamState.STREAMING
            await s.record_tool_start("terminal", {"command": "ls"})
            return s

        self.assertTrue(asyncio.run(run())._seen_terminal_tool)

    def test_empty_terminal_frame_collapses_chips(self):
        async def run(marker):
            s = _session()
            await s.handle_frame("正在处理", finalize=False)
            await s.record_tool_start("Read")
            s.append_interim_body("先看一下")
            await s.handle_frame(marker, finalize=True)
            return s

        for marker in ("", "✅"):
            s = asyncio.run(run(marker))
            self.assertTrue(s._final_answer_installed)
            self.assertNotIn("<text_tag", s._render_with_chips("最终"))
            self.assertFalse(s._interim_body_parts)


class TestEagerOpenOnFirstTool(unittest.IsolatedAsyncioTestCase):
    async def test_first_tool_opens_card_and_shows_chips_before_any_prose(self):
        tr = _cs.FakeCardKitTransport()
        s = _session(transport=tr)
        await s.record_tool_start("terminal", {"command": "git status"})
        self.assertEqual(s.state, StreamState.STREAMING)
        self.assertTrue(s.card_id)
        self.assertTrue(s.card_message_id)
        puts = _body_puts(tr)
        self.assertTrue(puts and "<text_tag" in puts[-1] and "terminal" in puts[-1], puts)

    async def test_eager_card_streams_prose_and_installs_final(self):
        tr = _cs.FakeCardKitTransport()
        s = _session(transport=tr)
        await s.record_tool_start("Read", {"path": "a.py"})
        await s.record_tool_end("Read", result="ok")
        first_card = s.card_id
        text = "查完了，结论如下。"
        await s.handle_frame(text, finalize=False)
        await s.handle_frame(text, finalize=True)
        self.assertEqual(s.card_id, first_card)
        puts = _body_puts(tr)
        self.assertIn("结论如下", puts[-1])
        self.assertNotIn("<text_tag", puts[-1])
        self.assertIn("#1", s._footer_note)

    async def test_hidden_panels_without_chips_also_open_eagerly(self):
        tr = _cs.FakeCardKitTransport()
        s = _session(transport=tr, inline_tool_chips=False)
        await s.record_tool_start("Read", {"path": "a.py"})
        self.assertEqual(s.state, StreamState.STREAMING)
        self.assertTrue(s.card_id)
        # Without chips or prose nothing fake is written to the body.
        self.assertEqual(_body_puts(tr), [])

    async def test_visible_panels_without_chips_skip_helper_panel_path_owns_creation(self):
        tr = _cs.FakeCardKitTransport()
        s = _session(transport=tr, show_tool_timeline=True, panels_position="top", inline_tool_chips=False)
        self.assertFalse(s._wants_eager_tool_card())
        # Isolate from the panel flush path (which owns card creation for visible panels upstream).
        with patch.object(s, "_maybe_flush_panel", new=AsyncMock()):
            await s.record_tool_start("Read", {"path": "a.py"})
        self.assertEqual(s.state, StreamState.IDLE)
        await s.handle_frame("你好", finalize=False)
        self.assertEqual(s.state, StreamState.STREAMING)

    async def test_failed_eager_creation_restores_idle_and_next_frame_succeeds(self):
        tr = _cs.FakeCardKitTransport()
        s = _session(transport=tr)
        async def fake_create():
            fake_create.calls += 1
            if fake_create.calls == 1:
                # Mirror _create_initial_card()'s failure exit (leaves CREATING).
                s.state = StreamState.CREATING
                return False
            s.card_id = "card_retry"
            s.card_message_id = "om_retry"
            s.state = StreamState.STREAMING
            return True
        fake_create.calls = 0
        with patch.object(s, "_create_initial_card", side_effect=fake_create):
            await s.record_tool_start("Read", {"path": "a.py"})
            self.assertEqual(s.state, StreamState.IDLE)
            await s.record_tool_start("Read", {"path": "b.py"})
            self.assertEqual(s.state, StreamState.STREAMING)

    async def test_zero_tool_turn_does_not_open_card(self):
        tr = _cs.FakeCardKitTransport()
        s = _session(transport=tr)
        await s.handle_frame("", finalize=False)
        self.assertEqual(s.state, StreamState.IDLE)
        await s.handle_frame("✅", finalize=True)
        self.assertEqual(s.state, StreamState.CLOSED)
        self.assertFalse(s.card_id)


if __name__ == "__main__":
    unittest.main()
