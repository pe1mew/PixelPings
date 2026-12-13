"""Tests for keep_image.py: visible pixels and source addresses."""

import io
import subprocess
import threading
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import keep_image

IF_INET6 = """\
fe800000000000000000000000000001 06 40 20 80   vlan30
20010db8000000300000000000000001 06 40 00 01   vlan30
20010db8000000300000000000000002 06 40 00 20   vlan30
20010db8000000300000000000000003 06 40 00 80   vlan30
20010db8000000310000000000000003 07 40 00 80   vlan31
"""


def completed(returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr="")


def source_of(command: list[str]) -> str | None:
    return next((part[len("--src="):] for part in command if part.startswith("--src=")), None)


class ImageTests(unittest.TestCase):
    def test_visible_pixel_count_skips_only_fully_transparent_pixels(self) -> None:
        from PIL import Image

        image = Image.new("RGBA", (3, 2), (0, 0, 0, 0))
        image.putpixel((0, 0), (255, 0, 0, 255))
        image.putpixel((2, 1), (0, 0, 255, 1))
        self.assertEqual(keep_image.visible_pixel_count(image), 2)
        self.assertEqual(keep_image.visible_pixel_count(Image.new("RGB", (4, 5))), 20)


class SourceTests(unittest.TestCase):
    def test_addresses_interfaces_and_commas(self) -> None:
        self.assertEqual(
            keep_image.resolve_sources(["vlan30,2001:DB8:0:99::1", "vlan31", "vlan30"],
                                       IF_INET6),
            ["2001:db8:0:30::3", "2001:db8:0:99::1", "2001:db8:0:31::3"],
        )

    def test_unknown_interface_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "vlan99"):
            keep_image.resolve_sources(["vlan99"], IF_INET6)

    @patch("keep_image.subprocess.run")
    def test_without_sources_fping_chooses(self, run) -> None:
        run.return_value = completed()
        keep_image.send_addresses([f"a{i}" for i in range(600)], "fping")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(source_of(call.args[0]) is None for call in run.call_args_list))

    @patch("keep_image.subprocess.run")
    def test_batches_are_spread_over_the_sources(self, run) -> None:
        run.return_value = completed()
        sources = ["2001:db8:0:30::3", "2001:db8:0:31::3", "2001:db8:0:32::3"]
        progress = io.StringIO()
        with redirect_stderr(progress):
            sent, unreachable = keep_image.send_addresses(
                (f"a{i}" for i in range(1100)), "fping", total_pixels=1100,
                sources=sources, first=1)
        self.assertEqual((sent, unreachable), (1100, 0))
        used = sorted((source_of(call.args[0]), len(call.kwargs["input"].splitlines()))
                      for call in run.call_args_list)
        # The second source gets the first batch, then the third, then the first.
        self.assertEqual(used, [(sources[0], 100), (sources[1], 500), (sources[2], 500)])
        self.assertIn("1100/1100", progress.getvalue())

    @patch("keep_image.subprocess.run")
    def test_sources_send_at_the_same_time(self, run) -> None:
        # Both fping runs of a round must be busy at once; sequential runs
        # would leave the barrier waiting until it times out.
        barrier = threading.Barrier(2, timeout=5)

        def fake(command, **kwargs):
            barrier.wait()
            return completed()

        run.side_effect = fake
        sent, _ = keep_image.send_addresses(
            [f"a{i}" for i in range(1000)], "fping",
            sources=["2001:db8:0:30::3", "2001:db8:0:31::3"])
        self.assertEqual(sent, 1000)

    @patch("keep_image.subprocess.run")
    def test_unreachable_and_errors_are_reported(self, run) -> None:
        run.side_effect = [completed(1), completed(0)]
        sent, unreachable = keep_image.send_addresses(
            [f"a{i}" for i in range(700)], "fping", sources=["2001:db8::1", "2001:db8::2"])
        self.assertEqual((sent, unreachable), (700, 1))
        run.side_effect = [completed(2)]
        with self.assertRaises(RuntimeError):
            keep_image.send_addresses(["a"], "fping", sources=["2001:db8::1"])


if __name__ == "__main__":
    unittest.main()
