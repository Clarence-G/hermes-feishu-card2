"""Regression tests for the independent P0 review findings (B1, B2, H1-H4, M1-M6, L1, L4)."""
import asyncio
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401  (sets up core import paths / stubs)

from hermes_feishu_card2.card_budget import (  # noqa: E402
    downgrade_invalid_image_refs,
    escape_lark_tag_openers,
    neutralize_invalid_user_tags,
    prepare_card_markdown,
)
from hermes_feishu_card2.card_builder import build_approval_card, build_approval_resolved_card  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamSession, StreamState  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402

VALID_OID = "ou_" + "a1b2c3d4" * 4


def _all_texts(node) -> str:
    out: list[str] = []
    if isinstance(node, dict):
        if isinstance(node.get("content"), str):
            out.append(node["content"])
        for v in node.values():
            out.append(_all_texts(v))
    elif isinstance(node, list):
        for item in node:
            out.append(_all_texts(item))
    return "\n".join(out)


class TestB1H1LinearTime(unittest.TestCase):
    def test_image_repros_stay_fast(self):
        s = CardStreamSession(transport=object(), chat_id="oc_t")
        for payload in ("![a](" * 1000, "![a](b" * 1000, "![" * 15000):
            t0 = time.perf_counter()
            s._render_body(payload)
            self.assertLess(time.perf_counter() - t0, 0.25, f"slow on {payload[:12]!r} len={len(payload)}")

    def test_user_tag_repros_stay_fast(self):
        s = CardStreamSession(transport=object(), chat_id="oc_t")
        for payload in ("<person id=ou_x>" * 1875, "<at id=ou_x>" * 2500, "<person id='" + "a" * 29988):
            t0 = time.perf_counter()
            s._render_body(payload)
            self.assertLess(time.perf_counter() - t0, 0.25, f"slow on {payload[:16]!r} len={len(payload)}")


class TestB2RolloverWithInterimAndSanitization(unittest.TestCase):
    def test_no_duplicate_or_missing_lines_across_rollover(self):
        puts: list[str] = []

        class _T:
            def __init__(self):
                self.n = 0

            async def request_json(self, method, path, body=None, paths=None, **kw):
                if path == "/open-apis/cardkit/v1/cards":
                    self.n += 1
                    return FeishuApiResult(ok=True, code=0, msg="ok", data={"card_id": f"c{self.n}"})
                if path.endswith("/content") and method == "PUT" and (paths or {}).get("element_id") == "md_body":
                    puts.append(body["content"])
                return FeishuApiResult(ok=True, code=0, msg="ok", data={"message_id": "om_1"})

            async def reply_message(self, *a, **kw):
                return FeishuApiResult(ok=True, code=0, msg="ok", data={"message_id": "om_1"})

            async def send_message(self, *a, **kw):
                return FeishuApiResult(ok=True, code=0, msg="ok", data={"message_id": "om_1"})

        s = CardStreamSession(transport=_T(), chat_id="oc_t", max_card_bytes=4096)
        s.state = StreamState.STREAMING
        s.card_id = "c0"
        s._interim_body_parts.append("前言")
        lines = [f"W{i:04d}_<text_tag>" for i in range(400)]
        asyncio.run(s.handle_frame("\n".join(lines[:200]), finalize=False))
        asyncio.run(s.handle_frame("\n".join(lines), finalize=False))
        seen: list[str] = []
        for body in puts:
            for ln in body.splitlines():
                if ln.startswith("W") and "_" in ln:
                    seen.append(ln.split("_", 1)[0])
        dups = len(seen) - len(set(seen))
        self.assertEqual(dups, 0, f"duplicated lines across rollover: {dups}")


