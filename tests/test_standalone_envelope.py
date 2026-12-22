"""Contract tests: standalone_send success envelope must satisfy core gateway/outbound/send.py."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
if "hermes_feishu_card2" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2.standalone import standalone_send  # noqa: E402


class _Res:
    def __init__(self, ok=True, code=0, data=None, msg=""):
        self.ok = ok
        self.code = code
        self.data = data or {}
        self.msg = msg


class _FakeTransport:
    def __init__(self, msg_ids=None):
        self._ids = list(msg_ids or ["om_single_1"])
        self.calls = []
        self.aclose = AsyncMock()

    async def reply_message(self, anchor, msg_type, content, **kw):
        self.calls.append(("reply", anchor, kw))
        mid = self._ids.pop(0) if self._ids else "om_extra"
        return _Res(True, 0, {"message_id": mid})

    async def send_message(self, chat_id, msg_type, content, **kw):
        self.calls.append(("send", chat_id, kw))
        mid = self._ids.pop(0) if self._ids else "om_extra"
        return _Res(True, 0, {"message_id": mid})


class StandaloneSuccessEnvelopeTest(unittest.IsolatedAsyncioTestCase):
    def _core_accepts(self, result):
        # Exact condition from gateway/outbound/send.py:
        # isinstance(result, dict) and (result.get("success") or result.get("error"))
        return isinstance(result, dict) and bool(result.get("success") or result.get("error"))

    async def test_single_text_success_satisfies_core_envelope_and_thread_anchor(self):
        tr = _FakeTransport(["om_thread_msg_1"])
        pconfig = SimpleNamespace(extra={})
        out = await standalone_send(
            pconfig,
            "oc_test_chat",
            "定时提额通知正文",
            thread_id="om_root_anchor_1",
            transport=tr,
            language="zh",
            get_plugin_config=lambda k, d=None: d,
        )
        self.assertTrue(self._core_accepts(out), f"core send.py would reject envelope: {out}")
        self.assertIs(out.get("success"), True)
        self.assertEqual(out.get("message_id"), "om_thread_msg_1")
        # Thread root anchor must be delivered via reply in thread
        self.assertTrue(tr.calls, "expected transport send/reply call")
        self.assertEqual(tr.calls[0][0], "reply")
        self.assertEqual(tr.calls[0][1], "om_root_anchor_1")
        self.assertTrue(tr.calls[0][2].get("reply_in_thread"))

    async def test_plain_chat_success_satisfies_core_envelope(self):
        tr = _FakeTransport(["om_dm_msg_1"])
        out = await standalone_send(
            SimpleNamespace(extra={}),
            "oc_dm_chat",
            "纯文本测试",
            transport=tr,
            language="zh",
            get_plugin_config=lambda k, d=None: d,
        )
        self.assertTrue(self._core_accepts(out), f"core send.py would reject envelope: {out}")
        self.assertIs(out.get("success"), True)


if __name__ == "__main__":
    unittest.main()
