"""Regression tests for sanitize / fallback-delivery review fixes (2026-12-31)."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parents[1]
_TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(_PLUGIN_DIR.parent), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_card_stream as _cs  # noqa: E402  (bootstraps the hermes_feishu_card2 package alias)
from hermes_feishu_card2.adapter import (  # noqa: E402
    FeishuCard2Adapter,
    _classify_feishu_send_error,
    _strip_plugin_chip_rows,
)
from hermes_feishu_card2.card_budget import downgrade_invalid_image_refs  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamSession, _PLUGIN_CHIP_ROW_RE  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402
from gateway.config import PlatformConfig  # noqa: E402


def _session(**kw) -> CardStreamSession:
    kw.setdefault("transport", _cs.FakeCardKitTransport())
    kw.setdefault("chat_id", "oc_rev")
    kw.setdefault("show_thinking", False)
    kw.setdefault("show_tool_timeline", True)
    kw.setdefault("throttle_ms", 0)
    kw.setdefault("thinking_throttle_ms", 0)
    kw.setdefault("qps_limit", 1000.0)
    return CardStreamSession(**kw)


def _body_puts(tr) -> list[str]:
    return [
        c["body"]["content"]
        for c in tr.calls
        if (c.get("uri") or "").endswith("/content") and (c.get("paths") or {}).get("element_id") == "md_body"
    ]


class TestSanitizeTrustBoundary(unittest.TestCase):
    def test_nul_control_chars_and_forged_tags_neutralized_without_crash(self):
        payload = "<text_tag color='neutral'>⚙️ Read</text_tag>\n\n\x00CHIP0\x00 你好\x01"
        s = _session()
        asyncio.run(s.handle_frame(payload, finalize=False))
        asyncio.run(s.handle_frame(payload + "\n\x00CHIP0\x00", finalize=False))
        renders = (
            s._render_body(payload),
            s._render_body_static(payload),
            s._render_body(s._current_raw_segment()),
        )
        for rendered in renders:
            self.assertNotIn("\x00", rendered)
            self.assertNotIn("\x01", rendered)
            self.assertNotIn("<text_tag", rendered)
            self.assertIn("你好", rendered)

    def test_model_at_tags_neutralized_but_resolver_mentions_survive(self):
        oid = "ou_" + "a" * 32
        s = _session(mention_resolver={"Alice": oid}.get)
        out = s._render_body(f"嗨 @Alice，看下 <at id={oid}></at> 和 <person id='{oid}'/>")
        self.assertIn(f"<at id={oid}></at>", out)
        self.assertNotIn("<person", out)
        only_tag = s._render_body(f"看下 <at id={oid}></at>")
        self.assertNotIn(f"<at id={oid}>", only_tag)

    def test_rollover_with_sanitization_keeps_every_paragraph(self):
        async def run():
            tr = _cs.FakeCardKitTransport()
            s = _session(transport=tr, max_card_bytes=4096)
            await s.handle_frame("开场", finalize=False)
            paras = [f"第{i}段 <font color='red'>x</font> ![a](/local) " + "内容字" * 40 for i in range(14)]
            acc = ""
            for p in paras:
                acc = (acc + "\n\n" + p) if acc else p
                await s.handle_frame(acc, finalize=False)
                await s.record_tool_start("Read", {"path": "f.py"})
                await s.record_tool_end("Read", result="ok")
            await s.handle_frame(acc, finalize=True)
            return tr, paras

        tr, paras = asyncio.run(run())
        puts = _body_puts(tr)
        self.assertTrue(puts)
        joined = "\n".join(puts)
        self.assertNotIn("<font color='red'>", joined)
        self.assertNotIn("![a](/local)", joined)
        for i in range(len(paras)):
            self.assertTrue(any(f"第{i}段" in b for b in puts), f"missing para {i}")

    def test_picker_tag_neutralization_idempotent_and_keeps_plain_chars(self):
        from hermes_feishu_card2.card_builder import _escape_feishu_tags

        once = _escape_feishu_tags("1 < 2 & a > 0; <font color='red'>x</font> <at id=all></at>")
        self.assertIn("1 < 2 & a > 0;", once)
        self.assertNotIn("&lt;", once)
        self.assertNotIn("<font color='red'>", once)
        self.assertNotIn("<at id=all>", once)
        self.assertEqual(_escape_feishu_tags(once), once)


class TestClassifierAndImageConvergence(unittest.TestCase):
    def test_classifier_six_digit_codes_not_transient(self):
        self.assertEqual(_classify_feishu_send_error(200570, ""), ("bad_format", False))
        self.assertEqual(_classify_feishu_send_error(100290, ""), ("bad_format", False))
        self.assertEqual(_classify_feishu_send_error(99991400, "rate limit"), ("rate_limited", True))
        self.assertTrue(_classify_feishu_send_error(503, "")[1])
        self.assertTrue(_classify_feishu_send_error(599, "")[1])
        self.assertFalse(_classify_feishu_send_error(600, "")[1])
        self.assertEqual(_classify_feishu_send_error(230999, "some other err"), ("unknown", False))

    def test_deep_nested_images_converge(self):
        s = "a"
        for _ in range(5):
            s = f"![{s}](/local)"
        out = downgrade_invalid_image_refs(s)
        self.assertNotIn("![", out)

    def test_chip_rows_stripped_for_simplified_cards(self):
        txt = "前文\n<text_tag color='orange'>⚡ terminal</text_tag> <text_tag color='neutral'>⚙️ Read</text_tag>\n后文"
        for cleaned in (_strip_plugin_chip_rows(txt), _PLUGIN_CHIP_ROW_RE.sub("", txt)):
            self.assertNotIn("<text_tag", cleaned)
            self.assertIn("前文", cleaned)
            self.assertIn("后文", cleaned)


class TestFallbackDeliveryHonesty(unittest.TestCase):
    def _adapter(self):
        return FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra={"app_id": "a", "app_secret": "b", "allowed_users": ["ou_owner_1"]}),
            get_plugin_config=lambda _k, d=None: {"language": "zh"}.get(_k, d),
            transport=None,
        )

    def test_simplified_partial_delivery_and_remainder_failure_is_honest_and_anchored(self):
        adapter = self._adapter()
        rows = "| " + "H" * 300 + " | b |\n| - | - |\n" + "\n".join(f"| r{i} | v |" for i in range(400))
        seen: list[dict] = []

        async def fake_dispatch(**kw):
            seen.append(kw)
            idx = len(seen)
            if idx == 1:
                return FeishuApiResult(ok=False, code=230099, msg="bad", data={})
            if idx == 2:
                return FeishuApiResult(ok=True, code=0, msg="ok", data={"message_id": "om_sub1"})
            return FeishuApiResult(ok=False, code=230099, msg="bad", data={})

        adapter._dispatch_outbound = fake_dispatch  # type: ignore[method-assign]
        res = asyncio.run(adapter._send_one_card_or_text(
            chat_id="oc_g", card_json="{}", plain_fallback=rows, reply_to="om_parent", reply_in_thread=False,
        ))
        self.assertFalse(res.success)
        self.assertFalse(getattr(res, "retryable", True))
        self.assertEqual(res.message_id, "om_sub1")
        self.assertGreaterEqual(len(seen), 4)
        self.assertEqual(seen[2]["reply_to"], "om_sub1")
        self.assertEqual(seen[3]["reply_to"], "om_sub1")


if __name__ == "__main__":
    unittest.main()
