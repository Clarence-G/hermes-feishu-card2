"""Tests for dual on_tool_start + pre_tool_call registration and deduplication (stdlib unittest)."""
from __future__ import annotations

import asyncio
import builtins
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
from hermes_feishu_card2.turn_registry import TurnContextRegistry  # noqa: E402


class HookNameCompatTest(unittest.TestCase):
    def test_registers_both_tool_hooks_without_importing_hermes_cli_plugins(self) -> None:
        orig_import = builtins.__import__

        def forbid_private_import(name, *args, **kwargs):
            if name == "hermes_cli.plugins" or name.startswith("hermes_cli.plugins."):
                raise AssertionError(f"Private core import should not occur: {name}")
            return orig_import(name, *args, **kwargs)

        hooks = {}

        class FakeCtx:
            def register_platform(self, **kwargs):
                pass

            def register_hook(self, name, fn):
                hooks[name] = fn

            def get_config(self, key, default=None):
                return default

        with patch.object(builtins, "__import__", side_effect=forbid_private_import):
            entry_mod.register(FakeCtx())

        self.assertIn("on_tool_start", hooks)
        self.assertIn("pre_tool_call", hooks)

    def test_pre_tool_call_survives_when_core_rejects_on_tool_start(self) -> None:
        hooks = {}

        class LegacyCtx:
            def register_platform(self, **kwargs):
                pass

            def register_hook(self, name, fn):
                if name == "on_tool_start":
                    raise ValueError("unknown hook: on_tool_start")
                hooks[name] = fn

            def get_config(self, key, default=None):
                return default

        entry_mod.register(LegacyCtx())
        self.assertNotIn("on_tool_start", hooks)
        self.assertIn("pre_tool_call", hooks)


class PairedToolStartDedupTest(unittest.IsolatedAsyncioTestCase):
    def _make_registry_and_session(self):
        reg = TurnContextRegistry()
        session = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            record_tool_start=AsyncMock(),
        )
        reg.register_stream(session, chat_id="oc_chat", turn_id="turn_1")
        reg.bind_session_id("sess_1", session)
        return reg, session

    async def test_paired_hooks_with_same_tool_call_id_record_once(self) -> None:
        reg, session = self._make_registry_and_session()
        payload = {
            "session_id": "sess_1",
            "tool_name": "terminal",
            "args": {"command": "ls"},
            "tool_call_id": "call_abc",
        }
        reg.dispatch_hook("pre_tool_call", payload)
        reg.dispatch_hook("on_tool_start", payload)
        await asyncio.sleep(0.02)
        session.record_tool_start.assert_awaited_once_with("terminal", {"command": "ls"})

    async def test_paired_hooks_without_tool_call_id_record_once(self) -> None:
        reg, session = self._make_registry_and_session()
        payload = {
            "session_id": "sess_1",
            "tool_name": "web_search",
            "args": {"query": "hermes"},
        }
        reg.dispatch_hook("pre_tool_call", payload)
        reg.dispatch_hook("on_tool_start", payload)
        await asyncio.sleep(0.02)
        session.record_tool_start.assert_awaited_once_with("web_search", {"query": "hermes"})

    async def test_same_hook_repeated_identical_calls_both_recorded(self) -> None:
        reg, session = self._make_registry_and_session()
        payload = {
            "session_id": "sess_1",
            "tool_name": "terminal",
            "args": {"command": "pwd"},
        }
        reg.dispatch_hook("on_tool_start", payload)
        reg.dispatch_hook("on_tool_start", payload)
        await asyncio.sleep(0.02)
        self.assertEqual(session.record_tool_start.await_count, 2)

    async def test_legacy_pre_tool_call_only_records_normally(self) -> None:
        reg, session = self._make_registry_and_session()
        reg.dispatch_hook(
            "pre_tool_call",
            {"session_id": "sess_1", "tool_name": "read_file", "args": {"path": "a.py"}},
        )
        await asyncio.sleep(0.02)
        session.record_tool_start.assert_awaited_once_with("read_file", {"path": "a.py"})


if __name__ == "__main__":
    unittest.main()
