#!/usr/bin/env python3
## @file keep_image.py
## @brief Paint an image on the Pixelpings IPv6 canvas and keep it there.
##
## @details The script resizes an input image to fit the canvas (its size is
## read from the server at start, 2560x1440 at the time of writing),
## converts visible pixels to IPv6 ping addresses, and submits them using
## `fping`. Transparent pixels are omitted. With `--live`, the script follows
## the server's live feed and repaints a pixel as soon as it is painted over;
## with `--canvas-url`, it reads a snapshot image again and again and re-sends
## pixels that differ from the image.
##
## @par Processing flow
## 1. `main()` parses the image path, required top-left coordinates, optional
##    output dimensions and scale, the optional random-order flag, and the
##    optional `--source` addresses or interfaces. It resolves the configured
##    `fping` executable and the source addresses before processing the image.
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
##    an interval that keeps it at `--rate` pings per second (default 50,
##    at most the server's limit per /64 from `/api/config`, 750 at the time
##    of writing), and a 100 ms timeout. The progress bar is updated after
##    each chunk and reports submitted addresses, not successful replies.
##    With several `--source` addresses, the chunks are spread over them in
##    turn, and one `fping` per source runs at the same time: each source's
##    /64 has its own rate limit.
## 6. The script prints the total submitted count. Batches that `fping` marks
##    unreachable are summarized as a warning; other nonzero exit statuses
##    and input or process errors are reported as command-line errors.
##
## 7. If `--canvas-url` is given, the script enters a repair loop that runs
##    until interrupted with Ctrl-C. Every `--interval` seconds
##    `fetch_canvas()` downloads a full-canvas snapshot image from that URL,
##    `wrong_pixel_addresses()` compares the image's rectangle in the snapshot
##    against the resized image, and every visible pixel whose color differs
##    by more than `--tolerance` on any channel is submitted again. A failed
##    snapshot download is reported and retried on the next pass. Each pass
##    starts with the next source, so a pixel whose ping a blocked /64 lost
##    goes out through another source in a later pass.
##
## 8. With `--live` instead, `live_loop()` reads the live feed
##    (`read_events()`), keeps a copy of the canvas from its snapshot and
##    `px` batches, and tracks in a `LiveKeeper` which of the image's pixels
##    are wrong. It skips the first full painting: it sends only the pixels
##    the snapshot shows wrong, then every pixel as soon as the feed shows it
##    painted over. A pixel still wrong `RESEND_AFTER` seconds after it was
##    sent goes out again, through the next source. Each round sends at most
##    one batch per source. A `SourceGuard` notes which source sent each
##    pixel: when none of a source's pixels appear for `BLOCK_SECONDS`, the
##    server ignores its /64, and the source rests for `BLOCK_REST_S` (longer
##    after each further block) while the others go on. It prints a summary
##    at most every `REPORT_S` seconds, and warns when pixels are painted over
##    again and again, the sign of another repair loop in the same place.
##
## @par Pixel address encoding
## Addresses use the fixed `PREFIX`, followed by the decimal canvas `x` and
## `y` coordinates, then the red and green channels as two hexadecimal bytes,
## and the blue channel followed by a zero byte. Coordinates are zero-based
## and must remain within the canvas.
"""Paint an image on the Pixelpings IPv6 canvas and keep it there."""

import argparse
import base64
import http.client
import ipaddress
import json
import math
import queue
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops

PREFIX = "2001:678:ed0:1225"  ##< IPv6 address prefix used by Pixelpings.

## The canvas size: the defaults below are replaced at start by the size the
## server reports in `/api/config` (see `find_server_settings()`).
WIDTH = 2560
## Canvas height in pixels; see WIDTH.
HEIGHT = 1440
MAX_SIDE = 4096  ##< Largest canvas side accepted from the server.
BATCH_SIZE = 500  ##< Number of pixel addresses submitted per fping process.

