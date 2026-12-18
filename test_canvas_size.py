#!/usr/bin/env python3
## @file test_canvas_size.py
## @brief Tests for reading the canvas size in the Morse tools and the heatmap.
##
## @details `pixelmorsesender.py`, `pixelmorsereceiver.py` and
## `pixelheatmap.py` each ask the server's `/api/config` for the canvas size
## at start. These tests replace the server with fixed answers.
"""Tests for the canvas size lookup of the Morse tools and the heatmap."""

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import pixelheatmap
import pixelmorsereceiver
import pixelmorsesender

## The three tools that read the canvas size the same way.
TOOLS = (pixelheatmap, pixelmorsereceiver, pixelmorsesender)


class CanvasSizeTests(unittest.TestCase):
    """Tests for find_canvas_size() in each tool."""

    def tearDown(self) -> None:
        """Put the default canvas size back in every tool."""
        for tool in TOOLS:
            tool.use_canvas_size(2560, 1440)

    def test_size_comes_from_the_config(self) -> None:
        """The width and height of /api/config become the canvas size."""
        for tool in TOOLS:
            body = io.BytesIO(b'{"width":3000,"height":2000,"rate":750}')
            with patch(f"{tool.__name__}.urllib.request.urlopen", return_value=body) as get:
                tool.find_canvas_size("https://example.invalid/")
            self.assertEqual(get.call_args[0][0], "https://example.invalid/api/config")
            self.assertEqual((tool.WIDTH, tool.HEIGHT), (3000, 2000), tool.__name__)

    def test_unusable_answers_keep_the_default(self) -> None:
        """A failed request or an answer without a size keeps 2560 x 1440, with a warning."""
        for tool in TOOLS:
            for effect in (OSError("down"), io.BytesIO(b"not json"),
                           io.BytesIO(b'{"width":0,"height":5}')):
                errors = io.StringIO()
                with patch(f"{tool.__name__}.urllib.request.urlopen", side_effect=[effect]), \
                        redirect_stderr(errors):
                    tool.find_canvas_size("https://example.invalid")
                self.assertEqual((tool.WIDTH, tool.HEIGHT), (2560, 1440), tool.__name__)
                self.assertIn("assuming 2560x1440", errors.getvalue())

    def test_the_receiver_watches_the_right_pixel(self) -> None:
        """The pixel index follows the canvas width."""
        self.assertEqual(pixelmorsereceiver.pixel_index(5, 2), 2 * 2560 + 5)
        pixelmorsereceiver.use_canvas_size(1920, 1080)
        self.assertEqual(pixelmorsereceiver.pixel_index(5, 2), 2 * 1920 + 5)

    def test_pixels_beyond_the_old_canvas_are_accepted(self) -> None:
        """The Morse sender accepts a pixel outside the old 1920 x 1080 area."""
        body = io.BytesIO(b'{"width":2560,"height":1440}')
        raw = io.BytesIO()
        output = io.TextIOWrapper(raw, encoding="utf-8")
        with patch("pixelmorsesender.urllib.request.urlopen", return_value=body), \
                patch("sys.stdout", output):
            code = pixelmorsesender.main(["--x", "2500", "--y", "1400", "--dry-run", "E"])
        output.flush()
        self.assertEqual(code, 0)
        self.assertIn("(2500, 1400)", raw.getvalue().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
