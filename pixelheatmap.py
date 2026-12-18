#!/usr/bin/env python3
## @file pixelheatmap.py
## @brief Measure Pixelpings canvas activity, list quiet pixels and save a
## heatmap.
##
## @details The script watches the Pixelpings live feed for a while (30
## minutes by default) and counts how often each canvas pixel is painted.
## It then prints the quietest pixels, which suit `pixelmorsesender.py`, and
## saves a heatmap of the canvas as a PNG.
##
## @par Processing flow
## 1. `main()` parses the options and calls `record()`, which reads the
##    Server-Sent Events stream at `<server>/api/events` until the time is
##    up or Ctrl-C is pressed. Each `px` event is a batch of 6-byte entries:
##    a 3-byte pixel index `y * WIDTH + x` and the RGB colour. `record()` adds
##    one to the pixel's counter for every entry, so repainting a pixel in
##    the same colour counts too. After a connection error or a `reset` it
##    reconnects and keeps counting.
## 2. `quiet_pixels()` takes the pixels that were never painted and ranks
##    them by their distance to the nearest painted pixel, measured by
##    `distance_to_activity()`. The quietest pixels are picked greedily, at
##    least `--separation` pixels apart, so the list does not all come from
##    one empty area.
## 3. `heatmap_rows()` colours each pixel by its count and `write_png()`
##    saves the image.
##
## @par Heatmap colours
## Pixels that were never painted are white. Painted pixels follow a
## gradient from green (least active) through blue (middle) to red (most
## active). The position on the gradient is `log(1 + count) /
## log(1 + highest count)`, so a few very busy pixels do not push everything
## else to green.
##
## @par Quietness
## The distance is a 3-4 chamfer distance, a close approximation of the
## straight-line distance in pixels. A pixel far from all activity is less
## likely to be painted over while it is used for Morse code. Activity
## outside the recording window is unknown, so a longer recording gives a
## more reliable list.
"""Measure Pixelpings canvas activity, list quiet pixels and save a heatmap."""

import argparse
import base64
import http.client
import json
import math
import struct
import sys
import time
import urllib.request
import zlib
from array import array
from pathlib import Path

DEFAULT_SERVER = "https://pixelpings.ffmuc.net"  ##< Pixelpings server URL.

## The canvas size: the defaults below are replaced at start by the size the
## server reports in `/api/config` (see `find_canvas_size()`).
WIDTH = 2560
## Canvas height in pixels; see WIDTH.
HEIGHT = 1440
MAX_SIDE = 4096  ##< Largest canvas side accepted from the server.
CONFIG_TIMEOUT_S = 15  ##< Timeout for reading `/api/config`, in seconds.
DEFAULT_MINUTES = 30.0  ##< Default recording time in minutes.
DEFAULT_TOP = 10  ##< Default number of quiet pixels to list.
DEFAULT_SEPARATION = 50  ##< Default minimum distance between listed pixels.
DIFF_ENTRY = 6  ##< Bytes per pixel entry in a `px` event.
READ_TIMEOUT = 30.0  ##< Seconds without data before the stream is reopened.
RECONNECT_DELAY = 2.0  ##< Seconds to wait before reconnecting.
PROGRESS_INTERVAL = 2.0  ##< Seconds between progress line updates.

NONE_COLOUR = (255, 255, 255)  ##< Heatmap colour of pixels never painted.
LOW_COLOUR = (0, 200, 0)  ##< Heatmap colour of the least active pixels.
MID_COLOUR = (0, 0, 255)  ##< Heatmap colour of middle activity.
HIGH_COLOUR = (255, 0, 0)  ##< Heatmap colour of the most active pixels.

STRAIGHT = 3  ##< Chamfer cost of a horizontal or vertical step.
DIAGONAL = 4  ##< Chamfer cost of a diagonal step.
FAR = 1 << 30  ##< Distance placeholder for "no activity found yet".


