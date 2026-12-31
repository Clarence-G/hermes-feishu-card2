"""RED/GREEN: inline tool-call chips interleaved between interim narration paragraphs."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401  (sets up core import paths / stubs)

from hermes_feishu_card2.card_stream import CardStreamSession, _format_tool_chips  # noqa: E402


class _DummyTransport:
    async def request_json(self, *a, **kw):
        raise AssertionError("compose-only test must not hit transport")


class TestPanelOffStillRecordsTools(unittest.IsolatedAsyncioTestCase):
    async def test_panels_off_still_records_tools_for_chips_and_footer(self):
        import asyncio
        tr = _cs.FakeCardKitTransport()
        s = CardStreamSession(
            transport=tr, chat_id="oc_nopanel", show_thinking=False, show_tool_timeline=False,
            inline_tool_chips=True, footer_stats=True,
            throttle_ms=0, thinking_throttle_ms=0, qps_limit=1000.0,
        )
        await s.handle_frame("先查一下。", finalize=False)
        await s.record_tool_start("terminal", {"command": "ls"})
        await s.record_tool_end("terminal", result="ok")
        await asyncio.sleep(0.2)
        await s.handle_frame("先查一下。\n\n结果如下，读个文件。", finalize=False)
        await s.record_tool_start("Read", {"path": "a.py"})
        await s.record_tool_end("Read", result="ok")
        await asyncio.sleep(0.2)
        await s.handle_frame("先查一下。\n\n结果如下，读个文件。\n\n完成。", finalize=True)

        self.assertEqual(len(s._tool_entries), 2)
        bodies = [
            c["body"]["content"] for c in tr.calls
            if (c.get("uri") or "").endswith("/content") and (c.get("paths") or {}).get("element_id") == "md_body"
        ]
        # Chips render during streaming (even with panels hidden) and collapse on final install.
        self.assertTrue(any("<text_tag" in b for b in bodies[:-1]))
        self.assertNotIn("<text_tag", bodies[-1])
        # Footer tool count present after finalize (panels off does not stop recording).
        self.assertIn("#2", s._footer_note)
        # Progress overlays / terminal command blocks never leak into the body.
        self.assertNotIn("Running", "\n".join(bodies))

    async def test_tool_end_during_eager_open_does_not_strand_running_entry(self):
        """Fast tool finishing while card creation awaits must close its entry, not duplicate."""
        tr = _cs.FakeCardKitTransport()
        s = CardStreamSession(
            transport=tr, chat_id="oc_race", inline_tool_chips=True,
            throttle_ms=0, thinking_throttle_ms=0, qps_limit=1000.0,
        )
        orig = s._maybe_open_for_tools
        fired = False

        async def _open_with_race():
            nonlocal fired
            if not fired:
                fired = True
                await s.record_tool_end("terminal", result="ok")
            await orig()

        s._maybe_open_for_tools = _open_with_race
        await s.record_tool_start("terminal", {"command": "ls"})
        self.assertEqual(len(s._tool_entries), 1)
        self.assertEqual(s._tool_entries[0]["status"], "done")
        self.assertEqual(s._active_tools["terminal"], [])


class TestInlineToolChips(unittest.TestCase):
    def _session(self, enabled: bool) -> CardStreamSession:
        return CardStreamSession(
            transport=_DummyTransport(),
            chat_id="oc_test",
            inline_tool_chips=enabled,
        )

    def test_format_aggregates_consecutive_duplicates(self):
        entries = [
            {"tool": "SetReminder"}, {"tool": "SetReminder"},
            {"tool": "Bash"}, {"tool": "Bash"}, {"tool": "Bash"},
            {"tool": "Write"},
            {"tool": "Bash"}, {"tool": "Bash"},
        ]
        line = _format_tool_chips(entries)
        self.assertIn("<text_tag color='neutral'>⚙️ SetReminder x2</text_tag>", line)
        self.assertIn("<text_tag color='neutral'>⚙️ Bash x3</text_tag>", line)
        self.assertIn("<text_tag color='neutral'>⚙️ Write</text_tag>", line)
        self.assertIn("<text_tag color='neutral'>⚙️ Bash x2</text_tag>", line)

    def test_chips_interleaved_between_paragraphs(self):
        s = self._session(True)
        s._tool_entries.extend([{"tool": "begin_qa_task"}])
        s._interim_body_parts.append("巡检结束了，现在开始实测。")
        s._interim_tool_marks.append(1)
        s._tool_entries.extend([{"tool": "Bash"}, {"tool": "Bash"}, {"tool": "Write"}])
        s._interim_body_parts.append("先签一个 Work key。")
        s._interim_tool_marks.append(4)
        s._tool_entries.append({"tool": "Bash"})

        out = s._compose_interim_body("")
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(lines[0], "<text_tag color='neutral'>⚙️ begin_qa_task</text_tag>")
        self.assertEqual(lines[1], "巡检结束了，现在开始实测。")
        self.assertIn("⚙️ Bash x2", lines[2])
        self.assertIn("⚙️ Write", lines[2])
        self.assertEqual(lines[3], "先签一个 Work key。")
        self.assertEqual(lines[4], "<text_tag color='neutral'>⚙️ Bash</text_tag>")

    def test_disabled_keeps_plain_paragraphs(self):
        s = self._session(False)
        s._tool_entries.append({"tool": "Bash"})
        s._interim_body_parts.append("段落一")
        s._interim_tool_marks.append(1)
        out = s._compose_interim_body("")
        self.assertEqual(out, "段落一")
        self.assertNotIn("text_tag", out)

    def test_chip_row_capped_with_overflow_counter(self):
        entries = [{"tool": f"Tool{i}"} for i in range(12)]
        line = _format_tool_chips(entries, max_chips=5)
        self.assertEqual(line.count("<text_tag"), 6, "5 tool chips + 1 overflow chip")
        self.assertIn("+7", line)

    def test_chips_spliced_into_streamed_text(self):
        s = self._session(True)
        s.full_text = "先看一下代码。\n"
        s._tool_entries.extend([{"tool": "Read"}, {"tool": "Read"}])
        s._tool_offsets.extend([len(s.full_text), len(s.full_text)])
        s.full_text += "找到原因了。\n"
        s._tool_entries.append({"tool": "Edit"})
        s._tool_offsets.append(len(s.full_text))
        s.full_text += "已经修好。"
        out = s._compose_interim_body(s.full_text)
        blocks = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(blocks[0], "先看一下代码。")
        self.assertIn("⚙️ Read x2", blocks[1])
        self.assertEqual(blocks[2], "找到原因了。")
        self.assertIn("⚙️ Edit", blocks[3])
        self.assertEqual(blocks[4], "已经修好。")

    def test_chips_hidden_after_final_answer_installed(self):
        s = self._session(True)
        s._tool_entries.append({"tool": "Bash"})
        s._tool_offsets.append(0)
        s._update_full_text("最终答案", finalize=True)
        self.assertEqual(s._current_raw_segment(), "最终答案")
        self.assertNotIn("text_tag", s._current_raw_segment())

    def test_render_body_preserves_chips_without_interim(self):
        """Chips render through the segment composer; raw/prose render stays chip-free & untrusted-safe."""
        s = self._session(True)
        s._tool_entries.append({"tool": "terminal", "status": "running"})
        s._tool_offsets.append(0)
        s.full_text = "先看下代码。"
        raw = s._current_raw_segment()
        self.assertNotIn("<text_tag", raw)  # rollover coordinates stay chip-free
        rendered = s._render_with_chips(raw)
        self.assertIn("<text_tag color='orange'>⚡ terminal</text_tag>", rendered)
        self.assertNotIn("\\<text_tag", rendered)
        self.assertNotIn("\u200btext_tag", rendered)
        forged = "<text_tag color='neutral'>⚙️ Bash</text_tag>"
        self.assertNotIn(forged, s._render_body(forged))
        self.assertNotIn(forged, s._render_body_static(forged))

    def test_single_interim_with_empty_stream_is_not_swallowed(self):
        """Single interim paragraph + empty full_text must still render prose alongside chips."""
        s = self._session(True)
        s._tool_entries.append({"tool": "Bash", "status": "done"})
        s._tool_offsets.append(0)
        s._interim_body_parts.append("先看一下配置。")
        s._interim_tool_marks.append(1)
        s.full_text = ""
        rendered = s._render_with_chips(s._current_raw_segment())
        self.assertIn("先看一下配置。", rendered)
        self.assertIn("Bash", rendered)
        # Identical paragraph arriving as the live stream tail is still deduped (shown once).
        s.full_text = "先看一下配置。"
        rendered_dup = s._render_with_chips(s._current_raw_segment())
        self.assertEqual(rendered_dup.count("先看一下配置。"), 1)

    def test_compose_interim_body_neutralizes_mentions(self):
        s = self._session(True)
        oid = "ou_" + "a1b2c3d4" * 4  # trusted-shaped mention (ou_ + 32 lowercase hex)
        forged = f"提醒一下 <at id={oid}></at> 看看"
        s._interim_body_parts.append(forged)
        s._interim_tool_marks.append(0)
        out = s._compose_interim_body("")
        self.assertNotIn(f"<at id={oid}></at>", out)

    def test_adjacent_tools_merge_into_one_chip_row(self):
        """Tools separated only by whitespace (or slightly different offsets) share one row."""
        s = self._session(True)
        s.full_text = "第一段说明。\n"
        s._tool_entries.append({"tool": "Read"})
        s._tool_offsets.append(len(s.full_text))
        s.full_text += "  \n"  # only whitespace streamed between the two tool calls
        s._tool_entries.append({"tool": "Bash"})
        s._tool_offsets.append(len(s.full_text))
        s.full_text += "第二段说明。"
        out = s._compose_interim_body(s.full_text)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3, f"expected text / merged-chips / text, got: {lines}")
        self.assertIn("Read", lines[1])
        self.assertIn("Bash", lines[1])


if __name__ == "__main__":
    unittest.main()
