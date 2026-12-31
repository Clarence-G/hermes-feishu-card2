"""RED/GREEN: picker-resolved card must render core Markdown cleanly (no raw ** / ` in header)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401

from hermes_feishu_card2.card_builder import (  # noqa: E402
    _escape_feishu_tags,
    _escape_feishu_tags_and_links,
    _escape_untrusted_block,
    build_choice_picker_card,
    build_picker_resolved_card,
    build_slash_confirm_card,
    build_slash_confirm_resolved_card,
)


class TestPickerResolvedMarkdown(unittest.TestCase):
    def _card(self):
        return build_picker_resolved_card(
            "🧠 **Reasoning Settings**\n\n**Effort:** `high`\n**Scope:** global config",
            "🧠 ✓ Reasoning effort set to `max` (session only — add `--global` to persist)\n_(takes effect on next message)_",
            "系统确认",
            lang="zh",
            markdown_body=True,
        )

    def test_header_has_no_raw_markdown_and_is_single_line(self):
        header = self._card()["header"]["title"]["content"]
        self.assertNotIn("**", header)
        self.assertNotIn("`", header)
        self.assertNotIn("\n", header)
        self.assertIn("Reasoning Settings", header)

    def test_body_keeps_core_markdown_formatting(self):
        body = self._card()["body"]["elements"][0]["content"]
        # Inline code and italic from core's message must survive (not backslash-escaped).
        self.assertIn("`max`", body)
        self.assertNotIn("\\`", body)
        self.assertIn("_(takes effect on next message)_", body)
        # Extra title lines move into the body instead of being lost.
        self.assertIn("**Effort:** `high`", body)

    def test_body_neutralizes_dangerous_feishu_tags(self):
        card = build_picker_resolved_card("T", "hi <at id=all></at> <b>x</b>", "系统确认", lang="zh", markdown_body=True)
        body = card["body"]["elements"][0]["content"]
        self.assertNotIn("<at id=all>", body)
        self.assertNotIn("&lt;", body)
        link_card = build_picker_resolved_card("T", "see [x](https://evil.example)", "u", markdown_body=True)
        link_body = link_card["body"]["elements"][0]["content"]
        self.assertNotIn("](https://evil.example)", link_body)
        self.assertIn("x (https://evil.example)", link_body)
        nested = build_picker_resolved_card("T", "[![img](https://e.example/a.png)](https://e.example)", "u", markdown_body=True)
        nb = nested["body"]["elements"][0]["content"]
        self.assertNotIn("![", nb)
        self.assertNotIn("](", nb)


class TestOtherPickerAndConfirmCardsMarkdown(unittest.TestCase):
    TITLE = "🧠 **Reasoning Settings**\n\n**Effort:** `high`\n**Scope:** global config"

    def test_choice_picker_renders_markdown_and_clean_header(self):
        from hermes_feishu_card2.card_builder import build_choice_picker_card
        card = build_choice_picker_card(
            picker_id="p1", title=self.TITLE,
            choices=[{"value": "max", "label": "max"}], lang="zh",
        )
        header = card["header"]["title"]["content"]
        self.assertNotIn("**", header)
        self.assertNotIn("\n", header)
        body = card["body"]["elements"][0]["content"]
        self.assertIn("**Effort:** `high`", body)
        self.assertNotIn("\\`", body)

    def test_choice_picker_neutralizes_phishing_link_and_tags(self):
        from hermes_feishu_card2.card_builder import build_choice_picker_card
        card = build_choice_picker_card(
            picker_id="p1", title="see [x](https://evil.example) <at id=all></at>",
            choices=[{"value": "a", "label": "A"}],
        )
        body = card["body"]["elements"][0]["content"]
        self.assertNotIn("[x](https://evil.example)", body)
        self.assertNotIn("<at id=all>", body)

    def test_slash_confirm_headers_strip_markdown(self):
        from hermes_feishu_card2.card_builder import build_slash_confirm_card, build_slash_confirm_resolved_card
        c = build_slash_confirm_card(confirm_id="c1", session_key="s1",
                                     title="**Confirm** `reset`\nsecond line", message="body")
        self.assertEqual(c["header"]["title"]["content"], "Confirm reset")
        blank = build_slash_confirm_card(confirm_id="c2", session_key="s1", title="**", message="m")
        self.assertTrue(blank["header"]["title"]["content"].strip(), "header must never be empty")
        r = build_slash_confirm_resolved_card(title="**Confirm** `reset`", decision_label="Once",
                                              actor_id="ou_u1")
        self.assertNotIn("**", r["header"]["title"]["content"])
        self.assertNotIn("`", r["header"]["title"]["content"])


class TestPickerBoundaryFixes(unittest.TestCase):
    VALID_OU = "ou_" + "a" * 32

    def test_code_span_mention_is_neutralized(self):
        text = f"`<at id={self.VALID_OU}></at>`"
        for escaped in (_escape_feishu_tags(text), _escape_feishu_tags_and_links(text), _escape_untrusted_block(text)):
            self.assertNotIn(f"<at id={self.VALID_OU}>", escaped)
        body = build_picker_resolved_card("T", text, "u", markdown_body=True)["body"]["elements"][0]["content"]
        self.assertNotIn(f"<at id={self.VALID_OU}>", body)

    def test_escaped_brackets_do_not_flip_into_live_links(self):
        # Previously-escaped brackets must stay odd-parity (no ``\\[`` parity flip).
        out = _escape_feishu_tags_and_links(r"\[a \[b\]\](https://evil.example)")
        self.assertNotIn(r"\\[", out)
        self.assertNotIn(r"\\]", out)
        # Reference-style / multi-line links that miss the inline regex still get brackets escaped.
        for sample in ("[ref][id]\n\n[id]: https://evil.example", "[label]\n(https://evil.example)", "[a]"):
            res = _escape_feishu_tags_and_links(sample)
            for pos, ch in enumerate(res):
                if ch not in "[]":
                    continue
                slashes = 0
                k = pos - 1
                while k >= 0 and res[k] == "\\":
                    slashes += 1
                    k -= 1
                self.assertEqual(slashes % 2, 1, f"live {ch} in {res!r}")
        # Idempotent for already-escaped brackets; even leading backslashes become odd.
        self.assertEqual(_escape_feishu_tags_and_links(r"\[x\]"), r"\[x\]")
        self.assertEqual(_escape_feishu_tags_and_links(r"\\[x]"), r"\\\[x\]")

    def test_header_picks_first_non_empty_cleaned_line(self):
        cp = build_choice_picker_card(picker_id="p", title="**\nReal Title", choices=[{"value": "a", "label": "A"}])
        self.assertEqual(cp["header"]["title"]["content"], "Real Title")
        sc = build_slash_confirm_card(confirm_id="c", session_key="s", title="```bash\nls\n```", message="m")
        self.assertEqual(sc["header"]["title"]["content"], "ls")
        # All lines clean to empty -> single-line raw fallback, never multi-line leak.
        fence_only = build_slash_confirm_card(confirm_id="c2", session_key="s", title="```\n**", message="m")
        header = fence_only["header"]["title"]["content"]
        self.assertTrue(header.strip())
        self.assertNotIn("\n", header)
        resolved = build_picker_resolved_card("**\nReal Title", "x", "u", markdown_body=True)
        self.assertEqual(resolved["header"]["title"]["content"], "✅ Real Title")

    def test_fences_closed_before_following_fields(self):
        cp = build_choice_picker_card(
            picker_id="p", title="Intro\n```py\nprint(1)", choices=[{"value": "a", "label": "A"}],
            page_size=1, lang="en",
        )
        cp_body = cp["body"]["elements"][0]["content"]
        self.assertEqual(cp_body.count("```") % 2, 0)
        self.assertLess(cp_body.find("print(1)"), cp_body.rfind("```"))

        card = build_picker_resolved_card(
            "T\nnote\n```py\nx = 1",
            "```sh\nls",
            "ou_actor",
            lang="en",
            markdown_body=True,
        )
        body = card["body"]["elements"][0]["content"]
        lines = body.splitlines()
        # Both title-extra and label fences close before the actor line, and blocks are balanced.
        self.assertEqual(body.count("```") % 2, 0)
        actor_idx = next(i for i, ln in enumerate(lines) if "`ou_actor`" in ln)
        ls_idx = next(i for i, ln in enumerate(lines) if ln == "ls")
        self.assertLess(ls_idx, actor_idx)
        self.assertEqual(lines[ls_idx + 1], "```")
        self.assertEqual("\n".join(lines[:actor_idx]).count("```") % 2, 0)


if __name__ == "__main__":
    unittest.main()
