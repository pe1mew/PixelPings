#!/usr/bin/env python3
## @file pixelmorsereceiver.py
## @brief Receive Morse code sent over a single Pixelpings pixel.
##
## @details The script watches one canvas pixel on the Pixelpings live feed
## and decodes the Morse code that `pixelmorsesender.py` sends with it, as
## specified in `pixelMorse.md`. White means on; any other colour means off.
## It uses the same defaults as the sender: pixel (1489, 383) and 3 WPM.
##
## @par Output
## Without `--output`, the decoded text is printed to the screen as it
## arrives. With `--output FILE`, the text is appended to that file instead,
## and the screen shows one status line that is updated in place:
## @code
## [█]  .-    4.8 WPM  12 chars  last: "HELLO W"
## @endcode
## The box shows the pixel as the receiver sees it (`█` white/on, blank
## black/off), followed by the dots and dashes of the character being
## received, the estimated speed, the number of characters written and the
## most recent text.
##
## @par Processing flow
## 1. `main()` parses the options and starts `read_events()` in a background
##    thread. That thread reads the Server-Sent Events stream at
##    `<server>/api/events`, and reconnects after an error or a `reset`.
## 2. A `snapshot` event (a PNG of the whole canvas, sent at every connect)
##    gives the pixel's current colour; `MorseDecoder.restart()` takes it
##    over without timing it, because it is unknown since when the pixel has
##    had that colour. Each `px` event is a batch of 6-byte
##    entries: a 3-byte pixel index `y * WIDTH + x` and the RGB colour. Only
##    entries for the watched pixel are kept, timed by their arrival.
## 3. The main loop passes each colour change to `MorseDecoder.change()` and
##    calls `MorseDecoder.tick()` about every 50 ms, so that character, word
##    and message ends are detected while the pixel stays off.
## 4. `MorseDecoder` classifies on times as dots or dashes and off times as
##    gaps within a character, between characters, between words, or the end
##    of a message (a line break), and sends the text to an output function.
##
## @par Timing classification
## With the dot length T: an on time below 2 T is a dot, up to 6 T a dash,
## and longer is ignored as noise. An off time below 2 T separates elements,
## from 2 T ends a character, from 5 T ends a word, and from 10 T ends the
## message. The server sends updates every 100 ms, so observed times are
## rounded to about 100 ms.
##
## @par Speed detection
## Unless `--fixed-speed` is given, `MorseDecoder` re-estimates T after every
## element from the last SPEED_SAMPLES on times and in-character gaps. It
## sorts the on times and splits them into dots and dashes at the largest
## ratio between neighbours, if that ratio is at least SPLIT_RATIO. T is then
## the median of the dot times, the in-character gaps and a third of each
## dash time. `--wpm` only sets the starting estimate, so the first few
## characters of a faster or slower sender can be wrong until enough dots and
## dashes have been seen.
"""Receive Morse code sent over a single Pixelpings pixel."""

import argparse
import base64
import http.client
import json
import math
import queue
import statistics
import struct
import sys
import threading
import time
import urllib.request
import zlib
from collections import deque
from collections.abc import Callable
from pathlib import Path

DEFAULT_SERVER = "https://pixelpings.ffmuc.net"  ##< Pixelpings server URL.

## The canvas size: the defaults below are replaced at start by the size the
## server reports in `/api/config` (see `find_canvas_size()`).
WIDTH = 2560
## Canvas height in pixels; see WIDTH.
HEIGHT = 1440
MAX_SIDE = 4096  ##< Largest canvas side accepted from the server.
CONFIG_TIMEOUT_S = 15  ##< Timeout for reading `/api/config`, in seconds.
DEFAULT_X = 1489  ##< Default pixel column, as in pixelmorsesender.py.
DEFAULT_Y = 383  ##< Default pixel row, as in pixelmorsesender.py.
DEFAULT_WPM = 3.0  ##< Default starting speed, as in pixelmorsesender.py.
MIN_DOT = 0.15  ##< Shortest dot length accepted by speed detection (8 WPM).
MAX_DOT = 2.4  ##< Longest dot length accepted by speed detection (0.5 WPM).
SPEED_SAMPLES = 40  ##< Number of recent timings used for speed detection.
SPLIT_RATIO = 1.8  ##< Smallest ratio that separates dots from dashes.
DIFF_ENTRY = 6  ##< Bytes per pixel entry in a `px` event.
ON_COLOUR = (255, 255, 255)  ##< Colour that means the signal is on.
RECONNECT_DELAY = 2.0  ##< Seconds to wait before reconnecting.
READ_TIMEOUT = 30.0  ##< Seconds without data before the stream is reopened.
TICK = 0.05  ##< Seconds between gap checks in the main loop.

