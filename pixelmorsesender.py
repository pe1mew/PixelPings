#!/usr/bin/env python3
## @file pixelmorsesender.py
## @brief Send Morse code over a single Pixelpings pixel.
##
## @details The script blinks one canvas pixel between white (on) and black
## (off) to send a text message in Morse code, as specified in
## `pixelMorse.md`. Each colour change is one IPv6 ping, sent with `fping`.
##
## @par Input
## The message comes from one of three places, checked in this order:
## 1. `--message TEXT` (or `-m TEXT`), or the text given as plain
##    command-line arguments, which are joined with spaces.
## 2. A text file named with `--file`; line breaks count as word gaps.
## 3. An interactive prompt; each line entered is sent before the next prompt
##    appears. End the session with an empty line, Ctrl-D or Ctrl-C.
##
## @par Repeating
## With `--repeat` (`-r`), a message from the command line or a file is sent
## again and again until Ctrl-C. Between repetitions the pixel stays off for
## `--pause` seconds (default: 7 dot lengths) on top of the 7-unit gap that
## starts every message. The resulting silence of 14 dot lengths makes
## `pixelmorsereceiver.py`, which ends a message after 10, put each
## repetition on its own line.
##
## @par Processing flow
## 1. `main()` parses the options, checks the pixel position and speed, and
##    resolves the `fping` executable (skipped with `--dry-run`).
## 2. `encode()` converts the text to Morse codes. Characters without a Morse
##    code are dropped and reported once as a warning.
## 3. `schedule()` turns the codes into a list of `(unit, on)` transitions,
##    where `unit` is the time in dot lengths from the start of the message.
##    The pixel is set off at unit 0 and the first character starts 7 units
##    later, so a receiver sees a word gap before every message.
## 4. `transmit()` waits for each transition against a monotonic clock
##    measured from the start of the message, so delays do not add up, and
##    calls `send_state()` to ping the on or off address. `fping` runs in the
##    background, so a slow reply never holds back the next transition.
## 5. On Ctrl-C during a message, the pixel is set off before exiting.
##    Output is line-buffered, so progress shows up immediately even when it
##    is redirected to a file.
##
## @par Timing
## The dot length is `1.2 / WPM` seconds (PARIS standard, 50 dot lengths per
## word). A dash lasts 3 dots; gaps are 1 dot within a character, 3 between
## characters and 7 between words. The canvas updates viewers every 100 ms,
## so speed is capped at MAX_WPM (6 WPM, a 200 ms dot).
##
## @par Pixel address encoding
## Addresses use the server prefix, the decimal canvas `x` and `y`, then the
## red and green channels as two hexadecimal bytes and the blue channel
## followed by a zero byte, as in `send_image.py`.
"""Send Morse code over a single Pixelpings pixel."""

import argparse
import http.client
import json
import math
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterable
from pathlib import Path

PIXELPINGS_PREFIX = "2001:678:ed0:1225"  ##< Address prefix of the Pixelpings server.

## The canvas size: the defaults below are replaced at start by the size the
## server reports in `/api/config` (see `find_canvas_size()`).
WIDTH = 2560
## Canvas height in pixels; see WIDTH.
HEIGHT = 1440
MAX_SIDE = 4096  ##< Largest canvas side accepted from the server.
CONFIG_TIMEOUT_S = 15  ##< Timeout for reading `/api/config`, in seconds.
DEFAULT_SERVER = "https://pixelpings.ffmuc.net"  ##< Server asked for the canvas size.
DEFAULT_X = 1489  ##< Default pixel column, a quiet one (see readme).
DEFAULT_Y = 383  ##< Default pixel row, a quiet one (see readme).
DEFAULT_WPM = 3.0  ##< Default speed in words per minute.
MAX_WPM = 6.0  ##< Highest speed allowed; a 200 ms dot at the 100 ms canvas update.
DEFAULT_PINGS = 2  ##< Pings sent per transition, as protection against loss.
PING_PERIOD_MS = 20  ##< Interval between the pings of one transition.
DEFAULT_PAUSE_DOTS = 7  ##< Default extra silence between repetitions, in dots.
ON_COLOUR = (255, 255, 255)  ##< Pixel colour while the signal is on.
OFF_COLOUR = (0, 0, 0)  ##< Pixel colour while the signal is off.

DOT = 1  ##< Dot length in units.
DASH = 3  ##< Dash length in units.
ELEMENT_GAP = 1  ##< Gap between dots and dashes within a character, in units.
CHARACTER_GAP = 3  ##< Gap between characters, in units.
WORD_GAP = 7  ##< Gap between words, in units.

## International Morse code, keyed by upper-case character.
MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.",
    "G": "--.", "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.",
    ".": ".-.-.-", ",": "--..--", "?": "..--..", "'": ".----.", "!": "-.-.--",
    "/": "-..-.", "(": "-.--.", ")": "-.--.-", "&": ".-...", ":": "---...",
    ";": "-.-.-.", "=": "-...-", "+": ".-.-.", "-": "-....-", "_": "..--.-",
    '"': ".-..-.", "$": "...-..-", "@": ".--.-.",
}


