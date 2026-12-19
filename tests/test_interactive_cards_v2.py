"""Tests for Batch 2 #1: Card 2.0 slash_confirm, vault_code, and update_prompt cards."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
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

from hermes_feishu_card2.adapter import FeishuCard2Adapter
from hermes_feishu_card2.transport import FeishuApiResult


def _make_adapter() -> tuple[FeishuCard2Adapter, MagicMock]:
    tr = MagicMock()
    tr.send_message = AsyncMock(
        return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_card_v2"})
    )
    tr.reply_message = AsyncMock(
        return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_card_v2"})
    )
    tr.patch_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={}))
    cfg = PlatformConfig(
        enabled=True,
        extra={
            "app_id": "cli_ic",
            "app_secret": "sec_ic",
            "allowed_users": ["ou_owner", "ou_other"],
            "group_allowed_chats": ["oc_grp"],
        },
    )
    adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=tr)
    adapter.remember_chat_type("oc_dm", "dm")
    adapter.remember_chat_type("oc_grp", "group")
    return adapter, tr


def _cb_event(
    *,
    clicker: str,
    chat_id: str,
    value: dict,
    form_value: dict | None = None,
    message_id: str = "om_card_v2",
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        event=types.SimpleNamespace(
            operator=types.SimpleNamespace(open_id=clicker),
            context=types.SimpleNamespace(open_chat_id=chat_id, open_message_id=message_id),
            action=types.SimpleNamespace(
                tag="button",
                name="act",
                value=value,
                form_value=form_value,
            ),
        )
    )


class TestInteractiveCardsV2(unittest.IsolatedAsyncioTestCase):
    async def test_slash_confirm_card_and_callback_resolves_and_patches(self) -> None:
        adapter, tr = _make_adapter()
        adapter._main_loop = asyncio.get_running_loop()

        res = await adapter.send_slash_confirm(
            chat_id="oc_dm",
            title="Reload MCP",
            message="Reloading MCP resets prompt cache.",
            session_key="sk_sc_1",
            confirm_id="cfm_123",
        )
        self.assertTrue(res.success)
        sent_card = json.loads(tr.send_message.await_args.args[2])
        self.assertEqual(sent_card["schema"], "2.0")
        btn_values = [col["elements"][0]["value"] for col in sent_card["body"]["elements"][1]["columns"]]
        self.assertEqual([v["choice"] for v in btn_values], ["once", "always", "cancel"])

        # Unauthorized actor rejected
        unauth_resp = adapter._action_router.handle_action_sync(
            _cb_event(clicker="ou_stranger", chat_id="oc_dm", value=btn_values[0])
        )
        self.assertIsNone(unauth_resp.card)

        # Authorized click resolves and patches result text
        with (
            patch("hermes_feishu_card2.card_actions.slash_confirm_refusal", return_value=None),
            patch("hermes_feishu_card2.card_actions.resolve_slash_confirm", new=AsyncMock(return_value="MCP reloaded.")) as res_mock,
        ):
            resp = adapter._action_router.handle_action_sync(
                _cb_event(clicker="ou_owner", chat_id="oc_dm", value=btn_values[0])
            )
            self.assertIsNotNone(resp.card)
            await asyncio.sleep(0.05)

        res_mock.assert_awaited_once_with("sk_sc_1", "cfm_123", "once")
        tr.patch_message.assert_awaited_once()
        patched_json = tr.patch_message.await_args.args[1]
        self.assertIn("MCP reloaded.", patched_json)

    async def test_vault_code_card_author_only_and_never_echoes_secret(self) -> None:
        adapter, tr = _make_adapter()
        received: list[str] = []

        def _submit(code: str) -> bool:
            received.append(code)
            return True

        res = await adapter.send_vault_code_prompt(
            chat_id="oc_grp",
            site="github.com",
            hint="Enter 6-digit SMS code",
            user_id="ou_owner",
            submit=_submit,
            timeout_s=120.0,
        )
        self.assertTrue(res.success)
        sent_card = json.loads(tr.send_message.await_args.args[2])
        form = sent_card["body"]["elements"][1]
        self.assertEqual(form["tag"], "form")
        self.assertEqual(form["elements"][0]["input_type"], "password")
        submit_val = form["elements"][1]["value"]

        # Another allowlisted group member MUST be rejected (author-only)
        other_resp = adapter._action_router.handle_action_sync(
            _cb_event(clicker="ou_other", chat_id="oc_grp", value=submit_val, form_value={"vault_code_value": "999999"})
        )
        self.assertIsNone(other_resp.card)
        self.assertEqual(received, [])

        # Blank input keeps card active without submitting
        blank_resp = adapter._action_router.handle_action_sync(
            _cb_event(clicker="ou_owner", chat_id="oc_grp", value=submit_val, form_value={"vault_code_value": "   "})
        )
        self.assertIsNone(blank_resp.card)
        self.assertEqual(received, [])

        # Valid author submission delivers secret and terminal card hides the code
        ok_resp = adapter._action_router.handle_action_sync(
            _cb_event(clicker="ou_owner", chat_id="oc_grp", value=submit_val, form_value={"vault_code_value": "654321"})
        )
        self.assertEqual(received, ["654321"])
        self.assertIsNotNone(ok_resp.card)
        terminal_blob = json.dumps(ok_resp.card.data, ensure_ascii=False)
        self.assertNotIn("654321", terminal_blob)
        self.assertIn("github.com", terminal_blob)

    async def test_update_prompt_card_writes_response_and_rejects_stale_card(self) -> None:
        adapter, tr = _make_adapter()
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            res1 = await adapter.send_update_prompt(chat_id="oc_dm", prompt="Proceed with update?", default="y")
            self.assertTrue(res1.success)
            card1 = json.loads(tr.send_message.await_args.args[2])
            yes_val_1 = card1["body"]["elements"][1]["columns"][0]["elements"][0]["value"]

            # Second prompt supersedes first prompt
            res2 = await adapter.send_update_prompt(chat_id="oc_dm", prompt="Restart gateway?", default="n")
            self.assertTrue(res2.success)
            card2 = json.loads(tr.send_message.await_args.args[2])
            yes_val_2 = card2["body"]["elements"][1]["columns"][0]["elements"][0]["value"]

            with (
                patch("hermes_feishu_card2.card_actions.update_prompt_refusal", return_value=None),
                patch("hermes_constants.get_hermes_home", return_value=home),
            ):
                # Old card cannot answer the new prompt
                stale_resp = adapter._action_router.handle_action_sync(
                    _cb_event(clicker="ou_owner", chat_id="oc_dm", value=yes_val_1)
                )
                self.assertFalse((home / ".update_response").exists())
                self.assertEqual(stale_resp.toast.type, "warning")

                # Active card writes .update_response atomically
                ok_resp = adapter._action_router.handle_action_sync(
                    _cb_event(clicker="ou_owner", chat_id="oc_dm", value=yes_val_2)
                )
                self.assertEqual((home / ".update_response").read_text(encoding="utf-8"), "y")
                self.assertEqual(ok_resp.toast.type, "success")
                self.assertIsNotNone(ok_resp.card)

    async def test_model_picker_select_static_provider_switch_and_responsive_approval(self) -> None:
        adapter, tr = _make_adapter()
        providers = [
            {"slug": "openkodo", "label": "openkodo", "models": [{"id": "m1", "label": "m1"}, {"id": "m2", "label": "m2"}]},
            {"slug": "deepseek", "label": "DeepSeek", "models": [{"id": "ds-v4", "label": "ds-v4"}]},
        ]
        res = await adapter.send_model_picker(
            chat_id="oc_dm",
            providers=providers,
            current_model="m1",
            current_provider="openkodo",
            session_key="sk_mp",
            on_model_selected=AsyncMock(),
        )
        self.assertTrue(res.success)
        sent_card = json.loads(tr.send_message.await_args.args[2])
        sel = next(el for el in sent_card["body"]["elements"] if el.get("tag") == "select_static")
        self.assertEqual(sel["initial_option"], "openkodo")

        # Simulate Feishu select_static callback carrying chosen provider in action.option
        cb = types.SimpleNamespace(
            event=types.SimpleNamespace(
                operator=types.SimpleNamespace(open_id="ou_owner"),
                context=types.SimpleNamespace(open_chat_id="oc_dm", open_message_id="om_card_v2"),
                action=types.SimpleNamespace(
                    tag="select_static",
                    name="mp_prov_sel",
                    value=sel["value"],
                    option="deepseek",
                    form_value=None,
                ),
            )
        )
        with patch("hermes_feishu_card2.card_actions.picker_refusal", return_value=None):
            resp = adapter._action_router.handle_action_sync(cb)
        self.assertIsNotNone(resp.card)
        updated_card = resp.card.data
        updated_sel = next(el for el in updated_card["body"]["elements"] if el.get("tag") == "select_static")
        self.assertEqual(updated_sel["initial_option"], "deepseek")
        self.assertIn("ds-v4", json.dumps(updated_card))

        # Verify approval card uses bisect flex_mode + fill width buttons
        from hermes_feishu_card2.card_builder import build_approval_card

        apr = build_approval_card("ls -la", "List dir", session_key="sk_apr")
        actions_row = apr["body"]["elements"][1]
        self.assertEqual(actions_row["flex_mode"], "bisect")
        for col in actions_row["columns"]:
            self.assertEqual(col["elements"][0]["width"], "fill")


if __name__ == "__main__":
    unittest.main()
