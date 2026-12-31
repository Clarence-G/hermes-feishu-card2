"""Busy-ack folding when timeline/thinking panels are hidden (grey footer slot, cleared at close)."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adapter_e2e_mock as _e2e  # noqa: E402
import test_card_stream as _cs  # noqa: E402

from hermes_feishu_card2.adapter import FeishuCard2Adapter, _busy_ack_notice_text  # noqa: E402
from hermes_feishu_card2.card_builder import EL_FOOTER_NOTE  # noqa: E402
from hermes_feishu_card2.card_stream import (  # noqa: E402
    CardStreamSession,
    VIRTUAL_STATUS_MSG_PREFIX,
)
from gateway.config import PlatformConfig  # noqa: E402


REDIRECT_ACK = "↪ Redirected current run (iteration 2/150). I'll adjust using your correction."
TIP_ACK = (
    REDIRECT_ACK
    + "\n\n💡 First-time tip — I redirected the current run using your message. "
    "Send `/busy interrupt` to switch."
)


def _footer_events(calls: list[dict]) -> list[tuple[str, str]]:
    """Return (op, content) for footer_note element writes/deletes across CardKit endpoints."""
    events: list[tuple[str, str]] = []
    for c in calls:
        method = c.get("method") or ""
        uri = c.get("uri") or ""
        paths = c.get("paths") or {}
        path_el = paths.get("element_id")
        body = c.get("body") or {}
        def _loads(v):
            return json.loads(v) if isinstance(v, str) else (v or {})
        if method == "POST" and uri.endswith("/elements"):
            for el in _loads(body.get("elements")):
                if el.get("element_id") == EL_FOOTER_NOTE:
                    events.append(("write", el.get("content", "")))
        elif method in {"PATCH", "PUT"} and "/elements" in uri:
            for el in _loads(body.get("elements")) or []:
                if el.get("element_id") == EL_FOOTER_NOTE:
                    events.append(("write", el.get("content", "")))
            if path_el == EL_FOOTER_NOTE:
                if "partial_element" in body:
                    el = _loads(body["partial_element"])
                    events.append(("write", el.get("content", "")))
                elif "content" in body:
                    events.append(("write", body["content"]))
        elif method == "POST" and uri.endswith("/batch_update"):
            for act in _loads(body.get("actions")):
                params = act.get("params") or {}
                kind = act.get("action")
                if kind == "add_elements":
                    for el in params.get("elements", []):
                        if el.get("element_id") == EL_FOOTER_NOTE:
                            events.append(("write", el.get("content", "")))
                elif kind in {"partial_update_element", "update_element"}:
                    el = params.get("partial_element") or params.get("element") or params
                    if params.get("element_id") == EL_FOOTER_NOTE:
                        events.append(("write", el.get("content", "")))
                elif kind == "delete_elements" and EL_FOOTER_NOTE in (params.get("element_ids") or []):
                    events.append(("delete", ""))
        elif (method == "DELETE" and (path_el == EL_FOOTER_NOTE or EL_FOOTER_NOTE in uri)):
            events.append(("delete", ""))
    return events


class BusyAckHiddenPanelFoldTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _e2e.clear_hermes_session_env(self)

    def _adapter(self, transport=None, **overrides):
        tr = transport if transport is not None else _e2e.MockE2ETransport()
        cfg_map = {
            "throttle_ms": 0,
            "show_thinking": False,
            "show_tool_timeline": False,
            "panels_position": "bottom",
            "footer_stats": True,
        }
        cfg_map.update(overrides)
        adapter = FeishuCard2Adapter(
            PlatformConfig(enabled=True, extra={"app_id": "cli_e2e", "app_secret": "sec_e2e"}),
            get_plugin_config=lambda _k, d=None: cfg_map.get(_k, d),
            transport=tr,
        )
        adapter._acquire_platform_lock = MagicMock(return_value=True)
        adapter._release_platform_lock = MagicMock()
        adapter._bot_open_id = "ou_bot_e2e"
        adapter.handle_message = AsyncMock()
        return adapter, tr

    async def _start(self, **overrides):
        adapter, tr = self._adapter(**overrides)
        await adapter.connect()
        await adapter.send_stream_frame("先处理第一步：", finalize=False, chat_id="oc_d", reply_to="om_in1")
        from hermes_feishu_card2.card_stream import _is_active_state_session

        sess = adapter._stream_manager._find_active_session("oc_d", predicate=_is_active_state_session)
        self.assertIsNotNone(sess)
        self.assertIsNotNone(sess.card_id)
        return adapter, tr, sess

    @staticmethod
    def _im_sends(tr):
        return [c for c in tr.calls if c["method"] in {"IM_SEND", "IM_REPLY"}]

    async def test_hidden_panels_fold_into_grey_slot_without_im_send_and_clear_at_finalize(self):
        for pos in ("bottom", "off"):
            for footer_stats in (True, False):
                with self.subTest(panels_position=pos, footer_stats=footer_stats):
                    adapter, tr, _sess = await self._start(panels_position=pos, footer_stats=footer_stats)
                    try:
                        tr.calls.clear()
                        res = await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_follow", metadata=None)
                        self.assertTrue(res.success)
                        self.assertTrue((res.message_id or "").startswith(VIRTUAL_STATUS_MSG_PREFIX), res)
                        self.assertEqual(self._im_sends(tr), [], "busy-ack must not become a standalone message")
                        ev = _footer_events(tr.calls)
                        self.assertTrue(
                            any(op == "write" and "Redirected current run" in txt and "grey" in txt for op, txt in ev),
                            f"expected grey footer write with ack, got {ev} / calls={tr.calls[-5:]}",
                        )
                        tr.calls.clear()
                        await adapter.send_stream_frame("按新方向处理完毕。", finalize=True, chat_id="oc_d", reply_to="om_in1")
                        self.assertEqual(self._im_sends(tr), [])
                        ev2 = _footer_events(tr.calls)
                        # Final footer state must not retain the transient ack: either a later write
                        # replaced it (no ack text) or the element was deleted.
                        wrote_ack_after = [txt for op, txt in ev2 if op == "write" and "Redirected current run" in txt]
                        self.assertEqual(wrote_ack_after, [], f"stale ack persisted at finalize: {ev2}")
                        self.assertTrue(ev2, "expected footer cleanup/rewrite at finalize after ack existed")
                        if not footer_stats:
                            self.assertTrue(any(op == "delete" or not txt.strip() for op, txt in ev2), ev2)
                    finally:
                        await adapter.disconnect()

    async def test_idle_session_fold_opens_card_and_writes_grey_notice(self):
        tr = _cs.FakeCardKitTransport()
        sess = CardStreamSession(
            transport=tr, chat_id="oc_idle", show_thinking=False, show_tool_timeline=False,
            panels_position="bottom", footer_stats=False, throttle_ms=0, qps_limit=1000.0,
        )
        ok = await sess.fold_busy_ack_notice(REDIRECT_ACK)
        self.assertTrue(ok)
        self.assertIsNotNone(sess.card_id)
        ev = _footer_events([
            {"method": c["method"], "uri": c.get("uri") or "", "paths": c.get("paths") or {}, "body": c.get("body") or {}}
            for c in tr.calls
        ])
        self.assertTrue(
            any(op == "write" and "Redirected current run" in t and "grey" in t for op, t in ev),
            f"expected grey footer write on IDLE fold, got {ev} (calls={len(tr.calls)})",
        )

    async def test_tip_suffix_folds_but_unrelated_multiline_passes_through(self):
        self.assertEqual(_busy_ack_notice_text(REDIRECT_ACK), REDIRECT_ACK)
        self.assertIsNotNone(_busy_ack_notice_text(TIP_ACK))
        self.assertIsNone(_busy_ack_notice_text("↪ Redirected current run\n\n这是普通模型说明。"))
        self.assertIsNone(_busy_ack_notice_text("普通正文。\n\n💡 正文提到灯泡。"))
        self.assertIsNone(_busy_ack_notice_text(""))
        adapter, tr, _sess = await self._start()
        try:
            tr.calls.clear()
            res = await adapter.send("oc_d", TIP_ACK, reply_to="om_follow", metadata=None)
            self.assertTrue((res.message_id or "").startswith(VIRTUAL_STATUS_MSG_PREFIX), res)
            self.assertEqual(self._im_sends(tr), [])
            self.assertTrue(any("First-time tip" in str(c) for c in tr.calls))
            # Unrelated multi-line (must NOT be absorbed as busy-ack)
            tr.calls.clear()
            other = "普通说明第一行。\n\n第二段细节。"
            await adapter.send("oc_d", other, reply_to="om_follow", metadata={"_skip_adopt": True})
            self.assertTrue(self._im_sends(tr), "unrelated multi-line text must not be swallowed as busy-ack")
        finally:
            await adapter.disconnect()

    async def test_visible_panels_keep_existing_panel_notice_path(self):
        adapter, tr, sess = await self._start(show_tool_timeline=True)
        try:
            tr.calls.clear()
            res = await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_follow", metadata=None)
            self.assertTrue((res.message_id or "").startswith(VIRTUAL_STATUS_MSG_PREFIX))
            self.assertEqual(sess._status_notice, REDIRECT_ACK)
            self.assertEqual(self._im_sends(tr), [])
            self.assertFalse(_footer_events(tr.calls), "panel-visible path should not write grey footer notice")
        finally:
            await adapter.disconnect()

    async def test_no_active_session_falls_back_to_real_send(self):
        adapter, tr = self._adapter()
        await adapter.connect()
        try:
            res = await adapter.send("oc_none", REDIRECT_ACK, reply_to="om_q", metadata=None)
            self.assertTrue(res.success)
            self.assertFalse((res.message_id or "").startswith(VIRTUAL_STATUS_MSG_PREFIX))
            self.assertTrue(self._im_sends(tr))
        finally:
            await adapter.disconnect()

    # --- independent-review repros (M1 / S2 / S3 / S4 / S5) ---
    async def test_interrupt_clears_folded_ack_from_card_not_only_memory(self):
        # Review MUST-1
        for footer_stats in (True, False):
            with self.subTest(footer_stats=footer_stats):
                adapter, tr, sess = await self._start(footer_stats=footer_stats)
                try:
                    ack = await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_f", metadata=None)
                    self.assertTrue((ack.message_id or "").startswith(VIRTUAL_STATUS_MSG_PREFIX))
                    self.assertIn("Redirected", sess._footer_note)
                    tr.calls.clear()
                    await sess.interrupt(reason="stopped")
                    ev = _footer_events(tr.calls)
                    self.assertTrue(ev, f"expected footer cleanup on interrupt: {ev}")
                    self.assertNotIn("Redirected", sess._footer_note)
                    self.assertEqual(sess._hidden_panel_notice, "")
                    # If any writes occurred, none carry the ack; and when nothing else remains,
                    # a delete/blanking op must have cleared the grey element.
                    self.assertFalse(any(op == "write" and "Redirected" in t for op, t in ev))
                    self.assertTrue(any(op == "delete" for op, _ in ev) or any(op == "write" and "Redirected" not in t for op, t in ev))
                finally:
                    await adapter.disconnect()

    async def test_fallback_cleanup_clears_folded_ack(self):
        adapter, tr, sess = await self._start(footer_stats=False)
        try:
            await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_f", metadata=None)
            tr.calls.clear()
            async with sess._card_lock:
                await sess._best_effort_cleanup_card_before_fallback_locked()
            ev = _footer_events(tr.calls)
            self.assertTrue(any(op == "delete" for op, _ in ev) or not sess._footer_note, ev)
            self.assertNotIn("Redirected", sess._footer_note)
            self.assertEqual(sess._hidden_panel_notice, "")
        finally:
            await adapter.disconnect()

    async def test_idle_fold_create_failure_restores_idle_and_recovers(self):
        # Review S2
        from hermes_feishu_card2.card_stream import StreamState
        from hermes_feishu_card2.transport import FeishuApiResult

        class _Flaky(_cs.FakeCardKitTransport):
            fail_create = True

            async def request_json(self, method, uri, *, paths=None, queries=None, body=None, **kw):
                if self.fail_create and method == "POST" and uri.endswith("/cards"):
                    return FeishuApiResult(ok=False, code=500, msg="boom-create")
                return await super().request_json(method, uri, paths=paths, queries=queries, body=body, **kw)

        tr = _Flaky()
        sess = CardStreamSession(transport=tr, chat_id="oc_idle_f", show_thinking=False, show_tool_timeline=False,
                                 panels_position="bottom", footer_stats=False, throttle_ms=0, qps_limit=1000.0)
        self.assertFalse(await sess.fold_busy_ack_notice(REDIRECT_ACK))
        self.assertEqual(sess.state, StreamState.IDLE)
        tr.fail_create = False
        await sess.handle_frame("恢复后的正文。", finalize=False)
        self.assertIsNotNone(sess.card_id)
        self.assertEqual(sess.state, StreamState.STREAMING)

    async def test_delete_failure_at_finalize_warns_and_tries_overwrite(self):
        import logging
        adapter, tr, sess = await self._start(footer_stats=False)
        try:
            await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_f", metadata=None)
            from unittest.mock import patch as _p
            orig_del = sess._delete_element_safe
            calls = {"del": 0, "patch": 0}
            orig_patch = sess._patch_element_safe

            async def _bad_del(eid):
                if eid == EL_FOOTER_NOTE:
                    calls["del"] += 1
                    from hermes_feishu_card2.transport import FeishuApiResult as _R
                    return False
                return await orig_del(eid)

            async def _spy_patch(eid, partial):
                if eid == EL_FOOTER_NOTE:
                    calls["patch"] += 1
                return await orig_patch(eid, partial)

            with _p.object(sess, "_delete_element_safe", side_effect=_bad_del), \
                    _p.object(sess, "_patch_element_safe", side_effect=_spy_patch), \
                    self.assertLogs("hermes_feishu_card2.card_stream", level=logging.WARNING) as cm:
                await adapter.send_stream_frame("最终答复", finalize=True, chat_id="oc_d", reply_to="om_in1")
            self.assertGreaterEqual(calls["del"], 1)
            self.assertGreaterEqual(calls["patch"], 1, "expected overwrite attempt after delete failure")
            self.assertTrue(any("footer" in m.lower() for m in cm.output))
        finally:
            await adapter.disconnect()

    async def test_tip_grammar_strict_and_interim_not_folded(self):
        # Review S4 (a) grammar
        self.assertIsNone(_busy_ack_notice_text(REDIRECT_ACK + "\n\n💡No space tip"))
        self.assertIsNone(_busy_ack_notice_text(TIP_ACK + "\n\n💡 Second tip"))
        self.assertIsNone(_busy_ack_notice_text(REDIRECT_ACK + "\n\n💡 line1\nline2"))
        self.assertIsNotNone(_busy_ack_notice_text(TIP_ACK.replace("\n\n", "\r\n\r\n")), "CRLF normalization")
        # (b) interim model commentary starting with a busy-ack-looking head is NOT folded into grey slot
        adapter, tr, sess = await self._start()
        try:
            tr.calls.clear()
            interim = "⏳ Compressing context — 稍后继续说明原因。"
            res = await adapter.send("oc_d", interim, reply_to="om_f", metadata={"_interim_send": True})
            self.assertFalse(any("Compressing" in t for _, t in _footer_events(tr.calls)),
                             "interim commentary must not fold into grey footer slot")
            self.assertFalse((res.message_id or "").startswith(VIRTUAL_STATUS_MSG_PREFIX),
                             "interim send must not take the busy-ack status-fold slot")
            self.assertEqual(self._im_sends(tr), [])
        finally:
            await adapter.disconnect()

    async def test_rollover_clears_old_card_ack_and_does_not_carry_to_continuation(self):
        # Review S1: real rollover path via _perform_rollover_locked (under card lock).
        adapter, tr, sess = await self._start(footer_stats=True)
        try:
            sess.full_text = "第一段（Part 1 正文）。\n\n" + ("后续内容。" * 40)
            await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_f", metadata=None)
            old_card = sess.card_id
            self.assertIn("Redirected", sess._footer_note)
            tr.calls.clear()
            async with sess._card_lock:
                cut = sess.full_text.index("\n\n")
                ok = await sess._perform_rollover_locked(
                    sess.full_text, cut, "第一段（Part 1 正文）。", "", is_final=False, skip_head_write=True,
                )
            self.assertTrue(ok)
            self.assertNotEqual(sess.card_id, old_card)
            self.assertEqual(sess._hidden_panel_notice, "")
            # Part 1 (old card) grey slot must have been cleaned (delete/overwrite on old card)
            old_events = _footer_events([
                c for c in tr.calls if (c.get("paths") or {}).get("card_id") == old_card
                or old_card in str(c.get("paths") or {})
            ])
            self.assertTrue(any(op == "delete" for op, _ in old_events) or
                            any(op == "write" and "Redirected" not in t for op, t in old_events),
                            f"expected cleanup on part-1 card {old_card}: {tr.calls[-6:]}")
            self.assertEqual(sess._footer_note, "")
            # Gateway runtime footer on continuation card must NOT carry stale ack
            await sess.set_footer_note("gpt-x · 3s")
            self.assertNotIn("Redirected", sess._footer_note)
            self.assertNotIn("Redirected", sess._combined_footer_note())
        finally:
            await adapter.disconnect()

    async def test_virtual_status_delete_clears_hidden_fold_or_reports_false(self):
        # Review S5
        adapter, tr, sess = await self._start()
        try:
            ack = await adapter.send("oc_d", REDIRECT_ACK, reply_to="om_f", metadata=None)
            tr.calls.clear()
            deleted = await adapter.delete_message("oc_d", ack.message_id)
            ev = _footer_events(tr.calls)
            self.assertEqual(sess._hidden_panel_notice, "")
            self.assertNotIn("Redirected", sess._footer_note)
            self.assertTrue(deleted and ev, f"delete={deleted}, events={ev}")
        finally:
            await adapter.disconnect()

    async def test_blank_overwrite_keeps_element_presence_so_next_write_patches_not_reposts(self):
        # Closure review N-S1: DELETE failed -> blank PATCH succeeded (element still on card).
        # Next fold / set_footer_note must PATCH (never POST a duplicate element_id, which real
        # CardKit rejects); mock enforces duplicate-POST rejection.
        from unittest.mock import patch as _p
        from hermes_feishu_card2.transport import FeishuApiResult

        class _DupStrict(_e2e.MockE2ETransport):
            def __init__(self):
                super().__init__()
                self.present: set[str] = set()
                self.dup_posts = 0

            async def request_json(self, method, uri, *, body=None, paths=None, queries=None):
                elems = (body or {}).get("elements")
                if method == "POST" and uri.endswith("/elements") and isinstance(elems, str):
                    for el in json.loads(elems):
                        eid = el.get("element_id")
                        if eid == EL_FOOTER_NOTE:
                            if eid in self.present:
                                self.dup_posts += 1
                                return FeishuApiResult(ok=False, code=300317, msg="duplicate element_id")
                            self.present.add(eid)
                if method == "DELETE" and (paths or {}).get("element_id") == EL_FOOTER_NOTE:
                    self.present.discard(EL_FOOTER_NOTE)
                return await super().request_json(method, uri, body=body, paths=paths, queries=queries)

        tr = _DupStrict()
        adapter, _tr0 = self._adapter(transport=tr, footer_stats=False)
        await adapter.connect()
        try:
            await adapter.send_stream_frame("第一步：", finalize=False, chat_id="oc_dup", reply_to="om_in1")
            sess = adapter._stream_manager._find_active_session("oc_dup", predicate=lambda s: True)
            self.assertTrue(await adapter.send("oc_dup", REDIRECT_ACK, reply_to="om_f", metadata=None))
            self.assertIn(EL_FOOTER_NOTE, tr.present)
            orig_del = sess._delete_element_safe

            async def _fail_del(eid):
                if eid == EL_FOOTER_NOTE:
                    return False
                return await orig_del(eid)

            with _p.object(sess, "_delete_element_safe", side_effect=_fail_del):
                ack = await adapter.send("oc_dup", REDIRECT_ACK, reply_to="om_f2", metadata=None)
                self.assertTrue(await adapter.delete_message("oc_dup", ack.message_id))
            self.assertIn(EL_FOOTER_NOTE, tr.present, "blank overwrite keeps element on card")
            self.assertEqual(sess._footer_note, "")
            # Subsequent fold & gateway footer must succeed via PATCH (zero duplicate POSTs)
            self.assertTrue((await adapter.send("oc_dup", REDIRECT_ACK, reply_to="om_f3", metadata=None)).success)
            self.assertTrue(await sess.set_footer_note("gpt-x · 3s"))
            self.assertEqual(tr.dup_posts, 0, "must not re-POST an existing footer_note element")
        finally:
            await adapter.disconnect()
