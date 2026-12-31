"""Regression tests for PR #27 maintainer review follow-ups."""
import asyncio
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_card_stream as _cs  # noqa: E402,F401  (sets up core import paths / stubs)

from hermes_feishu_card2.card_budget import neutralize_invalid_user_tags  # noqa: E402
from hermes_feishu_card2.card_builder import build_static_card  # noqa: E402
from hermes_feishu_card2.card_stream import CardStreamSession, StreamState  # noqa: E402
from hermes_feishu_card2.transport import FeishuApiResult  # noqa: E402

VALID_OID = "ou_" + "a1b2c3d4" * 4
_LIVE_USER_TAG_RE = re.compile(r"<(?:at|person)(?=[\s>])", re.IGNORECASE)
# Exceeds _USER_TAG_ANY_RE's bounded trailing-attribute window so only the catch-all covers it.
_OVERLONG_ATTR_TAG = '<at id="x" data-pad="' + ("p" * 400) + '">hi</at>'


class TestNulFailClosedNeutralization(unittest.TestCase):
    def test_nul_with_overlong_at_tag_in_code_is_neutralized(self):
        for body in (_OVERLONG_ATTR_TAG, _OVERLONG_ATTR_TAG.replace("<at", "<person")):
            md = f"```\n{body}\n```\n\x00CHIP\x00"
            out = neutralize_invalid_user_tags(md)
            self.assertIsNone(_LIVE_USER_TAG_RE.search(out), body[:30])

    def test_nul_with_valid_mention_is_fail_closed(self):
        md = f"hi <at id={VALID_OID}></at>\n\x00"
        out = neutralize_invalid_user_tags(md)
        self.assertIsNone(_LIVE_USER_TAG_RE.search(out))

    def test_static_card_with_nul_and_overlong_person_tag(self):
        card = build_static_card(f"body `{_OVERLONG_ATTR_TAG.replace('<at', '<person')}` \x00")
        blob = json.dumps(card, ensure_ascii=False)
        self.assertIsNone(_LIVE_USER_TAG_RE.search(blob))

    def test_without_nul_valid_mention_still_preserved(self):
        md = f"hi <at id={VALID_OID}></at> and <at id=all></at> {_OVERLONG_ATTR_TAG}"
        out = neutralize_invalid_user_tags(md)
        self.assertIn(f"<at id={VALID_OID}>", out)
        self.assertNotIn("<at id=all>", out)
        self.assertNotIn('<at id="x"', out)


class TestFallbackStaticPartialDeliveryNoDuplicateResend(unittest.TestCase):
    def _session_and_transport(self, *, fail_sub_at: int):
        rows = "| " + "H" * 60 + " | b |\n| - | - |\n" + "\n".join(f"| r{i} {'x' * 40} | v |" for i in range(6))
        text = rows + "\n\n" + "\n\n".join(f"para{i} " + "w" * 100 for i in range(12))
        s = CardStreamSession(transport=object(), chat_id="oc_t")
        s.state = StreamState.FALLBACK_STATIC
        s.full_text = text
        s.max_card_bytes = 1200
        calls: list[tuple[str, str]] = []
        sub_call = 0
        interactive_rejected = False
        failed_once = False
        delivered_subs: list[str] = []

        class _T:
            async def send_message(self, chat_id, msg_type, content, receive_id_type="chat_id"):
                nonlocal sub_call, failed_once, interactive_rejected
                calls.append((msg_type, content))
                if msg_type == "text":
                    return FeishuApiResult(ok=False, code=999, msg="text send failed")
                payload = json.loads(content)
                md = payload["body"]["elements"][0]["content"]
                if "| r0 " in md and not interactive_rejected:
                    interactive_rejected = True
                    return FeishuApiResult(ok=False, code=230099, msg="interactive rejected")
                if interactive_rejected and not failed_once:
                    sub_call += 1
                    if sub_call == fail_sub_at:
                        failed_once = True
                        return FeishuApiResult(ok=False, code=230099, msg="sub failed")
                    delivered_subs.append(md)
                return FeishuApiResult(ok=True, code=0, msg="ok", data={"message_id": f"om_{sub_call}"})

        s.transport = _T()
        return s, calls, delivered_subs

    def test_partial_simplified_then_remainder_fail_does_not_resend_full_chunk(self):
        # fail_sub_at=2 -> sub 1 delivered, sub 2 fails, remainder text fails
        s, calls, delivered_subs = self._session_and_transport(fail_sub_at=2)
        ok = asyncio.run(s._flush_fallback_static())
        self.assertFalse(ok)
        self.assertEqual(len(delivered_subs), 1)
        texts = [json.loads(c)["text"] for mt, c in calls if mt == "text"]
        self.assertEqual(len(texts), 1, "only the remainder text attempt should run")
        self.assertNotIn("| r0 ", texts[0])
        self.assertNotIn(delivered_subs[0].strip(), texts[0])

    def test_zero_delivered_still_falls_back_to_full_chunk_text(self):
        # fail_sub_at=1 -> first simplified sub fails (nothing delivered) -> outer text fallback runs
        s, calls, delivered_subs = self._session_and_transport(fail_sub_at=1)
        asyncio.run(s._flush_fallback_static())
        self.assertEqual(delivered_subs, [])
        first_text_idx = next(i for i, (mt, _) in enumerate(calls) if mt == "text")
        # Only the rejected interactive card + 1 failed simplified sub (nothing delivered) precede it.
        self.assertEqual(first_text_idx, 2)
        first_text = json.loads(calls[first_text_idx][1])["text"]
        self.assertIn("| r0 ", first_text)


if __name__ == "__main__":
    unittest.main()
