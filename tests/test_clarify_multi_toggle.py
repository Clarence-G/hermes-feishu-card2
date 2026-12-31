"""Native zero-callback checker multi-select clarify card (replaces dropdown)."""
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401

from hermes_feishu_card2.card_actions import (  # noqa: E402
    _checker_index_from_key,
    _checker_value_is_checked,
)
from hermes_feishu_card2.card_builder import (  # noqa: E402
    build_clarify_card,
    clarify_checker_entries,
    normalize_clarify_choices,
)


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


class TestMultiSelectCheckerCard(unittest.TestCase):
    CHOICES = ["方案 A", "方案 B", "方案 C"]

    def test_renders_checkers_not_dropdown(self):
        card = build_clarify_card(clarify_id="c1", question="选哪些？", choices=self.CHOICES,
                                  multi_select=True, lang="zh")
        tags = [n.get("tag") for n in _walk(card)]
        self.assertNotIn("multi_select_static", tags, "dropdown must be replaced by checkers")
        checkers = [n for n in _walk(card) if n.get("tag") == "checker"]
        self.assertEqual(len(checkers), 3)
        self.assertTrue(all("behaviors" not in c for c in checkers), "checkers must be client-side only")
        self.assertEqual([c["name"] for c in checkers], ["clr_chk_0", "clr_chk_1", "clr_chk_2"])
        submits = [n for n in _walk(card)
                   if n.get("tag") == "button" and (n.get("value") or {}).get("mode") == "multi_submit"]
        self.assertEqual(len(submits), 1)
        self.assertTrue(submits[0].get("behaviors"), "submit button must declare callback behaviors")

    def test_selected_indices_render_checked(self):
        card = build_clarify_card(clarify_id="c1", question="选哪些？", choices=self.CHOICES,
                                  multi_select=True, lang="zh", selected_indices={0, 2})
        checkers = [n for n in _walk(card) if n.get("tag") == "checker"]
        self.assertEqual([c["checked"] for c in checkers], [True, False, True])

    def test_truncation_notice_reports_true_total_beyond_20(self):
        """25 options (even with duplicates) must report total=25 (not clamped at 20) and shown=12."""
        choices = [f"opt-{i}" for i in range(25)] + ["opt-0", "opt-3"]
        card = build_clarify_card(clarify_id="c1", question="q", choices=choices, multi_select=True, lang="zh")
        checkers = [n for n in _walk(card) if n.get("tag") == "checker"]
        self.assertEqual(len(checkers), 12)
        hints = [n.get("content", "") for n in _walk(card) if n.get("element_id") == "clr_multi_hint"]
        self.assertTrue(hints)
        self.assertIn("25", hints[0])
        self.assertIn("12", hints[0])

    def test_shared_normalization_helpers(self):
        raw = [
            {"label": "生产", "value": "prod"},
            {"label": "生产", "value": "prod"},
            "dev",
            "",
            ("测试", "staging"),
        ]
        self.assertEqual(
            normalize_clarify_choices(raw),
            [("生产", "prod"), ("dev", "dev"), ("测试", "staging")],
        )
        shown, total = clarify_checker_entries(raw, limit=2)
        self.assertEqual(shown, [("生产", "prod"), ("dev", "dev")])
        self.assertEqual(total, 3)


