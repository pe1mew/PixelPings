## @file test_keep_image.py
## @brief Unit tests for keep_image.py.
##
## @details The tests check the visible pixel count, the resolution of
## `--source` values into IPv6 source addresses, the spreading of `fping`
## batches over several sources, the pacing with `--rate`, the resting of
## blocked sources (`SourceGuard`), and the `--live` repair mode. `fping` is
## never started: `subprocess.run` and `send_addresses()` are replaced with
## mocks, so no network traffic is sent. The live-mode tests feed snapshot and
## `px` events from a queue, built with `canvas_with()` and `px()`, into
## `LiveKeeper` and `live_loop()`.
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

## Sample /proc/net/if_inet6 contents with documentation-prefix addresses on
## two interfaces: a link-local, a temporary, a deprecated and a stable
## global address on vlan30, and a stable global address on vlan31.
IF_INET6 = """\
fe800000000000000000000000000001 06 40 20 80   vlan30
20010db8000000300000000000000001 06 40 00 01   vlan30
20010db8000000300000000000000002 06 40 00 20   vlan30
20010db8000000300000000000000003 06 40 00 80   vlan30
20010db8000000310000000000000003 07 40 00 80   vlan31
"""


def completed(returncode: int = 0) -> subprocess.CompletedProcess:
    """Return a finished process result, as a mocked `subprocess.run` gives it.

    @param returncode Exit status of the process.
    @return A CompletedProcess with that exit status and empty output.
    """
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr="")


def source_of(command: list[str]) -> str | None:
    """Return the source address of an fping command line.

    @param command The fping command and its arguments.
    @return The value of the `--src=` option, or None if there is none.
    """
    return next((part[len("--src="):] for part in command if part.startswith("--src=")), None)


class ImageTests(unittest.TestCase):
    """Tests for the image functions of keep_image.py."""

    def test_visible_pixel_count_skips_only_fully_transparent_pixels(self) -> None:
        """Only pixels with alpha 0 are left out of the visible pixel count."""
        from PIL import Image

        image = Image.new("RGBA", (3, 2), (0, 0, 0, 0))
        image.putpixel((0, 0), (255, 0, 0, 255))
        image.putpixel((2, 1), (0, 0, 255, 1))
        self.assertEqual(keep_image.visible_pixel_count(image), 2)
        self.assertEqual(keep_image.visible_pixel_count(Image.new("RGB", (4, 5))), 20)


class SourceTests(unittest.TestCase):
    """Tests for `--source` resolution and for sending batches over several sources."""

    def test_addresses_interfaces_and_commas(self) -> None:
        """Addresses, interface names and comma lists give addresses without duplicates."""
        self.assertEqual(
            keep_image.resolve_sources(["vlan30,2001:DB8:0:99::1", "vlan31", "vlan30"],
                                       IF_INET6),
            ["2001:db8:0:30::3", "2001:db8:0:99::1", "2001:db8:0:31::3"],
        )

    def test_unknown_interface_is_refused(self) -> None:
        """An interface name that is not in the table is refused with its name in the error."""
        with self.assertRaisesRegex(ValueError, "vlan99"):
            keep_image.resolve_sources(["vlan99"], IF_INET6)

    @patch("keep_image.subprocess.run")
    def test_without_sources_fping_chooses(self, run) -> None:
        """Without sources, fping is started without `--src` and chooses the address itself."""
        run.return_value = completed()
        keep_image.send_addresses([f"a{i}" for i in range(600)], "fping")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(source_of(call.args[0]) is None for call in run.call_args_list))

    @patch("keep_image.subprocess.run")
    def test_batches_are_spread_over_the_sources(self, run) -> None:
        """Batches go to the sources in turn, starting with the source given by `first`."""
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
        """The fping processes of different sources run at the same time."""
        # Both fping runs of a round must be busy at once; sequential runs
        # would leave the barrier waiting until it times out.
        barrier = threading.Barrier(2, timeout=5)

        def fake(command, **kwargs):
            """Wait at the barrier for the other fping run, then succeed.

            @param command The fping command line.
            @param kwargs The other arguments of `subprocess.run`.
            @return A successful process result.
            """
            barrier.wait()
            return completed()

        run.side_effect = fake
        sent, _ = keep_image.send_addresses(
            [f"a{i}" for i in range(1000)], "fping",
            sources=["2001:db8:0:30::3", "2001:db8:0:31::3"])
        self.assertEqual(sent, 1000)

    @patch("keep_image.subprocess.run")
    def test_unreachable_and_errors_are_reported(self, run) -> None:
        """Exit status 1 counts as an unreachable batch; a higher exit status raises an error."""
        run.side_effect = [completed(1), completed(0)]
        sent, unreachable = keep_image.send_addresses(
            [f"a{i}" for i in range(700)], "fping", sources=["2001:db8::1", "2001:db8::2"])
        self.assertEqual((sent, unreachable), (700, 1))
        run.side_effect = [completed(2)]
        with self.assertRaises(RuntimeError):
            keep_image.send_addresses(["a"], "fping", sources=["2001:db8::1"])