## The server's rate limit per sending /64, in pixels per second; replaced at
## start by the `rate` in `/api/config`.
MAX_RATE = 750
## Default pixels per second from each source, well below the limit: a /64
## that sends a lot is blocked for a while.
DEFAULT_RATE = 50
MAX_SERVER_RATE = 100000  ##< Largest rate limit accepted from the server.
MIN_INTERVAL_MS = 1.0  ##< Shortest interval fping accepts without root, in milliseconds.
PING_TIMEOUT_MS = 100  ##< fping response timeout, in milliseconds.
FETCH_TIMEOUT_S = 15  ##< Canvas snapshot download timeout, in seconds.
DEFAULT_SERVER = "https://pixelpings.ffmuc.net"  ##< Server for `--live`.
READ_TIMEOUT_S = 30  ##< Seconds without live-feed data before reconnecting.
RECONNECT_DELAY_S = 2  ##< Seconds to wait before reconnecting to the feed.
RESEND_AFTER = 2.0  ##< Seconds before a repainted pixel still wrong is sent again.
GATHER_S = 0.2  ##< Seconds to collect live-feed changes before repairing.
REPORT_S = 10.0  ##< Seconds between progress lines of `--live`.
WAR_WINDOW_S = 60.0  ##< Window in which repeated repairs of a pixel are counted.
WAR_REPAIRS = 5  ##< Repairs of one pixel within the window that suggest a repair war.
WAR_WARN_S = 600.0  ##< Seconds between two repair-war warnings.
BLOCK_SECONDS = 20.0  ##< Seconds in which none of a source's pixels appeared ...
BLOCK_PIXELS = 300  ##< ... while at least this many were sent: its /64 is blocked.
FEED_ALIVE_S = 5.0  ##< The feed counts as alive if it showed a change this recently.
BLOCK_REST_S = 7200.0  ##< Seconds a blocked /64 rests; doubled for each further block.
BLOCK_REST_MAX_S = 86400.0  ##< Longest rest of a blocked /64, in seconds.

## Address flags in /proc/net/if_inet6 that make an address unsuitable as a
## source: temporary, DAD failed, deprecated, tentative.
UNUSABLE_ADDRESS_FLAGS = 0x01 | 0x08 | 0x20 | 0x40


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


def interface_address(name: str, table: str | None = None) -> str:
    """Return the global IPv6 address of a network interface (Linux).

    @param name Interface name, such as `vlan30`.
    @param table Contents of /proc/net/if_inet6; read from the system if None.
    @return The first global address that is not temporary, deprecated or
            tentative.
    @throws ValueError If the interface has no such address.
    """
    if table is None:
        try:
            table = Path("/proc/net/if_inet6").read_text()
        except OSError:
            raise ValueError(f"cannot list the addresses of {name}; give an address "
                             "instead") from None
    for line in table.splitlines():
        fields = line.split()
        if len(fields) != 6 or fields[5] != name:
            continue
        address, _, _, scope, flags, _ = fields
        if int(scope, 16) == 0 and not int(flags, 16) & UNUSABLE_ADDRESS_FLAGS:
            return str(ipaddress.IPv6Address(bytes.fromhex(address)))
    raise ValueError(f"interface {name} has no usable global IPv6 address")


def resolve_sources(values: Iterable[str], table: str | None = None) -> list[str]:
    """Turn `--source` values into IPv6 source addresses.

    @param values Each an IPv6 address, an interface name, or several of
           those separated by commas.
    @param table Contents of /proc/net/if_inet6, for tests.
    @return The addresses, without duplicates, in the order given.
    @throws ValueError If a value is neither an address nor an interface
            with a usable address.
    """
    sources: list[str] = []
    for value in values:
        for text in filter(None, (part.strip() for part in value.split(","))):
            try:
                address = str(ipaddress.IPv6Address(text))
            except ValueError:
                address = interface_address(text, table)
            if address not in sources:
                sources.append(address)
    return sources


def pixel_address(x: int, y: int, rgb: tuple[int, int, int]) -> str:
    """Encode a canvas coordinate and RGB color as a Pixelpings IPv6 address.

    @param x Zero-based horizontal canvas coordinate.
    @param y Zero-based vertical canvas coordinate.
    @param rgb Red, green, and blue channel values, each from 0 to 255.
    @return The formatted IPv6 address for the requested pixel.
    """
    red, green, blue = rgb
    return f"{PREFIX}:{x}:{y}:{red:02x}{green:02x}:{blue:02x}00"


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


def fetch_canvas(url: str) -> Image.Image:
    """Download a snapshot of the whole canvas.

    @param url URL returning the current canvas as an image file.
    @return The snapshot in RGB mode, exactly WIDTH x HEIGHT pixels.
    @throws OSError If the download fails or the data is not an image.
    @throws ValueError If the snapshot does not have the canvas dimensions.
    """
    request = urllib.request.Request(
        url,
        headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_S) as response:
        data = response.read()
    with Image.open(BytesIO(data)) as snapshot:
        canvas = snapshot.convert("RGB")
    if canvas.size != (WIDTH, HEIGHT):
        raise ValueError(
            f"canvas snapshot is {canvas.width}x{canvas.height}, "
            f"expected {WIDTH}x{HEIGHT}"
        )
    return canvas