class TestCheckerValueParsing(unittest.TestCase):
    def test_key_parsing(self):
        self.assertEqual(_checker_index_from_key("clr_chk_0"), 0)
        self.assertEqual(_checker_index_from_key("clr_chk_11"), 11)
        self.assertIsNone(_checker_index_from_key("clr_chk_-1"))
        self.assertIsNone(_checker_index_from_key("clr_chk_x"))
        self.assertIsNone(_checker_index_from_key("clr_chk_"))
        self.assertIsNone(_checker_index_from_key("clarify_custom_text"))
        self.assertIsNone(_checker_index_from_key(None))

    def test_value_coercion(self):
        checked = [True, 1, "true", "True", " TRUE ", "1", "on", "yes", "checked",
                   ["opt-val"], [True], ["true"], {"checked": True}, {"values": ["x"]}]
        unchecked = [False, 0, 2, None, "", "false", "FALSE", "0", "off", "no",
                     [], [None], [False], ["false"], {"checked": False}, {}, {"other": 1}]
        for v in checked:
            self.assertTrue(_checker_value_is_checked(v), f"expected checked: {v!r}")
        for v in unchecked:
            self.assertFalse(_checker_value_is_checked(v), f"expected unchecked: {v!r}")
        # A client echoing the option label text (non-empty, not a known false token) -> checked.
        self.assertTrue(_checker_value_is_checked("方案 A"))


