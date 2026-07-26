import importlib.util
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_segmenter():
    spec = importlib.util.spec_from_file_location("paw_segmenter_test", ROOT / "paw_segmenter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeJieba:
    def tokenize(self, text):
        self.last_text = text
        return [("  ", 0, 2), ("hello", 2, 7), (" ", 7, 8), ("world", 8, 13)]


class SegmenterProtocolTests(unittest.TestCase):
    def setUp(self):
        self.segmenter = load_segmenter()

    def assert_leading_space_positions(self):
        self.assertEqual(
            self.segmenter.handle_request("  hello world\t2\tnext_word\n"), "7"
        )
        self.assertEqual(
            self.segmenter.handle_request("  hello world\t13\tprev_word\n"), "8"
        )
        self.assertEqual(
            self.segmenter.handle_request("  hello world\t13\tdelete_word\n"), "8,13"
        )

    def test_fallback_preserves_original_buffer_coordinates(self):
        with mock.patch.object(self.segmenter, "_jieba", None):
            self.assert_leading_space_positions()

    def test_jieba_preserves_original_buffer_coordinates(self):
        fake_jieba = FakeJieba()
        with mock.patch.object(self.segmenter, "_jieba", fake_jieba):
            self.assert_leading_space_positions()
        self.assertEqual(fake_jieba.last_text, "  hello world")

    def test_text_with_tab_keeps_existing_protocol_rejection(self):
        self.assertEqual(
            self.segmenter.handle_request("hello\tworld\t13\tprev_word\n"),
            "error: expected text\\tposition\\taction",
        )


if __name__ == "__main__":
    unittest.main()