def count_diff(data: bytes, counts: array) -> int:
    """Add one to the counter of every pixel in a `px` batch.

    @param data Decoded `px` event data: 6-byte entries of a 3-byte pixel
                index and an RGB colour.
    @param counts Per-pixel counters, indexed by `y * WIDTH + x`.
    @return Number of entries counted; entries outside the canvas are
            skipped.
    """
    size = len(counts)
    counted = 0
    for i in range(0, len(data) - DIFF_ENTRY + 1, DIFF_ENTRY):
        index = data[i] << 16 | data[i + 1] << 8 | data[i + 2]
        if index < size:
            counts[index] += 1
            counted += 1
    return counted


def record(server: str, seconds: float, counts: array) -> tuple[float, int]:
    """Count pixel updates from the live feed for a period of time.

    Stops early, without raising, when interrupted with Ctrl-C. A progress
    line on stderr shows the time left, the updates and the active pixels.

    @param server Server base URL.
    @param seconds Recording time in seconds.
    @param counts Per-pixel counters to add to.
    @return A pair of the time actually recorded, in seconds, and the
            number of updates counted.
    """
    url = server.rstrip("/") + "/api/events"
    start = time.monotonic()
    deadline = start + seconds
    updates = 0
    next_progress = start
    try:
        while time.monotonic() < deadline:
            try:
                request = urllib.request.Request(
                    url, headers={"Accept": "text/event-stream"}
                )
                with urllib.request.urlopen(request, timeout=READ_TIMEOUT) as stream:
                    event, data = "", []
                    for raw in stream:
                        now = time.monotonic()
                        if now >= deadline:
                            break
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:"):
                            if event == "px":
                                data.append(line[5:].strip())
                        elif not line:
                            if event == "reset":
                                break
                            if event == "px" and data:
                                updates += count_diff(
                                    base64.b64decode("".join(data)), counts
                                )
                            event, data = "", []
                        if now >= next_progress:
                            write_progress(deadline - now, updates, counts)
                            next_progress = now + PROGRESS_INTERVAL
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"\nWarning: connection lost: {exc}; reconnecting.\n")
                time.sleep(RECONNECT_DELAY)
    except KeyboardInterrupt:
        sys.stderr.write("\nStopped early; analysing what was recorded.")
    sys.stderr.write("\n")
    return min(time.monotonic(), deadline) - start, updates


def write_progress(left: float, updates: int, counts: array) -> None:
    """Show the recording progress on one stderr line.

    Counting the active pixels scans all counters, which takes a moment, so
    this is called only every PROGRESS_INTERVAL seconds.

    @param left Seconds of recording left.
    @param updates Updates counted so far.
    @param counts Per-pixel counters.
    """
    active = len(counts) - counts.count(0)
    minutes, secs = divmod(int(max(left, 0)), 60)
    sys.stderr.write(
        f"\rRecording: {minutes:02d}:{secs:02d} left, {updates} updates, "
        f"{active} pixels active   "
    )
    sys.stderr.flush()


def distance_to_activity(counts: array, width: int, height: int) -> array:
    """Compute each pixel's distance to the nearest painted pixel.

    Uses a two-pass 3-4 chamfer distance transform. Painted pixels get 0.

    @param counts Per-pixel counters, indexed by `y * width + x`.
    @param width Canvas width.
    @param height Canvas height.
    @return Distances in chamfer units (STRAIGHT per pixel), indexed like
            `counts`; FAR everywhere if no pixel was painted.
    """
    dist = array("I", (0 if count else FAR for count in counts))
    for y in range(height):
        row = y * width
        for x in range(width):
            i = row + x
            d = dist[i]
            if not d:
                continue
            if x and dist[i - 1] + STRAIGHT < d:
                d = dist[i - 1] + STRAIGHT
            if y:
                up = i - width
                if dist[up] + STRAIGHT < d:
                    d = dist[up] + STRAIGHT
                if x and dist[up - 1] + DIAGONAL < d:
                    d = dist[up - 1] + DIAGONAL
                if x + 1 < width and dist[up + 1] + DIAGONAL < d:
                    d = dist[up + 1] + DIAGONAL
            dist[i] = d
    for y in range(height - 1, -1, -1):
        row = y * width
        for x in range(width - 1, -1, -1):
            i = row + x
            d = dist[i]
            if not d:
                continue
            if x + 1 < width and dist[i + 1] + STRAIGHT < d:
                d = dist[i + 1] + STRAIGHT
            if y + 1 < height:
                down = i + width
                if dist[down] + STRAIGHT < d:
                    d = dist[down] + STRAIGHT
                if x + 1 < width and dist[down + 1] + DIAGONAL < d:
                    d = dist[down + 1] + DIAGONAL
                if x and dist[down - 1] + DIAGONAL < d:
                    d = dist[down - 1] + DIAGONAL
            dist[i] = d
    return dist


