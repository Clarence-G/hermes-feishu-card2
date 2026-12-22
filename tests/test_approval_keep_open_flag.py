"""Tests for the NATIVE_STREAM_KEEP_OPEN_ON_APPROVAL adapter opt-in flag."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402


class ApprovalKeepOpenFlagTest(unittest.TestCase):
    def test_adapter_declares_native_stream_keep_open_on_approval(self):
        self.assertIs(getattr(FeishuCard2Adapter, "NATIVE_STREAM_KEEP_OPEN_ON_APPROVAL", None), True)
        # Instances inherit the class capability flag without extra initialization.
        adapter = FeishuCard2Adapter.__new__(FeishuCard2Adapter)
        self.assertIs(getattr(adapter, "NATIVE_STREAM_KEEP_OPEN_ON_APPROVAL", None), True)


if __name__ == "__main__":
    unittest.main()
