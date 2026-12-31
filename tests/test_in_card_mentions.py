"""In-card @mention rewriting, boundary rules, real PUT payloads and adapter->manager wiring."""
import asyncio
import json
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adapter_e2e_mock as _e2e  # noqa: E402,F401

from hermes_feishu_card2.card_builder import _clean_summary_text  # noqa: E402
from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamManager,
    CardStreamSession,
    _make_throttled_mention_resolver,
    _short_summary,
    rewrite_at_mentions,
)
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402


def _recording_transport():
    calls: list[tuple[str, str, dict]] = []

    class _T:
        async def request_json(self, method, uri, *, paths=None, queries=None, body=None, **kw):
            calls.append((method, uri, body or {}))
            if uri.endswith("/cards") and method == "POST":
                return FeishuApiResult(ok=True, code=0, data={"card_id": f"c{len(calls)}"})
            return FeishuApiResult(ok=True, code=0, data={})

        async def reply_message(self, message_id, msg_type, content, **kw):
            return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_{len(calls)}"})

        async def send_message(self, chat_id, msg_type, content, **kw):
            return FeishuApiResult(ok=True, code=0, data={"message_id": f"om_{len(calls)}"})

    return _T(), calls


class TestOutboundAtMentionRewrite(unittest.TestCase):
    def _resolver(self, name):
        return {"陈逸洋": "ou_chen", "CoCo": "ou_coco", "Dr.John": "ou_dr"}.get(name)

    def test_rewrites_known_names_and_keeps_punctuation(self):
        out = rewrite_at_mentions("@陈逸洋，这个问题看这里；@CoCo 同步一下", self._resolver)
        self.assertEqual(out, '<at id=ou_chen></at>，这个问题看这里；<at id=ou_coco></at> 同步一下')

    def test_skips_code_blocks_and_inline_code(self):
        src = "说明 `@陈逸洋` 是装饰器\n```python\n@陈逸洋\ndef f(): pass\n```\n@陈逸洋 看上面"
        out = rewrite_at_mentions(src, self._resolver)
        self.assertIn("`@陈逸洋`", out)
        self.assertIn("\n@陈逸洋\ndef f(): pass", out)
        self.assertTrue(out.endswith('<at id=ou_chen></at> 看上面'))

    def test_ignores_emails_unknown_names_and_no_resolver(self):
        self.assertEqual(rewrite_at_mentions("发邮件到 foo@陈逸洋.com", self._resolver), "发邮件到 foo@陈逸洋.com")
        self.assertEqual(rewrite_at_mentions("@陌生人 你好", self._resolver), "@陌生人 你好")
        self.assertEqual(rewrite_at_mentions("@陈逸洋 你好", None), "@陈逸洋 你好")

    def test_skips_unclosed_fence_links_and_version_suffix(self):
        r = self._resolver
        self.assertNotIn("<at", rewrite_at_mentions("```python\n@陈逸洋\ndef f(): pass", r))
        self.assertNotIn("<at", rewrite_at_mentions("[@陈逸洋](https://x.example)", r))
        self.assertEqual(rewrite_at_mentions("@CoCo2.0 发布了", r), "@CoCo2.0 发布了")
        self.assertEqual(rewrite_at_mentions("**@陈逸洋**", r), "**<at id=ou_chen></at>**")
        self.assertNotIn("<at", rewrite_at_mentions("``@陈逸洋``", r))

    def test_fence_and_boundary_edge_cases(self):
        r = self._resolver
        # 4-backtick outer fence is NOT closed by inner 3-backtick lines
        self.assertNotIn("<at", rewrite_at_mentions("````text\n```\n@陈逸洋\n```\n````", r))
        # closing fence with an info string does not close the block
        self.assertNotIn("<at", rewrite_at_mentions("```python\n```js\n@陈逸洋\n```", r))
        # single-line triple-backtick span does not swallow the next line
        self.assertIn("<at id=ou_chen></at> 下一句", rewrite_at_mentions("```@陈逸洋``` 行内\n@陈逸洋 下一句", r))
        # brackets / ASCII punctuation / dotted names
        self.assertIn("<at id=ou_chen></at>（看这里）", rewrite_at_mentions("@陈逸洋（看这里）", r))
        self.assertIn("Hello,<at id=ou_coco></at> 看", rewrite_at_mentions("Hello,@CoCo 看", r))
        self.assertIn("<at id=ou_dr></at>，你好", rewrite_at_mentions("@Dr.John，你好", r))