def quiet_pixels(
    counts: array,
    width: int,
    height: int,
    top: int,
    separation: int,
) -> list[tuple[int, int, float]]:
    """Pick the pixels farthest from any activity.

    Only pixels that were never painted qualify. They are taken in order of
    distance, skipping any closer than `separation` to one already picked.

    @param counts Per-pixel counters, indexed by `y * width + x`.
    @param width Canvas width.
    @param height Canvas height.
    @param top Number of pixels to pick.
    @param separation Minimum distance in pixels between picked pixels.
    @return Up to `top` `(x, y, distance)` tuples, quietest first. The
            distance is in pixels, or `math.inf` if nothing was painted.
    """
    dist = distance_to_activity(counts, width, height)
    order = sorted(
        (i for i in range(len(dist)) if dist[i]),
        key=dist.__getitem__,
        reverse=True,
    )
    picked: list[tuple[int, int, float]] = []
    limit = separation * separation
    for i in order:
        y, x = divmod(i, width)
        if all((x - px) ** 2 + (y - py) ** 2 >= limit for px, py, _ in picked):
            d = dist[i]
            picked.append((x, y, math.inf if d >= FAR else d / STRAIGHT))
            if len(picked) == top:
                break
    return picked


def gradient(position: float) -> tuple[int, int, int]:
    """Return the heatmap colour for a position on the activity scale.

    @param position 0 for the least active pixels, 1 for the most active.
    @return An RGB colour from LOW_COLOUR through MID_COLOUR to HIGH_COLOUR.
    """
    if position <= 0.5:
        start, end, t = LOW_COLOUR, MID_COLOUR, position * 2
    else:
        start, end, t = MID_COLOUR, HIGH_COLOUR, position * 2 - 1
    return tuple(round(a + (b - a) * t) for a, b in zip(start, end))


def heatmap_rows(counts: array, width: int, height: int) -> list[bytes]:
    """Colour the canvas by activity.

    @param counts Per-pixel counters, indexed by `y * width + x`.
    @param width Canvas width.
    @param height Canvas height.
    @return One RGB byte string per row.
    """
    highest = max(counts)
    palette = [bytes(NONE_COLOUR)]
    scale = math.log1p(highest) if highest > 1 else 1.0
    for count in range(1, highest + 1):
        position = math.log1p(count) / scale if highest > 1 else 0.0
        palette.append(bytes(gradient(position)))
    return [
        b"".join(palette[count] for count in counts[y * width:(y + 1) * width])
        for y in range(height)
    ]


