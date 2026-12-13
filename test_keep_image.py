"""Tests for keep_image.py: visible pixels, source addresses, live repairs."""

import io
import queue
import subprocess
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from PIL import Image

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


def canvas_with(pixels: dict[tuple[int, int], tuple[int, int, int]]) -> bytes:
    """Return a black canvas with some pixels set."""
    rgb = bytearray(keep_image.WIDTH * keep_image.HEIGHT * 3)
    for (x, y), colour in pixels.items():
        index = 3 * (y * keep_image.WIDTH + x)
        rgb[index:index + 3] = bytes(colour)
    return bytes(rgb)


def px(x: int, y: int, colour: tuple[int, int, int]) -> bytes:
    """Return one live-feed px entry."""
    return (y * keep_image.WIDTH + x).to_bytes(3, "big") + bytes(colour)


def test_image() -> Image.Image:
    """A 2 x 2 image at (10, 20): red, green, transparent, blue."""
    image = Image.new("RGBA", (2, 2), (0, 0, 0, 0))
    image.putpixel((0, 0), (255, 0, 0, 255))
    image.putpixel((1, 0), (0, 255, 0, 255))
    image.putpixel((1, 1), (0, 0, 255, 255))
    return image


class LiveKeeperTests(unittest.TestCase):
    def test_snapshot_and_changes(self) -> None:
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        self.assertEqual(len(keeper.target), 3)
        keeper.load(canvas_with({(10, 20): (255, 0, 0)}))
        wrong = {(p % keep_image.WIDTH, p // keep_image.WIDTH) for p in keeper.wrong}
        self.assertEqual(wrong, {(11, 20), (11, 21)})
        keeper.apply(px(11, 20, (0, 255, 0)) + px(11, 21, (0, 0, 255)))
        self.assertEqual(keeper.wrong, set())
        # Painted over; the transparent pixel (10, 21) does not matter.
        keeper.apply(px(10, 20, (1, 2, 3)) + px(10, 21, (9, 9, 9)))
        self.assertEqual(keeper.wrong, {20 * keep_image.WIDTH + 10})
        self.assertEqual(keeper.addresses(keeper.wrong),
                         ["2001:678:ed0:1225:10:20:ff00:0000"])

    def test_tolerance(self) -> None:
        keeper = keep_image.LiveKeeper(test_image(), 10, 20, tolerance=4)
        keeper.load(canvas_with({(10, 20): (251, 4, 0), (11, 20): (0, 250, 0),
                                 (11, 21): (0, 0, 255)}))
        self.assertEqual(keeper.wrong, {20 * keep_image.WIDTH + 11})

    def test_a_sent_pixel_waits_before_it_is_sent_again(self) -> None:
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        keeper.load(canvas_with({}))
        self.assertEqual(len(keeper.due(100.0)), 3)
        self.assertEqual(keeper.due(101.0), [])
        self.assertEqual(len(keeper.due(100.0 + keep_image.RESEND_AFTER)), 3)
        # Once correct, a later overwrite is repaired at once.
        keeper.apply(px(10, 20, (255, 0, 0)))
        keeper.apply(px(10, 20, (0, 0, 0)))
        self.assertEqual(len(keeper.due(102.5)), 1)

    def test_px_before_snapshot_and_outside_the_canvas_are_ignored(self) -> None:
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        keeper.apply(px(10, 20, (1, 1, 1)))
        self.assertIsNone(keeper.mirror)
        keeper.load(canvas_with({}))
        keeper.apply((keep_image.WIDTH * keep_image.HEIGHT).to_bytes(3, "big") + b"abc")
        self.assertEqual(len(keeper.wrong), 3)


class LiveLoopTests(unittest.TestCase):
    def test_repairs_follow_the_feed(self) -> None:
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({(10, 20): (255, 0, 0)})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0):
            calls.append((list(addresses), first))
            if len(calls) == 1:
                # Our repaints appear, then someone paints over a pixel.
                events.put(("px", px(11, 20, (0, 255, 0)) + px(11, 21, (0, 0, 255))))
                events.put(("px", px(10, 20, (7, 7, 7))))
            else:
                stop.set()
            return len(calls[-1][0]), 0

        output = io.StringIO()
        with patch("keep_image.send_addresses", side_effect=fake_send), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            keep_image.live_loop(test_image(), 10, 20, "fping", "unused", 0, False,
                                 ["2001:db8::1", "2001:db8::2"], events, stop)
        self.assertEqual(calls[0], (["2001:678:ed0:1225:11:20:00ff:0000",
                                     "2001:678:ed0:1225:11:21:0000:ff00"], 1))
        self.assertEqual(calls[1], (["2001:678:ed0:1225:10:20:ff00:0000"], 2))
        self.assertIn("2 of 3 pixel(s) to paint", output.getvalue())

    def test_a_repair_war_is_reported_once(self) -> None:
        # Another loop paints pixel (10, 20) back each time we repair it.
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({(11, 20): (0, 255, 0), (11, 21): (0, 0, 255)})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0):
            calls.append(list(addresses))
            events.put(("px", px(10, 20, (255, 0, 0))))
            events.put(("px", px(10, 20, (7, 7, 7))))
            if len(calls) == 8:
                stop.set()
            return len(calls[-1]), 0

        output, errors = io.StringIO(), io.StringIO()
        with patch("keep_image.send_addresses", side_effect=fake_send), \
                redirect_stdout(output), redirect_stderr(errors):
            keep_image.live_loop(test_image(), 10, 20, "fping", "unused", 0, False,
                                 [None], events, stop)
        self.assertEqual(len(calls), 8)
        self.assertEqual(errors.getvalue().count("Warning: 1 pixel(s) were painted over"), 1)
        self.assertNotIn("re-sending", output.getvalue())

    def test_a_few_overwrites_are_no_war(self) -> None:
        # The first painting does not count; four repairs of a pixel are
        # still no war.
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0):
            calls.append(list(addresses))
            for x, y, colour in ((10, 20, (255, 0, 0)), (11, 20, (0, 255, 0)),
                                 (11, 21, (0, 0, 255))):
                events.put(("px", px(x, y, colour)))
            if len(calls) <= 4:
                events.put(("px", px(10, 20, (7, 7, 7))))
            else:
                stop.set()
            return len(calls[-1]), 0

        errors = io.StringIO()
        with patch("keep_image.send_addresses", side_effect=fake_send), \
                redirect_stdout(io.StringIO()), redirect_stderr(errors):
            keep_image.live_loop(test_image(), 10, 20, "fping", "unused", 0, False,
                                 [None], events, stop)
        self.assertEqual(len(calls), 5)
        self.assertNotIn("Warning", errors.getvalue())

    def test_live_and_canvas_url_exclude_each_other(self) -> None:
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            keep_image.main(["x.png", "--x", "0", "--y", "0", "--live",
                             "--canvas-url", "http://example.invalid/c.png"])
        self.assertIn("use either --live or --canvas-url", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