CHAR_GAP = 2.0  ##< Off time, in dots, from which a character has ended.
WORD_GAP = 5.0  ##< Off time, in dots, from which a word has ended.
MESSAGE_GAP = 10.0  ##< Off time, in dots, from which the message has ended.
DASH_LIMIT = 2.0  ##< On time, in dots, from which an element is a dash.
NOISE_LIMIT = 6.0  ##< On time, in dots, above which an element is ignored.
UNKNOWN = "*"  ##< Text written for a dot/dash pattern without a character.

## International Morse code, keyed by the dot/dash pattern.
MORSE = {
    ".-": "A", "-...": "B", "-.-.": "C", "-..": "D", ".": "E", "..-.": "F",
    "--.": "G", "....": "H", "..": "I", ".---": "J", "-.-": "K", ".-..": "L",
    "--": "M", "-.": "N", "---": "O", ".--.": "P", "--.-": "Q", ".-.": "R",
    "...": "S", "-": "T", "..-": "U", "...-": "V", ".--": "W", "-..-": "X",
    "-.--": "Y", "--..": "Z",
    "-----": "0", ".----": "1", "..---": "2", "...--": "3", "....-": "4",
    ".....": "5", "-....": "6", "--...": "7", "---..": "8", "----.": "9",
    ".-.-.-": ".", "--..--": ",", "..--..": "?", ".----.": "'", "-.-.--": "!",
    "-..-.": "/", "-.--.": "(", "-.--.-": ")", ".-...": "&", "---...": ":",
    "-.-.-.": ";", "-...-": "=", ".-.-.": "+", "-....-": "-", "..--.-": "_",
    ".-..-.": '"', "...-..-": "$", ".--.-.": "@",
}