class RateTests(unittest.TestCase):
    """Tests for the pacing of fping with `--rate`."""

    def test_interval_keeps_at_or_below_the_rate(self) -> None:
        """The fping interval is rounded up, so a source never sends faster than the rate."""
        self.assertEqual(keep_image.ping_interval_ms(50), 20)
        self.assertEqual(keep_image.ping_interval_ms(100), 10)
        self.assertEqual(keep_image.ping_interval_ms(750), 1.334)
        self.assertEqual(keep_image.ping_interval_ms(95), 10.527)
        self.assertEqual(keep_image.ping_interval_ms(5000), 1)

    @patch("keep_image.subprocess.run")
    def test_fping_gets_the_interval(self, run) -> None:
        """fping runs at the default rate, or at the rate given."""
        run.return_value = completed()
        keep_image.send_addresses(["a"], "fping")
        self.assertIn("--interval=20", run.call_args.args[0])
        keep_image.send_addresses(["a"], "fping", rate=100)
        self.assertIn("--interval=10", run.call_args.args[0])
        keep_image.send_addresses(["a"], "fping", rate=750)
        self.assertIn("--interval=1.334", run.call_args.args[0])

    def test_a_rate_above_the_server_limit_is_refused(self) -> None:
        """`--rate` above the limit /api/config reports is a command-line error."""
        config = io.BytesIO(b'{"width":2560,"height":1440,"rate":750}')
        errors = io.StringIO()
        try:
            with patch("keep_image.shutil.which", return_value="fping"), \
                    patch("keep_image.urllib.request.urlopen", return_value=config), \
                    redirect_stderr(errors), self.assertRaises(SystemExit):
                keep_image.main(["x.png", "--x", "0", "--y", "0", "--rate", "751"])
        finally:
            keep_image.use_canvas_size(2560, 1440, 750)
        self.assertIn("rate must be at most 750, the server's limit per /64",
                      errors.getvalue())

    def test_a_rate_of_zero_is_refused(self) -> None:
        """`--rate 0` is a command-line error before anything is sent or fetched."""
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            keep_image.main(["x.png", "--x", "0", "--y", "0", "--rate", "0"])
        self.assertIn("rate must be a number greater than zero", errors.getvalue())


class SourceGuardTests(unittest.TestCase):
    """Tests for SourceGuard, which rests sources whose /64 the server ignores."""

    def test_a_source_whose_pixels_never_appear_rests(self) -> None:
        """A source is blocked only after enough pixels, enough time and a live feed."""
        guard = keep_image.SourceGuard(["a", "b"])
        guard.sent("a", keep_image.BLOCK_PIXELS, 100.0)
        self.assertEqual(guard.check(119.0, True), [])
        self.assertEqual(guard.check(120.0, False), [])
        self.assertEqual(guard.check(120.0, True),
                         [("a", keep_image.BLOCK_PIXELS, 20.0, keep_image.BLOCK_REST_S)])
        self.assertEqual(guard.active(121.0), ["b"])
        self.assertEqual(guard.resting(121.0), ["a"])
        self.assertEqual(guard.active(120.0 + keep_image.BLOCK_REST_S), ["a", "b"])

    def test_an_arrival_clears_the_count(self) -> None:
        """One pixel that appears shows that the source still works."""
        guard = keep_image.SourceGuard([None])
        guard.sent(None, keep_image.BLOCK_PIXELS - 1, 100.0)
        guard.arrived(None)
        guard.sent(None, keep_image.BLOCK_PIXELS - 1, 110.0)
        self.assertEqual(guard.check(200.0, True), [])
        guard.sent(None, 1, 111.0)
        self.assertEqual(len(guard.check(200.0, True)), 1)

    def test_each_further_block_rests_twice_as_long(self) -> None:
        """The rest doubles with each block of the same source, up to the maximum."""
        guard = keep_image.SourceGuard(["a"], rest=10_000.0)
        rests, now = [], 0.0
        for _ in range(5):
            guard.sent("a", keep_image.BLOCK_PIXELS, now)
            now += keep_image.BLOCK_SECONDS
            rests.append(guard.check(now, True)[0][3])
            now += rests[-1]
        self.assertEqual(rests, [10_000.0, 20_000.0, 40_000.0, 80_000.0,
                                 keep_image.BLOCK_REST_MAX_S])