def write_png(path: Path, rows: list[bytes], width: int, height: int) -> None:
    """Save RGB rows as an 8-bit PNG.

    @param path File to write.
    @param rows One RGB byte string per row, `width * 3` bytes each.
    @param width Image width.
    @param height Image height.
    @throws OSError If the file cannot be written.
    """
    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body)) + kind + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    raw = b"".join(b"\x00" + row for row in rows)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def canvas_size(server: str) -> tuple[int, int]:
    """Ask the server for the size of its canvas.

    @param server Server base URL.
    @return `(width, height)` from `/api/config`.
    @throws OSError If the server cannot be reached.
    @throws ValueError If the answer holds no usable size.
    """
    url = server.rstrip("/") + "/api/config"
    with urllib.request.urlopen(url, timeout=CONFIG_TIMEOUT_S) as response:
        config = json.load(response)
    width, height = config.get("width"), config.get("height")
    if not (isinstance(width, int) and isinstance(height, int)
            and 0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise ValueError(f"no usable canvas size in {url}")
    return width, height


def use_canvas_size(width: int, height: int) -> None:
    """Set the canvas size the script works with.

    @param width Canvas width in pixels.
    @param height Canvas height in pixels.
    """
    global WIDTH, HEIGHT  # pylint: disable=global-statement
    WIDTH, HEIGHT = width, height


def find_canvas_size(server: str) -> None:
    """Use the server's canvas size, or keep the default if it is unknown.

    @param server Server base URL.
    """
    try:
        use_canvas_size(*canvas_size(server))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"Warning: could not read the canvas size from {server} ({exc}); "
              f"assuming {WIDTH}x{HEIGHT}.", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Parse command-line options, record, and report.

    @param argv Optional argument list; defaults to the process command line.
    @return Zero on success, 1 if nothing could be recorded.
    @throws SystemExit If arguments are invalid or the PNG cannot be saved.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--minutes", type=float, default=DEFAULT_MINUTES,
        help=f"recording time in minutes (default: {DEFAULT_MINUTES:g})",
    )
    parser.add_argument(
        "--top", type=int, default=DEFAULT_TOP,
        help=f"number of quiet pixels to list (default: {DEFAULT_TOP})",
    )
    parser.add_argument(
        "--separation", type=int, default=DEFAULT_SEPARATION,
        help="minimum distance in pixels between listed pixels "
        f"(default: {DEFAULT_SEPARATION})",
    )
    parser.add_argument(
        "--output", type=Path,
        help="heatmap PNG file (default: heatmap-YYYYMMDD-HHMM.png)",
    )
    parser.add_argument(
        "--server", default=DEFAULT_SERVER,
        help=f"server URL (default: {DEFAULT_SERVER})",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.minutes) or args.minutes <= 0:
        parser.error("minutes must be a finite number greater than zero")
    if args.top < 1:
        parser.error("top must be at least 1")
    if args.separation < 0:
        parser.error("separation must be zero or greater")
    output = args.output or Path(time.strftime("heatmap-%Y%m%d-%H%M.png"))
    find_canvas_size(args.server)

    counts = array("I", bytes(4 * WIDTH * HEIGHT))
    print(
        f"Recording {args.server} for {args.minutes:g} minutes; "
        "press Ctrl-C to stop early.",
        file=sys.stderr,
    )
    elapsed, updates = record(args.server, args.minutes * 60, counts)
    if not elapsed:
        print("Nothing was recorded.", file=sys.stderr)
        return 1

    active = len(counts) - counts.count(0)
    highest = max(counts)
    busiest = counts.index(highest)
    print(
        f"Recorded {elapsed / 60:.1f} minutes: {updates} updates "
        f"({updates / elapsed:.0f}/s), {active} of {len(counts)} pixels "
        f"painted ({100 * active / len(counts):.1f}%)."
    )
    if highest:
        print(
            f"Busiest pixel: ({busiest % WIDTH}, {busiest // WIDTH}), "
            f"painted {highest} times."
        )

    print("Analysing...", file=sys.stderr)
    picked = quiet_pixels(counts, WIDTH, HEIGHT, args.top, args.separation)
    print(f"\nTop {len(picked)} quietest pixels (never painted):")
    print(" rank      x     y   distance to nearest activity")
    for rank, (x, y, distance) in enumerate(picked, 1):
        shown = "none seen" if math.isinf(distance) else f"{distance:.0f} px"
        print(f" {rank:4d}  {x:5d} {y:5d}   {shown}")
    if picked:
        x, y, _ = picked[0]
        print(f"\nUse with: pixelmorsesender.py --x {x} --y {y} ...")

    try:
        write_png(output, heatmap_rows(counts, WIDTH, HEIGHT), WIDTH, HEIGHT)
    except OSError as exc:
        parser.error(f"cannot write {output}: {exc}")
    print(f"Heatmap saved as {output}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
