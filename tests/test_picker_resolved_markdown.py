"""RED/GREEN: picker-resolved card must render core Markdown cleanly (no raw ** / ` in header)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401

from hermes_feishu_card2.card_builder import build_picker_resolved_card  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
