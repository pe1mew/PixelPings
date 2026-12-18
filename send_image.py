#!/usr/bin/env python3
## @file send_image.py
## @brief Send an image to the Pixelpings IPv6 canvas.
##
## @details The script resizes an input image to fit the canvas (its size is
## read from the server at start, 2560x1440 at the time of writing),
## converts visible pixels to IPv6 ping addresses, and submits them using
## `fping`. Transparent pixels are omitted.
##
## @par Processing flow
## 1. `main()` parses the image path, required top-left coordinates, optional
##    output dimensions and scale, and the optional random-order flag. It also
##    resolves the configured `fping` executable before processing the image.
## 2. The image is opened with Pillow. An omitted width or height uses that
##    source dimension; the selected dimensions are multiplied by `--scale`
##    (a percentage, defaulting to 100). If the result does not fit in the
##    canvas area remaining from `--x, --y`, `output_size()` reduces both
##    dimensions proportionally and `main()` prints a warning.
## 3. `resize_image()` converts the image to RGBA and resizes it with Lanczos
##    resampling. `visible_pixel_count()` counts pixels with nonzero alpha.
##    `pixel_addresses()` traverses the resized image, omits fully transparent
##    pixels, and encodes each remaining pixel's canvas coordinate and RGB
##    color as an IPv6 address. Partial alpha is not encoded; its RGB channels
##    are used unchanged.
## 4. Pixels are generated row by row by default. With `--fuzz`, all addresses
##    are collected and shuffled first, so that mode uses memory proportional
##    to the number of visible pixels.
## 5. `batches()` groups addresses into chunks of at most 500. For each chunk,
##    `send_addresses()` starts `fping` with IPv6 mode, one ping per address,
##    an interval that keeps it at `--rate` pings per second (default 100, at
##    most the server's limit per /64 from `/api/config`), and a 100 ms
##    timeout. The progress bar is updated after each chunk and reports
##    submitted addresses, not successful replies.
## 6. The script prints the total submitted count. Batches that `fping` marks
##    unreachable are summarized as a warning; other nonzero exit statuses
##    and input or process errors are reported as command-line errors.
##
## @par Pixel address encoding
## Addresses use the fixed `PREFIX`, followed by the decimal canvas `x` and
## `y` coordinates, then the red and green channels as two hexadecimal bytes,
## and the blue channel followed by a zero byte. Coordinates are zero-based
## and must remain within the canvas.
"""Send an image to the Pixelpings IPv6 canvas."""

import argparse
import http.client
import json
import math
import random
import shutil
import subprocess
import sys
import urllib.request
from collections.abc import Iterable, Iterator
from pathlib import Path

from PIL import Image

PREFIX = "2001:678:ed0:1225"  ##< IPv6 address prefix used by Pixelpings.

## The canvas size: the defaults below are replaced at start by the size the
## server reports in `/api/config` (see `find_server_settings()`).
WIDTH = 2560
## Canvas height in pixels; see WIDTH.
HEIGHT = 1440
MAX_SIDE = 4096  ##< Largest canvas side accepted from the server.
DEFAULT_SERVER = "https://pixelpings.ffmuc.net"  ##< Server asked for the canvas size.
FETCH_TIMEOUT_S = 15  ##< Timeout for reading the canvas size, in seconds.
BATCH_SIZE = 500  ##< Number of pixel addresses submitted per fping process.

## The server's rate limit per sending /64, in pixels per second; replaced at
## start by the `rate` in `/api/config`.
MAX_RATE = 750
DEFAULT_RATE = 100  ##< Default pixels per second.
MAX_SERVER_RATE = 100000  ##< Largest rate limit accepted from the server.
MIN_INTERVAL_MS = 1.0  ##< Shortest interval fping accepts without root, in milliseconds.
PING_TIMEOUT_MS = 100  ##< fping response timeout, in milliseconds.


def pixel_address(x: int, y: int, rgb: tuple[int, int, int]) -> str:
    """Encode a canvas coordinate and RGB color as a Pixelpings IPv6 address.

    @param x Zero-based horizontal canvas coordinate.
    @param y Zero-based vertical canvas coordinate.
    @param rgb Red, green, and blue channel values, each from 0 to 255.
    @return The formatted IPv6 address for the requested pixel.
    """
    red, green, blue = rgb
    return f"{PREFIX}:{x}:{y}:{red:02x}{green:02x}:{blue:02x}00"