class TestStreamMentionPayloads(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _e2e.clear_hermes_session_env(self)

    async def test_real_stream_put_payload_contains_at_tag(self):
        tr, calls = _recording_transport()
        sess = CardStreamSession(
            transport=tr, chat_id="oc_nm", throttle_ms=0,
            mention_resolver={"陈逸洋": "ou_chen"}.get,
        )
        await sess.handle_frame("你好 @陈逸洋 看一下", finalize=False)
        await sess.handle_frame("你好 @陈逸洋 看一下这个", finalize=True)
        for _ in range(20):
            if any("elements" in uri for _m, uri, _b in calls):
                break
            await asyncio.sleep(0.05)
        self.assertTrue(calls)
        self.assertIn("<at id=ou_chen></at>", json.dumps(calls, ensure_ascii=False))

    async def test_split_and_summary_paths_keep_at_and_strip_summary(self):
        self.assertNotIn("<at", _clean_summary_text("<at id=ou_chen></at> 你好 **世界**"))
        tr, calls = _recording_transport()
        sess = CardStreamSession(
            transport=tr, chat_id="oc_nm", throttle_ms=0, max_card_bytes=2600,
            mention_resolver={"陈逸洋": "ou_chen"}.get,
        )
        long_body = "@陈逸洋 " + ("测试内容。" * 400)
        await sess.handle_frame("开始处理", finalize=False)
        await sess.handle_frame(long_body, finalize=True)
        for _ in range(30):
            if any("elements" in u or "settings" in u for _m, u, _b in calls):
                break
            await asyncio.sleep(0.05)
        element_puts = [b for _m, u, b in calls if "elements" in u]
        self.assertTrue(element_puts, f"expected element PUTs, calls={calls[:3]}")
        self.assertTrue(
            any("<at id=ou_chen></at>" in json.dumps(b, ensure_ascii=False) for b in element_puts),
            "split/near-budget PUT must still contain <at id=...>",
        )
        for _m, u, b in calls:
            if "settings" in u:
                self.assertNotIn("<at", json.dumps(b, ensure_ascii=False), "summary must not leak raw <at>")


class TestManagerMentionWiring(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _e2e.clear_hermes_session_env(self)

    def _manager(self, *, resolve_user_names: bool, snapshot_fn=None):
        tr, calls = _recording_transport()
        from hermes_feishu_card2.config import resolve_behavior_settings

        cfg = {"resolve_user_names": resolve_user_names, "throttle_ms": 0, "show_thinking": False,
               "show_tool_timeline": False, "footer_stats": False}
        settings = resolve_behavior_settings(lambda _k, d=None: cfg.get(_k, d))
        default_tables = {"oc_w1": {"陈逸洋": "ou_chen"}}

        def _snap(chat_id=None):
            if snapshot_fn is not None:
                return snapshot_fn(chat_id)
            return default_tables.get(chat_id, {}).get

        adapter = types.SimpleNamespace(
            transport=tr,
            behavior_settings=settings,
            mention_snapshot=_snap,
            get_plugin_config=lambda _k, d=None: cfg.get(_k, d),
            config_getter=lambda _k, d=None: cfg.get(_k, d),
            remember_message_thread=lambda *a, **k: None,
            lookup_thread_for_reply=lambda _r: None,
            lookup_sender_for_message=lambda _r: None,
        )
        from hermes_feishu_card2.turn_registry import TurnContextRegistry

        return CardStreamManager(adapter, TurnContextRegistry()), calls

    async def test_manager_wires_throttled_adapter_snapshot_into_sessions(self):
        mgr, calls = self._manager(resolve_user_names=True)
        await mgr.handle_stream_frame("请 @陈逸洋 看看", finalize=False, chat_id="oc_w1")
        sessions = list(mgr._sessions.values()) + list(mgr._turn_sessions.values())
        self.assertTrue(sessions, "manager should have created a session")
        self.assertIsNotNone(sessions[0].mention_resolver)
        self.assertEqual(sessions[0].mention_resolver("陈逸洋"), "ou_chen")
        await mgr.handle_stream_frame("请 @陈逸洋 看看这里", finalize=True, chat_id="oc_w1")
        for _ in range(20):
            if any("elements" in u for _m, u, _b in calls):
                break
            await asyncio.sleep(0.05)
        self.assertIn("<at id=ou_chen></at>", json.dumps(calls, ensure_ascii=False))

    async def test_manager_disables_resolver_when_resolve_user_names_false(self):
        mgr, calls = self._manager(resolve_user_names=False)
        await mgr.handle_stream_frame("请 @陈逸洋 看看", finalize=False, chat_id="oc_w1")
        sessions = list(mgr._sessions.values()) + list(mgr._turn_sessions.values())
        self.assertTrue(sessions)
        self.assertIsNone(sessions[0].mention_resolver)
        await mgr.handle_stream_frame("请 @陈逸洋 看看这里", finalize=True, chat_id="oc_w1")
        self.assertNotIn("<at id=ou_chen></at>", json.dumps(calls, ensure_ascii=False))

    async def test_manager_scopes_mentions_by_chat_and_disables_other_chats(self):
        tables = {"oc_a": {"Alice": "ou_alice", "张三": "ou_zha"}, "oc_b": {"张三": "ou_zhb"}}
        seen_chats: list[str] = []

        def _snap(chat_id=None):
            seen_chats.append(chat_id)
            return tables.get(chat_id, {}).get

        mgr, calls = self._manager(resolve_user_names=True, snapshot_fn=_snap)
        await mgr.handle_stream_frame("@Alice @张三 你好", finalize=False, chat_id="oc_a")
        await mgr.handle_stream_frame("@Alice @张三 你好", finalize=False, chat_id="oc_b")
        await mgr.handle_stream_frame("@Alice 单聊目标", finalize=False, chat_id="ou_alice")
        sess = {(s.chat_id): s for s in list(mgr._sessions.values()) + list(mgr._turn_sessions.values())}
        self.assertEqual(sess["oc_a"].mention_resolver("Alice"), "ou_alice")
        self.assertEqual(sess["oc_a"].mention_resolver("张三"), "ou_zha")
        self.assertIsNone(sess["oc_b"].mention_resolver("Alice"), "chat A member must not leak to chat B")
        self.assertEqual(sess["oc_b"].mention_resolver("张三"), "ou_zhb", "same name resolves per chat")
        self.assertIsNone(sess["ou_alice"].mention_resolver, "DM/ou_ target must not get a resolver")
        self.assertTrue(all(c in ("oc_a", "oc_b") for c in seen_chats) and seen_chats)

    def test_resolver_requires_explicit_chat_id(self):
        calls = []
        factory = lambda cid: (calls.append(cid) or {"Alice": "ou_alice"}.get)
        self.assertIsNone(_make_throttled_mention_resolver(factory))
        self.assertIsNone(_make_throttled_mention_resolver(factory, chat_id="ou_dm"))
        fn = _make_throttled_mention_resolver(factory, chat_id="oc_a")
        self.assertEqual(fn("Alice"), "ou_alice")
        self.assertEqual(calls, ["oc_a"])


class TestSummaryClipping(unittest.TestCase):
    def test_leading_long_at_tags_do_not_empty_summary(self):
        oid1, oid2 = "ou_" + "a1" * 16, "ou_" + "b2" * 16
        assert len(f"<at id={oid1}></at>") >= 47
        text = f"<at id={oid1}></at> <at id={oid2}></at> 你好，已完成两份报告的对比。"
        clipped = _short_summary(text)
        self.assertTrue(clipped.startswith("你好"))
        self.assertNotIn("<at", clipped)
        self.assertEqual(_short_summary("x" * 100), "x" * 60)


if __name__ == "__main__":
    unittest.main()
