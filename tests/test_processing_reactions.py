"""Opt-in processing-status reactions (Typing/CrossMark) via core lifecycle hooks."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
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

from gateway.config import PlatformConfig  # noqa: E402
from gateway.platforms.event import ProcessingOutcome  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402

REACTIONS_URI = "/open-apis/im/v1/messages/:message_id/reactions"


class ReactionMockTransport:
    """Records request_json calls; reactions POST yields a fresh reaction_id each time."""

    def __init__(self, *, fail_add: bool = False, raise_add: bool = False) -> None:
        self.calls: list[dict] = []
        self.reaction_seq = 0
        self.fail_add = fail_add
        self.raise_add = raise_add

    async def request_json(self, method: str, uri: str, *, body=None, paths=None, queries=None) -> FeishuApiResult:
        self.calls.append({"method": method, "uri": uri, "body": body, "paths": paths})
        if uri == REACTIONS_URI and method == "POST":
            if self.raise_add:
                raise RuntimeError("transport boom")
            if self.fail_add:
                return FeishuApiResult(ok=False, code=99991672, msg="denied")
            self.reaction_seq += 1
            return FeishuApiResult(ok=True, code=0, data={"reaction_id": f"reaction_test_{self.reaction_seq}"})
        return FeishuApiResult(ok=True, code=0, data={})


def _make_event(message_id: str = "om_in_react_1", chat_id: str = "oc_react") -> types.SimpleNamespace:
    return types.SimpleNamespace(
        source=types.SimpleNamespace(chat_id=chat_id, chat_type="group"),
        message_id=message_id,
    )


def _make_adapter(transport, *, reactions: bool = True) -> FeishuCard2Adapter:
    cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_react", "app_secret": "sec_react"})
    settings = {} if reactions else {"processing_reactions": False}
    return FeishuCard2Adapter(
        cfg,
        get_plugin_config=lambda k, d=None: settings.get(k, d),
        transport=transport,
    )


class TestProcessingReactions(unittest.IsolatedAsyncioTestCase):
    async def test_enabled_by_default_adds_typing_reaction(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr)  # no setting at all -> default
        self.assertTrue(adapter._reactions_enabled())
        evt = _make_event()
        await adapter.on_processing_start(evt)
        self.assertEqual(len(tr.calls), 1)
        self.assertEqual(tr.calls[0]["method"], "POST")
        self.assertIn("/reactions", tr.calls[0]["uri"])

    async def test_disabled_makes_no_rest_calls(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=False)
        self.assertFalse(adapter._reactions_enabled())
        evt = _make_event()
        await adapter.on_processing_start(evt)
        await adapter.on_processing_complete(evt, ProcessingOutcome.SUCCESS)
        self.assertEqual(tr.calls, [])
        self.assertEqual(adapter._pending_processing_reactions, {})

    async def test_enabled_start_adds_typing_reaction(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        posts = [c for c in tr.calls if c["method"] == "POST" and c["uri"] == REACTIONS_URI]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["body"], {"reaction_type": {"emoji_type": "Typing"}})
        self.assertEqual(posts[0]["paths"], {"message_id": "om_in_react_1"})
        self.assertEqual(adapter._pending_processing_reactions, {"om_in_react_1": "reaction_test_1"})

        # A second start for the same message must not stack another badge
        await adapter.on_processing_start(evt)
        self.assertEqual(len([c for c in tr.calls if c["method"] == "POST"]), 1)

    async def test_success_removes_typing_and_adds_nothing(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        await adapter.on_processing_complete(evt, ProcessingOutcome.SUCCESS)
        deletes = [c for c in tr.calls if c["method"] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]["paths"], {"message_id": "om_in_react_1", "reaction_id": "reaction_test_1"})
        posts = [c for c in tr.calls if c["method"] == "POST"]
        self.assertEqual(len(posts), 1)  # Typing only; no CrossMark on success
        self.assertNotIn("om_in_react_1", adapter._pending_processing_reactions)

    async def test_failure_swaps_typing_for_crossmark(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        await adapter.on_processing_complete(evt, ProcessingOutcome.FAILURE)
        deletes = [c for c in tr.calls if c["method"] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]["paths"]["reaction_id"], "reaction_test_1")
        posts = [c for c in tr.calls if c["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[1]["body"], {"reaction_type": {"emoji_type": "CrossMark"}})

    async def test_cancelled_removes_typing_and_adds_nothing(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        await adapter.on_processing_complete(evt, ProcessingOutcome.CANCELLED)
        self.assertEqual(len([c for c in tr.calls if c["method"] == "DELETE"]), 1)
        self.assertEqual(len([c for c in tr.calls if c["method"] == "POST"]), 1)

    async def test_cache_is_bounded(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        for i in range(257):
            await adapter.on_processing_start(_make_event(message_id=f"om_bounded_{i}"))
        cache = adapter._pending_processing_reactions
        self.assertLessEqual(len(cache), 256)
        self.assertNotIn("om_bounded_0", cache)  # oldest evicted
        self.assertIn("om_bounded_256", cache)

    async def test_transport_failure_never_raises(self) -> None:
        # Add-reaction rejected by Feishu
        tr = ReactionMockTransport(fail_add=True)
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        self.assertEqual(adapter._pending_processing_reactions, {})
        await adapter.on_processing_complete(evt, ProcessingOutcome.FAILURE)  # no cache entry; must not raise

        # Add-reaction raises inside transport
        tr2 = ReactionMockTransport(raise_add=True)
        adapter2 = _make_adapter(tr2, reactions=True)
        await adapter2.on_processing_start(evt)
        self.assertEqual(adapter2._pending_processing_reactions, {})
        await adapter2.on_processing_complete(evt, ProcessingOutcome.FAILURE)  # must not raise

    async def test_remove_reaction_failure_keeps_cache_handle(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        # Force the DELETE to fail: empty the transport so remove hits "transport is None" style path
        adapter.transport = None
        await adapter.on_processing_complete(evt, ProcessingOutcome.SUCCESS)
        self.assertIn("om_in_react_1", adapter._pending_processing_reactions)

    async def test_base_contract_signatures_present(self) -> None:
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        reaction_id = await adapter._add_reaction("oc_x", "om_y", "Typing")
        self.assertEqual(reaction_id, "reaction_test_1")
        self.assertTrue(await adapter._remove_reaction("oc_x", "om_y", "reaction_test_1"))
        self.assertFalse(await adapter._remove_reaction("oc_x", "om_y", None))

    async def test_manager_method_hook_invocation_style(self) -> None:
        """Hooks are invoked by core via getattr; ensure they exist and accept the event."""
        tr = ReactionMockTransport()
        adapter = _make_adapter(tr, reactions=True)
        evt = _make_event()
        await adapter.on_processing_start(evt)
        adapter.on_processing_complete = AsyncMock(wraps=adapter.on_processing_complete)
        await adapter.on_processing_complete(evt, ProcessingOutcome.SUCCESS)
        adapter.on_processing_complete.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
