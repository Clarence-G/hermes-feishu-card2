"""Tests for Batch 2 #4: native Opus voice bubbles, native video messages, and outbound size guards."""

from __future__ import annotations

import json
import sys
import tempfile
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
from hermes_feishu_card2.media import MAX_FEISHU_FILE_BYTES, MAX_FEISHU_IMAGE_BYTES
from hermes_feishu_card2.transport import FeishuApiResult


def _make_adapter() -> tuple[FeishuCard2Adapter, MagicMock]:
    tr = MagicMock()
    tr.send_message = AsyncMock(
        return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_media_1"})
    )
    tr.reply_message = AsyncMock(
        return_value=FeishuApiResult(ok=True, code=0, data={"message_id": "om_media_1"})
    )
    cfg = PlatformConfig(enabled=True, extra={"app_id": "cli_m", "app_secret": "sec_m"})
    adapter = FeishuCard2Adapter(cfg, get_plugin_config=lambda _k, d=None: d, transport=tr)
    return adapter, tr


class TestNativeVoiceVideoAndSizeGuards(unittest.IsolatedAsyncioTestCase):
    async def test_send_voice_transcodes_mp3_to_opus_sends_audio_with_duration_and_caption(self) -> None:
        adapter, tr = _make_adapter()
        with tempfile.TemporaryDirectory() as tmpdir:
            mp3_path = Path(tmpdir) / "reply.mp3"
            mp3_path.write_bytes(b"ID3dummy-mp3")
            ogg_path = Path(tmpdir) / "voice_transcode_1.ogg"
            ogg_path.write_bytes(b"OggSdummy-opus")

            with (
                patch("hermes_feishu_card2.media.transcode_to_ogg_opus", return_value=str(ogg_path)),
                patch("hermes_feishu_card2.adapter.probe_media_duration_ms", return_value=4200),
                patch("hermes_feishu_card2.adapter.upload_file_bytes", new=AsyncMock(return_value="fk_opus_1")) as up_mock,
            ):
                res = await adapter.send_voice("oc_dm", str(mp3_path), caption="Voice transcript")

            self.assertTrue(res.success)
            up_mock.assert_awaited_once()
            self.assertEqual(up_mock.await_args.kwargs["file_type"], "opus")
            self.assertEqual(up_mock.await_args.kwargs["duration_ms"], 4200)
            self.assertEqual(up_mock.await_args.kwargs["file_name"], "reply.opus")
            # First outbound call is native audio bubble, second is caption card.
            self.assertEqual(tr.send_message.await_count, 2)
            self.assertEqual(tr.send_message.await_args_list[0].args[1], "audio")
            self.assertEqual(json.loads(tr.send_message.await_args_list[0].args[2]), {"file_key": "fk_opus_1"})
            # Transcoded temp file cleaned up in finally.
            self.assertFalse(ogg_path.exists())

    async def test_send_video_sends_native_media_with_thumbnail_and_falls_back_to_file(self) -> None:
        adapter, tr = _make_adapter()
        with tempfile.TemporaryDirectory() as tmpdir:
            mp4_path = Path(tmpdir) / "demo.mp4"
            mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")

            with (
                patch("hermes_feishu_card2.adapter.probe_media_duration_ms", return_value=8500),
                patch("hermes_feishu_card2.adapter.extract_video_thumbnail_bytes", return_value=b"\xff\xd8\xffthumb"),
                patch("hermes_feishu_card2.adapter.upload_file_bytes", new=AsyncMock(return_value="fk_vid_1")),
                patch("hermes_feishu_card2.adapter.upload_image_bytes", new=AsyncMock(return_value="img_cover_1")),
            ):
                res = await adapter.send_video("oc_dm", str(mp4_path), caption="Demo clip")

            self.assertTrue(res.success)
            self.assertEqual(tr.send_message.await_args_list[0].args[1], "media")
            self.assertEqual(
                json.loads(tr.send_message.await_args_list[0].args[2]),
                {"file_key": "fk_vid_1", "image_key": "img_cover_1"},
            )

            # If Feishu rejects native media, seamlessly falls back to file attachment.
            tr.send_message.reset_mock()
            tr.send_message.side_effect = [
                FeishuApiResult(ok=False, code=230001, msg="media rejected"),
                FeishuApiResult(ok=True, code=0, data={"message_id": "om_vid_fb"}),
            ]
            with (
                patch("hermes_feishu_card2.adapter.probe_media_duration_ms", return_value=None),
                patch("hermes_feishu_card2.adapter.extract_video_thumbnail_bytes", return_value=None),
                patch("hermes_feishu_card2.adapter.upload_file_bytes", new=AsyncMock(return_value="fk_vid_2")),
            ):
                res2 = await adapter.send_video("oc_dm", str(mp4_path))

            self.assertTrue(res2.success)
            self.assertEqual(tr.send_message.await_args_list[0].args[1], "media")
            self.assertEqual(tr.send_message.await_args_list[1].args[1], "file")

    async def test_outbound_size_guards_reject_oversized_files_before_reading_bytes(self) -> None:
        adapter, tr = _make_adapter()
        with tempfile.TemporaryDirectory() as tmpdir:
            big_img = Path(tmpdir) / "huge.png"
            big_img.write_bytes(b"tiny")
            big_doc = Path(tmpdir) / "huge.pdf"
            big_doc.write_bytes(b"tiny")

            fake_img_stat = MagicMock(st_size=MAX_FEISHU_IMAGE_BYTES + 1)
            fake_doc_stat = MagicMock(st_size=MAX_FEISHU_FILE_BYTES + 1)

            with (
                patch.object(Path, "stat", return_value=fake_img_stat),
                patch.object(Path, "is_file", return_value=True),
                patch.object(Path, "read_bytes", side_effect=AssertionError("must not read oversized image")),
            ):
                res_img = await adapter.send_image_file("oc_dm", str(big_img))
            self.assertFalse(res_img.success)
            self.assertEqual(getattr(res_img, "error_kind", None), "too_long")

            with (
                patch.object(Path, "stat", return_value=fake_doc_stat),
                patch.object(Path, "is_file", return_value=True),
                patch.object(Path, "read_bytes", side_effect=AssertionError("must not read oversized doc")),
            ):
                res_doc = await adapter.send_document("oc_dm", str(big_doc))
            self.assertFalse(res_doc.success)
            self.assertEqual(getattr(res_doc, "error_kind", None), "too_long")
            tr.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
