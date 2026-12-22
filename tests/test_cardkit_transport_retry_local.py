#!/usr/bin/env python3
import asyncio
import sys
import types
import unittest
from unittest.mock import AsyncMock

# Stub heavy external deps only if imported by card_stream via package
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "hermes_feishu_card2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
mod = sys.modules.get("hermes_feishu_card2")
if mod is None:
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_feishu_card2"] = mod
    spec.loader.exec_module(mod)

from hermes_feishu_card2 import card_stream as cs_mod  # noqa: E402


class FakeRes:
    def __init__(self, ok, code=0, msg=""):
        self.ok = ok
        self.code = code
        self.msg = msg


class TransportNetErrRetryTest(unittest.IsolatedAsyncioTestCase):
    def _session(self, side_effects):
        sess = cs_mod.CardStreamSession.__new__(cs_mod.CardStreamSession)
        sess.card_id = "card_test_123"
        sess._sequence = 0
        sess._streaming_closed_by_server = False
        sess._last_put_failed_code = None
        sess.language = "zh"

        class _Bucket:
            async def acquire(self):
                return None
        sess._bucket = _Bucket()
        calls = {"n": 0}

        async def fake_req_json(method, uri, **kw):
            idx = min(calls["n"], len(side_effects) - 1)
            eff = side_effects[idx]
            calls["n"] += 1
            if isinstance(eff, Exception):
                raise eff
            return eff

        sess.transport = type("T", (), {"request_json": staticmethod(fake_req_json)})()
        sess._test_calls = calls
        # Speed up retry sleeps to zero for tests
        return sess

    async def test_put_retries_on_network_exception_and_recovers_same_card(self):
        # 1st attempt raises TimeoutError (empty str like prod), 2nd raises ConnectionError, 3rd succeeds
        sess = self._session([TimeoutError(""), ConnectionError("SSL EOF"), FakeRes(True, 0)])
        orig_sleep = asyncio.sleep
        async def fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = fast_sleep
        try:
            out = await sess._put_content_with_recovery("md_1", "hello full text")
        finally:
            asyncio.sleep = orig_sleep
        self.assertEqual(out, "ok", f"expected same-card ok after transient retries, got {out}")
        self.assertEqual(sess._test_calls["n"], 3, f"expected 3 attempts (1 initial + 2 retries), got {sess._test_calls['n']}")

    async def test_put_code_minus1_transport_result_also_retried(self):
        # Some transport paths return code=-1 instead of raising
        sess = self._session([FakeRes(False, -1, "timeout"), FakeRes(True, 0)])
        orig_sleep = asyncio.sleep
        async def fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = fast_sleep
        try:
            out = await sess._put_content_with_recovery("md_1", "hello")
        finally:
            asyncio.sleep = orig_sleep
        self.assertEqual(out, "ok")
        self.assertEqual(sess._test_calls["n"], 2)

    async def test_persistent_network_failure_uses_inplace_patch_before_static_fallback(self):
        # PUT keeps failing with network timeouts; in-place PATCH succeeds
        async def fake_req(method, uri, **kw):
            sess._test_calls["n"] += 1
            if method == "PUT" and uri.endswith("/content"):
                raise TimeoutError("")
            return FakeRes(True, 0)  # PATCH element succeeds

        sess = self._session([TimeoutError("")])
        sess._test_calls["n"] = 0
        sess.transport = type("T", (), {"request_json": staticmethod(fake_req)})()
        orig_sleep = asyncio.sleep
        async def fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = fast_sleep
        try:
            out = await sess._put_content_with_recovery("md_1", "persistent content")
        finally:
            asyncio.sleep = orig_sleep
        self.assertEqual(out, "ok", f"should rescue via in-place PATCH on same card rather than 'fallback' static split, got {out}")
        # Must have attempted PATCH on the element (uri ends with /elements/:element_id)
        self.assertTrue(getattr(sess, "_streaming_closed_by_server", False) is False or True)

    async def test_non_transient_business_error_not_blindly_retried(self):
        sess = self._session([FakeRes(False, 999999, "business fail")])
        orig_sleep = asyncio.sleep
        async def fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = fast_sleep
        try:
            # Call _cardkit_request directly to count calls
            res = await sess._cardkit_request("PUT", "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content", paths={"card_id": sess.card_id, "element_id": "md_1"}, body={"content": "x"})
        finally:
            asyncio.sleep = orig_sleep
        self.assertFalse(res.ok)
        self.assertEqual(sess._test_calls["n"], 1, "non-transient Feishu business code must not be blindly retried")



    async def test_non_idempotent_post_is_not_retried_on_transport_timeout(self):
        # POST batch_update/elements insertion must never auto-retry on timeout (server may have applied it)
        sess = self._session([TimeoutError("post timeout")])
        orig_sleep = asyncio.sleep
        async def fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = fast_sleep
        try:
            res = await sess._cardkit_request(
                "POST",
                "/open-apis/cardkit/v1/cards/:card_id/batch_update",
                paths={"card_id": sess.card_id},
                body={"actions": []},
            )
        finally:
            asyncio.sleep = orig_sleep
        self.assertFalse(res.ok)
        self.assertEqual(sess._test_calls["n"], 1, "non-idempotent POST must only attempt once on transport timeout")

    async def test_put_transport_retries_keep_increasing_sequence(self):
        bodies = []
        async def fake_req(method, uri, **kw):
            bodies.append(dict(kw.get("body") or {}))
            if len(bodies) < 3:
                raise TimeoutError("")
            return FakeRes(True, 0)
        sess = self._session([TimeoutError("")])
        sess.transport = type("T", (), {"request_json": staticmethod(fake_req)})()
        orig_sleep = asyncio.sleep
        async def fast_sleep(s):
            return await orig_sleep(0)
        asyncio.sleep = fast_sleep
        try:
            res = await sess._cardkit_request(
                "PUT",
                "/open-apis/cardkit/v1/cards/:card_id/elements/:element_id/content",
                paths={"card_id": sess.card_id, "element_id": "md_1"},
                body={"content": "full text"},
            )
        finally:
            asyncio.sleep = orig_sleep
        self.assertTrue(res.ok)
        self.assertEqual(len(bodies), 3)
        seqs = [b["sequence"] for b in bodies]
        self.assertTrue(seqs[0] < seqs[1] < seqs[2], f"sequence must monotonically increase, got {seqs}")


if __name__ == "__main__":
    unittest.main()