def server_settings(server: str) -> tuple[int, int, int | None]:
    """Ask the server for the size of its canvas and its rate limit.

    @param server Server base URL.
    @return `(width, height, rate)` from `/api/config`; the rate limit per
            /64 in pixels per second is None if the answer does not hold one.
    @throws OSError If the server cannot be reached.
    @throws ValueError If the answer holds no usable size.
    """
    url = server.rstrip("/") + "/api/config"
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_S) as response:
        config = json.load(response)
    width, height, rate = config.get("width"), config.get("height"), config.get("rate")
    if not (isinstance(width, int) and isinstance(height, int)
            and 0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise ValueError(f"no usable canvas size in {url}")
    if not (isinstance(rate, int) and 0 < rate <= MAX_SERVER_RATE):
        rate = None
    return width, height, rate


def use_canvas_size(width: int, height: int, rate: int | None = None) -> None:
    """Set the canvas size and rate limit the script works with.

    @param width Canvas width in pixels.
    @param height Canvas height in pixels.
    @param rate Rate limit per /64 in pixels per second; None keeps the
           current one.
    """
    global WIDTH, HEIGHT, MAX_RATE  # pylint: disable=global-statement
    WIDTH, HEIGHT = width, height
    if rate is not None:
        MAX_RATE = rate


def find_server_settings(server: str) -> None:
    """Use the server's canvas size and rate limit, or keep the defaults.

    @param server Server base URL.
    """
    try:
        use_canvas_size(*server_settings(server))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"Warning: could not read the canvas size from {server} ({exc}); "
              f"assuming {WIDTH}x{HEIGHT} and {MAX_RATE} pixels per second "
              "per /64.", file=sys.stderr)


def ping_interval_ms(rate: float) -> float:
    """Return the fping interval that keeps the pings at or below a rate.

    fping 5 accepts fractional intervals. The interval is a minimum: in
    practice fping sends somewhat slower at high rates.

    @param rate Pixels per second.
    @return Milliseconds between two pings, rounded up to whole
            microseconds, at least MIN_INTERVAL_MS.
    """
    return max(MIN_INTERVAL_MS, math.ceil(1_000_000 / rate) / 1000)


def validate_placement(x: int, y: int, width: int, height: int) -> None:
    """Validate that a positive-size rectangle lies within the canvas.

    @param x Zero-based horizontal coordinate of the rectangle's top-left.
    @param y Zero-based vertical coordinate of the rectangle's top-left.
    @param width Rectangle width in pixels.
    @param height Rectangle height in pixels.
    @throws ValueError If the coordinates or dimensions are invalid or the
                       rectangle extends beyond the canvas.
    """
    if x < 0 or y < 0:
        raise ValueError("x and y must be zero or greater")
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be greater than zero")
    if x + width > WIDTH or y + height > HEIGHT:
        raise ValueError(
            f"image rectangle ({x}, {y}, {width}, {height}) exceeds "
            f"the {WIDTH}x{HEIGHT} canvas"
        )


def resize_image(image: Image.Image, width: int, height: int) -> Image.Image:
    """Convert an image to RGBA and resize it using Lanczos resampling.

    @param image Source Pillow image.
    @param width Output width in pixels.
    @param height Output height in pixels.
    @return The resized image in RGBA mode.
    """
    return image.convert("RGBA").resize(
        (width, height),
        resample=Image.Resampling.LANCZOS,
    )