def pixel_address(
    prefix: str, x: int, y: int, rgb: tuple[int, int, int]
) -> str:
    """Encode a canvas coordinate and RGB colour as a Pixelpings IPv6 address.

    @param prefix First four groups of the server's /64 prefix.
    @param x Zero-based horizontal canvas coordinate.
    @param y Zero-based vertical canvas coordinate.
    @param rgb Red, green, and blue channel values, each from 0 to 255.
    @return The formatted IPv6 address for the requested pixel.
    """
    red, green, blue = rgb
    return f"{prefix}:{x}:{y}:{red:02x}{green:02x}:{blue:02x}00"


def dot_seconds(wpm: float) -> float:
    """Return the dot length for a speed, using the PARIS standard.

    @param wpm Speed in words per minute.
    @return Dot length in seconds.
    """
    return 1.2 / wpm


def encode(text: str) -> tuple[list[list[str]], set[str]]:
    """Convert text to Morse codes, grouped by word.

    Letters are matched case-insensitively. Characters without a Morse code
    are dropped; words left empty are dropped too.

    @param text Message text; any whitespace separates words.
    @return A pair of the words, each a list of character codes such as
            `".-"`, and the set of characters that were dropped.
    """
    words: list[list[str]] = []
    unknown: set[str] = set()
    for word in text.split():
        codes = []
        for character in word.upper():
            code = MORSE.get(character)
            if code is None:
                unknown.add(character)
            else:
                codes.append(code)
        if codes:
            words.append(codes)
    return words, unknown


def schedule(words: Iterable[list[str]]) -> list[tuple[int, bool]]:
    """Build the on/off transitions for a message.

    The list starts with an off transition at unit 0. The first character
    starts WORD_GAP units later and the list ends with the off transition of
    the last element.

    @param words Character codes grouped by word, as returned by `encode()`.
    @return `(unit, on)` pairs in time order, where `unit` counts dot lengths
            from the start of the message. Empty if there is nothing to send.
    """
    transitions: list[tuple[int, bool]] = []
    cursor = 0
    for word_index, word in enumerate(words):
        for char_index, code in enumerate(word):
            for element_index, element in enumerate(code):
                if element_index:
                    gap = ELEMENT_GAP
                elif char_index:
                    gap = CHARACTER_GAP
                else:
                    gap = WORD_GAP
                start = cursor + gap
                cursor = start + (DASH if element == "-" else DOT)
                transitions.append((start, True))
                transitions.append((cursor, False))
    if not transitions:
        return []
    return [(0, False)] + transitions