class TestMultiSelectCheckerActions(unittest.TestCase):
    CHOICES = ["方案 A", "方案 B", "方案 C"]

    def _adapter(self, *, choices=None, register_choices=True):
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
            choices=(self.CHOICES if choices is None else choices) if register_choices else None,
        )
        return adapter, _tca

    def _submit(self, adapter, _tca, *, form_value, mode="multi_submit", pending=None,
                action_value=None, resolve_return=True):
        if pending is None:
            pending = types.SimpleNamespace(question="选哪些？", choices=list(self.CHOICES))
        if action_value is None:
            action_value = {"hermes_route": "clarify", "clarify_id": "c1", "mode": mode}
        with (
            patch("hermes_feishu_card2.card_actions.clarify_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.get_pending", return_value=pending),
            patch("hermes_feishu_card2.card_actions.resolve_gateway_clarify", return_value=resolve_return) as mock_res,
        ):
            resp = adapter._on_card_action(_tca._make_card_trigger(action_value=action_value, form_value=form_value))
        return resp, mock_res

    def test_submit_resolves_with_selected_labels_in_order(self):
        adapter, _tca = self._adapter()
        _, mock_res = self._submit(
            adapter, _tca,
            form_value={"clr_chk_0": True, "clr_chk_1": False, "clr_chk_2": True,
                        "clarify_custom_text": "补充说明"},
        )
        mock_res.assert_called_once_with("c1", json.dumps(["方案 A", "方案 C", "补充说明"], ensure_ascii=False))

    def test_omitted_unchecked_keys_partial_selection(self):
        """Client omits unchecked keys entirely (only checked key(s) present)."""
        adapter, _tca = self._adapter()
        resp, mock_res = self._submit(adapter, _tca, form_value={"clr_chk_1": True})
        self.assertEqual(getattr(resp.toast, "type", None), "success")
        mock_res.assert_called_once_with("c1", json.dumps(["方案 B"], ensure_ascii=False))

    def test_all_unchecked_keys_omitted_warns_without_resolving(self):
        """All-cancelled submit with zero checker keys present -> empty selection, card stays open."""
        adapter, _tca = self._adapter()
        resp, mock_res = self._submit(adapter, _tca, form_value={})
        self.assertFalse(mock_res.called)
        self.assertEqual(getattr(resp.toast, "type", None), "warning")

    def test_all_explicit_false_warns_without_resolving(self):
        adapter, _tca = self._adapter()
        resp, mock_res = self._submit(
            adapter, _tca, form_value={"clr_chk_0": False, "clr_chk_1": False, "clr_chk_2": False},
        )
        self.assertFalse(mock_res.called)
        self.assertEqual(getattr(resp.toast, "type", None), "warning")

    def test_all_cancelled_with_custom_note_submits_note_only(self):
        adapter, _tca = self._adapter()
        _, mock_res = self._submit(adapter, _tca, form_value={"clarify_custom_text": "都不要"})
        mock_res.assert_called_once_with("c1", json.dumps(["都不要"], ensure_ascii=False))

    def test_string_and_list_shapes(self):
        adapter, _tca = self._adapter()
        _, mock_res = self._submit(
            adapter, _tca, form_value={"clr_chk_0": "true", "clr_chk_1": "false", "clr_chk_2": ["x"]},
        )
        mock_res.assert_called_once_with("c1", json.dumps(["方案 A", "方案 C"], ensure_ascii=False))

    def test_ignores_malformed_and_out_of_range_keys_and_non_dict_form(self):
        adapter, _tca = self._adapter()
        _, mock_res = self._submit(
            adapter, _tca,
            form_value={"clr_chk_9": True, "clr_chk_x": True, "clr_chk_-1": True, "clr_chk_1": "1"},
        )
        mock_res.assert_called_once_with("c1", json.dumps(["方案 B"], ensure_ascii=False))

        adapter2, _tca2 = self._adapter()
        resp, mock_res2 = self._submit(adapter2, _tca2, form_value=["not", "a", "dict"])
        self.assertFalse(mock_res2.called)
        self.assertEqual(getattr(resp.toast, "type", None), "warning")

    def test_empty_submit_keeps_card_open_with_warning(self):
        adapter, _tca = self._adapter()
        resp, mock_res = self._submit(adapter, _tca, form_value=None)
        self.assertFalse(mock_res.called)
        self.assertIsNotNone(resp.toast)

    def test_no_server_side_selection_state_exists(self):
        adapter, _tca = self._adapter()
        self.assertFalse(hasattr(adapter._action_router, "_clarify_selections"))

    def test_retired_multi_toggle_mode_rejected_without_falling_into_single(self):
        adapter, _tca = self._adapter()
        resp, mock_res = self._submit(
            adapter, _tca, form_value=None, mode="multi_toggle",
            action_value={"hermes_route": "clarify", "clarify_id": "c1",
                          "mode": "multi_toggle", "choice_index": 1},
        )
        self.assertFalse(mock_res.called)
        self.assertEqual(getattr(resp.toast, "type", None), "warning")

    def test_legacy_multi_form_card_still_resolves(self):
        adapter, _tca = self._adapter()
        _, mock_res = self._submit(
            adapter, _tca, mode="multi_form",
            form_value={"clarify_choices": ["opt_0", "opt_2"], "clarify_custom_text": ""},
        )
        mock_res.assert_called_once_with("c1", json.dumps(["方案 A", "方案 C"], ensure_ascii=False))

    def test_cache_miss_fallback_aligns_indices_with_deduped_rendering(self):
        """Session cache lost: fallback must dedupe pending.choices like rendering so indices match."""
        dup_choices = [
            {"label": "生产环境", "value": "prod"},
            {"label": "生产环境", "value": "prod"},
            {"label": "开发环境", "value": "dev"},
        ]
        # Rendered indices after dedup: 0=prod, 1=dev.
        adapter, _tca = self._adapter(register_choices=False)
        pending = types.SimpleNamespace(question="选哪些？", choices=dup_choices)
        resp, mock_res = self._submit(adapter, _tca, form_value={"clr_chk_1": True}, pending=pending)
        self.assertEqual(getattr(resp.toast, "type", None), "success")
        mock_res.assert_called_once_with("c1", json.dumps(["dev"], ensure_ascii=False))
        # Display answer uses the label, not the raw value.
        card_data = getattr(resp.card, "data", resp.card)
        self.assertIn("开发环境", json.dumps(card_data, ensure_ascii=False))

    def test_dict_choices_keep_labels_from_cached_entries(self):
        dict_choices = [
            {"label": "生产环境", "value": "prod"},
            {"label": "开发环境", "value": "dev"},
        ]
        adapter, _tca = self._adapter(choices=dict_choices)
        self.assertEqual(
            adapter._action_router._clarify_choices["c1"],
            [("生产环境", "prod"), ("开发环境", "dev")],
        )
        resp, mock_res = self._submit(adapter, _tca, form_value={"clr_chk_0": True})
        mock_res.assert_called_once_with("c1", json.dumps(["prod"], ensure_ascii=False))
        card_data = getattr(resp.card, "data", resp.card)
        self.assertIn("生产环境", json.dumps(card_data, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
