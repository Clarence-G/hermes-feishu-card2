"""Tests for on_tool_start -> pre_tool_call fallback on older Hermes cores."""
from __future__ import annotations

import builtins
import importlib.util
import sys
import types
from pathlib import Path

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


def _run_register(monkeypatch, valid_hooks):
    fake_plugins = types.ModuleType("hermes_cli.plugins")
    fake_plugins.VALID_HOOKS = set(valid_hooks)
    fake_cli = types.ModuleType("hermes_cli")
    fake_cli.plugins = fake_plugins
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins", fake_plugins)

    class FakeCtx:
        def __init__(self):
            self.hooks = {}

        def register_platform(self, **kwargs):
            pass

        def register_hook(self, name, fn):
            self.hooks[name] = fn

        def get_config(self, key, default=None):
            return default

    ctx = FakeCtx()
    entry_mod.register(ctx)
    return ctx


def test_falls_back_to_pre_tool_call_when_on_tool_start_unknown(monkeypatch):
    ctx = _run_register(monkeypatch, {"pre_llm_call", "pre_tool_call", "post_tool_call"})
    assert "pre_tool_call" in ctx.hooks
    assert "on_tool_start" not in ctx.hooks


def test_keeps_on_tool_start_when_supported(monkeypatch):
    ctx = _run_register(monkeypatch, {"pre_llm_call", "on_tool_start", "pre_tool_call", "post_tool_call"})
    assert "on_tool_start" in ctx.hooks


def test_keeps_on_tool_start_when_valid_hooks_unavailable(monkeypatch):
    orig_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "hermes_cli.plugins":
            raise ImportError("no module")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    class Ctx:
        def __init__(self): self.hooks = []
        def register_platform(self, **kw): pass
        def register_hook(self, n, fn): self.hooks.append(n)
        def get_config(self, k, d=None): return d
    ctx = Ctx()
    entry_mod.register(ctx)
    assert "on_tool_start" in ctx.hooks