def output_size(
    source_width: int,
    source_height: int,
    width: int | None,
    height: int | None,
    scale: float,
    x: int,
    y: int,
) -> tuple[tuple[int, int], bool]:
    """Calculate scaled image dimensions that fit at the canvas position.

    Missing dimensions default to the corresponding source dimension. If the
    requested size exceeds the remaining canvas area, it is reduced
    proportionally to fit.

    @param source_width Source image width in pixels.
    @param source_height Source image height in pixels.
    @param width Optional requested output width before applying scale.
    @param height Optional requested output height before applying scale.
    @param scale Scale percentage, where 100 represents the requested size.
    @param x Zero-based horizontal canvas position.
    @param y Zero-based vertical canvas position.
    @return A pair containing the final (width, height) and whether it was
            automatically reduced to fit.
    @throws ValueError If the scale, dimensions, or position are invalid.
    """
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("scale must be a finite number greater than zero")
    if (width is not None and width <= 0) or (height is not None and height <= 0):
        raise ValueError("width and height must be greater than zero")
    if x < 0 or y < 0 or x >= WIDTH or y >= HEIGHT:
        raise ValueError("x and y must be within the canvas")

    requested_width = max(
        1, round((width if width is not None else source_width) * scale / 100)
    )
    requested_height = max(
        1, round((height if height is not None else source_height) * scale / 100)
    )
    available_width = WIDTH - x
    available_height = HEIGHT - y
    fit_scale = min(
        1,
        available_width / requested_width,
        available_height / requested_height,
    )
    if fit_scale == 1:
        return (requested_width, requested_height), False

    fitted_size = (
        max(1, int(requested_width * fit_scale)),
        max(1, int(requested_height * fit_scale)),
    )
    return fitted_size, True


def pixel_addresses(
    image: Image.Image,
    x: int = 0,
    y: int = 0,
    fuzz: bool = False,
) -> Iterator[str]:
    """Yield addresses for non-transparent pixels in an image.

    Pixels are yielded row by row unless `fuzz` is true, in which case all
    addresses are shuffled before yielding.

    @param image Image whose pixels should be encoded.
    @param x Horizontal canvas offset.
    @param y Vertical canvas offset.
    @param fuzz Randomize the order of the resulting pixel addresses.
    @return An iterator over encoded IPv6 addresses.
    """
    rgba = image.convert("RGBA")
    pixels = rgba.load()
    assert pixels is not None
    if fuzz:
        addresses = []
        for local_y in range(rgba.height):
            for local_x in range(rgba.width):
                red, green, blue, alpha = pixels[local_x, local_y]
                if alpha != 0:
                    addresses.append(
                        pixel_address(x + local_x, y + local_y, (red, green, blue))
                    )
        random.shuffle(addresses)
        yield from addresses
        return

    for local_y in range(rgba.height):
        for local_x in range(rgba.width):
            red, green, blue, alpha = pixels[local_x, local_y]
            if alpha == 0:
                continue
            yield pixel_address(x + local_x, y + local_y, (red, green, blue))


def visible_pixel_count(image: Image.Image) -> int:
    """Count pixels whose alpha channel is nonzero.

    @param image Image to inspect.
    @return Number of pixels that will be submitted.
    """
    alpha = image.convert("RGBA").getchannel("A")
    return alpha.width * alpha.height - alpha.histogram()[0]


def batches(addresses: Iterable[str]) -> Iterator[list[str]]:
    """Group addresses into lists no larger than BATCH_SIZE.

    @param addresses Iterable of encoded pixel addresses.
    @return An iterator yielding each non-empty address batch.
    """
    batch: list[str] = []
    for address in addresses:
        batch.append(address)
        if len(batch) == BATCH_SIZE:
            yield batch
            batch = []
    if batch:
        yield batch


def write_progress(sent: int, total: int) -> None:
    """Render the current send count as an in-place progress bar on stderr.

    @param sent Number of pixel addresses submitted so far.
    @param total Total number of visible pixels.
    """
    bar_width = 30
    fraction = min(sent / total, 1)
    filled = int(bar_width * fraction)
    bar = "#" * filled + "-" * (bar_width - filled)
    percent = int(fraction * 100)
    ending = "\n" if sent >= total else ""
    sys.stderr.write(
        f"\rProgress: [{bar}] {percent:3d}% ({sent}/{total}){ending}"
    )
    sys.stderr.flush()


