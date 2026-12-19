"""Regression tests for Batch 1 fixes: YAML bridge, build_source, thread/quote routing,
outbound thread caching, PR #5/#6 hardening, model picker >6 providers, CJK table alignment,
on_tool_start / post_tool_call status handling, and PlatformEntry / SendResult contracts.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if "hermes_feishu_card2" not in sys.modules:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2",
        REPO_ROOT / "__init__.py",
        submodule_search_locations=[str(REPO_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from gateway.config import PlatformConfig

from hermes_feishu_card2 import _parse_target_ref, _validate_target_ref
from hermes_feishu_card2.adapter import FeishuCard2Adapter, _classify_feishu_send_error
from hermes_feishu_card2.card_budget import _display_width, degrade_excess_tables
from hermes_feishu_card2.card_builder import build_model_picker_card
from hermes_feishu_card2.card_stream import CardStreamSession
from hermes_feishu_card2.config import apply_yaml_config
from hermes_feishu_card2.transport import FeishuApiResult
from hermes_feishu_card2.turn_registry import TurnContextRegistry


def _make_adapter(extra: dict | None = None, transport: object | None = None) -> FeishuCard2Adapter:
    cfg = PlatformConfig(
        enabled=True,
        extra=extra
        or {
            "app_id": "cli_batch1",
            "app_secret": "sec_batch1",
            "allowed_users": ["ou_owner"],
            "group_allowed_chats": ["oc_grp_1"],
        },
    )
    adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=transport)
    adapter._bot_open_id = "ou_bot_1"
    adapter._bot_name = "HermesBot"
    adapter.handle_message = AsyncMock()
    return adapter


class TestYamlConfigBridgeTwoArgs(unittest.TestCase):
    def test_apply_yaml_config_accepts_two_args_and_uses_platform_section(self) -> None:
        full_yaml = {"gateway": {"platforms": {"feishu_card2": {"app_id": "cli_from_root"}}}}
        platform_block = {
            "app_id": "cli_effective",
            "app_secret": "sec_effective",
            "domain": "lark",
            "allowed_users": ["ou_1", "ou_2"],
        }
        with patch("hermes_feishu_card2.config.apply_yaml_bridge", return_value={"app_id": "cli_effective"}) as bridge:
            res = apply_yaml_config(full_yaml, platform_block)
        bridge.assert_called_once()
        self.assertIs(bridge.call_args.args[0], platform_block)
        self.assertEqual(res, {"app_id": "cli_effective"})

    def test_apply_yaml_config_single_arg_backcompat(self) -> None:
        platform_block = {"app_id": "cli_single"}
        with patch("hermes_feishu_card2.config.apply_yaml_bridge", return_value={"app_id": "cli_single"}) as bridge:
            res = apply_yaml_config(platform_block)
        bridge.assert_called_once()
        self.assertIs(bridge.call_args.args[0], platform_block)
        self.assertEqual(res, {"app_id": "cli_single"})


class TestThreadRoutingAndQuoteContext(unittest.IsolatedAsyncioTestCase):
    async def test_plain_dm_quote_does_not_split_thread_and_injects_quoted_text(self) -> None:
        tr = MagicMock()
        tr.get_message = AsyncMock(
            return_value=FeishuApiResult(
                ok=True,
                code=0,
                data={
                    "items": [
                        {
                            "message_id": "om_parent_1",
                            "msg_type": "text",
                            "sender": {"id": "ou_bot_1", "sender_type": "app"},
                            "body": {"content": json.dumps({"text": "Previous assistant answer"})},
                        }
                    ]
                },
            )
        )
        adapter = _make_adapter(transport=tr)

        inbound = types.SimpleNamespace(
            event=types.SimpleNamespace(
                sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="ou_owner")),
                message=types.SimpleNamespace(
                    message_id="om_in_quote_1",
                    chat_id="oc_dm_1",
                    chat_type="p2p",
                    message_type="text",
                    content=json.dumps({"text": "Can you explain this part?"}),
                    mentions=[],
                    root_id="om_parent_1",
                    parent_id="om_parent_1",
                    thread_id=None,
                ),
            )
        )
        await adapter._on_ws_message(inbound)

        tr.get_message.assert_awaited_once_with("om_parent_1")
        evt = adapter.handle_message.await_args.args[0]
        self.assertIsNone(evt.source.thread_id)
        self.assertEqual(evt.user_id, "ou_owner")
        self.assertEqual(evt.reply_to_message_id, "om_parent_1")
        self.assertEqual(evt.reply_to_text, "Previous assistant answer")
        self.assertEqual(evt.reply_to_author_id, "ou_bot_1")
        self.assertTrue(evt.reply_to_is_own_message)
        # Built via BasePlatformAdapter.build_source -> carries weakref to transport adapter.
        self.assertIsNotNone(getattr(evt.source, "_transport_adapter_ref", None))

    async def test_true_group_topic_keeps_thread_id_and_quotes_parent_card(self) -> None:
        card_payload = {
            "schema": "2.0",
            "header": {"title": {"tag": "plain_text", "content": "Deploy Report"}},
            "body": {"elements": [{"tag": "markdown", "content": "Service v2 deployed cleanly."}]},
        }
        tr = MagicMock()
        tr.get_message = AsyncMock(
            return_value=FeishuApiResult(
                ok=True,
                code=0,
                data={
                    "items": [
                        {
                            "message_id": "om_parent_card",
                            "msg_type": "interactive",
                            "sender": {"id": "ou_alice", "sender_type": "user"},
                            "body": {"content": json.dumps(card_payload)},
                        }
                    ]
                },
            )
        )
        adapter = _make_adapter(transport=tr)

        inbound = types.SimpleNamespace(
            event=types.SimpleNamespace(
                sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="ou_owner")),
                message=types.SimpleNamespace(
                    message_id="om_in_topic_1",
                    chat_id="oc_grp_1",
                    chat_type="group",
                    message_type="text",
                    content=json.dumps({"text": "@_user_1 check logs"}),
                    mentions=[types.SimpleNamespace(key="@_user_1", name="HermesBot", id=types.SimpleNamespace(open_id="ou_bot_1"))],
                    root_id="om_topic_root",
                    parent_id="om_parent_card",
                    thread_id="omt_real_topic",
                ),
            )
        )
        await adapter._on_ws_message(inbound)

        evt = adapter.handle_message.await_args.args[0]
        self.assertEqual(evt.source.thread_id, "om_topic_root")
        self.assertEqual(evt.reply_to_message_id, "om_parent_card")
        self.assertIn("Service v2 deployed cleanly.", evt.reply_to_text or "")
        self.assertFalse(evt.reply_to_is_own_message)

    async def test_unauthorized_quote_never_calls_get_message(self) -> None:
        tr = MagicMock()
        tr.get_message = AsyncMock()
        adapter = _make_adapter(transport=tr)

        inbound = types.SimpleNamespace(
            event=types.SimpleNamespace(
                sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="ou_stranger")),
                message=types.SimpleNamespace(
                    message_id="om_unauth_quote",
                    chat_id="oc_dm_1",
                    chat_type="p2p",
                    message_type="text",
                    content=json.dumps({"text": "tell me what this says"}),
                    mentions=[],
                    root_id="om_secret_msg",
                    parent_id="om_secret_msg",
                    thread_id=None,
                ),
            )
        )
        await adapter._on_ws_message(inbound)

        tr.get_message.assert_not_awaited()
        evt = adapter.handle_message.await_args.args[0]
        self.assertEqual(evt.reply_to_message_id, "om_secret_msg")
        self.assertIsNone(evt.reply_to_text)


class TestOutboundThreadCacheAndCustomCallback(unittest.IsolatedAsyncioTestCase):
    async def test_outbound_card_caches_thread_for_custom_card_callback(self) -> None:
        tr = MagicMock()
        tr.reply_message = AsyncMock(
            return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_bot_card_99"})
        )
        adapter = _make_adapter(transport=tr)

        res = await adapter.send("oc_grp_1", "Action card", metadata={"thread_id": "om_root_77"})
        self.assertTrue(res.success)
        self.assertEqual(adapter.lookup_thread_for_reply("om_bot_card_99"), "om_root_77")

        # Simulate clicking a custom button on that outbound card (without running loop -> _last_custom_event)
        cb_data = types.SimpleNamespace(
            event=types.SimpleNamespace(
                operator=types.SimpleNamespace(open_id="ou_owner"),
                context=types.SimpleNamespace(open_chat_id="oc_grp_1", open_message_id="om_bot_card_99"),
                action=types.SimpleNamespace(tag="button", name="btn_go", value={"step": "confirm"}, form_value=None),
            )
        )
        adapter._action_router.handle_action_sync(cb_data)
        custom_evt = adapter._last_custom_event
        self.assertEqual(custom_evt.source.thread_id, "om_root_77")
        self.assertEqual(custom_evt.user_id, "ou_owner")
        self.assertIsNotNone(getattr(custom_evt.source, "_transport_adapter_ref", None))


class TestPr6FlaggedFooterAfterFinalize(unittest.IsolatedAsyncioTestCase):
    async def test_flagged_runtime_footer_attaches_to_just_finalized_stream_card(self) -> None:
        requests: list[tuple[str, str, dict]] = []

        async def _req(method, uri, *, body=None, paths=None, queries=None):
            requests.append((method, uri, dict(body or {})))
            if uri.endswith("/cards"):
                return FeishuApiResult(ok=True, code=0, data={"card_id": "card_fin_1"})
            return FeishuApiResult(ok=True, code=0, data={})

        tr = MagicMock()
        tr.request_json = AsyncMock(side_effect=_req)
        tr.send_message = AsyncMock(
            return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_stream_fin_1"})
        )
        tr.reply_message = AsyncMock(
            return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_stream_fin_1"})
        )
        adapter = _make_adapter(transport=tr)

        self.assertTrue(await adapter.send_stream_frame("Hello world", finalize=False, chat_id="oc_dm_1"))
        self.assertTrue(await adapter.send_stream_frame("Hello world", finalize=True, chat_id="oc_dm_1"))

        # Stream is now CLOSED and removed from _sessions; core sends flagged trailing footer.
        send_count_before = tr.send_message.await_count
        res = await adapter.send(
            "oc_dm_1",
            "gpt-5 · 12% · 3s",
            metadata={"_runtime_footer": True},
        )
        self.assertTrue(res.success)
        # Must NOT send a second standalone card; must attach to the finalized card via CardKit.
        self.assertEqual(tr.send_message.await_count, send_count_before)
        footer_posts = [b for m, u, b in requests if m == "POST" and u.endswith("/elements") and "footer_note" in str(b)]
        self.assertTrue(footer_posts)


class TestP1UiHooksAndContracts(unittest.TestCase):
    def test_model_picker_uses_select_static_for_many_providers_and_two_col_grid(self) -> None:
        providers = [
            {
                "slug": f"prov_{i}",
                "label": f"Provider {i}",
                "models": [{"id": f"m_{i}_{j}", "label": f"Model {i}-{j}"} for j in range(6)],
            }
            for i in range(12)
        ]
        card = build_model_picker_card(
            picker_id="mp_many",
            providers=providers,
            current_model="m_0_0",
            current_provider="prov_0",
            selected_provider="prov_9",
        )
        selects = [el for el in card["body"]["elements"] if el.get("tag") == "select_static"]
        self.assertEqual(len(selects), 1)
        sel = selects[0]
        self.assertEqual(sel["width"], "fill")
        self.assertEqual(sel["initial_option"], "prov_9")
        option_vals = [opt["value"] for opt in sel["options"]]
        self.assertEqual(len(option_vals), 12)
        self.assertIn("prov_11", option_vals)

        grid_rows = [
            el
            for el in card["body"]["elements"]
            if el.get("tag") == "column_set" and str(el.get("element_id", "")).startswith("mp_row_")
        ]
        self.assertEqual(len(grid_rows), 3)  # 6 models -> 3 rows of 2
        for row in grid_rows:
            self.assertEqual(row["flex_mode"], "stretch")
            self.assertEqual(len(row["columns"]), 2)
            for col in row["columns"]:
                self.assertEqual(col["elements"][0]["width"], "fill")

    def test_cjk_excess_table_alignment_uses_display_width(self) -> None:
        tables = "\n\n".join(
            f"| 名称 | 状态 |\n| --- | --- |\n| 服务{i} | OK |"
            for i in range(6)
        )
        out = degrade_excess_tables(tables, max_tables=5)
        self.assertIn("```text", out)
        code_block = out.split("```text\n", 1)[1].split("\n```", 1)[0].splitlines()
        # Header and data row pipes must line up in display columns.
        header_pipe_col = _display_width(code_block[0].split("|")[0])
        row_pipe_col = _display_width(code_block[2].split("|")[0])
        self.assertEqual(header_pipe_col, row_pipe_col)

    def test_on_tool_start_and_post_tool_call_status_error(self) -> None:
        async def _run() -> None:
            reg = TurnContextRegistry()
            tr = MagicMock()
            tr.request_json = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"card_id": "c_t1"}))
            tr.send_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_t1"}))
            loop = asyncio.get_running_loop()
            sess = CardStreamSession(
                transport=tr,
                chat_id="oc_t1",
                throttle_ms=0,
                thinking_throttle_ms=0,
                loop=loop,
            )
            reg.register_stream(sess, chat_id="oc_t1", turn_id="turn_xyz")

            with patch("hermes_feishu_card2.turn_registry.get_session_env", return_value="feishu_card2"):
                reg.dispatch_hook("on_tool_start", {"tool_name": "terminal", "args": {"command": "false"}, "turn_id": "turn_xyz"})
                await asyncio.sleep(0.05)
                reg.dispatch_hook("post_tool_call", {"tool_name": "terminal", "status": "error", "error_message": "exit 1", "turn_id": "turn_xyz"})
                await asyncio.sleep(0.05)

            self.assertEqual(len(sess._tool_entries), 1)
            self.assertEqual(sess._tool_entries[0]["status"], "error")

        asyncio.run(_run())

    def test_target_ref_parsing_and_send_error_classification(self) -> None:
        self.assertEqual(_parse_target_ref("oc_chat123"), ("oc_chat123", None))
        self.assertEqual(_parse_target_ref("oc_chat123:om_root456"), ("oc_chat123", "om_root456"))
        self.assertIsNone(_parse_target_ref("invalid_target"))
        self.assertIs(_validate_target_ref("ou_user123"), True)
        self.assertIsInstance(_validate_target_ref("bad"), str)

        self.assertEqual(_classify_feishu_send_error(99991400, "rate limit"), ("rate_limited", True))
        self.assertEqual(_classify_feishu_send_error(230002, "forbidden"), ("forbidden", False))
        self.assertEqual(_classify_feishu_send_error(200860, "body too large"), ("too_long", False))
        self.assertEqual(_classify_feishu_send_error(exc=TimeoutError("timed out")), ("transient", True))


if __name__ == "__main__":
    unittest.main()
