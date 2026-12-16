"""Security tests for inbound REST / attachment fetch authorization."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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
from gateway.platforms.event import MessageType  # noqa: E402
from hermes_feishu_card2.adapter import FeishuCard2Adapter  # noqa: E402
from hermes_feishu_card2.merge_forward import (  # noqa: E402
    MERGE_FORWARD_FALLBACK_TEXT,
    MERGE_FORWARD_HEADER,
)
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402


def _make_adapter(extra: dict, transport: object | None = None) -> FeishuCard2Adapter:
    cfg = PlatformConfig(
        enabled=True,
        extra={
            "app_id": "cli_authz_test",
            "app_secret": "sec_authz_test",
            **extra,
        },
    )
    adapter = FeishuCard2Adapter(
        cfg,
        get_plugin_config=lambda k, d=None: False if k == "require_mention_in_group" else d,
        transport=transport,
    )
    adapter._bot_open_id = "ou_bot_self"
    adapter.handle_message = AsyncMock()
    return adapter


def _ws_event(
    *,
    sender_open_id: str = "ou_stranger",
    message_id: str = "om_authz_1",
    msg_type: str = "text",
    content: str = '{"text":"hello"}',
    chat_type: str = "p2p",
    chat_id: str = "oc_dm_1",
    root_id: str | None = "om_thread_root",
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        event=types.SimpleNamespace(
            sender=types.SimpleNamespace(
                sender_type="user",
                sender_id=types.SimpleNamespace(open_id=sender_open_id),
            ),
            message=types.SimpleNamespace(
                message_id=message_id,
                chat_id=chat_id,
                chat_type=chat_type,
                message_type=msg_type,
                content=content,
                mentions=[],
                root_id=root_id,
                parent_id=None,
            ),
        )
    )


def _items(root: str = "om_authz_mf") -> list[dict]:
    return [
        {
            "message_id": "om_child_1",
            "upper_message_id": root,
            "create_time": "100",
            "msg_type": "text",
            "sender": {"name": "Alice"},
            "body": {"content": json.dumps({"text": "forwarded secret"})},
        },
        {
            "message_id": "om_child_2",
            "upper_message_id": root,
            "create_time": "200",
            "msg_type": "image",
            "sender": {"name": "Alice"},
            "body": {"content": json.dumps({"image_key": "img_mf"})},
        },
    ]


async def _fake_cache(_tr, *, message_id, file_key, msg_type, file_name=None):
    return f"/tmp/{file_key}", "image/jpeg"


class TestInboundFetchAuthz(unittest.IsolatedAsyncioTestCase):
    async def test_unauthorized_stranger_makes_no_rest_or_cache_calls_but_event_dispatched(self) -> None:
        tr = MagicMock()
        tr.get_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"items": _items()}))
        tr.download_resource = AsyncMock()
        adapter = _make_adapter(
            {"allowed_users": ["ou_allowed"], "group_allowed_chats": ["oc_group_allowed"]},
            transport=tr,
        )

        cases = [
            ("om_mf", "merge_forward", '{"content":"ignored"}'),
            ("om_img", "image", json.dumps({"image_key": "img_1"})),
            ("om_file", "file", json.dumps({"file_key": "f_1", "file_name": "a.pdf"})),
            (
                "om_post",
                "post",
                json.dumps(
                    {
                        "zh_cn": {
                            "title": "T",
                            "content": [
                                [{"tag": "text", "text": "hello"}],
                                [{"tag": "img", "image_key": "img_post"}],
                                [{"tag": "file", "file_key": "f_post", "file_name": "b.pdf"}],
                            ],
                        }
                    }
                ),
            ),
            (
                "om_card",
                "interactive",
                json.dumps(
                    {
                        "title": None,
                        "elements": [[{"tag": "text", "text": "Please upgrade to the latest version to view content"}]],
                    }
                ),
            ),
        ]

        for mid, msg_type, content in cases:
            with patch("hermes_feishu_card2.adapter.cache_inbound_resource", side_effect=_fake_cache) as cache_mock:
                await adapter._on_ws_message(
                    _ws_event(message_id=mid, msg_type=msg_type, content=content)
                )
            cache_mock.assert_not_awaited()
            adapter.handle_message.assert_awaited()
            evt = adapter.handle_message.await_args.args[0]
            self.assertEqual(evt.media_urls, [])
            self.assertNotIn("could not be downloaded", evt.text)
            if msg_type == "merge_forward":
                self.assertEqual(evt.text, MERGE_FORWARD_FALLBACK_TEXT)
                self.assertEqual(evt.message_type, MessageType.TEXT)

        tr.get_message.assert_not_awaited()
        tr.download_resource.assert_not_awaited()
        self.assertEqual(adapter._message_threads, {})

    async def test_fail_closed_pairing_mode_and_gateway_auth_check_override(self) -> None:
        tr = MagicMock()
        tr.get_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"items": _items()}))
        adapter = _make_adapter({"allow_all_users": False}, transport=tr)

        # No whitelist configured and no gateway authorization_check -> fail closed.
        with patch("hermes_feishu_card2.adapter.cache_inbound_resource", side_effect=_fake_cache) as cache_mock:
            await adapter._on_ws_message(
                _ws_event(message_id="om_authz_mf", msg_type="merge_forward", content="{}")
            )
        tr.get_message.assert_not_awaited()
        cache_mock.assert_not_awaited()
        evt = adapter.handle_message.await_args.args[0]
        self.assertEqual(evt.text, MERGE_FORWARD_FALLBACK_TEXT)
        self.assertEqual(evt.media_urls, [])

        # Gateway check returns True (e.g. paired user) -> full expansion + cache allowed.
        tr.get_message.return_value = FeishuApiResult(ok=True, code=0, data={"items": _items("om_authz_mf_2")})
        adapter.set_authorization_check(lambda _u, _ct, _cid, **_kw: True)
        with patch("hermes_feishu_card2.adapter.cache_inbound_resource", side_effect=_fake_cache) as cache_mock:
            await adapter._on_ws_message(
                _ws_event(message_id="om_authz_mf_2", msg_type="merge_forward", content="{}")
            )
        tr.get_message.assert_awaited_once_with("om_authz_mf_2")
        cache_mock.assert_awaited_once()
        evt = adapter.handle_message.await_args.args[0]
        self.assertTrue(evt.text.startswith(MERGE_FORWARD_HEADER))
        self.assertEqual(evt.media_urls, ["/tmp/img_mf"])

        # Gateway check returns False even with legacy whitelist in config -> strict deny.
        tr.get_message.reset_mock()
        adapter2 = _make_adapter({"allowed_users": ["ou_stranger"]}, transport=tr)
        adapter2.set_authorization_check(lambda _u, _ct, _cid, **_kw: False)
        with patch("hermes_feishu_card2.adapter.cache_inbound_resource", side_effect=_fake_cache) as cache_mock2:
            await adapter2._on_ws_message(
                _ws_event(message_id="om_authz_mf_3", msg_type="merge_forward", content="{}")
            )
        tr.get_message.assert_not_awaited()
        cache_mock2.assert_not_awaited()
        evt = adapter2.handle_message.await_args.args[0]
        self.assertEqual(evt.text, MERGE_FORWARD_FALLBACK_TEXT)
        self.assertEqual(adapter2._message_threads, {})

    async def test_group_chat_and_sender_allowlist_combinations(self) -> None:
        tr = MagicMock()
        tr.get_message = AsyncMock(return_value=FeishuApiResult(ok=True, code=0, data={"items": _items()}))
        adapter = _make_adapter(
            {
                "allowed_users": ["ou_member"],
                "group_allowed_chats": ["oc_allowed_group"],
            },
            transport=tr,
        )

        # Unauthorized group chat, even with an allowlisted sender -> no fetch/cache.
        with patch("hermes_feishu_card2.adapter.cache_inbound_resource", side_effect=_fake_cache) as cache_mock:
            await adapter._on_ws_message(
                _ws_event(
                    sender_open_id="ou_member",
                    message_id="om_grp_denied",
                    msg_type="merge_forward",
                    content="{}",
                    chat_type="group",
                    chat_id="oc_other_group",
                )
            )
        tr.get_message.assert_not_awaited()
        cache_mock.assert_not_awaited()
        self.assertEqual(adapter.handle_message.await_args.args[0].text, MERGE_FORWARD_FALLBACK_TEXT)
        self.assertEqual(adapter._message_threads, {})

        # Allowlisted group chat + allowlisted sender -> normal fetch/cache.
        tr.get_message.return_value = FeishuApiResult(ok=True, code=0, data={"items": _items("om_grp_allowed")})
        with patch("hermes_feishu_card2.adapter.cache_inbound_resource", side_effect=_fake_cache) as cache_mock:
            await adapter._on_ws_message(
                _ws_event(
                    sender_open_id="ou_member",
                    message_id="om_grp_allowed",
                    msg_type="merge_forward",
                    content="{}",
                    chat_type="group",
                    chat_id="oc_allowed_group",
                )
            )
        tr.get_message.assert_awaited_once_with("om_grp_allowed")
        cache_mock.assert_awaited_once()
        evt = adapter.handle_message.await_args.args[0]
        self.assertTrue(evt.text.startswith(MERGE_FORWARD_HEADER))
        self.assertEqual(evt.media_urls, ["/tmp/img_mf"])
        self.assertEqual(adapter._message_threads.get("om_grp_allowed"), "om_thread_root")


if __name__ == "__main__":
    unittest.main()