def canvas_with(pixels: dict[tuple[int, int], tuple[int, int, int]]) -> bytes:
    """Return a black canvas with some pixels set.

    @param pixels Colour per (x, y) canvas coordinate.
    @return The canvas as raw RGB bytes, row by row.
    """
    rgb = bytearray(keep_image.WIDTH * keep_image.HEIGHT * 3)
    for (x, y), colour in pixels.items():
        index = 3 * (y * keep_image.WIDTH + x)
        rgb[index:index + 3] = bytes(colour)
    return bytes(rgb)


def px(x: int, y: int, colour: tuple[int, int, int]) -> bytes:
    """Return one live-feed px entry.

    @param x Horizontal canvas coordinate.
    @param y Vertical canvas coordinate.
    @param colour RGB colour of the pixel.
    @return Six bytes: the 3-byte pixel position, then the RGB colour.
    """
    return (y * keep_image.WIDTH + x).to_bytes(3, "big") + bytes(colour)


def test_image() -> Image.Image:
    """A 2 x 2 image at (10, 20): red, green, transparent, blue.

    @return The RGBA image; the transparent pixel is at (0, 1).
    """
    image = Image.new("RGBA", (2, 2), (0, 0, 0, 0))
    image.putpixel((0, 0), (255, 0, 0, 255))
    image.putpixel((1, 0), (0, 255, 0, 255))
    image.putpixel((1, 1), (0, 0, 255, 255))
    return image


class CanvasSizeTests(unittest.TestCase):
    """Tests for reading the canvas size from the server."""

    def tearDown(self) -> None:
        """Put the default canvas size back."""
        keep_image.use_canvas_size(2560, 1440, 750)

    def answer(self, body: bytes) -> io.BytesIO:
        """Return a fake HTTP response.

        @param body Response body.
        @return A readable object that works as a context manager.
        """
        return io.BytesIO(body)

    def test_size_comes_from_the_config(self) -> None:
        """The width and height of /api/config become the canvas size."""
        body = b'{"width":3000,"height":2000,"rate":750}'
        with patch("keep_image.urllib.request.urlopen", return_value=self.answer(body)) as get:
            keep_image.find_server_settings("https://example.invalid/")
        self.assertEqual(get.call_args[0][0], "https://example.invalid/api/config")
        self.assertEqual((keep_image.WIDTH, keep_image.HEIGHT), (3000, 2000))
        self.assertEqual(keep_image.MAX_RATE, 750)

    def test_the_rate_limit_comes_from_the_config(self) -> None:
        """The rate in /api/config becomes the cap; without one, the cap stays."""
        for body, expected in ((b'{"width":2560,"height":1440,"rate":1200}', 1200),
                               (b'{"width":2560,"height":1440}', 750),
                               (b'{"width":2560,"height":1440,"rate":-5}', 750)):
            keep_image.use_canvas_size(2560, 1440, 750)
            with patch("keep_image.urllib.request.urlopen", return_value=self.answer(body)):
                keep_image.find_server_settings("https://example.invalid")
            self.assertEqual(keep_image.MAX_RATE, expected)

    def test_unusable_answers_keep_the_default(self) -> None:
        """A failed request or an answer without a size keeps 2560 x 1440, with a warning."""
        for effect in (OSError("down"), self.answer(b'{"width":"wide"}'),
                       self.answer(b"not json"), self.answer(b'{"width":0,"height":5}')):
            errors = io.StringIO()
            with patch("keep_image.urllib.request.urlopen", side_effect=[effect]), \
                    redirect_stderr(errors):
                keep_image.find_server_settings("https://example.invalid")
            self.assertEqual((keep_image.WIDTH, keep_image.HEIGHT), (2560, 1440))
            self.assertIn("assuming 2560x1440", errors.getvalue())

    def test_a_snapshot_of_another_size_is_explained(self) -> None:
        """A snapshot of another size names both sizes."""
        png = io.BytesIO()
        Image.new("RGB", (1920, 1080)).save(png, "PNG")
        with self.assertRaisesRegex(ValueError, "snapshot is 1920x1080, expected 2560x1440"):
            keep_image.decode_snapshot(png.getvalue())
        with self.assertRaisesRegex(ValueError, "unreadable snapshot"):
            keep_image.decode_snapshot(b"no image")