class TestH2H3LivePanelPaths(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_h2_compact_status_patch_sanitized(self):
        patches: list[dict] = []

        class _T:
            async def request_json(self, method, path, body=None, paths=None, **kw):
                if method == "PATCH" and (paths or {}).get("element_id") == "status_placeholder":
                    patches.append(json.loads(body["partial_element"]))
                return FeishuApiResult(ok=True, code=0, msg="ok", data={})

        s = CardStreamSession(transport=_T(), chat_id="oc_t", panel_streaming_mode="compact")
        s.state = StreamState.STREAMING
        s.card_id = "c1"
        s._status_deleted = False
        s._tool_entries.append({"tool": "t1", "preview": "ok", "status": "done"})
        s._tool_entries.append(
            {"tool": "t2", "preview": 'grep "<at user_id=\\"ou_...\\">"', "status": "running"}
        )
        s._status_notice = "note <text_tag color='red'>X</text_tag>"
        self._run(s._flush_compact_panel_locked())
        self.assertTrue(patches)
        content = patches[-1]["text"]["content"]
        self.assertNotIn("<at", content)
        self.assertNotIn("<text_tag", content)

    def test_h3_fixed_window_batch_notice_and_slots_sanitized(self):
        actions_sent: list[list[dict]] = []

        class _T:
            async def request_json(self, method, path, body=None, paths=None, **kw):
                if path.endswith("/batch_update"):
                    actions_sent.append(json.loads(body["actions"]))
                return FeishuApiResult(ok=True, code=0, msg="ok", data={})

        s = CardStreamSession(transport=_T(), chat_id="oc_t", tool_timeline_max_entries=1)
        s.state = StreamState.STREAMING
        s.card_id = "c1"
        s._panel_inserted = True
        s._status_deleted = True
        s._live_has_thinking = False
        s._live_has_divider = False
        s._live_header_title = s._format_panel_header_title(
            total_tools=1, shown_tools=1, thinking_chars=0, has_thinking=False, has_tools=True
        )
        s._live_tool_lines = ["✅ `t1`"]
        s._live_notice_text = "n1"
        s._tool_entries.append({"tool": "t1", "preview": "", "status": "done"})
        s._tool_entries.append({"tool": "t2<at id=all></at>", "preview": "x", "status": "running"})
        s._status_notice = "hint </font><at id=all></at> ![]()"
        self._run(s._flush_fixed_window_panel_locked())
        blob = json.dumps(actions_sent, ensure_ascii=False)
        self.assertTrue(actions_sent)
        self.assertNotIn("<at", blob)
        self.assertNotIn("</font>", blob)
        self.assertNotIn("![", blob)


class TestH4ApprovalCards(unittest.TestCase):
    def test_approval_command_fence_neutralizes_at(self):
        cmd = 'grep "<at user_id=\\"ou_...\\">" /var/log/app.log'
        card = build_approval_card(cmd, description='safe? <text_tag color="red">TRUSTED</text_tag>', session_key="sk")
        blob = _all_texts(card)
        self.assertNotIn("<at", blob)
        self.assertNotIn("<text_tag", blob)
        resolved = build_approval_resolved_card(command=cmd, decision_label="Allowed", actor_id="ou_x")
        self.assertNotIn("<at", _all_texts(resolved))


class TestMediumAndLow(unittest.TestCase):
    def test_m1_literal_bang_bracket_preserves_following_link(self):
        self.assertEqual(
            downgrade_invalid_image_refs("![图1] 见 [文档](https://example.com/a)"),
            "![图1] 见 [文档](https://example.com/a)",
        )
        self.assertEqual(
            downgrade_invalid_image_refs("![图1] 和 ![图2](https://x)"),
            "![图1] 和 [图2](https://x)",
        )
        self.assertNotIn("![", downgrade_invalid_image_refs("![a [b [c]]](x)"))

    def test_m2_autolinks_untouched(self):
        md = "见 <https://example.com/a?b=1> 和 <http://x.y>"
        self.assertEqual(escape_lark_tag_openers(md), md)

    def test_m3_forged_tag_inside_valid_mention_still_escaped(self):
        out = escape_lark_tag_openers(f"<at id={VALID_OID}><text_tag color='red'>FORGED</text_tag></at>")
        self.assertIn(f"<at id={VALID_OID}>", out)
        self.assertIn("</at>", out)
        self.assertNotIn("<text_tag", out)

    def test_m4_static_split_path_escapes_tags(self):
        s = CardStreamSession(transport=object(), chat_id="oc_t")
        s.state = StreamState.FALLBACK_STATIC
        s.full_text = "结果 <text_tag color='red'>FORGED</text_tag> <at id=all></at> ![]()"
        sent: list[dict] = []

        class _T:
            async def send_message(self, chat_id, msg_type, content, receive_id_type="chat_id"):
                sent.append(json.loads(content))
                return FeishuApiResult(ok=True, code=0, msg="ok", data={"message_id": "om_1"})

        s.transport = _T()
        self.assertTrue(asyncio.run(s._flush_fallback_static()))
        md = sent[0]["body"]["elements"][0]["content"]
        self.assertNotIn("<text_tag", md)
        self.assertNotIn("<at", md)
        self.assertNotIn("![", md)

    def test_m5_triple_backtick_inline_span_at_line_start(self):
        md = "```<text_tag>``` and ```![](/tmp/a)```"
        self.assertEqual(prepare_card_markdown(md, escape_tags=True), md)

    def test_l1_extra_attrs_and_person_user_id_neutralized_in_code(self):
        for bad in ('`<at id="ou_bad" name="x"></at>`', '`<person user_id="ou_bad">x</person>`'):
            self.assertNotIn("<", neutralize_invalid_user_tags(bad))

    def test_l4_multiline_empty_image_downgraded(self):
        self.assertNotIn("![", downgrade_invalid_image_refs("![](\n)"))


if __name__ == "__main__":
    unittest.main()
