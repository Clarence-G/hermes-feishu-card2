#!/usr/bin/env python3
"""Feishu Card 2.0 offline payload verifier & live E2E smoke test runner.

Usage:
  # Offline Schema 2.0 & budget validation (no credentials required):
  python scripts/feishu_smoke.py --dry-run

  # Live test group smoke test:
  FEISHU_E2E_APP_ID=cli_... FEISHU_E2E_APP_SECRET=... FEISHU_E2E_CHAT_ID=oc_... \
    python scripts/feishu_smoke.py --scenario all
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def _install_dry_run_gateway_stubs() -> None:
    """Install minimal ``gateway.*`` stubs when running ``--dry-run`` outside a Hermes venv."""
    if importlib.util.find_spec("gateway") is not None:
        return

    gateway_mod = sys.modules.setdefault("gateway", types.ModuleType("gateway"))
    platforms_mod = sys.modules.setdefault("gateway.platforms", types.ModuleType("gateway.platforms"))
    setattr(gateway_mod, "platforms", platforms_mod)

    registry_mod = sys.modules.get("gateway.platform_registry")
    if registry_mod is None:
        registry_mod = types.ModuleType("gateway.platform_registry")

        @dataclasses.dataclass
        class PlatformEntry:
            name: str = ""

        setattr(registry_mod, "PlatformEntry", PlatformEntry)
        sys.modules["gateway.platform_registry"] = registry_mod
        setattr(gateway_mod, "platform_registry", registry_mod)

    shared_mod = sys.modules.get("gateway.platforms._shared")
    if shared_mod is None:
        shared_mod = types.ModuleType("gateway.platforms._shared")
        setattr(shared_mod, "apply_yaml_bridge", lambda *_a, **_kw: None)
        setattr(shared_mod, "decode_json_list_literal", lambda v: v)
        setattr(shared_mod, "extra_or_secret", lambda extra, key, _env, default="": (extra or {}).get(key, default))
        setattr(shared_mod, "seed_extra_from_env", lambda *_a, **_kw: {})
        sys.modules["gateway.platforms._shared"] = shared_mod
        setattr(platforms_mod, "_shared", shared_mod)


def _load_plugin_pkg(*, allow_gateway_stubs: bool = False) -> Any:
    if "hermes_feishu_card2" in sys.modules:
        return sys.modules["hermes_feishu_card2"]
    if allow_gateway_stubs:
        _install_dry_run_gateway_stubs()
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2",
        REPO_ROOT / "__init__.py",
        submodule_search_locations=[str(REPO_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)
    return mod


def run_dry_run() -> dict[str, Any]:
    """Validate Card JSON 2.0 schemas, budget limits, table cap, and rollover offline."""
    _load_plugin_pkg(allow_gateway_stubs=True)
    from hermes_feishu_card2.card_budget import (
        count_card_elements,
        degrade_excess_tables,
        measure_card_envelope_bytes,
        split_markdown_for_cards,
    )
    from hermes_feishu_card2.card_builder import (
        EL_STOP_BAR,
        build_approval_card,
        build_clarify_card,
        build_cron_card,
        build_fixed_window_panel_element,
        build_model_picker_card,
        build_settings_payload,
        build_slash_confirm_card,
        build_streaming_card,
        build_thinking_panel_element,
        build_update_prompt_card,
        build_vault_code_card,
    )

    streaming = build_streaming_card(body_text="Hello **Feishu Card 2.0**", show_stop_button=True, chat_id="oc_smoke")
    thinking = build_thinking_panel_element(thinking_text="Step 1 -> Step 2", tools_text="- ✅ `read_file`")
    fixed_panel = build_fixed_window_panel_element(
        thinking_preview="Checking schema 2.0",
        tool_lines=["✅ `read_file` · `README.md`"],
        thinking_lines=2,
    )

    six_tables = "\n\n".join(
        f"#### Table {i}\n| Key | Val |\n| --- | --- |\n| k{i} | v{i} |" for i in range(1, 7)
    )
    degraded_md = degrade_excess_tables(six_tables, max_tables=5)

    long_code = "Intro paragraph.\n\n```python\n" + "\n".join(f"x_{i} = {i}" for i in range(2500)) + "\n```\n\nDone."
    rollover_chunks = split_markdown_for_cards(long_code)

    approval = build_approval_card("rm -rf /tmp/test", "Demo approval", session_key="smoke", request_id="req_smoke")
    clarify_form = build_clarify_card("clr_smoke", "Select environments:", ["dev", "staging", "prod"], multi_select=True)
    model_picker = build_model_picker_card(
        picker_id="mp_smoke",
        providers=[
            {"slug": "openai", "label": "OpenAI", "models": [{"id": "gpt-5", "label": "GPT-5"}]},
            {"slug": "anthropic", "label": "Anthropic", "models": [{"id": "claude-4", "label": "Claude 4"}]},
        ],
        current_model="gpt-5",
        current_provider="openai",
    )
    slash_confirm = build_slash_confirm_card(
        confirm_id="cfm_smoke",
        session_key="smoke",
        chat_id="oc_smoke",
        title="Reload MCP",
        message="Confirm reloading MCP servers?",
    )
    vault_code = build_vault_code_card(prompt_id="vc_smoke", site="github.com", hint="Enter 6-digit OTP")
    update_prompt = build_update_prompt_card(prompt_id="upd_smoke", prompt_text="Apply Hermes update?", default="y")
    cron = build_cron_card("Smoke Cron Report", degraded_md, status="success")
    settings_json = build_settings_payload(streaming_mode=False, summary="Smoke summary")

    for name, card in (
        ("streaming", streaming),
        ("approval", approval),
        ("clarify_form", clarify_form),
        ("model_picker", model_picker),
        ("slash_confirm", slash_confirm),
        ("vault_code", vault_code),
        ("update_prompt", update_prompt),
        ("cron", cron),
    ):
        assert card.get("schema") == "2.0", f"{name} missing schema 2.0"
        assert "wide_screen_mode" not in card.get("config", {}), f"{name} must not have wide_screen_mode"
        assert card["config"].get("width_mode") == "fill", f"{name} missing width_mode=fill"
        assert count_card_elements(card) <= 180
        assert measure_card_envelope_bytes(card) <= 28 * 1024

    summary = {
        "dry_run": True,
        "streaming_elements": [e["element_id"] for e in streaming["body"]["elements"]],
        "streaming_has_stop_bar": any(e.get("element_id") == EL_STOP_BAR for e in streaming["body"]["elements"]),
        "thinking_panel_tag": thinking["tag"],
        "fixed_window_panel_tag": fixed_panel["tag"],
        "table_degradation_code_blocks": degraded_md.count("```text"),
        "rollover_chunk_count": len(rollover_chunks),
        "approval_buttons": len(approval["body"]["elements"][1]["columns"]),
        "approval_flex_mode": approval["body"]["elements"][1].get("flex_mode"),
        "clarify_form_top_tags": [e["tag"] for e in clarify_form["body"]["elements"]],
        "model_picker_has_select_static": any(e.get("tag") == "select_static" for e in model_picker["body"]["elements"]),
        "slash_confirm_buttons": len(slash_confirm["body"]["elements"][1]["columns"]),
        "vault_code_has_password_input": vault_code["body"]["elements"][1]["elements"][0].get("input_type") == "password",
        "update_prompt_buttons": len(update_prompt["body"]["elements"][1]["columns"]),
        "cron_header_template": cron["header"]["template"],
        "close_settings_has_summary": bool(json.loads(settings_json)["config"]["summary"]["content"]),
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary


async def run_live_scenarios(scenario: str) -> None:
    """Execute live scenarios against Feishu Open Platform using FEISHU_E2E_* env vars."""
    app_id = os.environ.get("FEISHU_E2E_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_E2E_APP_SECRET", "").strip()
    chat_id = os.environ.get("FEISHU_E2E_CHAT_ID", "").strip()
    domain = os.environ.get("FEISHU_E2E_DOMAIN", "feishu").strip()

    if not (app_id and app_secret and chat_id):
        raise SystemExit(
            "Missing live credentials: set FEISHU_E2E_APP_ID, FEISHU_E2E_APP_SECRET, and FEISHU_E2E_CHAT_ID "
            "(or pass --dry-run for offline validation)."
        )

    _load_plugin_pkg()
    from hermes_feishu_card2.card_builder import build_approval_card
    from hermes_feishu_card2.card_stream import CardStreamSession
    from hermes_feishu_card2.standalone import standalone_send
    from hermes_feishu_card2.transport import FeishuTransport

    transport = FeishuTransport(app_id, app_secret, domain)
    try:
        transport.ensure_client()
        bot = await transport.probe_bot_info_raw()
        if not bot:
            raise RuntimeError(
                "Bot identity probe failed (probe_bot_info_raw returned None); check credentials, domain, and network."
            )
        print(f"Bot probed: {bot}")

        scenarios = ["stream", "thinking", "tables", "rollover", "interactive", "cron"] if scenario == "all" else [scenario]

        if "stream" in scenarios:
            sess = CardStreamSession(transport=transport, chat_id=chat_id, throttle_ms=150)
            if not await sess.handle_frame("", finalize=False):
                raise RuntimeError("Scenario stream failed: initial handle_frame returned False")
            for chunk in ("Checking Feishu CardKit v1 ", "Checking Feishu CardKit v1 typewriter stream... ", "Checking Feishu CardKit v1 typewriter stream... Done!"):
                if not await sess.handle_frame(chunk, finalize=False):
                    raise RuntimeError("Scenario stream failed: intermediate handle_frame returned False")
                await asyncio.sleep(0.25)
            if not await sess.handle_frame("Checking Feishu CardKit v1 typewriter stream... Done!", finalize=True):
                raise RuntimeError("Scenario stream failed: finalize handle_frame returned False")
            print("Scenario stream: OK")

        if "thinking" in scenarios:
            sess = CardStreamSession(transport=transport, chat_id=chat_id, throttle_ms=150, thinking_throttle_ms=200)
            if not await sess.handle_frame("", finalize=False):
                raise RuntimeError("Scenario thinking failed: initial handle_frame returned False")
            await sess.append_thinking_delta("1. Inspecting CardKit v1 element insertion...\n")
            await sess.record_tool_start("read_file", {"path": "docs/card-protocol-spec.md"})
            await asyncio.sleep(0.3)
            await sess.record_tool_end("read_file")
            if not await sess.handle_frame("Thinking panel + tool timeline test passed.", finalize=True):
                raise RuntimeError("Scenario thinking failed: finalize handle_frame returned False")
            print("Scenario thinking: OK")

        if "tables" in scenarios:
            six_tables = "\n\n".join(
                f"#### Table {i}\n| Item | Status |\n| --- | --- |\n| Row {i} | OK |" for i in range(1, 7)
            )
            res = await standalone_send({}, chat_id, six_tables, transport=transport, title="6-Table Degradation Check", status="success")
            if not isinstance(res, dict) or res.get("error") or not res.get("message_id"):
                raise RuntimeError(f"Scenario tables failed: {res}")
            print("Scenario tables: OK")

        if "rollover" in scenarios:
            sess = CardStreamSession(transport=transport, chat_id=chat_id, throttle_ms=150, max_card_bytes=4096)
            if not await sess.handle_frame("", finalize=False):
                raise RuntimeError("Scenario rollover failed: initial handle_frame returned False")
            long_text = "\n\n".join(f"Section {i}: " + ("abcdefg " * 40) for i in range(25))
            if not await sess.handle_frame(long_text, finalize=True):
                raise RuntimeError("Scenario rollover failed: finalize handle_frame returned False")
            print("Scenario rollover: OK")

        if "interactive" in scenarios:
            card = build_approval_card("echo 'smoke ok'", "Smoke approval button check", session_key="smoke", request_id="req_smoke")
            res = await transport.send_message(chat_id, "interactive", json.dumps(card, ensure_ascii=False))
            if not getattr(res, "ok", False):
                raise RuntimeError(
                    f"Scenario interactive failed: code={getattr(res, 'code', None)} msg={getattr(res, 'msg', '')}"
                )
            print(f"Scenario interactive send ok={res.ok} msg_id={res.data.get('message_id')}")

        if "cron" in scenarios:
            res = await standalone_send({}, chat_id, "## Cron Smoke Report\n\nAll checks nominal.", transport=transport, title="Cron Smoke", status="success")
            if not isinstance(res, dict) or res.get("error") or not res.get("message_id"):
                raise RuntimeError(f"Scenario cron failed: {res}")
            print(f"Scenario cron: {res}")
    finally:
        await transport.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Feishu Card 2.0 smoke test & offline validator")
    parser.add_argument(
        "--scenario",
        choices=("all", "stream", "thinking", "tables", "rollover", "interactive", "cron"),
        default="all",
        help="Live E2E scenario to run when FEISHU_E2E_* env vars are set",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate Card JSON 2.0 templates & budget logic offline without credentials",
    )
    args = parser.parse_args()
    if args.dry_run:
        run_dry_run()
        return 0
    try:
        asyncio.run(run_live_scenarios(args.scenario))
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
