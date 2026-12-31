"""RED/GREEN: Card 2.0 form submit buttons must declare `behaviors` callback value.

Feishu Card JSON 2.0 only echoes `action.value` for form submit buttons when configured
via `behaviors: [{"type": "callback", "value": {...}}]`; legacy `value` alone returns empty
`action.value`, causing clarify form submits to fall through to the generic inbound path.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adapter_e2e_mock as _e2e  # noqa: E402,F401  (registers hermes_feishu_card2)

from hermes_feishu_card2.card_builder import build_clarify_card, build_vault_code_card  # noqa: E402


def _submit_buttons(node):
    found = []
    if isinstance(node, dict):
        if node.get("tag") == "button" and node.get("form_action_type") == "submit":
            found.append(node)
        for v in node.values():
            found.extend(_submit_buttons(v))
    elif isinstance(node, list):
        for item in node:
            found.extend(_submit_buttons(item))
    return found


class TestFormSubmitBehaviors(unittest.TestCase):
    def _assert_submit_has_callback_behaviors(self, card, expected_route, expected_mode=None):
        submits = _submit_buttons(card)
        self.assertEqual(len(submits), 1, f"expected 1 submit button, got {len(submits)}")
        btn = submits[0]
        behaviors = btn.get("behaviors")
        self.assertIsInstance(behaviors, list, f"submit button missing behaviors: {btn}")
        cbs = [b for b in behaviors if isinstance(b, dict) and b.get("type") == "callback"]
        self.assertEqual(len(cbs), 1, f"submit button missing callback behavior: {behaviors}")
        val = cbs[0].get("value")
        self.assertIsInstance(val, dict)
        self.assertEqual(val.get("hermes_route"), expected_route)
        if expected_mode is not None:
            self.assertEqual(val.get("mode"), expected_mode)
        # Keep legacy `value` in sync for older clients / tooling.
        self.assertEqual(btn.get("value"), val)

    def test_multi_clarify_form_submit_has_behaviors(self):
        card = build_clarify_card("cid_2", "选哪些？", ["A", "B"], multi_select=True, lang="zh")
        self._assert_submit_has_callback_behaviors(card, "clarify", "multi_submit")

    def test_vault_code_form_submit_has_behaviors(self):
        card = build_vault_code_card(prompt_id="pid_1", site="example.com", lang="zh")
        self._assert_submit_has_callback_behaviors(card, "vault_code")


if __name__ == "__main__":
    unittest.main()