class MorseDecoder:
    """Turn timed on/off changes of one pixel into text.

    The decoder does not read a clock: every call passes the time, which
    keeps it testable. Text goes to the `emit` function given at creation.
    """

    def __init__(
        self,
        emit: Callable[[str], None],
        dot: float,
        auto_speed: bool = True,
    ) -> None:
        """Create a decoder.

        @param emit Called with each piece of decoded text: a character, a
                    space after a word, or a line break after a message.
        @param dot Starting dot length in seconds.
        @param auto_speed Re-estimate the dot length from the received signal.
        """
        ## Output function for decoded text.
        self.emit = emit
        ## Current dot length estimate, in seconds.
        self.dot = dot
        ## Whether speed detection is on.
        self.auto_speed = auto_speed
        ## Current pixel state.
        self.on = False
        ## Time of the last change.
        self.since: float | None = None
        ## On times of the current character.
        self.marks: list[float] = []
        ## A character was emitted since the last space.
        self.in_word = False
        ## Text was emitted since the last line break.
        self.in_message = False
        ## Recent on times.
        self.on_times: deque[float] = deque(maxlen=SPEED_SAMPLES)
        ## Recent in-character gaps.
        self.gap_times: deque[float] = deque(maxlen=SPEED_SAMPLES)

    @property
    def wpm(self) -> float:
        """Return the current speed estimate in words per minute.

        @return Words per minute.
        """
        return 1.2 / self.dot

    @property
    def pattern(self) -> str:
        """Return the dots and dashes of the character being received.

        @return A string of `.` and `-`; empty between characters.
        """
        return "".join(self.classify(mark) for mark in self.marks)

    def classify(self, duration: float) -> str:
        """Classify an on time as a dot or a dash.

        @param duration On time in seconds.
        @return `"."` or `"-"`.
        """
        return "-" if duration >= DASH_LIMIT * self.dot else "."

    def change(self, on: bool, now: float) -> None:
        """Record a change of the pixel state.

        @param on True if the pixel turned on (white), false if it turned off.
        @param now Time of the change, in seconds.
        """
        if on == self.on:
            return
        if self.since is None:
            self.on, self.since = on, now
            return
        self.tick(now)
        duration = now - self.since
        if on:
            if self.marks and duration < CHAR_GAP * self.dot:
                self.gap_times.append(duration)
        else:
            # With speed detection, a long on time may mean a slower sender,
            # so it updates the estimate before the noise check.
            limit = MAX_DOT if self.auto_speed else self.dot
            if duration <= NOISE_LIMIT * limit:
                self.on_times.append(duration)
                if self.auto_speed:
                    self.update_speed()
                if duration <= NOISE_LIMIT * self.dot:
                    self.marks.append(duration)
                else:
                    self.on_times.pop()
        self.on, self.since = on, now

    def tick(self, now: float) -> None:
        """Emit characters, spaces and line breaks for the current off time.

        @param now Current time, in seconds.
        """
        if self.on or self.since is None:
            return
        silence = now - self.since
        if self.marks and silence >= CHAR_GAP * self.dot:
            pattern = self.pattern
            self.marks = []
            self.emit(MORSE.get(pattern, UNKNOWN))
            self.in_word = self.in_message = True
        if self.in_word and silence >= WORD_GAP * self.dot:
            self.emit(" ")
            self.in_word = False
        if self.in_message and silence >= MESSAGE_GAP * self.dot:
            self.emit("\n")
            self.in_message = False

    def update_speed(self) -> None:
        """Re-estimate the dot length from the recent timings."""
        marks = sorted(self.on_times)
        dots, dashes = marks, []
        ratio, split = max(
            (
                (marks[i + 1] / max(marks[i], 1e-3), i + 1)
                for i in range(len(marks) - 1)
            ),
            default=(0.0, 0),
        )
        if ratio >= SPLIT_RATIO:
            dots, dashes = marks[:split], marks[split:]
        elif marks and statistics.median(marks) >= DASH_LIMIT * self.dot:
            # All on times are alike and long for the current estimate.
            dots, dashes = [], marks
        samples = dots + list(self.gap_times) + [dash / 3 for dash in dashes]
        if samples:
            self.dot = min(max(statistics.median(samples), MIN_DOT), MAX_DOT)

    def restart(self, on: bool) -> None:
        """Set the pixel state after a (re)connect, without timing it.

        A snapshot shows the pixel's colour but not since when it has had
        it, so the next change starts the timing instead of ending an
        element. A character still being received is emitted first.

        @param on True if the pixel is on (white).
        """
        self.finish()
        self.on, self.since = on, None

    def finish(self) -> None:
        """Emit the character still being received, if any."""
        if self.marks:
            pattern = self.pattern
            self.emit(MORSE.get(pattern, UNKNOWN))
            self.marks = []


def pixel_index(x: int, y: int) -> int:
    """Return the pixel index used in `px` events.

    @param x Pixel column.
    @param y Pixel row.
    @return `y * WIDTH + x`.
    """
    return y * WIDTH + x


def colour_in_diff(data: bytes, index: int) -> tuple[int, int, int] | None:
    """Find the last colour a `px` batch gives one pixel.

    @param data Decoded `px` event data: 6-byte entries of a 3-byte pixel
                index and an RGB colour.
    @param index Pixel index from `pixel_index()`.
    @return The RGB colour, or None if the batch does not touch the pixel.
    """
    colour = None
    for i in range(0, len(data) - DIFF_ENTRY + 1, DIFF_ENTRY):
        if data[i] << 16 | data[i + 1] << 8 | data[i + 2] == index:
            colour = (data[i + 3], data[i + 4], data[i + 5])
    return colour


