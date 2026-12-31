"""RED/GREEN: P0 card-markdown hardening borrowed from lize/kitty.

Reproduces two real production failures observed on this host's gateway log:
1. 2026-12-29 23:27  code=200570 "card contains invalid image keys; exists empty image key"
   -> streaming card rejected, static fallback card rejected again (230099/200570).
2. 2026-12-28 13:58  code=100290 "there is an invalid user resource (at/person) in your card;
   ErrorValue: ou_..." during CardKit panel finalize.
Plus forged lark-md pills (<text_tag>) from untrusted model/tool text.
"""
import sys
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
from hermes_feishu_card2.card_builder import (  # noqa: E402
    build_compact_status_div,
    build_fixed_window_panel_element,
    build_live_notice_div,
    build_live_tool_div,
    build_static_card,
    build_thinking_panel_element,
)
from hermes_feishu_card2.card_stream import CardStreamSession  # noqa: E402


class _DummyTransport:
    async def request_json(self, *a, **kw):
        raise AssertionError("render-only test must not hit transport")


def _all_markdown_contents(node) -> list[str]:
    out: list[str] = []
    if isinstance(node, dict):
        if node.get("tag") in ("markdown", "div") and isinstance(node.get("content"), str):
            out.append(node["content"])
        text = node.get("text")
        if isinstance(text, dict) and isinstance(text.get("content"), str):
            out.append(text["content"])
        for v in node.values():
            out.extend(_all_markdown_contents(v))
    elif isinstance(node, list):
        for item in node:
            out.extend(_all_markdown_contents(item))
    return out


VALID_OID = "ou_" + "a1b2c3d4" * 4  # ou_ + 32 lowercase hex


class TestImageRefDowngrade(unittest.TestCase):
    """Feishu CardKit 200570: any ![alt](X) whose X is not an img_vN_ key rejects the whole card."""

    def test_empty_target_is_downgraded(self):
        # Exact 2026-12-29 failure: "exists empty image key".
        self.assertNotIn("![", downgrade_invalid_image_refs("看图 ![]() 完"))
        self.assertNotIn("![", prepare_card_markdown("看图 ![]() 完"))

    def test_http_image_becomes_link(self):
        out = downgrade_invalid_image_refs("![架构图](https://example.com/a.png)")
        self.assertEqual(out, "[架构图](https://example.com/a.png)")

    def test_http_image_without_alt_gets_label(self):
        out = downgrade_invalid_image_refs("![](https://example.com/a.png)")
        self.assertNotIn("![", out)
        self.assertIn("https://example.com/a.png", out)

    def test_local_path_and_attachment_become_alt_text(self):
        self.assertEqual(downgrade_invalid_image_refs("![chart](/tmp/chart.png)"), "chart")
        self.assertEqual(downgrade_invalid_image_refs("![x](attachment:abc)"), "x")

    def test_valid_image_key_passes_through(self):
        for key in ("img_v2_abc-DEF_123", "img_v3_02132_deadbeef"):
            md = f"![alt]({key})"
            self.assertEqual(downgrade_invalid_image_refs(md), md)

    def test_title_syntax_and_fake_keys_are_downgraded(self):
        self.assertNotIn("![", downgrade_invalid_image_refs('![a](img_v3_abc "标题")'))
        self.assertNotIn("![", downgrade_invalid_image_refs("![a](img_inner)"))
        self.assertNotIn("![", downgrade_invalid_image_refs("![a](img_v2_key(foo))"))

    def test_nested_brackets_catchall(self):
        self.assertNotIn("![", downgrade_invalid_image_refs("![a [b [c]]](x)"))

    def test_fenced_and_inline_code_preserved(self):
        md = "```markdown\n![a](https://x)\n![]()\n```\ninline `![](y)` stays"
        self.assertEqual(downgrade_invalid_image_refs(md), md)

    def test_unclosed_streaming_fence_preserved(self):
        md = "before ![x](/tmp/a)\n```md\n![](https://still-streaming)"
        out = downgrade_invalid_image_refs(md)
        self.assertIn("```md\n![](https://still-streaming)", out)
        self.assertNotIn("![x]", out)

    def test_static_card_and_stream_body_have_no_invalid_images(self):
        card = build_static_card("结果：![](/tmp/out.png)")
        joined = "\n".join(_all_markdown_contents(card))
        self.assertNotIn("![", joined)

        s = CardStreamSession(transport=_DummyTransport(), chat_id="oc_t")
        self.assertNotIn("![", s._render_body("结果 ![](https://e.com/x.png) 和 ![]()"))


