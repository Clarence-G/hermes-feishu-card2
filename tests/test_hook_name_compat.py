"""Tests for on_tool_start -> pre_tool_call fallback on older Hermes cores (stdlib unittest)."""
from __future__ import annotations

import builtins
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

import hermes_feishu_card2 as entry_mod  # noqa: E402


def _register_with_valid_hooks(valid_hooks):
    fake_plugins = types.ModuleType("hermes_cli.plugins")
    fake_plugins.VALID_HOOKS = set(valid_hooks)
    fake_cli = types.ModuleType("hermes_cli")
    fake_cli.plugins = fake_plugins
    with patch.dict(sys.modules, {"hermes_cli": fake_cli, "hermes_cli.plugins": fake_plugins}):
        hooks = {}

        class FakeCtx:
            def register_platform(self, **kwargs):
                pass

            def register_hook(self, name, fn):
                hooks[name] = fn

            def get_config(self, key, default=None):
                return default

        entry_mod.register(FakeCtx())
        return hooks


class HookNameCompatTest(unittest.TestCase):
    def test_falls_back_to_pre_tool_call_when_on_tool_start_unknown(self):
        hooks = _register_with_valid_hooks({"pre_llm_call", "pre_tool_call", "post_tool_call"})
        self.assertIn("pre_tool_call", hooks)
        self.assertNotIn("on_tool_start", hooks)

    def test_keeps_on_tool_start_when_supported(self):
        hooks = _register_with_valid_hooks(
            {"pre_llm_call", "on_tool_start", "pre_tool_call", "post_tool_call"}
        )
        self.assertIn("on_tool_start", hooks)

    def test_keeps_on_tool_start_when_valid_hooks_unavailable(self):
        orig_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "hermes_cli.plugins":
                raise ImportError("no module")
            return orig_import(name, *args, **kwargs)

        hooks = {}
        with patch.object(builtins, "__import__", side_effect=fake_import):
            class Ctx:
                def register_platform(self, **kw):
                    pass

                def register_hook(self, n, fn):
                    hooks[n] = fn

                def get_config(self, k, d=None):
                    return d

            entry_mod.register(Ctx())
        self.assertIn("on_tool_start", hooks)


if __name__ == "__main__":
    unittest.main()