class LiveKeeperTests(unittest.TestCase):
    """Tests for LiveKeeper, which tracks the wrong pixels of the image in `--live` mode."""

    def test_snapshot_and_changes(self) -> None:
        """The snapshot and later px changes update the set of wrong pixels."""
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
        """A colour within the tolerance on every channel counts as correct."""
        keeper = keep_image.LiveKeeper(test_image(), 10, 20, tolerance=4)
        keeper.load(canvas_with({(10, 20): (251, 4, 0), (11, 20): (0, 250, 0),
                                 (11, 21): (0, 0, 255)}))
        self.assertEqual(keeper.wrong, {20 * keep_image.WIDTH + 11})

    def test_a_sent_pixel_waits_before_it_is_sent_again(self) -> None:
        """A sent pixel that is still wrong is sent again only after RESEND_AFTER seconds."""
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        keeper.load(canvas_with({}))
        self.assertEqual(len(keeper.due(100.0)), 3)
        self.assertEqual(keeper.due(101.0), [])
        self.assertEqual(len(keeper.due(100.0 + keep_image.RESEND_AFTER)), 3)
        # Once correct, a later overwrite is repaired at once.
        keeper.apply(px(10, 20, (255, 0, 0)))
        keeper.apply(px(10, 20, (0, 0, 0)))
        self.assertEqual(len(keeper.due(102.5)), 1)

    def test_due_keeps_to_the_limit(self) -> None:
        """With a limit, the other wrong pixels wait for a later call."""
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        keeper.load(canvas_with({}))
        self.assertEqual(len(keeper.due(100.0, 2)), 2)
        self.assertEqual(len(keeper.due(100.0, 2)), 1)

    def test_arrivals_name_the_sender(self) -> None:
        """A sent pixel that turns correct is reported once, with its source."""
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        keeper.load(canvas_with({}))
        keeper.sender[20 * keep_image.WIDTH + 10] = "2001:db8::1"
        keeper.apply(px(10, 20, (255, 0, 0)) + px(11, 20, (0, 255, 0)))
        keeper.apply(px(10, 20, (0, 0, 0)) + px(10, 20, (255, 0, 0)))
        self.assertEqual(keeper.arrivals, ["2001:db8::1"])

    def test_px_before_snapshot_and_outside_the_canvas_are_ignored(self) -> None:
        """px entries that arrive before the snapshot or lie outside the canvas are ignored."""
        keeper = keep_image.LiveKeeper(test_image(), 10, 20)
        keeper.apply(px(10, 20, (1, 1, 1)))
        self.assertIsNone(keeper.mirror)
        keeper.load(canvas_with({}))
        keeper.apply((keep_image.WIDTH * keep_image.HEIGHT).to_bytes(3, "big") + b"abc")
        self.assertEqual(len(keeper.wrong), 3)