class TestInvalidUserTagNeutralize(unittest.TestCase):
    """Feishu CardKit 100290: invalid at/person id fails the whole update and freezes the card."""

    def test_placeholder_open_id_neutralized(self):
        # Exact 2026-12-28 failure: ErrorValue: ou_...
        out = neutralize_invalid_user_tags('示例 <at user_id="ou_..."></at>')
        self.assertNotIn("<at", out)

    def test_various_invalid_ids_neutralized(self):
        for bad in (
            "<at user_id=ou_xxx></at>",
            '<at id=""></at>',
            "<at id=ou_></at>",
            '<person id="ou_bad">x</person>',
            '<at user_id="ou_' + "A" * 32 + '"></at>',  # uppercase hex not trusted
            "<at user_id='ou_123\">",  # mismatched quotes
        ):
            with self.subTest(bad=bad):
                self.assertNotIn("<", neutralize_invalid_user_tags(bad))

    def test_valid_mentions_kept_when_allowed(self):
        for good in (f'<at id="{VALID_OID}"></at>', f'<person id="{VALID_OID}">'):
            self.assertEqual(neutralize_invalid_user_tags(good), good)

    def test_at_all_neutralized_even_when_mentions_allowed(self):
        # @all requires group-owner permission or the whole card send fails; resolver never emits it.
        self.assertNotIn("<at", neutralize_invalid_user_tags("<at id=all></at>"))

    def test_all_mentions_neutralized_when_disallowed(self):
        out = neutralize_invalid_user_tags(f"<at id=all></at> <at id={VALID_OID}></at>", allow_mentions=False)
        self.assertNotIn("<", out)

    def test_code_spans_are_also_neutralized(self):
        # CardKit validates user resources even inside inline/fenced code (12-28 panel had backticked previews).
        md = '`<at user_id="ou_...">` and\n```\n<at id="ou_xxx"></at>\n```'
        out = neutralize_invalid_user_tags(md)
        self.assertNotIn("<at", out)

    def test_panel_finalize_repro_has_no_invalid_at(self):
        thinking = '用户在问 <at user_id="ou_..."></at> 怎么写'
        tools = '- ✅ `terminal` — `grep "<at user_id=\\"ou_...\\">" card.py`'
        panel = build_thinking_panel_element(title="t", thinking_text=thinking, tools_text=tools)
        joined = "\n".join(_all_markdown_contents(panel))
        self.assertNotIn("<at", joined)
        self.assertNotIn("<person", joined)

    def test_render_body_neutralizes_model_at_but_keeps_resolver_mentions(self):
        resolver = {"陈逸洋": "ou_chen"}.get
        s = CardStreamSession(transport=_DummyTransport(), chat_id="oc_t", mention_resolver=resolver)
        out = s._render_body('看 <at user_id="ou_..."></at>，@陈逸洋 同步下')
        self.assertNotIn("<at user_id", out)
        self.assertIn("＜at user_id", out)
        self.assertIn("<at id=ou_chen></at>", out)

    def test_static_card_neutralizes_invalid_at(self):
        card = build_static_card('<at user_id="ou_..."></at>')
        self.assertNotIn("<at", "\n".join(_all_markdown_contents(card)))


class TestForgedTagOpeners(unittest.TestCase):
    """Untrusted <text_tag> / </font> etc. must render as literal text, not live lark-md markup."""

    def test_text_tag_opener_broken(self):
        out = escape_lark_tag_openers("<text_tag color='red'>假胶囊</text_tag>")
        self.assertNotIn("<text_tag", out)
        self.assertNotIn("</text_tag>", out)
        self.assertIn("假胶囊", out)

    def test_comparisons_and_code_untouched(self):
        md = "1 < 2 and a < b\n```cpp\nstd::vector<std::string> v;\n<div>\n```\n`Map<K>`"
        self.assertEqual(escape_lark_tag_openers(md), md)

    def test_valid_mention_whitelisted_when_allowed(self):
        md = f"<at id={VALID_OID}></at> <text_tag>x</text_tag>"
        out = escape_lark_tag_openers(md)
        self.assertIn(f"<at id={VALID_OID}></at>", out)
        self.assertNotIn("<text_tag", out)

    def test_render_body_escapes_model_forged_chip_tags(self):
        s = CardStreamSession(transport=_DummyTransport(), chat_id="oc_t")
        s.full_text = "before <text_tag color='green'>⚙️ Read</text_tag> after"
        out = s._render_body(s._current_raw_segment())
        self.assertNotIn("<text_tag", out)
        self.assertIn("Read", out)
    def test_live_divs_and_status_escape_untrusted_tags(self):
        for el in (
            build_live_tool_div(0, "✅ `Bash` · <text_tag color='red'>x</text_tag>"),
            build_live_notice_div("hint </font><text_tag>x</text_tag>"),
            build_compact_status_div("运行 `<at id=all></at>` <text_tag>x</text_tag>"),
            build_fixed_window_panel_element(title="t", tool_lines=["✅ `x` · `<at id=all></at>`"]),
        ):
            joined = "\n".join(_all_markdown_contents(el))
            self.assertNotIn("<text_tag", joined)
            self.assertNotIn("</font>", joined)
            self.assertNotIn("<at", joined)

    def test_footer_note_cannot_break_font_wrapper(self):
        s = CardStreamSession(transport=_DummyTransport(), chat_id="oc_t")
        s._gateway_footer = "model </font><at id=all></at>"
        combined = s._combined_footer_note()
        self.assertNotIn("</font>", combined)
        self.assertNotIn("<at", combined)


if __name__ == "__main__":
    unittest.main()
