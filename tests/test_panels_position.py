"""Tests for panels_position top/bottom placement (stdlib unittest)."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.card_builder import (  # noqa: E402
    EL_FOOTER_NOTE, EL_MD_BODY, EL_STOP_BAR, EL_THINKING_PANEL,
)
from hermes_feishu_card2.card_stream import CardStreamSession  # noqa: E402
from hermes_feishu_card2.config import resolve_behavior_settings  # noqa: E402


def _mk(pos="top", with_footer=False, stop_btn=False):
    from types import SimpleNamespace
    sess = CardStreamSession(
        transport=SimpleNamespace(),
        chat_id="oc_1",
        thread_id="om_root",
        language="en",
        panels_position=pos,
        show_stop_button=stop_btn,
    )
    sess._footer_note = "kimi · 5% · 4 tools" if with_footer else ""
    sess._panel_inserted = True
    sess.thinking_text = "think"
    return sess


def _ids(card):
    return [e.get("element_id") for e in card["body"]["elements"]]


class PanelsPositionTest(unittest.TestCase):
    def test_settings_default_top_and_bottom_parsed(self):
        s0 = resolve_behavior_settings(lambda k, d=None: d)
        self.assertEqual(s0.panels_position, "top")
        s1 = resolve_behavior_settings(lambda k, d=None: "bottom" if k == "panels_position" else d)
        self.assertEqual(s1.panels_position, "bottom")

    def test_invalid_value_defaults_top(self):
        self.assertEqual(_mk("invalid").panels_position, "top")
        self.assertEqual(_mk("invalid")._panel_post_kwargs()["target_element_id"], EL_MD_BODY)

    def test_top_unchanged_in_rebuilt_card_and_post(self):
        sess = _mk("top")
        ids = _ids(sess._build_card_budget_probe("hello"))
        self.assertLess(ids.index(EL_THINKING_PANEL), ids.index(EL_MD_BODY))
        self.assertEqual(
            sess._panel_post_kwargs(),
            {"target_element_id": EL_MD_BODY, "insert_type": "insert_before"},
        )

    def test_bottom_in_rebuilt_card_and_post(self):
        sess = _mk("bottom")
        ids = _ids(sess._build_card_budget_probe("hello"))
        self.assertLess(ids.index(EL_MD_BODY), ids.index(EL_THINKING_PANEL))
        self.assertEqual(
            sess._panel_post_kwargs(),
            {"target_element_id": EL_MD_BODY, "insert_type": "insert_after"},
        )

    def test_bottom_with_footer_keeps_panel_above_footer(self):
        sess = _mk("bottom", with_footer=True, stop_btn=True)
        ids = _ids(sess._build_card_budget_probe("hello"))
        self.assertLess(ids.index(EL_MD_BODY), ids.index(EL_THINKING_PANEL))
        self.assertLess(ids.index(EL_THINKING_PANEL), ids.index(EL_FOOTER_NOTE))
        self.assertLess(ids.index(EL_THINKING_PANEL), ids.index(EL_STOP_BAR))
        kw = sess._panel_post_kwargs()
        self.assertEqual(kw, {"target_element_id": EL_FOOTER_NOTE, "insert_type": "insert_before"})
        self.assertEqual(sess._panel_add_params([{"element_id": EL_THINKING_PANEL}])["type"], "insert_before")


if __name__ == "__main__":
    unittest.main()