def wrong_pixel_addresses(
    image: Image.Image,
    canvas: Image.Image,
    x: int = 0,
    y: int = 0,
    tolerance: int = 0,
) -> list[str]:
    """Collect addresses for visible pixels the canvas shows incorrectly.

    @param image Resized RGBA image that should be on the canvas.
    @param canvas Full-canvas RGB snapshot from `fetch_canvas()`.
    @param x Horizontal canvas offset of the image.
    @param y Vertical canvas offset of the image.
    @param tolerance Largest per-channel difference still treated as correct.
    @return Addresses, row by row, of the pixels that need to be sent again.
    """
    rgba = image.convert("RGBA")
    target = rgba.convert("RGB")
    region = canvas.crop((x, y, x + rgba.width, y + rgba.height))
    red, green, blue = ImageChops.difference(target, region).split()
    worst = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    wrong = worst.point(lambda value: 255 if value > tolerance else 0)
    visible = rgba.getchannel("A").point(lambda value: 255 if value else 0)
    mask = ImageChops.multiply(wrong, visible)

    bbox = mask.getbbox()
    if bbox is None:
        return []
    left, top, right, bottom = bbox
    mask_pixels = mask.load()
    target_pixels = target.load()
    assert mask_pixels is not None and target_pixels is not None
    return [
        pixel_address(x + local_x, y + local_y, target_pixels[local_x, local_y])
        for local_y in range(top, bottom)
        for local_x in range(left, right)
        if mask_pixels[local_x, local_y]
    ]


def decode_snapshot(png: bytes) -> bytes:
    """Decode a live-feed canvas snapshot to RGB bytes.

    @param png Image of the whole canvas.
    @return WIDTH * HEIGHT * 3 bytes.
    @throws ValueError If the image cannot be read, or has another size.
    """
    try:
        with Image.open(BytesIO(png)) as snapshot:
            if snapshot.size != (WIDTH, HEIGHT):
                width, height = snapshot.size
                raise ValueError(
                    f"snapshot is {width}x{height}, expected {WIDTH}x{HEIGHT}; "
                    "the canvas size changed, restart the script")
            return snapshot.convert("RGB").tobytes()
    except OSError as exc:
        raise ValueError(f"unreadable snapshot: {exc}") from exc


def read_events(server: str, events: queue.Queue, stop: threading.Event) -> None:
    """Read the live feed and queue snapshots and `px` batches.

    Runs until `stop` is set. Queues `(kind, value)`: `"snapshot"` with RGB
    bytes, `"px"` with the batch data (3 bytes of pixel index and 3 of
    colour per pixel), or `"error"` with a message; after an error it
    reconnects.

    @param server Server base URL.
    @param events Queue that receives the results.
    @param stop Set to end the thread.
    """
    url = server.rstrip("/") + "/api/events"
    while not stop.is_set():
        try:
            request = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
            with urllib.request.urlopen(request, timeout=READ_TIMEOUT_S) as stream:
                event, data = "", []
                for raw in stream:
                    if stop.is_set():
                        return
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif not line:
                        if event == "reset":
                            break
                        if event in ("px", "snapshot") and data:
                            payload = base64.b64decode("".join(data))
                            if event == "px":
                                events.put(("px", payload))
                            else:
                                try:
                                    events.put(("snapshot", decode_snapshot(payload)))
                                except ValueError as exc:
                                    events.put(("error", str(exc)))
                        event, data = "", []
            if not stop.is_set():
                events.put(("error", "stream ended; reconnecting"))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            events.put(("error", f"connection lost: {exc!r}; reconnecting"))
        except Exception as exc:  # pylint: disable=broad-except
            # The reader must never die: without it the repairs stop.
            events.put(("error", f"unexpected error: {exc!r}; reconnecting"))
        stop.wait(RECONNECT_DELAY_S)


