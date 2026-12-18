## @file test_send_image.py
## @brief Unit tests for send_image.py.
##
## @details The tests check the IPv6 address encoding of a pixel, image
## resizing, the skipping of transparent pixels, the canvas placement checks,
## the output size calculation, the `--fuzz` shuffle, and the batching of
## addresses over `fping` processes. `fping` is never started: the tests
## replace `subprocess.run` with a mock, so no network traffic is sent.
"""Tests for send_image.py: address encoding, sizing and fping batches."""

import io
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

from PIL import Image

import send_image


class SendImageTests(unittest.TestCase):
    """Tests for the image, address and sending functions of send_image.py."""

    def test_pixel_address_uses_pixelpings_encoding(self) -> None:
        """A pixel's coordinate and colour are encoded in the Pixelpings address format."""
        self.assertEqual(
            send_image.pixel_address(640, 360, (220, 0, 103)),
            "2001:678:ed0:1225:640:360:dc00:6700",
        )

    def test_resize_and_skip_transparent_pixels_at_offset(self) -> None:
        """A resized image gives addresses at its offset and omits fully transparent pixels."""
        source = Image.new("RGBA", (2, 1))
        source.putpixel((0, 0), (255, 0, 0, 255))
        source.putpixel((1, 0), (0, 255, 0, 0))

        resized = send_image.resize_image(source, 2, 1)
        addresses = list(send_image.pixel_addresses(resized, 10, 20))

        self.assertEqual(resized.size, (2, 1))
        self.assertEqual(
            addresses,
            ["2001:678:ed0:1225:10:20:ff00:0000"],
        )

    def test_visible_pixel_count_skips_only_fully_transparent_pixels(self) -> None:
        """Only pixels with alpha 0 are left out of the visible pixel count."""
        image = Image.new("RGBA", (3, 2), (0, 0, 0, 0))
        image.putpixel((0, 0), (255, 0, 0, 255))
        image.putpixel((2, 1), (0, 0, 255, 1))
        self.assertEqual(send_image.visible_pixel_count(image), 2)
        self.assertEqual(send_image.visible_pixel_count(Image.new("RGB", (4, 5))), 20)

    def test_validate_placement_rejects_images_outside_canvas(self) -> None:
        """An image that extends past the canvas edge is refused."""
        with self.assertRaisesRegex(ValueError, "exceeds"):
            send_image.validate_placement(send_image.WIDTH - 1, 0, 2, 1)

    def test_output_size_defaults_and_scales_to_available_canvas(self) -> None:
        """An image too large for the remaining canvas is scaled down to fit."""
        size, auto_scaled = send_image.output_size(
            2000, 1000, None, None, 100, send_image.WIDTH - 1900, 50
        )

        self.assertEqual(size, (1900, 950))
        self.assertTrue(auto_scaled)

    def test_output_size_applies_scale_percentage(self) -> None:
        """The scale percentage is applied to the source dimensions."""
        size, auto_scaled = send_image.output_size(
            200, 100, None, None, 50, 0, 0
        )

        self.assertEqual(size, (100, 50))
        self.assertFalse(auto_scaled)

    def test_fuzz_shuffles_pixel_addresses(self) -> None:
        """With fuzz on, the pixel addresses are shuffled before they are returned."""
        image = Image.new("RGB", (2, 1))
        image.putpixel((0, 0), (255, 0, 0))
        image.putpixel((1, 0), (0, 255, 0))
        expected = list(send_image.pixel_addresses(image))

        with patch(
            "send_image.random.shuffle",
            side_effect=lambda values: values.reverse(),
        ):
            addresses = list(send_image.pixel_addresses(image, fuzz=True))

        self.assertEqual(addresses, list(reversed(expected)))

    @patch("send_image.subprocess.run")
    def test_rate_sets_the_fping_interval(self, run: Mock) -> None:
        """`rate` becomes a fractional fping interval that never sends faster."""
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        with redirect_stderr(io.StringIO()):
            send_image.send_addresses(["a"], "fping", rate=750)
        self.assertIn("--interval=1.334", run.call_args.args[0])

    @patch("send_image.subprocess.run")
    def test_send_addresses_batches_and_applies_rate_limit(
        self, run: Mock
    ) -> None:
        """Addresses go to fping in rate-limited batches; unreachable batches are counted."""
        run.side_effect = [
            subprocess.CompletedProcess(args=[], returncode=0),
            subprocess.CompletedProcess(args=[], returncode=1),
        ]
        addresses = (f"address-{index}" for index in range(501))
        progress = io.StringIO()

        with redirect_stderr(progress):
            sent, unreachable_batches = send_image.send_addresses(
                addresses,
                "fping",
                total_pixels=501,
            )

        self.assertEqual((sent, unreachable_batches), (501, 1))
        self.assertIn("500/501", progress.getvalue())
        self.assertIn("501/501", progress.getvalue())
        self.assertEqual(run.call_count, 2)
        self.assertIn("--interval=10", run.call_args_list[0].args[0])
        self.assertIn("--timeout=100", run.call_args_list[0].args[0])
        self.assertEqual(
            len(run.call_args_list[0].kwargs["input"].splitlines()),
            send_image.BATCH_SIZE,
        )
        self.assertEqual(
            len(run.call_args_list[1].kwargs["input"].splitlines()),
            1,
        )


class CanvasSizeTests(unittest.TestCase):
    """Tests for reading the canvas size from the server."""

    def tearDown(self) -> None:
        """Put the default canvas size back."""
        send_image.use_canvas_size(2560, 1440, 750)

    def test_placement_follows_the_server_size(self) -> None:
        """An image placed beyond the old 1920 x 1080 canvas fits the server's size."""
        body = io.BytesIO(b'{"width":2560,"height":1440}')
        with patch("send_image.urllib.request.urlopen", return_value=body):
            send_image.find_server_settings("https://example.invalid")
        send_image.validate_placement(2000, 1200, 500, 200)
        with self.assertRaises(ValueError):
            send_image.validate_placement(2500, 0, 100, 1)


if __name__ == "__main__":
    unittest.main()