def send_state(
    on: bool,
    prefix: str,
    x: int,
    y: int,
    fping: str,
    pings: int,
    running: list[subprocess.Popen],
) -> None:
    """Ping the on or off address of the pixel without waiting for replies.

    @param on True to show ON_COLOUR, false to show OFF_COLOUR.
    @param prefix First four groups of the server's /64 prefix.
    @param x Pixel column.
    @param y Pixel row.
    @param fping Path to the fping executable.
    @param pings Number of pings to send for this transition.
    @param running List of started fping processes; finished ones are removed
                   and the new one is added.
    @throws OSError If the fping process cannot be started.
    """
    running[:] = [process for process in running if process.poll() is None]
    address = pixel_address(prefix, x, y, ON_COLOUR if on else OFF_COLOUR)
    running.append(
        subprocess.Popen(
            [
                fping,
                "--ipv6",
                "--quiet",
                f"--count={pings}",
                f"--period={PING_PERIOD_MS}",
                address,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    )


def transmit(
    transitions: list[tuple[int, bool]],
    dot: float,
    prefix: str,
    x: int,
    y: int,
    fping: str | None,
    pings: int,
) -> None:
    """Send a schedule of transitions at the right moments.

    Each transition is timed from the start of the message on a monotonic
    clock. If interrupted, the pixel is set off before the interrupt is
    passed on.

    @param transitions `(unit, on)` pairs from `schedule()`.
    @param dot Dot length in seconds.
    @param prefix First four groups of the server's /64 prefix.
    @param x Pixel column.
    @param y Pixel row.
    @param fping Path to the fping executable, or None to only print the
                 transitions (dry run).
    @param pings Number of pings to send per transition.
    @throws KeyboardInterrupt If interrupted with Ctrl-C.
    @throws OSError If an fping process cannot be started.
    """
    running: list[subprocess.Popen] = []
    start = time.monotonic()
    try:
        for unit, on in transitions:
            delay = start + unit * dot - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            if fping is None:
                print(f"{unit * dot:8.2f} s  {'on' if on else 'off'}")
            else:
                send_state(on, prefix, x, y, fping, pings, running)
    except KeyboardInterrupt:
        if fping is not None:
            send_state(False, prefix, x, y, fping, pings, running)
        raise
    finally:
        for process in running:
            process.wait()


def send_text(
    text: str,
    args: argparse.Namespace,
    fping: str | None,
) -> None:
    """Encode and send one message, reporting what is sent.

    With `args.repeat` the message is sent again after every `args.pause`
    seconds of silence, until interrupted.

    @param text Message text.
    @param args Parsed command-line options.
    @param fping Path to the fping executable, or None for a dry run.
    @throws KeyboardInterrupt If interrupted with Ctrl-C.
    @throws OSError If an fping process cannot be started.
    """
    words, unknown = encode(text)
    if unknown:
        print(
            "Warning: no Morse code for "
            + " ".join(repr(character) for character in sorted(unknown))
            + "; skipped.",
            file=sys.stderr,
        )
    transitions = schedule(words)
    if not transitions:
        print("Nothing to send.", file=sys.stderr)
        return
    dot = dot_seconds(args.wpm)
    duration = transitions[-1][0] * dot
    sent_text = " ".join(
        "".join(
            next(key for key, value in MORSE.items() if value == code)
            for code in word
        )
        for word in words
    )
    print(
        f"Sending {sent_text!r} at {args.wpm:g} WPM to pixel "
        f"({args.x}, {args.y}): {len(transitions)} transitions, "
        f"{duration:.1f} s"
        + (", repeating until Ctrl-C." if args.repeat else ".")
    )
    pause = args.pause if args.pause is not None else DEFAULT_PAUSE_DOTS * dot
    count = 0
    while True:
        count += 1
        if args.repeat:
            print(f"[{time.strftime('%H:%M:%S')}] Sending #{count}.")
        transmit(transitions, dot, args.prefix, args.x, args.y, fping, args.pings)
        if not args.repeat:
            break
        time.sleep(pause)
    print("Done.")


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
    """Parse command-line options and send the message.

    @param argv Optional argument list; defaults to the process command line.
    @return Zero on success, 130 when interrupted with Ctrl-C.
    @throws SystemExit If arguments are invalid or an input/send error occurs.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "message",
        nargs="*",
        help="text to send; without it and without --message or --file, "
        "prompt for lines",
    )
    parser.add_argument(
        "-m", "--message", dest="message_option", metavar="TEXT",
        help="text to send, as an alternative to giving it as plain arguments",
    )
    parser.add_argument(
        "--file", type=Path, help="send the contents of this text file"
    )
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
        help=f"speed in words per minute, at most {MAX_WPM:g} "
        f"(default: {DEFAULT_WPM:g})",
    )
    parser.add_argument(
        "--prefix", default=PIXELPINGS_PREFIX,
        help="first four groups of the server's /64 address prefix "
        f"(default: Pixelpings, {PIXELPINGS_PREFIX})",
    )
    parser.add_argument(
        "-r", "--repeat", action="store_true",
        help="keep sending the message until Ctrl-C (not with the prompt)",
    )
    parser.add_argument(
        "--pause", type=float, metavar="SECONDS",
        help="extra silence between repetitions "
        f"(default: {DEFAULT_PAUSE_DOTS} dot lengths)",
    )
    parser.add_argument(
        "--pings", type=int, default=DEFAULT_PINGS,
        help="pings per transition, against packet loss "
        f"(default: {DEFAULT_PINGS})",
    )
    parser.add_argument(
        "--fping", default="fping",
        help="path to fping executable (default: fping)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="print the transitions with their times instead of sending",
    )
    parser.add_argument(
        "--server", default=DEFAULT_SERVER,
        help=f"server to ask for the canvas size (default: {DEFAULT_SERVER})",
    )
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(line_buffering=True)

    if args.message_option is not None:
        if args.message:
            parser.error("give the message either with --message or as "
                         "plain arguments, not both")
        args.message = [args.message_option]
    if args.message and args.file:
        parser.error("give either a message or --file, not both")
    find_canvas_size(args.server)
    if not (0 <= args.x < WIDTH and 0 <= args.y < HEIGHT):
        parser.error(f"pixel must be within the {WIDTH}x{HEIGHT} canvas")
    if not math.isfinite(args.wpm) or not 0 < args.wpm <= MAX_WPM:
        parser.error(f"wpm must be greater than 0 and at most {MAX_WPM:g}")
    if not 1 <= args.pings <= 5:
        parser.error("pings must be between 1 and 5")
    if args.pause is not None and (
        not math.isfinite(args.pause) or args.pause < 0
    ):
        parser.error("pause must be a finite number of seconds, 0 or more")
    if args.repeat and not (args.message or args.file):
        parser.error("--repeat needs a message or --file")

    fping = None
    if not args.dry_run:
        fping = shutil.which(args.fping)
        if fping is None:
            parser.error(f"cannot find fping executable: {args.fping}")

    try:
        if args.message:
            send_text(" ".join(args.message), args, fping)
        elif args.file:
            try:
                text = args.file.read_text(encoding="utf-8")
            except OSError as exc:
                parser.error(f"cannot read {args.file}: {exc}")
            send_text(text, args, fping)
        else:
            print("Enter a message per line; an empty line or Ctrl-D ends.")
            while True:
                try:
                    line = input("morse> ")
                except EOFError:
                    print()
                    break
                if not line.strip():
                    break
                send_text(line, args, fping)
    except KeyboardInterrupt:
        print("\nInterrupted; pixel set off.", file=sys.stderr)
        return 130
    except OSError as exc:
        parser.error(f"could not run fping: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