class LiveLoopTests(unittest.TestCase):
    """Tests for live_loop(), the `--live` repair loop, with a mocked send_addresses()."""

    def test_repairs_follow_the_feed(self) -> None:
        """Only wrong pixels are sent; a pixel painted over goes out through the next source."""
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({(10, 20): (255, 0, 0)})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0,
                      rate=None):
            """Record a send; the first time, feed back the repaints and one overwrite.

            @param addresses The pixel addresses to send.
            @param fping Path of the fping program (unused).
            @param total_pixels Total for the progress bar (unused).
            @param sources Source addresses, in the order they get the batches.
            @param first Index of the first source to use (unused).
            @param rate Pixels per second per source (unused).
            @return The number of addresses sent and 0 unreachable batches.
            """
            calls.append((list(addresses), sources[0]))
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
                                     "2001:678:ed0:1225:11:21:0000:ff00"], "2001:db8::1"))
        self.assertEqual(calls[1], (["2001:678:ed0:1225:10:20:ff00:0000"], "2001:db8::2"))
        self.assertIn("2 of 3 pixel(s) to paint", output.getvalue())

    def test_a_repair_war_is_reported_once(self) -> None:
        """A pixel that is painted over again and again gives one repair-war warning."""
        # Another loop paints pixel (10, 20) back each time we repair it.
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({(11, 20): (0, 255, 0), (11, 21): (0, 0, 255)})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0,
                      rate=None):
            """Record a send, then feed back the repair and another overwrite.

            @param addresses The pixel addresses to send.
            @param fping Path of the fping program (unused).
            @param total_pixels Total for the progress bar (unused).
            @param sources Source addresses (unused).
            @param first Index of the first source to use (unused).
            @param rate Pixels per second per source (unused).
            @return The number of addresses sent and 0 unreachable batches.
            """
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
        """A few repairs of the same pixel give no repair-war warning."""
        # The first painting does not count; four repairs of a pixel are
        # still no war.
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0,
                      rate=None):
            """Record a send, feed back the painted pixels and, four times, an overwrite.

            @param addresses The pixel addresses to send.
            @param fping Path of the fping program (unused).
            @param total_pixels Total for the progress bar (unused).
            @param sources Source addresses (unused).
            @param first Index of the first source to use (unused).
            @param rate Pixels per second per source (unused).
            @return The number of addresses sent and 0 unreachable batches.
            """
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

    @patch.multiple("keep_image", BLOCK_PIXELS=1, BLOCK_SECONDS=0.0, RESEND_AFTER=0.0)
    def test_a_blocked_source_rests_while_the_others_go_on(self) -> None:
        """Pixels from a source whose /64 is ignored go out from the other source."""
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0,
                      rate=None):
            """Record a send; paint the pixels only if the second source sent them.

            @param addresses The pixel addresses to send.
            @param fping Path of the fping program (unused).
            @param total_pixels Total for the progress bar (unused).
            @param sources Source addresses, in the order they get the batches.
            @param first Index of the first source to use (unused).
            @param rate Pixels per second per source (unused).
            @return The number of addresses sent and 0 unreachable batches.
            """
            calls.append((len(addresses), list(sources)))
            if sources[0] == "2001:db8::2":
                for x, y, colour in ((10, 20, (255, 0, 0)), (11, 20, (0, 255, 0)),
                                     (11, 21, (0, 0, 255))):
                    events.put(("px", px(x, y, colour)))
                stop.set()
            else:
                # The server ignores the first /64; the feed shows others' changes.
                events.put(("px", px(500, 500, (1, 2, 3))))
            return len(addresses), 0

        output, errors = io.StringIO(), io.StringIO()
        with patch("keep_image.send_addresses", side_effect=fake_send), \
                redirect_stdout(output), redirect_stderr(errors):
            keep_image.live_loop(test_image(), 10, 20, "fping", "unused", 0, False,
                                 ["2001:db8::1", "2001:db8::2"], events, stop)
        self.assertEqual(calls, [(3, ["2001:db8::1", "2001:db8::2"]),
                                 (3, ["2001:db8::2"])])
        self.assertIn("sent from 2001:db8::1 appeared", errors.getvalue())
        self.assertIn("Resting it for 2 h", errors.getvalue())

    @patch.multiple("keep_image", BLOCK_PIXELS=1, BLOCK_SECONDS=0.0, RESEND_AFTER=0.0)
    def test_nothing_is_sent_while_every_source_rests(self) -> None:
        """With every source resting, the loop sends nothing and says so once."""
        events: queue.Queue = queue.Queue()
        stop = threading.Event()
        events.put(("snapshot", canvas_with({})))
        calls = []

        def fake_send(addresses, fping, total_pixels=None, sources=(None,), first=0,
                      rate=None):
            """Record a send; nothing appears, but the feed shows others' changes.

            @param addresses The pixel addresses to send.
            @param fping Path of the fping program (unused).
            @param total_pixels Total for the progress bar (unused).
            @param sources Source addresses (unused).
            @param first Index of the first source to use (unused).
            @param rate Pixels per second per source (unused).
            @return The number of addresses sent and 0 unreachable batches.
            """
            calls.append(len(addresses))
            events.put(("px", px(500, 500, (1, 2, 3))))
            return len(addresses), 0

        timer = threading.Timer(1.0, stop.set)
        errors = io.StringIO()
        with patch("keep_image.send_addresses", side_effect=fake_send), \
                redirect_stdout(io.StringIO()), redirect_stderr(errors):
            timer.start()
            keep_image.live_loop(test_image(), 10, 20, "fping", "unused", 0, False,
                                 [None], events, stop)
        timer.cancel()
        self.assertEqual(calls, [3])
        self.assertIn("sent from the default address appeared", errors.getvalue())
        self.assertEqual(errors.getvalue().count("every source is resting"), 1)

    def test_live_and_canvas_url_exclude_each_other(self) -> None:
        """`--live` together with `--canvas-url` is refused as a command-line error."""
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            keep_image.main(["x.png", "--x", "0", "--y", "0", "--live",
                             "--canvas-url", "http://example.invalid/c.png"])
        self.assertIn("use either --live or --canvas-url", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
