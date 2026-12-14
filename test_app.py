import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app import (
    VideoEditorHandler,
    build_keep_ranges,
    create_srt,
    parse_multipart,
    parse_silence_ranges,
    parse_trim_range,
)


class VideoEditorTests(unittest.TestCase):
    def test_parse_multipart_extracts_video_and_trim_times(self):
        content_type = "multipart/form-data; boundary=test-boundary"
        body = (
            b'--test-boundary\r\nContent-Disposition: form-data; name="video"; '
            b'filename="sample.mp4"\r\nContent-Type: video/mp4\r\n\r\nvideo-bytes\r\n'
            b'--test-boundary\r\nContent-Disposition: form-data; name="start"\r\n\r\n'
            b"1.25\r\n"
            b'--test-boundary\r\nContent-Disposition: form-data; name="end"\r\n\r\n'
            b"4.5\r\n--test-boundary--\r\n"
        )

        fields, video = parse_multipart(
            content_type,
            body,
        )

        self.assertEqual(video, ("sample.mp4", b"video-bytes"))
        self.assertEqual(parse_trim_range(fields), (1.25, 4.5))

    def test_rejects_trim_range_with_end_before_start(self):
        with self.assertRaisesRegex(ValueError, "maior que o início"):
            parse_trim_range({"start": "5", "end": "4"})

    def test_rejects_invalid_trim_range(self):
        with self.assertRaisesRegex(ValueError, "segundos"):
            parse_trim_range({"start": "abc", "end": "4"})

    def test_video_preview_supports_byte_range_requests(self):
        handler = object.__new__(VideoEditorHandler)
        handler.headers = {"Range": "bytes=2-5"}
        handler.wfile = io.BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()

        with tempfile.TemporaryDirectory() as temporary_dir:
            video_path = Path(temporary_dir) / "preview.mp4"
            video_path.write_bytes(b"0123456789")

            handler.send_video(video_path)

        handler.send_response.assert_called_once_with(206)
        self.assertIn(
            unittest.mock.call("Content-Range", "bytes 2-5/10"),
            handler.send_header.call_args_list,
        )
        self.assertEqual(handler.wfile.getvalue(), b"2345")

    def test_long_silence_is_removed_with_natural_pause_margins(self):
        ranges = parse_silence_ranges(
            "[silencedetect] silence_start: 2.0\n"
            "[silencedetect] silence_end: 5.0 | silence_duration: 3.0\n",
            8.0,
        )

        self.assertEqual(ranges, [(2.0, 5.0)])
        self.assertEqual(build_keep_ranges(8.0, ranges), [(0.0, 2.2), (4.8, 8.0)])

    def test_silence_at_video_end_is_detected(self):
        self.assertEqual(
            parse_silence_ranges("[silencedetect] silence_start: 7.0\n", 8.0),
            [(7.0, 8.0)],
        )

    def test_subtitle_timestamps_follow_the_cut_timeline(self):
        subtitles = create_srt(
            [(2.2, 2.8, "  Oi,   tudo bem? ")],
            [(0.0, 1.0), (2.0, 3.0)],
        )

        self.assertIn("00:00:01,200 --> 00:00:01,800", subtitles)
        self.assertIn("Oi, tudo bem?", subtitles)


if __name__ == "__main__":
    unittest.main()
