"""RED/GREEN: friendly toggle-button multi-select clarify card (replaces dropdown)."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401

from hermes_feishu_card2.card_builder import build_clarify_card  # noqa: E402
from hermes_feishu_card2.card_actions import CardActionRouter  # noqa: E402


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


class TestMultiSelectToggleCard(unittest.TestCase):
    CHOICES = ["方案 A", "方案 B", "方案 C"]

    def test_renders_toggle_buttons_not_dropdown(self):
        card = build_clarify_card(clarify_id="c1", question="选哪些？", choices=self.CHOICES,
                                  multi_select=True, lang="zh")
        tags = [n.get("tag") for n in _walk(card)]
        self.assertNotIn("multi_select_static", tags, "dropdown must be replaced by toggle buttons")
        checkers = [n for n in _walk(card) if n.get("tag") == "checker"]
        self.assertEqual(len(checkers), 3)
        self.assertTrue(all("behaviors" not in c for c in checkers), "checkers must be client-side only")
        self.assertEqual([c["name"] for c in checkers], ["clr_chk_0", "clr_chk_1", "clr_chk_2"])
        submits = [n for n in _walk(card)
                   if n.get("tag") == "button" and (n.get("value") or {}).get("mode") == "multi_submit"]
        self.assertEqual(len(submits), 1)
        self.assertTrue(submits[0].get("behaviors"), "submit button must declare callback behaviors")

    def test_selected_indices_render_checked_and_counted(self):
        card = build_clarify_card(clarify_id="c1", question="选哪些？", choices=self.CHOICES,
                                  multi_select=True, lang="zh", selected_indices={0, 2})
        checkers = [n for n in _walk(card) if n.get("tag") == "checker"]
        self.assertEqual(len(checkers), 3)
        self.assertEqual([c["checked"] for c in checkers], [True, False, True])


class TestMultiSelectToggleActions(unittest.TestCase):
    def _adapter(self):
        import test_card_actions as _tca
        from hermes_feishu_card2.adapter import FeishuCard2Adapter
        from gateway.config import PlatformConfig
        tr = _tca.MockTransport() if hasattr(_tca, "MockTransport") else None
        adapter = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra={"app_id": "a", "app_secret": "b", "allowed_users": ["ou_owner_1"]}),
            get_plugin_config=lambda _k, d=None: {"language": "zh"}.get(_k, d),
            transport=tr,
        )
        adapter._action_router.remember_clarify(
            "c1", "om_card_msg_1", "选哪些？", chat_id="oc_group_1",
            option_value_map={"opt_0": "方案 A", "opt_1": "方案 B", "opt_2": "方案 C"},
            choices=["方案 A", "方案 B", "方案 C"],
        )
        return adapter, _tca

    def test_toggle_flips_selection_and_returns_updated_card(self):
        adapter, _tca = self._adapter()
        import types as _types
        with (
            patch("hermes_feishu_card2.card_actions.clarify_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.get_pending", return_value=_types.SimpleNamespace(question="选哪些？")),
        ):
            ev = _tca._make_card_trigger(action_value={
                "hermes_route": "clarify", "clarify_id": "c1", "mode": "multi_toggle", "choice_index": 1})
            resp = adapter._on_card_action(ev)
        self.assertIsNotNone(resp.card)
        card_data = getattr(resp.card, "data", resp.card)
        # Legacy toggle callbacks still succeed and re-render the card (now with checkers).
        checkers = [n for n in _walk(card_data) if n.get("tag") == "checker"]
        self.assertEqual(len(checkers), 3)
        self.assertEqual(adapter._action_router._clarify_selections.get("c1"), {1})

    def test_submit_resolves_with_selected_labels_in_order(self):
        adapter, _tca = self._adapter()
        import types as _types
        with (
            patch("hermes_feishu_card2.card_actions.clarify_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.get_pending", return_value=_types.SimpleNamespace(question="选哪些？")),
            patch("hermes_feishu_card2.card_actions.resolve_gateway_clarify", return_value=True) as mock_res,
        ):
            adapter._on_card_action(_tca._make_card_trigger(
                action_value={"hermes_route": "clarify", "clarify_id": "c1", "mode": "multi_submit"},
                form_value={"clr_chk_0": True, "clr_chk_1": False, "clr_chk_2": True,
                            "clarify_custom_text": "补充说明"},
            ))
        mock_res.assert_called_once_with("c1", json.dumps(["方案 A", "方案 C", "补充说明"], ensure_ascii=False))


    def test_submit_ignores_stale_selections_when_form_reports_checkers(self):
        """All-unchecked checker submit must not resurrect legacy server-side selections (C-M1)."""
        import types as _types
        adapter, _tca = self._adapter()
        router = adapter._action_router
        router._clarify_selections["c1"] = {1}
        pending = _types.SimpleNamespace(question="选哪些？", choices=["方案 A", "方案 B", "方案 C"])
        with (
            patch("hermes_feishu_card2.card_actions.clarify_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.get_pending", return_value=pending),
            patch("hermes_feishu_card2.card_actions.resolve_gateway_clarify") as mock_res,
        ):
            resp = adapter._on_card_action(_tca._make_card_trigger(
                action_value={"hermes_route": "clarify", "clarify_id": "c1", "mode": "multi_submit"},
                form_value={"clr_chk_0": False, "clr_chk_1": False, "clr_chk_2": False},
            ))
        self.assertFalse(mock_res.called)
        self.assertEqual(getattr(resp.toast, "type", None), "warning")

    def test_empty_submit_keeps_card_open_with_warning(self):
        adapter, _tca = self._adapter()
        with (
            patch("hermes_feishu_card2.card_actions.clarify_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.resolve_gateway_clarify") as mock_res,
        ):
            resp = adapter._on_card_action(_tca._make_card_trigger(action_value={
                "hermes_route": "clarify", "clarify_id": "c1", "mode": "multi_submit"}))
        self.assertFalse(mock_res.called)
        self.assertIsNotNone(resp.toast)


if __name__ == "__main__":
    unittest.main()