def colour_in_snapshot(data: bytes, x: int, y: int) -> tuple[int, int, int] | None:
    """Read one pixel's colour from a `snapshot` event.

    The PNG is decoded with the standard library: only 8-bit RGB or RGBA
    images without interlacing are supported, which is what the server
    sends. Rows are decompressed and unfiltered only down to row `y`.

    @param data Decoded snapshot data, a PNG of the whole canvas.
    @param x Pixel column.
    @param y Pixel row.
    @return The RGB colour, or None if the image cannot be read or has an
            unsupported format.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    position, idat = 8, []
    width = height = channels = 0
    try:
        while position + 8 <= len(data):
            length, kind = struct.unpack(">I4s", data[position:position + 8])
            body = data[position + 8:position + 8 + length]
            position += 12 + length
            if kind == b"IHDR":
                width, height, depth, colour_type, _, _, interlace = (
                    struct.unpack(">IIBBBBB", body)
                )
                channels = {2: 3, 6: 4}.get(colour_type, 0)
                if depth != 8 or interlace or not channels:
                    return None
            elif kind == b"IDAT":
                idat.append(body)
            elif kind == b"IEND":
                break
        if not channels or not (0 <= x < width and 0 <= y < height):
            return None
        stride = width * channels
        needed = (stride + 1) * (y + 1)
        raw = zlib.decompressobj().decompress(b"".join(idat), needed)
        if len(raw) < needed:
            return None
    except (struct.error, zlib.error):
        return None

    previous = bytearray(stride)
    for row in range(y + 1):
        start = row * (stride + 1)
        filter_type = raw[start]
        line = bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            left = line[i - channels] if i >= channels else 0
            up = previous[i]
            if filter_type == 1:
                line[i] = (line[i] + left) & 0xFF
            elif filter_type == 2:
                line[i] = (line[i] + up) & 0xFF
            elif filter_type == 3:
                line[i] = (line[i] + (left + up) // 2) & 0xFF
            elif filter_type == 4:
                corner = previous[i - channels] if i >= channels else 0
                estimate = left + up - corner
                pa, pb, pc = (
                    abs(estimate - left), abs(estimate - up),
                    abs(estimate - corner),
                )
                if pa <= pb and pa <= pc:
                    predictor = left
                elif pb <= pc:
                    predictor = up
                else:
                    predictor = corner
                line[i] = (line[i] + predictor) & 0xFF
            elif filter_type != 0:
                return None
        previous = line
    offset = x * channels
    return previous[offset], previous[offset + 1], previous[offset + 2]


def read_events(
    server: str,
    x: int,
    y: int,
    events: "queue.Queue[tuple[float, str, object]]",
    stop: threading.Event,
) -> None:
    """Read the live feed and queue the watched pixel's colours.

    Runs until `stop` is set. Queues `(time, kind, value)`: kind `"px"` or
    `"snapshot"` with the pixel's colour as value, or kind `"error"` with a
    message when the connection fails; it then reconnects after
    RECONNECT_DELAY seconds.

    @param server Server base URL.
    @param x Pixel column.
    @param y Pixel row.
    @param events Queue that receives the results.
    @param stop Set to end the thread.
    """
    url = server.rstrip("/") + "/api/events"
    index = pixel_index(x, y)
    while not stop.is_set():
        try:
            request = urllib.request.Request(
                url, headers={"Accept": "text/event-stream"}
            )
            with urllib.request.urlopen(request, timeout=READ_TIMEOUT) as stream:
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
                        arrived = time.monotonic()
                        if event == "reset":
                            break
                        if event in ("px", "snapshot") and data:
                            payload = base64.b64decode("".join(data))
                            colour = (
                                colour_in_diff(payload, index)
                                if event == "px"
                                else colour_in_snapshot(payload, x, y)
                            )
                            if colour is not None:
                                events.put((arrived, event, colour))
                        event, data = "", []
        except (OSError, ValueError) as exc:
            events.put((time.monotonic(), "error", f"connection lost: {exc}"))
        stop.wait(RECONNECT_DELAY)


class StatusLine:
    """Show the pixel state and progress on one screen line."""

    def __init__(self) -> None:
        """Create an empty status line."""
        ## Characters written so far, spaces excluded.
        self.count = 0
        ## Most recent text, for display.
        self.recent = ""
        ## Text currently on the screen.
        self.shown = ""

    def add(self, text: str) -> None:
        """Record text that was written to the file.

        @param text Decoded text.
        """
        if text.strip():
            self.count += len(text.strip())
        self.recent = (self.recent + text.replace("\n", " ¶ "))[-20:]

    def draw(self, decoder: MorseDecoder) -> None:
        """Redraw the line if anything shown on it changed.

        @param decoder Decoder whose state is shown.
        """
        pixel = "█" if decoder.on else " "
        line = (
            f"[{pixel}]  {decoder.pattern:<7} {decoder.wpm:4.1f} WPM  "
            f"{self.count} chars  last: {self.recent!r}"
        )
        if line != self.shown:
            sys.stdout.write("\r" + line.ljust(len(self.shown)))
            sys.stdout.flush()
            self.shown = line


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
    """Parse command-line options and receive until interrupted.

    @param argv Optional argument list; defaults to the process command line.
    @return Zero when stopped with Ctrl-C.
    @throws SystemExit If arguments are invalid or the output file cannot be
                       opened.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--x", type=int, default=DEFAULT_X,
        help=f"pixel column (default: {DEFAULT_X})",
    )
    parser.add_argument(
        "--y", type=int, default=DEFAULT_Y,
        help=f"pixel row (default: {DEFAULT_Y})",
    )
    parser.add_argument(
        "--wpm", type=float, default=DEFAULT_WPM,
        help=f"starting speed in words per minute (default: {DEFAULT_WPM:g})",
    )
    parser.add_argument(
        "--fixed-speed", action="store_true",
        help="keep --wpm instead of detecting the speed",
    )
    parser.add_argument(
        "--output", type=Path, metavar="FILE",
        help="append decoded text to FILE and show a status line instead",
    )
    parser.add_argument(
        "--server", default=DEFAULT_SERVER,
        help=f"server URL (default: {DEFAULT_SERVER})",
    )
    args = parser.parse_args(argv)
    find_canvas_size(args.server)
    if not (0 <= args.x < WIDTH and 0 <= args.y < HEIGHT):
        parser.error(f"pixel must be within the {WIDTH}x{HEIGHT} canvas")
    if not math.isfinite(args.wpm) or args.wpm <= 0:
        parser.error("wpm must be a finite number greater than zero")

    output = None
    if args.output:
        try:
            output = args.output.open("a", encoding="utf-8")
        except OSError as exc:
            parser.error(f"cannot open {args.output}: {exc}")
    status = StatusLine() if output else None

    def emit(text: str) -> None:
        if output is None:
            sys.stdout.write(text)
            sys.stdout.flush()
            return
        output.write(text)
        output.flush()
        assert status is not None
        status.add(text)

    decoder = MorseDecoder(
        emit,
        min(max(1.2 / args.wpm, MIN_DOT), MAX_DOT),
        auto_speed=not args.fixed_speed,
    )
    events: queue.Queue[tuple[float, str, object]] = queue.Queue()
    stop = threading.Event()
    reader = threading.Thread(
        target=read_events,
        args=(args.server, args.x, args.y, events, stop),
        daemon=True,
    )
    print(
        f"Watching pixel ({args.x}, {args.y}) on {args.server}"
        + (f", writing to {args.output}" if output else "")
        + "; press Ctrl-C to stop.",
        file=sys.stderr,
    )
    reader.start()
    try:
        while True:
            try:
                arrived, kind, item = events.get(timeout=TICK)
            except queue.Empty:
                pass
            else:
                if kind == "error":
                    sys.stderr.write(f"\nWarning: {item}; reconnecting.\n")
                elif kind == "snapshot":
                    decoder.restart(item == ON_COLOUR)
                else:
                    decoder.change(item == ON_COLOUR, arrived)
            decoder.tick(time.monotonic())
            if status is not None:
                status.draw(decoder)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        decoder.finish()
        if output is not None:
            output.close()
        print("\nStopped.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