class LiveKeeper:
    """Track which pixels of an image the live canvas shows wrong."""

    def __init__(self, image: Image.Image, x: int, y: int, tolerance: int = 0) -> None:
        """Prepare the image's visible pixels.

        @param image Resized RGBA image that should be on the canvas.
        @param x Horizontal canvas offset of the image.
        @param y Vertical canvas offset of the image.
        @param tolerance Largest per-channel difference still treated as correct.
        """
        rgba = image.convert("RGBA")
        pixels = rgba.load()
        assert pixels is not None
        ## Canvas pixel index -> colour, for every visible pixel of the image.
        self.target: dict[int, tuple[int, int, int]] = {}
        for local_y in range(rgba.height):
            for local_x in range(rgba.width):
                red, green, blue, alpha = pixels[local_x, local_y]
                if alpha:
                    self.target[(y + local_y) * WIDTH + x + local_x] = (red, green, blue)
        ## Accepted difference per channel.
        self.tolerance = tolerance
        ## Copy of the canvas, once known.
        self.mirror: bytearray | None = None
        ## Image pixels the canvas shows wrong.
        self.wrong: set[int] = set()
        ## Pixel index -> time it was last sent.
        self.sent: dict[int, float] = {}
        ## Pixel index -> source it was last sent from, until it is correct.
        self.sender: dict[int, str | None] = {}
        ## Sources of the sent pixels that turned correct since the list was
        ## last emptied, one entry per pixel; `live_loop()` empties it.
        self.arrivals: list[str | None] = []

    def _check(self, position: int) -> None:
        """Update `wrong` for one image pixel from the mirror.

        @param position Canvas pixel index of one of the image's pixels.
        """
        mirror = self.mirror
        index = 3 * position
        if any(abs(mirror[index + channel] - value) > self.tolerance
               for channel, value in enumerate(self.target[position])):
            self.wrong.add(position)
        else:
            self.wrong.discard(position)
            self.sent.pop(position, None)
            if position in self.sender:
                self.arrivals.append(self.sender.pop(position))

    def load(self, rgb: bytes) -> None:
        """Take a full snapshot of the canvas.

        @param rgb WIDTH * HEIGHT * 3 bytes of the canvas, row by row.
        """
        self.mirror = bytearray(rgb)
        self.wrong.clear()
        for position in self.target:
            self._check(position)

    def apply(self, data: bytes) -> None:
        """Apply a live-feed `px` batch to the mirror.

        @param data Decoded event data: 3 bytes of pixel index and 3 of colour per pixel.
        """
        mirror, target = self.mirror, self.target
        if mirror is None:
            return
        for offset in range(0, len(data) - 5, 6):
            position = int.from_bytes(data[offset:offset + 3], "big")
            if 3 * position + 3 > len(mirror):
                continue
            mirror[3 * position:3 * position + 3] = data[offset + 3:offset + 6]
            if position in target:
                self._check(position)

    def due(self, now: float, limit: int | None = None) -> list[int]:
        """Return the wrong pixels to send now, and note them as sent.

        A pixel sent less than RESEND_AFTER seconds ago is left alone: its
        repaint may not have shown up in the feed yet.

        @param now Monotonic time.
        @param limit Most pixels to return; the others wait for a later call.
        @return Canvas pixel indexes, in order.
        """
        positions = sorted(
            position for position in self.wrong
            if now - self.sent.get(position, -RESEND_AFTER) >= RESEND_AFTER
        )[:limit]
        for position in positions:
            self.sent[position] = now
        return positions

    def addresses(self, positions: Iterable[int]) -> list[str]:
        """Return the ping addresses that paint these pixels correctly.

        @param positions Canvas pixel indexes of the image's pixels.
        @return One IPv6 address per pixel.
        """
        return [
            pixel_address(position % WIDTH, position // WIDTH, self.target[position])
            for position in positions
        ]


def source_name(source: str | None) -> str:
    """Name a source address in messages.

    @param source Source address, or None for the system's choice.
    @return The address, or a description of the system's choice.
    """
    return source or "the default address"


class SourceGuard:
    """Notice sources whose /64 the server ignores, and let them rest.

    The server sometimes stops painting the pixels of a /64 for a while,
    though it still answers its pings, and blocks it sooner and for longer
    when it keeps sending. A source counts as blocked when none of the
    pixels it sent appeared in the live feed for BLOCK_SECONDS, while it
    sent at least BLOCK_PIXELS and the feed showed other changes. It then
    rests for BLOCK_REST_S, twice as long for each further block in this
    run, at most BLOCK_REST_MAX_S; nothing is sent from it while it rests.
    """

    def __init__(self, sources: Sequence[str | None], rest: float = BLOCK_REST_S) -> None:
        """Start with every source in use.

        @param sources Source addresses; None stands for the system's choice.
        @param rest Seconds of the first rest of a blocked source.
        """
        ## All sources, in the order given.
        self.sources = list(sources)
        ## Seconds of the first rest.
        self.rest = rest
        ## Source -> pixels sent from it since one of its pixels last appeared.
        self.unseen: dict[str | None, int] = dict.fromkeys(self.sources, 0)
        ## Source -> time the first of those pixels was sent, or None.
        self.unseen_since: dict[str | None, float | None] = dict.fromkeys(self.sources)
        ## Source -> time until which it rests.
        self.until: dict[str | None, float] = dict.fromkeys(self.sources, 0.0)
        ## Source -> number of times it was blocked.
        self.blocks: dict[str | None, int] = dict.fromkeys(self.sources, 0)

    def active(self, now: float) -> list[str | None]:
        """Return the sources not resting, in the order given.

        @param now Monotonic time.
        @return The sources that may send now.
        """
        return [source for source in self.sources if now >= self.until[source]]

    def resting(self, now: float) -> list[str | None]:
        """Return the sources that rest now.

        @param now Monotonic time.
        @return The resting sources, in the order given.
        """
        return [source for source in self.sources if now < self.until[source]]

    def sent(self, source: str | None, count: int, now: float) -> None:
        """Note pixels sent from a source.

        @param source The source they were sent from.
        @param count Number of pixels.
        @param now Monotonic time once they were sent.
        """
        if self.unseen_since[source] is None:
            self.unseen_since[source] = now
        self.unseen[source] += count

    def arrived(self, source: str | None) -> None:
        """Note that a pixel sent from a source appeared on the canvas.

        @param source The source it was sent from.
        """
        if source in self.unseen:
            self.unseen[source] = 0
            self.unseen_since[source] = None

    def check(self, now: float, feed_alive: bool) -> list[tuple[str | None, int, float, float]]:
        """Find the sources that are blocked now, and let them rest.

        @param now Monotonic time.
        @param feed_alive Whether the live feed showed changes recently; a
               quiet feed proves nothing.
        @return One (source, pixels unseen, seconds unseen, seconds of rest)
                per source found blocked.
        """
        found = []
        for source in self.active(now):
            since = self.unseen_since[source]
            if (feed_alive and since is not None and self.unseen[source] >= BLOCK_PIXELS
                    and now - since >= BLOCK_SECONDS):
                self.blocks[source] += 1
                rest = min(self.rest * 2 ** (self.blocks[source] - 1), BLOCK_REST_MAX_S)
                self.until[source] = now + rest
                found.append((source, self.unseen[source], now - since, rest))
                self.unseen[source], self.unseen_since[source] = 0, None
        return found


def live_loop(
    image: Image.Image,
    x: int,
    y: int,
    fping: str,
    server: str,
    tolerance: int,
    fuzz: bool,
    sources: Sequence[str | None] = (None,),
    events: queue.Queue | None = None,
    stop: threading.Event | None = None,
    rate: float = DEFAULT_RATE,
    guard: SourceGuard | None = None,
) -> None:
    """Keep the image on the canvas by following the live feed.

    Runs until interrupted, or until `stop` is set. Each round sends at most
    one batch per source, so that a blocked source is noticed and left out
    (`SourceGuard`) also during a long first painting.

    @param image Resized RGBA image that should be on the canvas.
    @param x Horizontal canvas offset of the image.
    @param y Vertical canvas offset of the image.
    @param fping Path to the fping executable.
    @param server Server base URL.
    @param tolerance Largest per-channel difference still treated as correct.
    @param fuzz Send each round's repairs in random order.
    @param sources Source addresses to spread the pings over; None lets the
           system choose.
    @param events Queue of live-feed events; if None, a reader thread for
           `server` fills a new one.
    @param stop Set to end the loop; also ends the reader thread.
    @param rate Most pixels per second from each source.
    @param guard Tracks blocked sources; if None, one for `sources` is made.
    @throws OSError If the fping process cannot be started.
    @throws RuntimeError If fping exits with an unexpected status.
    """
    stop = stop or threading.Event()
    if events is None:
        events = queue.Queue()
        threading.Thread(target=read_events, args=(server, events, stop),
                         daemon=True).start()
    keeper = LiveKeeper(image, x, y, tolerance)
    guard = guard or SourceGuard(sources)
    rounds = 0
    was_clean = False
    repaired = 0  # pixels repaired since the last progress line
    painting: set[int] = set()  # pixels of the first painting not sent yet
    paint_total, paint_shown = 0, -1
    progress_open = False  # a progress bar line is waiting for its end
    last_report = time.monotonic()
    last_px = -math.inf  # time the feed last showed changes
    war_start, war_counts = last_report, {}
    last_warning = -WAR_WARN_S
    resting: set[str | None] = set()
    all_resting = False

    def note(message: str, error: bool = False) -> None:
        """Print a line, ending an unfinished progress bar first.

        @param message The line to print.
        @param error Print it on stderr instead of stdout.
        """
        nonlocal progress_open
        if progress_open:
            sys.stderr.write("\n")
            progress_open = False
        print(message, file=sys.stderr if error else sys.stdout)

    def clock(seconds: float) -> str:
        """Return the wall-clock time some seconds from now.

        @param seconds Seconds from now.
        @return The time as HH:MM.
        """
        return time.strftime("%H:%M", time.localtime(time.time() + seconds))

    try:
        while not stop.is_set():
            try:
                kind, value = events.get(timeout=GATHER_S)
            except queue.Empty:
                kind, value = "", None
            while kind:
                if kind == "snapshot":
                    first = keeper.mirror is None
                    keeper.load(value)
                    if first:
                        painting = set(keeper.wrong)
                        paint_total = len(painting)
                        note(f"Live feed connected: {len(keeper.wrong)} of "
                             f"{len(keeper.target)} pixel(s) to paint.")
                elif kind == "px":
                    keeper.apply(value)
                    last_px = time.monotonic()
                elif kind == "error":
                    note(f"Warning: live feed: {value}", error=True)
                try:
                    kind, value = events.get_nowait()
                except queue.Empty:
                    kind = ""
            if keeper.mirror is None:
                continue

            for source in keeper.arrivals:
                guard.arrived(source)
            keeper.arrivals.clear()
            now = time.monotonic()
            for source, unseen, seconds, rest in guard.check(now, now - last_px < FEED_ALIVE_S):
                note(f"Warning: none of the last {unseen} pixel(s) sent from "
                     f"{source_name(source)} appeared in {seconds:.0f} s, while the "
                     "live feed shows other changes: the server ignores this /64. "
                     f"Resting it for {rest / 3600:g} h, until {clock(rest)}.",
                     error=True)
            now_resting = set(guard.resting(now))
            for source in guard.sources:
                if source in resting and source not in now_resting:
                    note(f"[{time.strftime('%H:%M:%S')}] Sending from "
                         f"{source_name(source)} again after its rest.")
            resting = now_resting
            active = guard.active(now)
            if not active:
                if not all_resting:
                    wait = min(guard.until.values()) - now
                    note("Warning: every source is resting; nothing is sent until "
                         f"{clock(wait)}. Add another /64 with --source to go on "
                         "sooner.", error=True)
                    all_resting = True
                continue
            all_resting = False

            shift = rounds % len(active)
            order = active[shift:] + active[:shift]
            positions = keeper.due(now, len(order) * BATCH_SIZE)
            if positions:
                if fuzz:
                    random.shuffle(positions)
                rounds += 1
                fresh = painting.intersection(positions)
                if now - war_start >= WAR_WINDOW_S:
                    war_start, war_counts = now, {}
                for position in positions:
                    if position not in fresh:
                        war_counts[position] = war_counts.get(position, 0) + 1
                fighting = sum(count >= WAR_REPAIRS for count in war_counts.values())
                if fighting and now - last_warning >= WAR_WARN_S:
                    last_warning = now
                    note(f"Warning: {fighting} pixel(s) were painted over "
                         f"{WAR_REPAIRS} or more times within a minute. Another "
                         "repair loop probably keeps this area; two loops repaint "
                         "each other forever. Consider moving the image.",
                         error=True)
                # send_addresses() gives batch i to order[i]: note who sends what.
                senders = [order[(index // BATCH_SIZE) % len(order)]
                           for index in range(len(positions))]
                keeper.sender.update(zip(positions, senders))
                send_addresses(keeper.addresses(positions), fping, sources=order,
                               rate=rate)
                done = time.monotonic()
                for source in order:
                    count = senders.count(source)
                    if count:
                        guard.sent(source, count, done)
                painting -= fresh
                repaired += len(positions) - len(fresh)
                was_clean = False

            if paint_total and paint_shown < paint_total:
                painting &= keeper.wrong  # painted meanwhile, by someone else
                painted = paint_total - len(painting)
                if painted != paint_shown:
                    write_progress(painted, paint_total)
                    paint_shown = painted
                    progress_open = painted < paint_total
            now = time.monotonic()
            stamp = time.strftime("%H:%M:%S")
            if repaired and now - last_report >= REPORT_S and not progress_open:
                state = ("the image is intact" if not keeper.wrong
                         else f"{len(keeper.wrong)} pixel(s) wrong now")
                note(f"[{stamp}] Repaired {repaired} pixel(s) in the last "
                     f"{now - last_report:.0f} s; {state}.")
                repaired, last_report = 0, now
            elif not keeper.wrong and not was_clean and not repaired:
                note(f"[{stamp}] Canvas matches the image; watching.")
                was_clean, last_report = True, now
    finally:
        if progress_open:
            sys.stderr.write("\n")
        stop.set()


def repair_loop(
    image: Image.Image,
    x: int,
    y: int,
    fping: str,
    canvas_url: str,
    interval: float,
    tolerance: int,
    fuzz: bool,
    sources: Sequence[str | None] = (None,),
    rate: float = DEFAULT_RATE,
) -> None:
    """Repeatedly compare the canvas with the image and re-send wrong pixels.

    Runs until interrupted. Snapshot download failures are reported and the
    pass is skipped.

    @param image Resized RGBA image that should be on the canvas.
    @param x Horizontal canvas offset of the image.
    @param y Vertical canvas offset of the image.
    @param fping Path to the fping executable.
    @param canvas_url URL returning the current canvas as an image file.
    @param interval Seconds to wait before each canvas read.
    @param tolerance Largest per-channel difference still treated as correct.
    @param fuzz Send the repairs of each pass in random order.
    @param sources Source addresses to spread the pings over; None lets the
           system choose.
    @param rate Most pixels per second from each source.
    @throws OSError If the fping process cannot be started.
    @throws RuntimeError If fping exits with an unexpected status.
    """
    was_clean = False
    passes = 0
    while True:
        time.sleep(interval)
        try:
            canvas = fetch_canvas(canvas_url)
        except (OSError, ValueError) as exc:
            print(f"Warning: could not read canvas: {exc}", file=sys.stderr)
            continue
        addresses = wrong_pixel_addresses(image, canvas, x, y, tolerance)
        stamp = time.strftime("%H:%M:%S")
        if not addresses:
            if not was_clean:
                print(f"[{stamp}] Canvas matches the image; watching.")
            was_clean = True
            continue
        was_clean = False
        if fuzz:
            random.shuffle(addresses)
        print(f"[{stamp}] {len(addresses)} wrong pixel(s); re-sending.")
        passes += 1
        send_addresses(addresses, fping, total_pixels=len(addresses),
                       sources=sources, first=passes, rate=rate)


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


def ping_interval_ms(rate: float) -> float:
    """Return the fping interval that keeps one source at or below a rate.

    fping 5 accepts fractional intervals. The interval is a minimum: in
    practice fping sends somewhat slower, about 610 pings per second at
    1.333 ms.

    @param rate Pixels per second.
    @return Milliseconds between two pings, rounded up to whole
            microseconds, at least MIN_INTERVAL_MS.
    """
    return max(MIN_INTERVAL_MS, math.ceil(1_000_000 / rate) / 1000)


def send_addresses(
    addresses: Iterable[str],
    fping: str,
    total_pixels: int | None = None,
    sources: Sequence[str | None] = (None,),
    first: int = 0,
    rate: float = DEFAULT_RATE,
) -> tuple[int, int]:
    """Submit pixel addresses to fping in batches.

    Batches go to the sources in turn. With more than one source, one fping
    per source runs at the same time, so each source's /64 sends at its own
    rate limit.

    @param addresses Iterable of encoded Pixelpings IPv6 addresses.
    @param fping Path to the fping executable.
    @param total_pixels Optional total used to display a progress bar.
    @param sources Source addresses (`fping --src`); None lets the system
           choose.
    @param first Index of the source that gets the first batch; it is taken
           modulo the number of sources.
    @param rate Most pixels per second from each source.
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
    sources = list(sources) or [None]
    shift = first % len(sources)
    sources = sources[shift:] + sources[:shift]

    def run(batch: list[str], source: str | None) -> subprocess.CompletedProcess:
        """Run one fping process for a batch.

        @param batch Addresses to ping.
        @param source Source address, or None to let the system choose.
        @return The finished fping process.
        """
        return subprocess.run(
            command + ([f"--src={source}"] if source else []),
            input="\n".join(batch) + "\n",
            text=True,
            capture_output=True,
            check=False,
        )

    def rounds() -> Iterator[list[list[str]]]:
        """Group the batches into rounds of one batch per source.

        @return Iterator over the rounds.
        """
        group: list[list[str]] = []
        for batch in batches(addresses):
            group.append(batch)
            if len(group) == len(sources):
                yield group
                group = []
        if group:
            yield group

    progress_started = False
    try:
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            for group in rounds():
                results = list(pool.map(run, group, sources))
                for batch, result in zip(group, results):
                    sent += len(batch)
                    if result.returncode == 1:
                        unreachable_batches += 1
                    elif result.returncode != 0:
                        detail = result.stderr.strip() or result.stdout.strip()
                        message = detail or f"fping exited with status {result.returncode}"
                        raise RuntimeError(message)
                if total_pixels is not None:
                    write_progress(sent, total_pixels)
                    progress_started = True
    finally:
        if progress_started and total_pixels is not None and sent < total_pixels:
            sys.stderr.write("\n")

    return sent, unreachable_batches


def main(argv: list[str] | None = None) -> int:
    """Parse command-line options and send the selected image.

    @param argv Optional argument list; defaults to the process command line.
    @return Zero when all pixel addresses are submitted successfully, or when
            the repair loop is stopped with Ctrl-C.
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
        "--source",
        action="append",
        default=[],
        metavar="ADDRESS|INTERFACE",
        help="send pings from this IPv6 address, or from the global address of "
        "this interface (Linux); repeat it, or separate values with commas, to "
        "spread the pings over several /64s, each with its own rate limit "
        "(default: chosen by the system)",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=DEFAULT_RATE,
        metavar="PIXELS",
        help="most pixels per second from each source, at most the server's "
        "limit per /64 from /api/config; sending slower delays the blocks the "
        f"server puts on a /64 that sends a lot (default: {DEFAULT_RATE})",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="keep the image by following the server's live feed: repaint "
        "pixels as soon as they are painted over (no snapshot URL needed)",
    )
    parser.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        metavar="URL",
        help="server for --live, and to ask for the canvas size "
        f"(default: {DEFAULT_SERVER})",
    )
    parser.add_argument(
        "--canvas-url",
        metavar="URL",
        help="URL of a full-canvas snapshot image; when given, keep reading "
        "the canvas after sending and re-send wrong pixels until interrupted",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5,
        metavar="SECONDS",
        help="seconds to wait before each canvas read (default: 5)",
    )
    parser.add_argument(
        "--tolerance",
        type=int,
        default=0,
        metavar="LEVELS",
        help="per-channel color difference still accepted as correct, "
        "0-255 (default: 0; raise it for lossy snapshots such as JPEG)",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("interval must be a finite number greater than zero")
    if not 0 <= args.tolerance <= 255:
        parser.error("tolerance must be between 0 and 255")
    if not (math.isfinite(args.rate) and args.rate > 0):
        parser.error("rate must be a number greater than zero")
    if args.live and args.canvas_url:
        parser.error("use either --live or --canvas-url")

    fping = shutil.which(args.fping)
    if fping is None:
        parser.error(f"cannot find fping executable: {args.fping}")
    find_server_settings(args.server)
    if args.rate > MAX_RATE:
        parser.error(f"rate must be at most {MAX_RATE}, the server's limit per /64")
    try:
        sources: list[str | None] = resolve_sources(args.source) or [None]
    except ValueError as exc:
        parser.error(str(exc))
    if sources != [None]:
        print(f"Sending from {len(sources)} source(s), at most {args.rate:g} "
              f"pixels per second each: {', '.join(sources)}.")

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

    if args.live:
        print(f"Following the live feed of {args.server}; press Ctrl-C to stop.")
        try:
            live_loop(image, args.x, args.y, fping, args.server, args.tolerance,
                      args.fuzz, sources, rate=args.rate)
        except KeyboardInterrupt:
            print("\nStopped watching.", file=sys.stderr)
        except OSError as exc:
            parser.error(f"could not run fping: {exc}")
        except RuntimeError as exc:
            parser.error(str(exc))
        return 0

    try:
        addresses = pixel_addresses(image, args.x, args.y, args.fuzz)
        total_pixels = visible_pixel_count(image)
        sent, unreachable_batches = send_addresses(
            addresses,
            fping,
            total_pixels=total_pixels,
            sources=sources,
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

    if args.canvas_url:
        print(
            f"Watching {args.canvas_url} every {args.interval:g} s; "
            f"press Ctrl-C to stop."
        )
        try:
            repair_loop(
                image,
                args.x,
                args.y,
                fping,
                args.canvas_url,
                args.interval,
                args.tolerance,
                args.fuzz,
                sources,
                args.rate,
            )
        except KeyboardInterrupt:
            print("\nStopped watching.", file=sys.stderr)
        except OSError as exc:
            parser.error(f"could not run fping: {exc}")
        except RuntimeError as exc:
            parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())