def send_addresses(
    addresses: Iterable[str],
    fping: str,
    total_pixels: int | None = None,
    rate: float = DEFAULT_RATE,
) -> tuple[int, int]:
    """Submit pixel addresses to fping in batches.

    @param addresses Iterable of encoded Pixelpings IPv6 addresses.
    @param fping Path to the fping executable.
    @param total_pixels Optional total used to display a progress bar.
    @param rate Most pixels per second.
    @return A pair containing the number submitted and the number of batches
            fping marked unreachable.
    @throws OSError If the fping process cannot be started.
    @throws RuntimeError If fping exits with an unexpected status.
    """
    sent = 0
    unreachable_batches = 0
    command = [
        fping,
        "--ipv6",
        "--quiet",
        "--count=1",
        f"--interval={ping_interval_ms(rate):g}",
        f"--timeout={PING_TIMEOUT_MS}",
    ]

    progress_started = False
    try:
        for batch in batches(addresses):
            result = subprocess.run(
                command,
                input="\n".join(batch) + "\n",
                text=True,
                capture_output=True,
                check=False,
            )
            sent += len(batch)
            if total_pixels is not None:
                write_progress(sent, total_pixels)
                progress_started = True
            if result.returncode == 1:
                unreachable_batches += 1
            elif result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip()
                message = detail or f"fping exited with status {result.returncode}"
                raise RuntimeError(message)
    finally:
        if progress_started and total_pixels is not None and sent < total_pixels:
            sys.stderr.write("\n")

    return sent, unreachable_batches


def main(argv: list[str] | None = None) -> int:
    """Parse command-line options and send the selected image.

    @param argv Optional argument list; defaults to the process command line.
    @return Zero when all pixel addresses are submitted successfully.
    @throws SystemExit If arguments are invalid or an input/send error occurs.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="image file to send")
    parser.add_argument("--x", type=int, required=True, help="canvas x position")
    parser.add_argument("--y", type=int, required=True, help="canvas y position")
    parser.add_argument(
        "--width",
        type=int,
        help="output width (default: image width)",
    )
    parser.add_argument(
        "--height",
        type=int,
        help="output height (default: image height)",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=100,
        metavar="PERCENT",
        help="scale the selected image size (default: 100%%)",
    )
    parser.add_argument(
        "--fuzz",
        action="store_true",
        help="send pixels in random order instead of row by row",
    )
    parser.add_argument(
        "--fping",
        default="fping",
        help="path to fping executable (default: fping)",
    )
    parser.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        metavar="URL",
        help="server to ask for the canvas size and rate limit "
        f"(default: {DEFAULT_SERVER})",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=DEFAULT_RATE,
        metavar="PIXELS",
        help="most pixels per second, at most the server's limit per /64 from "
        f"/api/config (default: {DEFAULT_RATE})",
    )
    args = parser.parse_args(argv)
    if not (math.isfinite(args.rate) and args.rate > 0):
        parser.error("rate must be a number greater than zero")

    fping = shutil.which(args.fping)
    if fping is None:
        parser.error(f"cannot find fping executable: {args.fping}")
    find_server_settings(args.server)
    if args.rate > MAX_RATE:
        parser.error(f"rate must be at most {MAX_RATE}, the server's limit per /64")

    try:
        with Image.open(args.image) as source:
            source_width, source_height = source.size
            try:
                size, auto_scaled = output_size(
                    source_width,
                    source_height,
                    args.width,
                    args.height,
                    args.scale,
                    args.x,
                    args.y,
                )
            except ValueError as exc:
                parser.error(str(exc))
            if auto_scaled:
                requested_width = round(
                    (args.width if args.width is not None else source_width)
                    * args.scale
                    / 100
                )
                requested_height = round(
                    (args.height if args.height is not None else source_height)
                    * args.scale
                    / 100
                )
                print(
                    f"Warning: requested size "
                    f"{requested_width}x{requested_height} "
                    f"exceeds the available canvas area; scaling down to "
                    f"{size[0]}x{size[1]}.",
                    file=sys.stderr,
                )
            image = resize_image(source, *size)
    except OSError as exc:
        parser.error(f"cannot open image {args.image}: {exc}")

    try:
        addresses = pixel_addresses(image, args.x, args.y, args.fuzz)
        total_pixels = visible_pixel_count(image)
        sent, unreachable_batches = send_addresses(
            addresses,
            fping,
            total_pixels=total_pixels,
            rate=args.rate,
        )
    except OSError as exc:
        parser.error(f"could not run fping: {exc}")
    except RuntimeError as exc:
        parser.error(str(exc))

    print(f"Submitted {sent} pixel pings to Pixelpings.")
    if unreachable_batches:
        print(
            f"fping marked one or more targets unreachable in "
            f"{unreachable_batches} batch(es); verify IPv6 connectivity.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
