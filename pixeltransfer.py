#!/usr/bin/env python3
## @file pixeltransfer.py
## @brief Transfer files over the Pixelpings canvas (pixelTransfer, phases 1 and 2).
##
## @details The script implements `pixelTransfer.md`: files are coded into
## the colours of pixels that are scattered over the canvas in a
## pseudo-random pattern derived from a shared seed. Two peers identify each
## other with Ed25519 keys in a signed handshake, then transfer files. In
## phase 1 the frames are clear and each file is checked against a signed
## SHA-256 hash. In phase 2 (`--encrypt`) the handshake also agrees session
## keys with X25519, every frame is encrypted and authenticated with
## ChaCha20-Poly1305, and the session pixels are at positions that the seed
## alone does not reveal. Damaged or lost frames are repaired or sent again
## until every file is complete.
##
## @par Structure
## - `PositionStream` produces the pseudo-random pixel positions (spec
##   section 11). `encode_frame()` / `decode_frame()` code clear frames of 64
##   pixels, and `encode_secure_frame()` / `decode_secure_frame()` encrypted
##   ones (section 12).
## - `Peer` is the protocol state machine. It does no input or output of its
##   own: `on_snapshot()` and `on_px()` feed it the canvas, and `tick()`,
##   called every 100 ms, returns the pixels to paint. This makes the
##   protocol testable against a simulated canvas.
## - `read_events()`, `Pinger` and `run_peer()` connect a `Peer` to the real
##   server: they read the live event stream and send the pings.
##
## @par Processing flow
## 1. `main()` parses the subcommand. `keygen`, `seedgen` and `fingerprint`
##    manage the key and seed files. `listen` and `send` read the seed file,
##    the own private key and the peer's public key, check the server
##    configuration, and start `run_peer()`.
## 2. `run_peer()` starts `read_events()` in a background thread. The first
##    `snapshot` event gives the peer its copy of the canvas, the mirror;
##    every `px` event updates it.
## 3. Every tick, `Peer.tick()` runs the timers, checks its own pixels on the
##    mirror and returns the pixels it may send within the rate budget.
##    `Pinger.send()` turns them into pings.
## 4. The initiator (`send`) paints a HELLO and the responder (`listen`)
##    answers. After the handshake, files are offered, sent in DATA frames,
##    acknowledged with selective ACKs, and confirmed with FILE-DONE. Then
##    the initiator closes the connection and both peers stop.
"""Transfer files over the Pixelpings canvas (pixelTransfer, phases 1 and 2)."""

import argparse
import base64
import getpass
import hashlib
import heapq
import hmac
import http.client
import ipaddress
import itertools
import json
import math
import os
import queue
import random
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from collections import deque
from collections.abc import Callable, Iterable
from io import BytesIO
from pathlib import Path

from cryptography.exceptions import InvalidSignature, InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

PIXELPINGS_PREFIX = "2001:678:ed0:1225"  ##< Address prefix of the Pixelpings server.
DEFAULT_SERVER = "https://pixelpings.ffmuc.net"  ##< Pixelpings server URL.

## The canvas size: the defaults below are replaced at start by the size the
## server reports in `/api/config` (see `use_canvas_size()`). Both peers read
## it from the same server, so they agree on it.
WIDTH = 2560
## Canvas height in pixels; see WIDTH.
HEIGHT = 1440
## Number of canvas pixels; see WIDTH.
PIXELS = WIDTH * HEIGHT
MAX_SIDE = 4096  ##< Largest canvas side accepted from the server.

## Peer region meaning the whole canvas, whatever its size at the time.
WHOLE_CANVAS = "whole canvas"

VERSION = 1  ##< Protocol version.
FRAME_PIXELS = 64  ##< Pixels per frame (N).
FRAME_BYTES = FRAME_PIXELS * 3  ##< Bytes per frame.
HEADER_BYTES = 8  ##< Phase 1 frame header size.
CRC_BYTES = 4  ##< Phase 1 frame CRC size.
BODY_BYTES = FRAME_BYTES - HEADER_BYTES - CRC_BYTES  ##< Largest message body.
CHUNK_BYTES = BODY_BYTES - 5  ##< File bytes per DATA frame (C), phase 1.
TAG_BYTES = 16  ##< Phase 2 Poly1305 tag size.
SECURE_HEADER_BYTES = 4  ##< Phase 2 plaintext header size.

## Largest message body in phase 2.
SECURE_BODY_BYTES = FRAME_BYTES - TAG_BYTES - SECURE_HEADER_BYTES
SECURE_CHUNK_BYTES = SECURE_BODY_BYTES - 5  ##< File bytes per DATA frame (C), phase 2.
CAP_ENCRYPT = 1  ##< Capability bit in HELLO and HELLO-REPLY: encryption (phase 2).
MAX_NAME_BYTES = 64  ##< Longest file name in a FILE-OFFER, in UTF-8 bytes.

## Default sending rate in pixels per second, well below the server's limit:
## a /64 that sends a lot is blocked for a while.
DEFAULT_RATE = 95.0
## Rate limit per sending /64 in pixels per second; replaced at start by the
## `rate` in `/api/config`. The tool sends at most RATE_MARGIN of it.
MAX_RATE = 750.0
RATE_MARGIN = 0.95  ##< Share of the server's rate limit the tool sends at most.
TICK = 0.1  ##< Length of one iteration, the server's update interval.
WINDOW = 128  ##< Most reliable frames not yet acknowledged (W).
LOOKAHEAD = 128  ##< Frames a receiver expects ahead of its base.
REUSE_EXCLUSION = 16384  ##< Positions not reused within this many outputs (U).
MIN_REGION = 131072  ##< Smallest region in pixels.
ECHO_DELAY = 0.5  ##< Seconds before a sent pixel is checked on the mirror.
MAX_REPAIRS = 2  ##< Default repaints per pixel of a frame that is not held.
HELD_CHECK = 2.0  ##< Seconds between checks of a held frame's pixels.
ACK_INTERVAL = 2.0  ##< Shortest time between ACKs.
RETRANSMIT_TIMEOUT = 6.0  ##< Seconds without an ACK before a frame is lost.
FAST_RETRANSMIT = 3  ##< Later frames acknowledged before a frame is lost.
MAX_RETRANSMITS = 10  ##< Retransmissions of one message before giving up.
HELLO_REFRESH = 30.0  ##< Seconds before the initiator paints a new HELLO.
HELLO_MAX_AGE = 60.0  ##< Oldest HELLO timestamp a responder accepts.
HANDSHAKE_TIMEOUT = 120.0  ##< Seconds to complete the handshake.
BOOTSTRAP_CHECK = 1.0  ##< Seconds between reads of the handshake frames.
KEEPALIVE = 15.0  ##< Seconds without sending before a KEEPALIVE.
PEER_TIMEOUT = 60.0  ##< Seconds without a valid frame before giving up.
CLOSE_TIMEOUT = 30.0  ##< Seconds the initiator waits for CLOSE to be acknowledged.

## Seconds the responder keeps running after CLOSE; more than
## RETRANSMIT_TIMEOUT, so a resent CLOSE is answered.
CLOSE_LINGER = 15.0
MIN_SEED_BYTES = 16  ##< Shortest seed.
MAX_LATENCY_SAMPLES = 100000  ##< Pixel delays kept for the summary.
READ_TIMEOUT = 30.0  ##< Seconds without data before the stream is reopened.
CONFIG_ATTEMPTS = 3  ##< Attempts to read the server settings.
RECONNECT_DELAY = 2.0  ##< Seconds to wait before reconnecting.
GRID_COLUMNS = 8  ##< Columns of the guard test grid; also the vertical strips.
GRID_ROWS = 4  ##< Rows of the guard test grid; also the horizontal bands.
PROBE_PER_CELL = 12  ##< Test pixels per grid cell.
PROBE_WAIT = 2.0  ##< Seconds to watch after the last test pixel.
PROBE_MARGIN = 0.05  ##< Share of bad test pixels by which a larger region may lose.
BLOCK_SECONDS = 20.0  ##< Seconds in which none of our pixels appeared ...
BLOCK_PIXELS = 300  ##< ... while at least this many were sent: this /64 is ignored.
FEED_ALIVE = 5.0  ##< Seconds since the last live-feed change for the feed to count as alive.

HELLO = 1  ##< Frame type: connection request.
HELLO_REPLY = 2  ##< Frame type: answer to HELLO, with the responder's identity.
AUTH = 3  ##< Frame type: the initiator's identity.
READY = 4  ##< Frame type: session started.
ACK = 5  ##< Frame type: selective acknowledgement.
KEEPALIVE_TYPE = 6  ##< Frame type: keeps an idle connection alive.
FILE_OFFER = 7  ##< Frame type: file offered.
FILE_ANSWER = 8  ##< Frame type: offer accepted or refused.
DATA = 9  ##< Frame type: file data.
FILE_DONE = 10  ##< Frame type: file received, with the hash result.
FILE_CANCEL = 11  ##< Frame type: transfer cancelled.
CLOSE = 12  ##< Frame type: connection closed.

## Frame types that are acknowledged and resent when lost.
RELIABLE_TYPES = {FILE_OFFER, FILE_ANSWER, DATA, FILE_DONE, FILE_CANCEL, CLOSE}
## Frame type names, for messages.
TYPE_NAMES = {
    HELLO: "HELLO", HELLO_REPLY: "HELLO-REPLY", AUTH: "AUTH", READY: "READY",
    ACK: "ACK", KEEPALIVE_TYPE: "KEEPALIVE", FILE_OFFER: "FILE-OFFER",
    FILE_ANSWER: "FILE-ANSWER", DATA: "DATA", FILE_DONE: "FILE-DONE",
    FILE_CANCEL: "FILE-CANCEL", CLOSE: "CLOSE",
}

## FILE-ANSWER and FILE-DONE status texts.
ANSWER_TEXT = {0: "accepted", 1: "refused", 2: "file exists", 3: "too large"}

HELLO_FORMAT = ">BBBB4HQ16s32s"  ##< HELLO body layout.
REPLY_FORMAT = ">BBBB4H16s32s32s"  ##< HELLO-REPLY body layout, signature excluded.
OFFER_FORMAT = ">BQ32sB"  ##< FILE-OFFER fields before the name.
ANSWER_FORMAT = ">BBI"  ##< FILE-ANSWER: transfer ID, status, first missing chunk.
RESUME_BITS = 128  ##< Chunks after the first missing one that FILE-ANSWER describes.
MAP_MAGIC = b"pixelTransfer map 2\n"  ##< First bytes of a `.part.map` file.
MAP_FORMAT = ">Q32sH"  ##< Map fields: file size, SHA-256, chunk size.
OLD_MAP_MAGIC = b"pixelTransfer map 1\n"  ##< Earlier map, without chunk size (phase 1).
OLD_MAP_FORMAT = ">Q32s"  ##< Earlier map fields: file size, SHA-256.
MAP_SAVE_INTERVAL = 2.0  ##< Seconds between saves of the chunk map.

Region = tuple[int, int, int, int]  ##< x0, y0, width, height.
Pixel = tuple[int, bytes]  ##< Canvas pixel index and 3-byte RGB colour.


def hkdf(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """Derive key material with HKDF-SHA256 (RFC 5869).

    @param ikm Input key material.
    @param salt Salt.
    @param info Context information.
    @param length Number of bytes to return.
    @return The derived bytes.
    """
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    output, block = b"", b""
    for counter in itertools.count(1):
        if len(output) >= length:
            break
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        output += block
    return output[:length]


def bootstrap_key(seed: bytes) -> bytes:
    """Return the position key of the handshake frames (spec 11.3).

    @param seed Seed bytes.
    @return K_boot.
    """
    return hkdf(seed, b"pixelTransfer v1 bootstrap", b"positions")


def session_key(seed: bytes, handshake_hash: bytes) -> bytes:
    """Return the phase 1 position key of the session frames (spec 11.3).

    @param seed Seed bytes.
    @param handshake_hash The handshake hash H.
    @return K_pos.
    """
    return hkdf(seed, handshake_hash, b"positions")


def session_keys(shared: bytes, handshake_hash: bytes) -> tuple[bytes, bytes, bytes]:
    """Return the phase 2 session keys (spec 17.3).

    @param shared The X25519 shared secret Z.
    @param handshake_hash The handshake hash H.
    @return `(k_IR, k_RI, K_pos)`: the key of the frames from initiator to
            responder, the key of the frames back, and the position key.
    """
    okm = hkdf(shared, handshake_hash, b"pixelTransfer v1 keys", 96)
    return okm[:32], okm[32:64], okm[64:]


def x25519_public(key: X25519PrivateKey) -> bytes:
    """Return the raw 32-byte public key of an X25519 private key.

    @param key Private key.
    @return 32 bytes.
    """
    return key.public_key().public_bytes(serialization.Encoding.Raw,
                                         serialization.PublicFormat.Raw)


def x25519_shared(key: X25519PrivateKey, peer: bytes) -> bytes | None:
    """Return the X25519 shared secret, or None for an unusable peer key.

    @param key Own private key.
    @param peer Raw 32-byte public key of the peer.
    @return 32 bytes, or None.
    """
    try:
        return key.exchange(X25519PublicKey.from_public_bytes(peer))
    except ValueError:
        return None


def use_canvas_size(width: int, height: int) -> None:
    """Set the canvas size the tool works with.

    @param width Canvas width in pixels.
    @param height Canvas height in pixels.
    @throws ValueError If the size is not usable.
    """
    global WIDTH, HEIGHT, PIXELS  # pylint: disable=global-statement
    if not (isinstance(width, int) and isinstance(height, int)
            and 0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise ValueError(f"unusable canvas size {width}x{height}")
    WIDTH, HEIGHT, PIXELS = width, height, width * height


def check_region(region: Region) -> str | None:
    """Check that a region lies on the canvas and is large enough.

    @param region x0, y0, width and height.
    @return An error message, or None if the region is valid.
    """
    x0, y0, width, height = region
    if x0 < 0 or y0 < 0 or width <= 0 or height <= 0:
        return "region must have a non-negative origin and a positive size"
    if x0 + width > WIDTH or y0 + height > HEIGHT:
        return f"region must lie within the {WIDTH}x{HEIGHT} canvas"
    if width * height < MIN_REGION:
        return f"region must have at least {MIN_REGION} pixels"
    return None


def candidate_regions() -> list[Region]:
    """Return the regions an automatic choice is made from (spec 10.3).

    In order of preference: the whole canvas, the horizontal bands from the
    top, then the vertical strips from the left.

    @return Regions, most preferred first.
    """
    band, strip = HEIGHT // GRID_ROWS, WIDTH // GRID_COLUMNS
    return ([(0, 0, WIDTH, HEIGHT)]
            + [(0, row * band, WIDTH, band) for row in range(GRID_ROWS)]
            + [(column * strip, 0, strip, HEIGHT) for column in range(GRID_COLUMNS)])


def chunk_bytes(size: int, chunks: Iterable[int], chunk: int = CHUNK_BYTES) -> int:
    """Return the number of file bytes in the given chunks of a file.

    @param size File size in bytes.
    @param chunks Chunk indexes.
    @param chunk Chunk size in bytes.
    @return Number of bytes.
    """
    return sum(max(0, min(chunk, size - index * chunk)) for index in chunks)


def rate_text(size: int, earlier: int, seconds: float) -> str:
    """Describe a finished transfer: bytes, time, and the rate of this connection.

    @param size File size in bytes.
    @param earlier Bytes received in earlier connections.
    @param seconds Duration of this connection.
    @return One line of text.
    """
    now = size - earlier
    text = f"{size} bytes in {seconds:.0f} s"
    if earlier:
        text += f", {now} of them in this connection"
    return text + f" ({now / seconds:.0f} bytes/s)"


def region_text(region: Region) -> str:
    """Format a region as X,Y,W,H.

    @param region Region to format.
    @return Text such as `0,0,2560,1440`.
    """
    return ",".join(str(value) for value in region)


class PositionStream:
    """Pseudo-random pixel positions of one stream (spec section 11.2).

    Positions are generated in order and kept per frame until forgotten, so
    a frame's positions can be looked up again.
    """

    def __init__(self, key: bytes, direction: int, region: Region) -> None:
        """Create the stream.

        @param key Position key K.
        @param direction 0 for initiator to responder, 1 for the reverse.
        @param region x0, y0, width and height of the region.
        """
        ## Position key.
        self.key = key
        ## Direction byte, 0 or 1.
        self.direction = direction
        x0, y0, width, height = region
        ## Left edge of the region.
        self.x0 = x0
        ## Top edge of the region.
        self.y0 = y0
        ## Width of the region.
        self.width = width
        ## Cells per direction (M).
        self.cells = (self.width * height) // 2
        ## Rejection bound.
        self.limit = 2**32 - (2**32 % self.cells)
        ## Next SHA-256 block number.
        self.block = 0
        ## Unused words of the last block.
        self.words: deque[int] = deque()
        ## Last accepted cell numbers.
        self.recent: deque[int] = deque()
        ## The same, for lookups.
        self.recent_set: set[int] = set()
        ## Positions per frame.
        self.frames: dict[int, tuple[int, ...]] = {}
        ## Number of frames generated.
        self.generated = 0

    def next_position(self) -> int:
        """Generate the next position.

        @return Canvas pixel index `y * WIDTH + x`.
        """
        while True:
            if not self.words:
                digest = hashlib.sha256(
                    self.key + bytes([self.direction])
                    + self.block.to_bytes(8, "big")
                ).digest()
                self.block += 1
                self.words.extend(struct.unpack(">8I", digest))
            value = self.words.popleft()
            if value >= self.limit:
                continue
            cell = value % self.cells
            if cell in self.recent_set:
                continue
            self.recent.append(cell)
            self.recent_set.add(cell)
            if len(self.recent) > REUSE_EXCLUSION:
                self.recent_set.discard(self.recent.popleft())
            number = 2 * cell + self.direction
            x = self.x0 + number % self.width
            y = self.y0 + number // self.width
            return y * WIDTH + x

    def frame(self, index: int) -> tuple[int, ...]:
        """Return the positions of a frame, generating frames as needed.

        @param index Frame index.
        @return FRAME_PIXELS canvas pixel indices, in slot order.
        @throws KeyError If the frame was forgotten.
        """
        while self.generated <= index:
            self.frames[self.generated] = tuple(
                self.next_position() for _ in range(FRAME_PIXELS)
            )
            self.generated += 1
        return self.frames[index]

    def forget_before(self, index: int) -> None:
        """Drop the stored positions of frames before an index.

        @param index First frame to keep.
        """
        for old in [key for key in self.frames if key < index]:
            del self.frames[old]


def encode_frame(kind: int, index: int, floor_delta: int, body: bytes) -> bytes:
    """Code a phase 1 frame (spec section 12.1).

    @param kind Frame type.
    @param index Frame index.
    @param floor_delta Frame index minus the sender's floor, 0 to 255.
    @param body Message body, at most BODY_BYTES.
    @return FRAME_BYTES bytes.
    """
    if len(body) > BODY_BYTES:
        raise ValueError("message body too long")
    data = (
        struct.pack(">BBIBB", VERSION << 4 | kind, 0, index, len(body), floor_delta)
        + body + bytes(BODY_BYTES - len(body))
    )
    return data + struct.pack(">I", zlib.crc32(data))


def decode_frame(data: bytes, index: int) -> tuple[int, int, bytes] | None:
    """Check and decode a phase 1 frame.

    @param data FRAME_BYTES bytes read from the frame's positions.
    @param index The frame index those positions belong to.
    @return `(type, floor delta, body)`, or None if the CRC, version, index
            or length is wrong.
    """
    if len(data) != FRAME_BYTES:
        return None
    payload = data[:-CRC_BYTES]
    if zlib.crc32(payload) != struct.unpack(">I", data[-CRC_BYTES:])[0]:
        return None
    version_kind, _, frame_index, length, floor_delta = struct.unpack(
        ">BBIBB", payload[:HEADER_BYTES]
    )
    if version_kind >> 4 != VERSION or frame_index != index or length > BODY_BYTES:
        return None
    return version_kind & 0x0F, floor_delta, payload[HEADER_BYTES:HEADER_BYTES + length]


def frame_nonce(index: int) -> bytes:
    """Return the ChaCha20-Poly1305 nonce of a phase 2 frame (spec 12.2).

    @param index Frame index.
    @return 12 bytes: four zero bytes and the index as a big-endian uint64.
    """
    return bytes(4) + struct.pack(">Q", index)


def encode_secure_frame(cipher: ChaCha20Poly1305, kind: int, index: int,
                        floor_delta: int, body: bytes) -> bytes:
    """Code an encrypted phase 2 frame (spec section 12.2).

    @param cipher The sending direction's cipher.
    @param kind Frame type.
    @param index Frame index; it gives the nonce and is not transmitted.
    @param floor_delta Frame index minus the sender's floor, 0 to 255.
    @param body Message body, at most SECURE_BODY_BYTES.
    @return FRAME_BYTES bytes: ciphertext and tag.
    """
    if len(body) > SECURE_BODY_BYTES:
        raise ValueError("message body too long")
    plain = (struct.pack(">BBBB", VERSION << 4 | kind, 0, len(body), floor_delta)
             + body + bytes(SECURE_BODY_BYTES - len(body)))
    return cipher.encrypt(frame_nonce(index), plain, None)


def decode_secure_frame(cipher: ChaCha20Poly1305, data: bytes,
                        index: int) -> tuple[int, int, bytes] | None:
    """Check and decrypt a phase 2 frame.

    @param cipher The receiving direction's cipher.
    @param data FRAME_BYTES bytes read from the frame's positions.
    @param index The frame index those positions belong to.
    @return `(type, floor delta, body)`, or None if the tag, version or
            length is wrong: a damaged, old or forged frame.
    """
    if len(data) != FRAME_BYTES:
        return None
    try:
        plain = cipher.decrypt(frame_nonce(index), data, None)
    except InvalidTag:
        return None
    version_kind, _, length, floor_delta = struct.unpack(">BBBB", plain[:SECURE_HEADER_BYTES])
    if version_kind >> 4 != VERSION or length > SECURE_BODY_BYTES:
        return None
    return (version_kind & 0x0F, floor_delta,
            plain[SECURE_HEADER_BYTES:SECURE_HEADER_BYTES + length])


def encode_ack(base: int, received: Iterable[int]) -> bytes:
    """Code an ACK body (spec section 14).

    @param base Lowest frame index not yet received.
    @param received Frame indices above the base that were received.
    @return 20 bytes: base, then a 128-bit bitmap. Bit i, for frame
            base + 1 + i, is bit `0x80 >> (i % 8)` of byte `i // 8`.
    """
    bitmap = bytearray(LOOKAHEAD // 8)
    for index in received:
        bit = index - base - 1
        if 0 <= bit < LOOKAHEAD:
            bitmap[bit // 8] |= 0x80 >> (bit % 8)
    return struct.pack(">I", base) + bytes(bitmap)


def decode_ack(body: bytes) -> tuple[int, set[int]]:
    """Decode an ACK body.

    @param body Body from `encode_ack()`.
    @return The base and the set of acknowledged frame indices above it.
    @throws struct.error If the body is too short.
    """
    base = struct.unpack(">I", body[:4])[0]
    bitmap = body[4:4 + LOOKAHEAD // 8]
    if len(bitmap) != LOOKAHEAD // 8:
        raise struct.error("ACK body too short")
    acked = {
        base + 1 + bit for bit in range(LOOKAHEAD)
        if bitmap[bit // 8] & (0x80 >> (bit % 8))
    }
    return base, acked


def safe_name(raw: bytes, transfer_id: int) -> str:
    """Turn a received file name into a safe local name (spec section 18).

    @param raw File name from a FILE-OFFER, UTF-8.
    @param transfer_id Transfer ID, for the fallback name.
    @return The last path component without control characters or leading
            dots, or `transfer-<id>` if nothing is left.
    """
    name = raw.decode("utf-8", "replace").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127)
    name = name.lstrip(".").strip()
    return name or f"transfer-{transfer_id}"


def public_raw(key: Ed25519PublicKey) -> bytes:
    """Return the 32 raw bytes of a public key.

    @param key Public key.
    @return 32 bytes.
    """
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(key: Ed25519PublicKey) -> str:
    """Return a key fingerprint in the form `ssh-keygen -l` shows.

    @param key Public key.
    @return `SHA256:` and the unpadded base64 SHA-256 of the OpenSSH key blob.
    """
    line = key.public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    blob = base64.b64decode(line.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def raw_fingerprint(raw: bytes) -> str:
    """Return the fingerprint of a raw public key, or a hex dump if invalid.

    @param raw Raw public key.
    @return Fingerprint text.
    """
    try:
        return fingerprint(Ed25519PublicKey.from_public_bytes(raw))
    except ValueError:
        return raw.hex()


def verify(raw_key: bytes, signature: bytes, data: bytes) -> bool:
    """Check an Ed25519 signature.

    @param raw_key Raw public key.
    @param signature Signature.
    @param data Signed data.
    @return True if the signature is valid.
    """
    try:
        Ed25519PublicKey.from_public_bytes(raw_key).verify(signature, data)
    except (InvalidSignature, ValueError):
        return False
    return True


class Message:
    """A message waiting to be sent, or sent and not yet acknowledged."""

    def __init__(
        self,
        kind: int,
        body: bytes,
        held: bool = False,
        on_ack: Callable[[float], None] | None = None,
    ) -> None:
        """Create a message.

        @param kind Frame type.
        @param body Message body.
        @param held Keep the frame on the canvas until it is released.
        @param on_ack Called with the time when the message is acknowledged.
        """
        ## Frame type.
        self.kind = kind
        ## Message body.
        self.body = body
        ## Acknowledged and resent.
        self.reliable = kind in RELIABLE_TYPES
        ## Repaired until released.
        self.held = held
        ## Retransmissions so far.
        self.retries = 0
        ## Acknowledgement callback.
        self.on_ack = on_ack


class OutFrame:
    """A frame that was built for sending."""

    def __init__(self, index: int, message: Message, data: bytes, pixels: tuple[int, ...]) -> None:
        """Create the frame.

        @param index Frame index.
        @param message The message it carries.
        @param data FRAME_BYTES coded bytes.
        @param pixels Canvas positions, in slot order.
        """
        ## Frame index.
        self.index = index
        ## Carried message.
        self.message = message
        ## Repaired until released.
        self.held = message.held
        ## Canvas positions.
        self.pixels = pixels
        ## Slot colours.
        self.colours = [data[3 * i:3 * i + 3] for i in range(FRAME_PIXELS)]
        ## Repaints per slot.
        self.repairs = [0] * FRAME_PIXELS
        ## Slots not yet sent once.
        self.unsent = FRAME_PIXELS
        ## Time the last pixel was sent.
        self.last_sent = 0.0
        ## False once acknowledged, released or lost.
        self.active = True
        ## First send per slot.
        self.first_sent: list[float | None] = [None] * FRAME_PIXELS
        ## Slot's colour seen in the live feed.
        self.seen = [False] * FRAME_PIXELS
        ## Slot waiting in the repair queue.
        self.queued = [False] * FRAME_PIXELS


class OutStream:
    """The sending side of one frame stream."""

    def __init__(self, positions: PositionStream) -> None:
        """Create the stream.

        @param positions The stream's positions.
        """
        ## Position generator.
        self.positions = positions
        ## Index of the next frame.
        self.next_index = 0
        ## Reliable frames not acknowledged.
        self.unacked: dict[int, OutFrame] = {}

    def floor(self) -> int:
        """Return the oldest frame still to be acknowledged, or the next index.

        @return Frame index.
        """
        return min(self.unacked, default=self.next_index)

    def window_open(self) -> bool:
        """Return True if another reliable frame may be sent.

        @return True if the window has room.
        """
        return self.next_index - self.floor() < WINDOW


class InStream:
    """The receiving side of one frame stream (spec sections 13 and 14)."""

    def __init__(self, positions: PositionStream) -> None:
        """Create the stream.

        @param positions The stream's positions.
        """
        ## Position generator.
        self.positions = positions
        ## Lowest frame index not yet received.
        self.base = 0
        ## Frames received above the base.
        self.received: set[int] = set()
        ## Expected position -> frame index.
        self.table: dict[int, int] = {}
        ## Frames below this index are in the table.
        self.filled_to = 0
        ## Reliable frames received since the last ACK.
        self.pending_ack = False
        ## Send an ACK without waiting for the interval.
        self.force_ack = False
        ## Time of the last ACK.
        self.last_ack = -ACK_INTERVAL
        self.expect()

    def expect(self) -> None:
        """Add the frames of the look-ahead window to the table."""
        for index in range(max(self.filled_to, self.base), self.base + LOOKAHEAD):
            for position in self.positions.frame(index):
                self.table[position] = index
        self.filled_to = max(self.filled_to, self.base + LOOKAHEAD)

    def drop(self, index: int) -> None:
        """Remove a frame's positions from the table.

        @param index Frame index.
        """
        for position in self.positions.frame(index):
            if self.table.get(position) == index:
                del self.table[position]

    def accept(self, index: int, floor: int) -> None:
        """Record a valid frame and move the base.

        @param index Index of the received frame.
        @param floor The sender's floor from the frame header.
        """
        self.received.add(index)
        self.drop(index)
        if floor > self.base:
            for skipped in range(self.base, min(floor, self.filled_to)):
                if skipped not in self.received:
                    self.drop(skipped)
            self.base = floor
        while self.base in self.received:
            self.base += 1
        self.received = {done for done in self.received if done > self.base}
        self.expect()
        self.positions.forget_before(self.base)

    def wanted(self, index: int) -> bool:
        """Return True if a frame is expected and not yet received.

        @param index Frame index.
        @return True if the frame is wanted.
        """
        return index >= self.base and index not in self.received


class Peer:
    """The pixelTransfer protocol state machine for one peer.

    The peer does no input or output of its own. Feed it the canvas with
    `on_snapshot()` and `on_px()`, and call `tick()` every TICK seconds to
    get the pixels it wants painted.
    """

    def __init__(
        self,
        initiator: bool,
        seed: bytes,
        key: Ed25519PrivateKey,
        peer_key: bytes,
        region: Region | str | None = WHOLE_CANVAS,
        rate: float = DEFAULT_RATE,
        files: Iterable[Path] = (),
        download_dir: Path | None = None,
        overwrite: bool = False,
        log: Callable[[str], None] = print,
        wall: Callable[[], float] = time.time,
        verbose: bool = False,
        max_repairs: int = MAX_REPAIRS,
        encrypt: bool = False,
    ) -> None:
        """Create a peer.

        @param initiator True for the initiator, False for the responder.
        @param seed Seed bytes.
        @param key Own private key.
        @param peer_key The peer's raw public key.
        @param region Region of the canvas to use; WHOLE_CANVAS for the whole
               canvas; or None to choose one: the initiator tests the canvas
               for guarded areas, the responder looks for a HELLO in every
               candidate region.
        @param rate Sending rate in pixels per second.
        @param files Files to send after connecting.
        @param download_dir Directory for received files, or None to refuse
               offers.
        @param overwrite Replace existing files when receiving.
        @param log Function that reports events.
        @param wall Wall clock, for HELLO timestamps.
        @param verbose Report every lost frame.
        @param max_repairs Repaints per pixel before a frame is left to the
               retransmission timers.
        @param encrypt Use phase 2: the initiator asks for it and refuses a
               connection without it; the responder then refuses requests
               without it. A responder without it accepts both phases.
        """
        if region == WHOLE_CANVAS:
            region = (0, 0, WIDTH, HEIGHT)
        ## Role.
        self.initiator = initiator
        ## Seed bytes.
        self.seed = seed
        ## Own private key.
        self.key = key
        ## Own raw public key.
        self.own_key = public_raw(key.public_key())
        ## Expected raw public key of the peer.
        self.peer_key = peer_key
        ## Region of the canvas, once known.
        self.region: Region | None = None
        ## Sending rate in pixels per second.
        self.rate = rate
        ## Files still to send.
        self.files = deque(files)
        ## Directory for received files.
        self.download_dir = download_dir
        ## Replace existing files.
        self.overwrite = overwrite
        ## Event reporter.
        self.log = log
        ## Wall clock.
        self.wall = wall
        ## Report every lost frame.
        self.verbose = verbose
        ## Repaints per pixel of a frame not held.
        self.max_repairs = max_repairs
        ## Ask for (initiator) or require (responder) phase 2.
        self.encrypt = encrypt
        ## This connection uses phase 2.
        self.encrypted = False
        ## Own ephemeral key, phase 2.
        self.ephemeral: X25519PrivateKey | None = None
        ## X25519 shared secret until the keys are derived.
        self.shared = b""
        ## Cipher of own session frames.
        self.cipher_out: ChaCha20Poly1305 | None = None
        ## Cipher of the peer's frames.
        self.cipher_in: ChaCha20Poly1305 | None = None
        ## File bytes per DATA frame in this connection.
        self.chunk = CHUNK_BYTES

        ## K_boot.
        self.boot = bootstrap_key(seed)
        ## Direction of own frames.
        self.out_direction = 0 if initiator else 1
        ## Handshake frames sent.
        self.boot_out: OutStream | None = None
        ## Handshake frames read.
        self.boot_in: PositionStream | None = None
        ## Responder: candidate region -> stream whose frame 0 may hold a HELLO.
        self.hello_streams: dict[Region, PositionStream] = {}
        if not initiator:
            for candidate in candidate_regions() if region is None else [region]:
                self.hello_streams[candidate] = PositionStream(self.boot, 0, candidate)
        ## Positions of the handshake frames read.
        self.boot_watch: set[int] = set()
        ## Guard test pixels: position -> [colour, cell, appeared, reverted].
        self.probe: dict[int, list] = {}
        ## Test pixels still to send.
        self.probe_queue: deque[int] = deque()
        ## Time the last test pixel was sent.
        self.probe_last = 0.0
        if region is not None:
            self._set_region(region)
        else:
            self._watch_bootstrap()
        ## Session frames sent.
        self.session_out: OutStream | None = None
        ## Session frames read.
        self.session_in: InStream | None = None

        ## Copy of the canvas.
        self.mirror = bytearray(PIXELS * 3)
        ## Slots to send.
        self.pending: deque[tuple[OutFrame, int]] = deque()
        ## Slots to repaint.
        self.repairs: deque[tuple[OutFrame, int]] = deque()
        ## Echo checks, a heap.
        self.checks: list[tuple[float, int, OutFrame, int]] = []
        ## Tie-breaker for the heap.
        self.check_order = itertools.count()
        ## Reliable control messages.
        self.control: deque[Message] = deque()
        ## Lost messages to resend.
        self.retransmit: deque[Message] = deque()
        ## Pixels that may be sent now.
        self.tokens = 0.0
        ## Time of the last tick.
        self.last_emit: float | None = None

        ## Connection state.
        self.state = ("hello" if region is not None else "probe") if initiator else "listen"
        ## Time of the first tick.
        self.start_time: float | None = None
        ## Time the current handshake step began.
        self.state_time = 0.0
        ## Time of the last handshake read.
        self.last_boot_check = -BOOTSTRAP_CHECK
        ## Time of the last valid session frame.
        self.last_valid = 0.0
        ## Time the last session frame was built.
        self.last_built = 0.0
        ## HELLO body this session is based on.
        self.hello_body = b""
        ## H.
        self.handshake_hash = b""
        ## Held frames of the handshake.
        self.held: list[OutFrame] = []
        ## Nonces of the HELLOs answered.
        self.answered: set[bytes] = set()
        ## Keys already reported as refused.
        self.refused: set[bytes] = set()
        ## Request without encryption reported.
        self.warned_plain = False
        ## Time CLOSE was sent or received.
        self.close_time: float | None = None

        ## Last outgoing transfer ID.
        self.transfer_id = 0
        ## Outgoing transfer.
        self.tx: dict | None = None
        ## Incoming transfer.
        self.rx: dict | None = None
        ## True when the peer has stopped.
        self.finished = False
        ## 0 if every transfer succeeded.
        self.exit_code = 0
        ## Counters.
        self.stats = {"frames": 0, "resent": 0, "repairs": 0, "pixels": 0,
                      "received": 0, "sent_ok": 0, "received_ok": 0,
                      "failed": 0, "painted_over": 0, "never_seen": 0}
        ## Lost frames by the number of their pixels that were wrong on the canvas.
        self.lost_by_wrong = {"0": 0, "1": 0, "2": 0, "3+": 0}
        ## Positions of reliable session frames and held frames -> (frame, slot).
        self.own: dict[int, tuple[OutFrame, int]] = {}
        ## Seconds until own pixels appeared.
        self.latencies: list[float] = []
        ## First send since own pixels last appeared.
        self.unseen_since: float | None = None
        ## Watched pixels sent since own pixels last appeared.
        self.unseen_count = 0
        ## Time of the last live-feed change.
        self.last_feed = 0.0

    # ----- input -----------------------------------------------------------

    def on_snapshot(self, rgb: bytes, now: float) -> None:
        """Take over a full canvas image.

        @param rgb WIDTH * HEIGHT * 3 bytes, row by row.
        @param now Monotonic time.
        """
        self.mirror[:] = rgb
        frames = set(self.session_in.table.values()) if self.session_in else set()
        self._process(frames, True, now)

    def on_px(self, data: bytes, now: float) -> None:
        """Apply a `px` batch: 6-byte entries of pixel index and RGB.

        @param data Decoded event data.
        @param now Monotonic time.
        """
        table = self.session_in.table if self.session_in else {}
        if data:
            self.last_feed = now
        touched: set[int] = set()
        boot_touched = False
        mirror = self.mirror
        for i in range(0, len(data) - 5, 6):
            position = data[i] << 16 | data[i + 1] << 8 | data[i + 2]
            if position >= PIXELS:
                continue
            mirror[3 * position:3 * position + 3] = data[i + 3:i + 6]
            if self.probe:
                test = self.probe.get(position)
                if test is not None:
                    if data[i + 3:i + 6] == test[0]:
                        test[2] = True
                        self._appeared()
                    elif test[2]:
                        test[3] = True
            own = self.own.get(position)
            if own is not None:
                self._seen(own[0], own[1], data[i + 3:i + 6], now)
            frame = table.get(position)
            if frame is not None:
                touched.add(frame)
            if position in self.boot_watch:
                boot_touched = True
        self._process(touched, boot_touched, now)

    def _seen(self, frame: OutFrame, slot: int, colour: bytes, now: float) -> None:
        """Handle a live-feed change of one of our own pixels.

        The first time our colour appears, its delay is recorded. If the
        pixel changes to another colour after that, it was painted over, and
        it is repaired at once instead of at the next echo check (spec 15).

        @param frame Frame the pixel belongs to.
        @param slot Pixel slot in the frame.
        @param colour New colour of the pixel, 3 bytes.
        @param now Monotonic time.
        """
        if not frame.active:
            return
        if colour == frame.colours[slot]:
            if not frame.seen[slot]:
                frame.seen[slot] = True
                self._appeared()
                sent = frame.first_sent[slot]
                if sent is not None and len(self.latencies) < MAX_LATENCY_SAMPLES:
                    self.latencies.append(now - sent)
        elif frame.seen[slot]:
            self._queue_repair(frame, slot)

    def _appeared(self) -> None:
        """Note that one of our watched pixels appeared in the live feed."""
        self.unseen_since = None
        self.unseen_count = 0

    def _watched_sent(self, now: float) -> None:
        """Note that a pixel whose appearance is watched was sent.

        @param now Monotonic time.
        """
        if self.unseen_since is None:
            self.unseen_since = now
        self.unseen_count += 1

    def _check_blocked(self, now: float) -> None:
        """Stop if the server ignores our pings (spec 9.4).

        None of our watched pixels appeared for BLOCK_SECONDS, although at
        least BLOCK_PIXELS were sent and the live feed shows other changes.

        @param now Monotonic time.
        """
        if (self.unseen_since is not None and self.unseen_count >= BLOCK_PIXELS
                and now - self.unseen_since >= BLOCK_SECONDS
                and now - self.last_feed < FEED_ALIVE):
            self._fail(
                f"none of the last {self.unseen_count} pixels sent appeared on the canvas "
                f"in {now - self.unseen_since:.0f} s, while the live feed shows other "
                "changes: the server ignores pings from this /64 (rate limit or block). "
                "Try again later, or from another network.")

    def _queue_repair(self, frame: OutFrame, slot: int) -> None:
        """Queue a slot for repainting, if it may still be repaired.

        @param frame Frame the slot belongs to.
        @param slot Pixel slot in the frame.
        """
        if not frame.queued[slot] and (frame.held or frame.repairs[slot] < self.max_repairs):
            frame.queued[slot] = True
            self.repairs.append((frame, slot))

    def _retire(self, frame: OutFrame) -> None:
        """Mark a frame inactive and stop watching its pixels.

        @param frame Frame to retire.
        """
        frame.active = False
        for position in frame.pixels:
            if self.own.get(position, (None,))[0] is frame:
                del self.own[position]

    def _read(self, positions: PositionStream, index: int,
              cipher: ChaCha20Poly1305 | None = None) -> tuple[int, int, bytes] | None:
        """Read and decode a frame from the mirror.

        @param positions Stream the frame belongs to.
        @param index Frame index.
        @param cipher Cipher of an encrypted stream, or None for a clear one.
        @return `(type, floor delta, body)`, or None if the frame cannot be decoded yet.
        """
        mirror = self.mirror
        data = b"".join(
            mirror[3 * p:3 * p + 3] for p in positions.frame(index)
        )
        if cipher is not None:
            return decode_secure_frame(cipher, data, index)
        return decode_frame(data, index)

    def _process(self, frames: set[int], boot_touched: bool, now: float) -> None:
        """Decode touched frames.

        @param frames Indexes of session frames with changed pixels.
        @param boot_touched True if a handshake frame changed.
        @param now Monotonic time.
        """
        if boot_touched:
            self._check_bootstrap(now)
        session_in = self.session_in
        if session_in is None:
            return
        for index in sorted(frames):
            if self.finished or not session_in.wanted(index):
                continue
            decoded = self._read(session_in.positions, index, self.cipher_in)
            if decoded is not None:
                kind, floor_delta, body = decoded
                self.stats["received"] += 1
                session_in.accept(index, index - floor_delta)
                self._on_session_frame(kind, body, now)

    # ----- output ----------------------------------------------------------

    def tick(self, now: float) -> list[Pixel]:
        """Run the timers and return the pixels to paint in this tick.

        @param now Monotonic time.
        @return `(pixel index, RGB bytes)` pairs, at most the rate budget.
        """
        if self.start_time is None:
            self.start_time = self.state_time = now
            if self.state == "probe":
                self._start_probe()
            elif self.initiator:
                self._send_hello(now)
        if not self.finished:
            self._check_blocked(now)
        if not self.finished:
            self._timers(now)
        self._run_checks(now)
        return self._emit(now)

    def _emit(self, now: float) -> list[Pixel]:
        """Return pixels within the rate budget.

        @param now Monotonic time.
        @return Pixels to send now.
        """
        elapsed = TICK if self.last_emit is None else now - self.last_emit
        self.last_emit = now
        self.tokens = min(self.tokens + self.rate * elapsed, self.rate * TICK + 1)
        pixels = []
        while self.tokens >= 1 and not self.finished:
            pixel = self._next_pixel(now)
            if pixel is None:
                break
            pixels.append(pixel)
            self.tokens -= 1
        self.stats["pixels"] += len(pixels)
        return pixels

    def _next_pixel(self, now: float) -> Pixel | None:
        """Return the next pixel to send: a repair first, then frame slots.

        @param now Monotonic time.
        @return The pixel, or None if there is nothing to send.
        """
        if self.state == "probe":
            if not self.probe_queue:
                return None
            position = self.probe_queue.popleft()
            self.probe_last = now
            self._watched_sent(now)
            return position, self.probe[position][0]
        while self.repairs:
            frame, slot = self.repairs.popleft()
            frame.queued[slot] = False
            if frame.active:
                frame.repairs[slot] += 1
                self.stats["repairs"] += 1
                return self._sent(frame, slot, now)
        while True:
            if not self.pending and not self._build(now):
                return None
            frame, slot = self.pending.popleft()
            if frame.active:
                frame.unsent -= 1
                return self._sent(frame, slot, now)

    def _sent(self, frame: OutFrame, slot: int, now: float) -> Pixel:
        """Record that a slot is sent and schedule its echo check.

        @param frame Frame the slot belongs to.
        @param slot Pixel slot in the frame.
        @param now Monotonic time.
        @return The pixel to send.
        """
        if not frame.seen[slot] and self.own.get(frame.pixels[slot], (None,))[0] is frame:
            self._watched_sent(now)
        frame.last_sent = now
        if frame.first_sent[slot] is None:
            frame.first_sent[slot] = now
        heapq.heappush(self.checks, (now + ECHO_DELAY, next(self.check_order), frame, slot))
        return frame.pixels[slot], frame.colours[slot]

    def _run_checks(self, now: float) -> None:
        """Compare sent pixels with the mirror and queue repairs (spec 15).

        @param now Monotonic time.
        """
        while self.checks and self.checks[0][0] <= now:
            _, _, frame, slot = heapq.heappop(self.checks)
            if not frame.active:
                continue
            position = frame.pixels[slot]
            if self.mirror[3 * position:3 * position + 3] == frame.colours[slot]:
                if frame.held:
                    heapq.heappush(
                        self.checks,
                        (now + HELD_CHECK, next(self.check_order), frame, slot),
                    )
            else:
                self._queue_repair(frame, slot)

    def _send_frame(
        self, stream: OutStream, message: Message, now: float, index: int | None = None
    ) -> OutFrame:
        """Code a message into a frame and queue its slots.

        @param stream Stream to send on.
        @param message Message to send.
        @param now Monotonic time.
        @param index Fixed frame index for handshake frames, or None for the
               stream's next index.
        @return The frame.
        """
        if index is None:
            index = stream.next_index
            stream.next_index += 1
        floor = min(
            list(stream.unacked) + ([index] if message.reliable else []),
            default=index,
        )
        delta = min(255, index - floor)
        if stream is self.session_out and self.cipher_out is not None:
            data = encode_secure_frame(self.cipher_out, message.kind, index, delta, message.body)
        else:
            data = encode_frame(message.kind, index, delta, message.body)
        frame = OutFrame(index, message, data, stream.positions.frame(index))
        if message.reliable:
            stream.unacked[index] = frame
        if message.held or (message.reliable and stream is self.session_out):
            for slot, position in enumerate(frame.pixels):
                self.own[position] = (frame, slot)
        self.pending.extend((frame, slot) for slot in range(FRAME_PIXELS))
        self.stats["frames"] += 1
        if stream is self.session_out:
            self.last_built = now
            stream.positions.forget_before(index)
        return frame

    def _build(self, now: float) -> bool:
        """Build the next session frame, if there is anything to send.

        Priority: ACK, control messages, retransmissions, file data, and a
        KEEPALIVE when idle.

        @return True if a frame was queued.
        @param now Monotonic time.
        """
        stream, session_in = self.session_out, self.session_in
        if stream is None or session_in is None or self.state != "established":
            return False
        if session_in.pending_ack and (
            session_in.force_ack or now - session_in.last_ack >= ACK_INTERVAL
        ):
            body = encode_ack(session_in.base, session_in.received)
            session_in.pending_ack = session_in.force_ack = False
            session_in.last_ack = now
            self._send_frame(stream, Message(ACK, body), now)
            return True
        if stream.window_open():
            for messages in (self.control, self.retransmit):
                if messages:
                    self._send_frame(stream, messages.popleft(), now)
                    return True
            message = self._next_data()
            if message is not None:
                self._send_frame(stream, message, now)
                return True
        if now - self.last_built >= KEEPALIVE:
            self._send_frame(stream, Message(KEEPALIVE_TYPE, b""), now)
            return True
        return False

    # ----- timers ----------------------------------------------------------

    def _timers(self, now: float) -> None:
        """Run handshake, retransmission and connection timers.

        @param now Monotonic time.
        """
        if self.state == "probe":
            if not self.probe_queue and now - self.probe_last >= PROBE_WAIT:
                self._choose_region(now)
            return
        if self.state == "hello" and now - self.state_time >= HELLO_REFRESH:
            self._send_hello(now)
        if self.state in ("hello", "auth") and now - self.start_time >= HANDSHAKE_TIMEOUT:
            self._fail("no connection within the handshake timeout")
            return
        if self.state == "replied" and now - self.state_time >= HANDSHAKE_TIMEOUT:
            self.log("Handshake not completed; listening again.")
            self._release_held()
            self.state = "listen"
        if now - self.last_boot_check >= BOOTSTRAP_CHECK:
            self._check_bootstrap(now)
        if self.state != "established":
            return
        stream = self.session_out
        for frame in list(stream.unacked.values()):
            if frame.unsent == 0 and now - frame.last_sent > RETRANSMIT_TIMEOUT:
                self._lost(frame, f"not acknowledged within {RETRANSMIT_TIMEOUT:g} s")
        if now - self.last_valid > PEER_TIMEOUT:
            if self.initiator or (self.rx is not None and self.rx["state"] == "receiving"):
                self._fail("no frames from the peer; connection lost")
            else:
                self.log("Peer stopped sending; connection closed.")
                self._finish()
        elif self.close_time is not None:
            limit = CLOSE_TIMEOUT if self.initiator else CLOSE_LINGER
            if now - self.close_time >= limit:
                if self.initiator:
                    self.log("Peer did not confirm the close.")
                self._finish()

    def _lost(self, frame: OutFrame, reason: str) -> None:
        """Handle a reliable frame that was not acknowledged.

        @param frame The frame.
        @param reason Why it counts as lost, for the verbose report.
        """
        stream = self.session_out
        stream.unacked.pop(frame.index, None)
        wrong = [
            slot for slot, position in enumerate(frame.pixels)
            if self.mirror[3 * position:3 * position + 3] != frame.colours[slot]
        ]
        painted_over = sum(1 for slot in wrong if frame.seen[slot])
        self.stats["painted_over"] += painted_over
        self.stats["never_seen"] += len(wrong) - painted_over
        self.lost_by_wrong[str(len(wrong)) if len(wrong) < 3 else "3+"] += 1
        self._retire(frame)
        message = frame.message
        message.retries += 1
        self.stats["resent"] += 1
        if self.verbose:
            self.log(f"Frame {frame.index} ({TYPE_NAMES[message.kind]}) lost: "
                     f"{reason}; {len(wrong)} of {FRAME_PIXELS} pixels wrong "
                     f"({painted_over} painted over, {len(wrong) - painted_over} "
                     f"never appeared); resending (attempt {message.retries + 1}).")
        if message.retries > MAX_RETRANSMITS:
            if message.kind == CLOSE:
                self.log("Peer did not confirm the close.")
                self._finish()
            else:
                self._fail("a message was lost too often; giving up")
        else:
            self.retransmit.append(message)

    def _fail(self, reason: str) -> None:
        """Stop with an error.

        @param reason Error message for the log.
        """
        self.log(f"Error: {reason}")
        self._abort_transfers()
        self.state = "failed"
        self.exit_code = 1
        self.finished = True

    def _finish(self) -> None:
        """Stop normally."""
        self._abort_transfers()
        self.state = "closed"
        self.finished = True
        if self.stats["failed"]:
            self.exit_code = 1

    def interrupt(self) -> None:
        """Stop at once, keeping a partial download so that it can be resumed."""
        if not self.finished:
            self._abort_transfers()
            self.state = "interrupted"
            self.finished = True

    def _abort_transfers(self) -> None:
        """Close open transfer files, keeping partial downloads."""
        if self.rx is not None and self.rx["state"] == "receiving":
            self._save_map(0.0, force=True)
            self.rx["file"].close()
            self.log(f"Incomplete file kept as {self.rx['part']}; "
                     f"{self.rx['count']} of {self.rx['chunks']} chunks, to be resumed.")
            self.stats["failed"] += 1
            self.rx = None
        if self.tx is not None:
            self.tx["file"].close()
            self.stats["failed"] += 1
            self.tx = None

    def _release_held(self) -> None:
        """Stop repairing the held handshake frames."""
        for frame in self.held:
            self._retire(frame)
        self.held.clear()

    # ----- region ----------------------------------------------------------

    def _set_region(self, region: Region) -> None:
        """Use a region for the handshake and the session.

        @param region Region to use.
        """
        self.region = region
        self.boot_out = OutStream(PositionStream(self.boot, self.out_direction, region))
        self.boot_in = PositionStream(self.boot, 1 - self.out_direction, region)
        self._watch_bootstrap()

    def _watch_bootstrap(self) -> None:
        """Collect the positions of the handshake frames to read."""
        watch: set[int] = set()
        for stream in self.hello_streams.values():
            watch.update(stream.frame(0))
        if self.boot_in is not None:
            watch.update(self.boot_in.frame(0))
            watch.update(self.boot_in.frame(1))
        self.boot_watch = watch

    def _start_probe(self) -> None:
        """Queue test pixels in every cell of the grid (spec 10.3)."""
        rng = random.Random(os.urandom(16))
        cell_width, cell_height = WIDTH // GRID_COLUMNS, HEIGHT // GRID_ROWS
        for row in range(GRID_ROWS):
            for column in range(GRID_COLUMNS):
                placed = 0
                while placed < PROBE_PER_CELL:
                    x = column * cell_width + rng.randrange(cell_width)
                    y = row * cell_height + rng.randrange(cell_height)
                    position = y * WIDTH + x
                    if position in self.probe:
                        continue
                    current = bytes(self.mirror[3 * position:3 * position + 3])
                    colour = current
                    while colour == current:
                        colour = rng.randbytes(3)
                    self.probe[position] = [colour, (column, row), False, False]
                    self.probe_queue.append(position)
                    placed += 1
        self.log(f"Testing {len(self.probe)} pixels for guarded areas.")

    def _choose_region(self, now: float) -> None:
        """Pick the region whose test pixels fared best, then send HELLO.

        @param now Monotonic time.
        """
        cells: dict[tuple[int, int], list[int]] = {}
        reverted = lost = 0
        for _, cell, appeared, was_reverted in self.probe.values():
            counts = cells.setdefault(cell, [0, 0])
            counts[0] += 1
            if was_reverted or not appeared:
                counts[1] += 1
            reverted += was_reverted
            lost += not appeared
        total = len(self.probe)
        cell_width, cell_height = WIDTH // GRID_COLUMNS, HEIGHT // GRID_ROWS

        def score(region: Region) -> float:
            """Return the share of test pixels painted back in a region.

            @param region Candidate region.
            @return A fraction from 0 to 1; lower is better.
            """
            x0, y0, width, height = region
            inside = [counts for (column, row), counts in cells.items()
                      if x0 <= column * cell_width < x0 + width
                      and y0 <= row * cell_height < y0 + height]
            return sum(c[1] for c in inside) / max(1, sum(c[0] for c in inside))

        scores = [(score(region), region) for region in candidate_regions()]
        best = min(value for value, _ in scores)
        value, region = next(item for item in scores if item[0] <= best + PROBE_MARGIN)
        self.log(f"Guard test: {reverted} of {total} test pixels painted back, "
                 f"{lost} never appeared; using region {region_text(region)} "
                 f"({100 * value:.0f}% bad, whole canvas {100 * scores[0][0]:.0f}%).")
        if lost == total:
            self._fail("none of the test pixels appeared on the canvas: the server "
                       "ignores pings from this /64 (rate limit or block). Try again "
                       "later, or from another network.")
            return
        if lost > total // 2:
            self.log("Most test pixels never appeared: pings from this network may be "
                     "blocked or rate limited.")
        if self.verbose:
            self.log("Bad test pixels per cell, % (columns of "
                     f"{cell_width} px, rows of {cell_height} px):")
            for row in range(GRID_ROWS):
                self.log("  " + " ".join(
                    f"{100 * cells[(column, row)][1] // max(1, cells[(column, row)][0]):3d}"
                    for column in range(GRID_COLUMNS)))
        self.probe = {}
        self._set_region(region)
        self.state = "hello"
        self._send_hello(now)

    # ----- handshake -------------------------------------------------------

    def _send_hello(self, now: float) -> None:
        """Paint a new HELLO (spec section 16).

        @param now Monotonic time.
        """
        x0, y0, width, height = self.region
        caps, ephemeral = 0, bytes(32)
        if self.encrypt:
            self.ephemeral = X25519PrivateKey.generate()
            caps, ephemeral = CAP_ENCRYPT, x25519_public(self.ephemeral)
        self.hello_body = struct.pack(
            HELLO_FORMAT, VERSION, caps, FRAME_PIXELS, int(self.rate),
            x0, y0, width, height, int(self.wall()), os.urandom(16), ephemeral,
        )
        self._release_held()
        self.held.append(self._send_frame(
            self.boot_out, Message(HELLO, self.hello_body, held=True), now, index=0
        ))
        self.state_time = now

    def _hash(self, reply_without_signature: bytes) -> bytes:
        """Return the handshake hash H.

        @param reply_without_signature HELLO-REPLY body without its signature.
        @return 32 bytes.
        """
        return hashlib.sha256(
            b"pixelTransfer v1" + hashlib.sha256(self.seed).digest()
            + self.hello_body + reply_without_signature
        ).digest()

    def _check_bootstrap(self, now: float) -> None:
        """Read the handshake frames that are relevant in this state.

        @param now Monotonic time.
        """
        self.last_boot_check = now
        if self.initiator and self.state == "hello":
            decoded = self._read(self.boot_in, 0)
            if decoded and decoded[0] == HELLO_REPLY:
                self._on_reply(decoded[2], now)
        elif not self.initiator and self.state in ("listen", "replied"):
            newest = None
            for region, stream in self.hello_streams.items():
                decoded = self._read(stream, 0)
                if decoded and decoded[0] == HELLO:
                    fields = self._hello_fields(decoded[2], region)
                    if fields is not None and (newest is None or fields[0] > newest[0]):
                        newest = (fields[0], decoded[2], region)
            if newest is not None:
                self._on_hello(newest[1], newest[2], now)
            if self.state == "replied":
                decoded = self._read(self.boot_in, 1)
                if decoded and decoded[0] == AUTH:
                    self._on_auth(decoded[2], now)

    def _parameters_match(self, version: int, size: int, region: tuple,
                          expected: Region | None) -> bool:
        """Check the version, frame size and region of a handshake message.

        @param version Protocol version in the message.
        @param size Frame size in pixels in the message.
        @param region Region in the message, as `(x, y, width, height)`.
        @param expected Region the message must name.
        @return True if all three match.
        """
        return version == VERSION and size == FRAME_PIXELS and tuple(region) == expected

    def _hello_fields(self, body: bytes, region: Region) -> tuple[int, bytes] | None:
        """Return the timestamp and nonce of a HELLO that may be answered.

        @param body HELLO body.
        @param region Region the HELLO was read in; it must name that region.
        @return `(timestamp, nonce)`, or None to ignore the HELLO.
        """
        try:
            fields = struct.unpack(HELLO_FORMAT, body)
        except struct.error:
            return None
        version, caps, size, _, x0, y0, width, height, stamp, nonce, _ = fields
        if nonce in self.answered or abs(self.wall() - stamp) > HELLO_MAX_AGE:
            return None
        if not self._parameters_match(version, size, (x0, y0, width, height), region):
            return None
        if caps & ~CAP_ENCRYPT:
            return None
        if self.encrypt and not caps & CAP_ENCRYPT:
            if not self.warned_plain:
                self.warned_plain = True
                self.log("Ignored a connection request without encryption "
                         "(listening with --encrypt).")
            return None
        return stamp, nonce

    def _refuse(self, raw_key: bytes, what: str) -> None:
        """Report a refused key, once per key.

        @param raw_key Raw public key that was refused.
        @param what What the key sent, for the message.
        """
        if raw_key not in self.refused:
            self.refused.add(raw_key)
            self.log(f"Refused {what} from unknown key {raw_fingerprint(raw_key)}.")

    def _on_hello(self, body: bytes, region: Region, now: float) -> None:
        """Answer a valid HELLO with a HELLO-REPLY (responder).

        @param body HELLO body, checked with `_hello_fields()`.
        @param region Region the HELLO was read in.
        @param now Monotonic time.
        """
        fields = struct.unpack(HELLO_FORMAT, body)
        caps, nonce, peer_ephemeral = fields[1] & CAP_ENCRYPT, fields[9], fields[10]
        own_ephemeral = bytes(32)
        if caps:
            ephemeral = X25519PrivateKey.generate()
            shared = x25519_shared(ephemeral, peer_ephemeral)
            if shared is None:
                self.answered.add(nonce)
                return
            own_ephemeral = x25519_public(ephemeral)
        self._release_held()
        if region != self.region:
            self._set_region(region)
        self.hello_body = body
        self.encrypted = bool(caps)
        self.shared = shared if caps else b""
        reply = struct.pack(
            REPLY_FORMAT, VERSION, caps, FRAME_PIXELS, int(self.rate),
            *self.region, os.urandom(16), own_ephemeral, self.own_key,
        )
        self.handshake_hash = self._hash(reply)
        signature = self.key.sign(b"pixelTransfer responder" + self.handshake_hash)
        self.held.append(self._send_frame(
            self.boot_out, Message(HELLO_REPLY, reply + signature, held=True), now, index=0
        ))
        self.answered.add(nonce)
        self.state, self.state_time = "replied", now
        where = f" in region {region_text(region)}" if len(self.hello_streams) > 1 else ""
        self.log(f"Connection request received{where}; replied.")

    def _on_reply(self, body: bytes, now: float) -> None:
        """Check a HELLO-REPLY and answer with AUTH (initiator).

        @param body HELLO-REPLY body.
        @param now Monotonic time.
        """
        size = struct.calcsize(REPLY_FORMAT)
        try:
            fields = struct.unpack(REPLY_FORMAT, body[:size])
        except struct.error:
            return
        signature = body[size:size + 64]
        (version, caps, frame_size, _, x0, y0, width, height, _, responder_ephemeral,
         responder_key) = fields
        if not self._parameters_match(version, frame_size, (x0, y0, width, height),
                                      self.region):
            return
        handshake_hash = self._hash(body[:size])
        if responder_key != self.peer_key:
            self._refuse(responder_key, "reply")
            return
        if not verify(responder_key, signature, b"pixelTransfer responder" + handshake_hash):
            return
        if caps != (CAP_ENCRYPT if self.encrypt else 0):
            self._fail("the peer answered without encryption, which --encrypt requires"
                       if self.encrypt else "the peer answered with unknown capabilities")
            return
        if self.encrypt:
            shared = x25519_shared(self.ephemeral, responder_ephemeral)
            if shared is None:
                return
            self.encrypted, self.shared = True, shared
        self.handshake_hash = handshake_hash
        self._start_session()
        self._release_held()
        signature = self.key.sign(b"pixelTransfer initiator" + handshake_hash + self.own_key)
        self.held.append(self._send_frame(
            self.boot_out, Message(AUTH, self.own_key + signature, held=True), now, index=1
        ))
        self.state, self.state_time = "auth", now
        self.log(f"Peer {raw_fingerprint(responder_key)} answered; authenticating.")

    def _on_auth(self, body: bytes, now: float) -> None:
        """Check AUTH and start the session (responder).

        @param body AUTH body.
        @param now Monotonic time.
        """
        initiator_key, signature = body[:32], body[32:96]
        if len(signature) != 64:
            return
        if initiator_key != self.peer_key:
            self._refuse(initiator_key, "authentication")
            return
        if not verify(initiator_key, signature,
                      b"pixelTransfer initiator" + self.handshake_hash + initiator_key):
            return
        self._start_session()
        self.held.append(self._send_frame(self.session_out, Message(READY, b"", held=True), now))
        self._established(now)

    def _start_session(self) -> None:
        """Create the session streams, and in phase 2 the ciphers.

        In phase 2 the keys come from the X25519 shared secret and the
        handshake hash; the ephemeral key and the secret are then dropped.
        """
        if self.encrypted:
            k_ir, k_ri, key = session_keys(self.shared, self.handshake_hash)
            out_key, in_key = (k_ir, k_ri) if self.initiator else (k_ri, k_ir)
            self.cipher_out, self.cipher_in = ChaCha20Poly1305(out_key), ChaCha20Poly1305(in_key)
            self.chunk = SECURE_CHUNK_BYTES
            self.shared, self.ephemeral = b"", None
        else:
            key = session_key(self.seed, self.handshake_hash)
        out_direction = 0 if self.initiator else 1
        self.session_out = OutStream(PositionStream(key, out_direction, self.region))
        self.session_in = InStream(PositionStream(key, 1 - out_direction, self.region))

    def _established(self, now: float) -> None:
        """Enter the established state.

        @param now Monotonic time.
        """
        self.state = "established"
        self.last_valid = self.last_built = now
        how = "encrypted" if self.encrypted else "not encrypted"
        self.log(f"Connected to {raw_fingerprint(self.peer_key)} ({how}).")
        if self.initiator:
            self._release_held()
            self._next_file(now)

    # ----- session ---------------------------------------------------------

    def _on_session_frame(self, kind: int, body: bytes, now: float) -> None:
        """Handle a valid session frame.

        @param kind Frame type.
        @param body Message body.
        @param now Monotonic time.
        """
        self.last_valid = now
        if self.state == "auth":
            self._established(now)
        elif not self.initiator and self.held:
            self._release_held()
        if kind in RELIABLE_TYPES:
            self.session_in.pending_ack = True
        handlers = {
            ACK: self._on_ack, FILE_OFFER: self._on_offer, FILE_ANSWER: self._on_answer,
            DATA: self._on_data, FILE_DONE: self._on_done, FILE_CANCEL: self._on_cancel,
            CLOSE: self._on_close,
        }
        handler = handlers.get(kind)
        if handler is not None:
            try:
                handler(body, now)
            except (struct.error, ValueError, IndexError):
                self.log(f"Ignored a malformed message of type {kind}.")

    def _on_ack(self, body: bytes, now: float) -> None:
        """Process a selective ACK (spec section 14).

        @param body ACK body.
        @param now Monotonic time.
        """
        base, acked = decode_ack(body)
        stream = self.session_out
        for index, frame in list(stream.unacked.items()):
            if index < base or index in acked:
                del stream.unacked[index]
                self._retire(frame)
                if frame.message.on_ack is not None:
                    frame.message.on_ack(now)
        for index, frame in list(stream.unacked.items()):
            later = sum(1 for done in acked if done > index)
            if frame.unsent == 0 and later >= FAST_RETRANSMIT:
                self._lost(frame, f"{later} later frames acknowledged")

    def _on_close(self, body: bytes, now: float) -> None:
        """The peer closes the connection.

        @param body CLOSE body.
        @param now Monotonic time.
        """
        if self.close_time is None:
            self.log("Peer closed the connection.")
            self.close_time = now
        self.session_in.force_ack = True

    # ----- sending files ---------------------------------------------------

    def _next_file(self, now: float) -> None:
        """Offer the next file, or close the connection when all are sent.

        @param now Monotonic time.
        """
        while self.files:
            path = Path(self.files.popleft())
            try:
                handle = path.open("rb")
                digest = hashlib.sha256()
                size = 0
                for block in iter(lambda: handle.read(1 << 16), b""):
                    digest.update(block)
                    size += len(block)
            except OSError as exc:
                self.log(f"Cannot read {path}: {exc}")
                self.stats["failed"] += 1
                continue
            self.transfer_id = self.transfer_id % 255 + 1
            name = path.name.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", "ignore").encode()
            fields = struct.pack(
                OFFER_FORMAT, self.transfer_id, size, digest.digest(), len(name)
            ) + name
            if not self.encrypted:
                fields += self.key.sign(b"pixelTransfer offer" + self.handshake_hash + fields)
            chunks = (size + self.chunk - 1) // self.chunk
            self.tx = {"id": self.transfer_id, "path": path, "file": handle, "size": size,
                       "chunks": chunks, "next": 0, "acked": 0, "state": "offered",
                       "start": now, "skip": set()}
            self.control.append(Message(FILE_OFFER, fields))
            self.log(f"Offering {path.name} ({size} bytes, {chunks} chunks).")
            return
        if self.initiator and self.close_time is None:
            self.control.append(Message(CLOSE, b"\x00", on_ack=lambda _now: self._finish()))
            self.close_time = now

    def _next_data(self) -> Message | None:
        """Return the next DATA message of the outgoing transfer, if any.

        @return The message, or None if no chunk may be sent now.
        """
        tx = self.tx
        if tx is None or tx["state"] != "sending":
            return None
        while tx["next"] in tx["skip"]:
            tx["next"] += 1
        if tx["next"] >= tx["chunks"]:
            return None
        chunk = tx["next"]
        tx["next"] += 1
        tx["file"].seek(chunk * self.chunk)
        data = tx["file"].read(self.chunk)
        return Message(DATA, struct.pack(">BI", tx["id"], chunk) + data,
                       on_ack=lambda now, tx=tx: self._chunk_acked(tx))

    def _chunk_acked(self, tx: dict) -> None:
        """Count an acknowledged chunk.

        @param tx Outgoing transfer.
        """
        tx["acked"] += 1
        if tx["acked"] >= tx["chunks"] and tx["state"] == "sending":
            tx["state"] = "waiting"

    def _on_answer(self, body: bytes, now: float) -> None:
        """The peer accepted or refused an offer.

        @param body FILE-ANSWER body.
        @param now Monotonic time.
        """
        head = struct.calcsize(ANSWER_FORMAT)
        transfer_id, status, first = struct.unpack(ANSWER_FORMAT, body[:head])
        tx = self.tx
        if tx is None or transfer_id != tx["id"] or tx["state"] != "offered":
            return
        if status == 0:
            first = min(first, tx["chunks"])
            bitmap = body[head:head + RESUME_BITS // 8]
            skip = set(range(first))
            for bit in range(8 * len(bitmap)):
                if bitmap[bit // 8] & (0x80 >> (bit % 8)) and first + bit < tx["chunks"]:
                    skip.add(first + bit)
            tx["skip"] = skip
            tx["earlier"] = chunk_bytes(tx["size"], skip, self.chunk)
            tx["next"] = first
            tx["acked"] = len(skip)
            tx["state"] = "sending" if tx["acked"] < tx["chunks"] else "waiting"
            tx["start"] = now
            if skip:
                self.log(f"Resuming {tx['path'].name}: the peer has {len(skip)} of "
                         f"{tx['chunks']} chunks.")
            else:
                self.log(f"Sending {tx['path'].name}.")
        else:
            self.log(f"Peer refused {tx['path'].name}: "
                     f"{ANSWER_TEXT.get(status, f'status {status}')}.")
            tx["file"].close()
            self.stats["failed"] += 1
            self.tx = None
            self._next_file(now)

    def _on_done(self, body: bytes, now: float) -> None:
        """The peer received a whole file.

        @param body FILE-DONE body.
        @param now Monotonic time.
        """
        transfer_id, status = struct.unpack(">BB", body[:2])
        tx = self.tx
        if tx is None or transfer_id != tx["id"]:
            return
        tx["file"].close()
        self._drop_data(transfer_id)
        seconds = max(now - tx["start"], 1e-9)
        if status == 0:
            self.stats["sent_ok"] += 1
            self.log(f"Sent {tx['path'].name}: "
                     f"{rate_text(tx['size'], tx.get('earlier', 0), seconds)}.")
        else:
            self.stats["failed"] += 1
            self.log(f"Peer reports a wrong hash for {tx['path'].name}.")
        self.tx = None
        self._next_file(now)

    def _drop_data(self, transfer_id: int) -> None:
        """Stop resending DATA of a transfer that the peer has finished.

        @param transfer_id ID of the finished transfer.
        """
        def is_data(message: Message) -> bool:
            """Return True for a DATA message of this transfer.

            @param message Queued message.
            @return True if the message is to be dropped.
            """
            return message.kind == DATA and message.body[0] == transfer_id

        stream = self.session_out
        for index, frame in list(stream.unacked.items()):
            if is_data(frame.message):
                del stream.unacked[index]
                self._retire(frame)
        self.retransmit = deque(m for m in self.retransmit if not is_data(m))

    def _on_cancel(self, body: bytes, now: float) -> None:
        """The peer cancelled a transfer.

        @param body FILE-CANCEL body.
        @param now Monotonic time.
        """
        transfer_id = body[0]
        if self.rx is not None and self.rx["id"] == transfer_id and self.rx["state"] == "receiving":
            self.log("Peer cancelled the transfer.")
            self._abort_transfers()
        elif self.tx is not None and self.tx["id"] == transfer_id:
            self.log(f"Peer cancelled {self.tx['path'].name}.")
            self.tx["file"].close()
            self.stats["failed"] += 1
            self.tx = None
            self._next_file(now)

    # ----- receiving files -------------------------------------------------

    def _answer(self, transfer_id: int, status: int, have: bytearray | None = None) -> None:
        """Queue a FILE-ANSWER, with the chunks already held when resuming.

        @param transfer_id Transfer ID of the offer.
        @param status 0 to accept, or a refusal code.
        @param have One byte per chunk, non-zero for chunks already held.
        """
        first, bitmap = 0, b""
        if have and any(have):
            first = have.find(0) if 0 in have else len(have)
            bits = bytearray(RESUME_BITS // 8)
            for bit in range(RESUME_BITS):
                if first + bit < len(have) and have[first + bit]:
                    bits[bit // 8] |= 0x80 >> (bit % 8)
            bitmap = bytes(bits)
        self.control.append(Message(
            FILE_ANSWER, struct.pack(ANSWER_FORMAT, transfer_id, status, first) + bitmap))

    @staticmethod
    def _map_path(part: Path) -> Path:
        """Return the chunk map file of a `.part` file.

        @param part Path of the `.part` file.
        @return Path of the map file.
        """
        return part.with_name(part.name + ".map")

    def _save_map(self, now: float, force: bool = False) -> None:
        """Write the incoming transfer's chunk map, at most every 2 s.

        @param now Monotonic time.
        @param force Write now, however recent the last write.
        """
        rx = self.rx
        if rx is None or (not force and now - rx["saved"] < MAP_SAVE_INTERVAL):
            return
        rx["saved"] = now
        try:
            rx["file"].flush()
            os.fsync(rx["file"].fileno())
            bits = bytearray((rx["chunks"] + 7) // 8)
            for chunk, held in enumerate(rx["have"]):
                if held:
                    bits[chunk // 8] |= 0x80 >> (chunk % 8)
            path = self._map_path(rx["part"])
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_bytes(MAP_MAGIC + struct.pack(MAP_FORMAT, rx["size"], rx["digest"],
                                                          self.chunk) + bytes(bits))
            os.replace(temporary, path)
        except (OSError, ValueError) as exc:
            self.log(f"Cannot save the chunk map of {rx['part']}: {exc}")

    def _load_map(self, part: Path, size: int, digest: bytes, chunks: int) -> bytearray | None:
        """Return the chunks held in a `.part` file of the same file, if any.

        A map written with another chunk size (the other phase) is converted:
        a chunk counts as held if all its bytes are in chunks held there.

        @param part Path of the `.part` file.
        @param size File size in bytes.
        @param digest SHA-256 hash of the file.
        @param chunks Number of chunks of the file in this connection.
        @return One byte per chunk, nonzero if held; or None if there is no usable map.
        """
        try:
            data = self._map_path(part).read_bytes()
            if not part.is_file():
                return None
        except OSError:
            return None
        if data.startswith(MAP_MAGIC):
            head = len(MAP_MAGIC) + struct.calcsize(MAP_FORMAT)
            if len(data) < head:
                return None
            old_size, old_digest, old_chunk = struct.unpack(MAP_FORMAT, data[len(MAP_MAGIC):head])
        elif data.startswith(OLD_MAP_MAGIC):
            head = len(OLD_MAP_MAGIC) + struct.calcsize(OLD_MAP_FORMAT)
            if len(data) < head:
                return None
            old_size, old_digest = struct.unpack(OLD_MAP_FORMAT, data[len(OLD_MAP_MAGIC):head])
            old_chunk = CHUNK_BYTES
        else:
            return None
        if (old_size, old_digest) != (size, digest) or old_chunk == 0:
            return None
        old_chunks = (size + old_chunk - 1) // old_chunk
        bits = data[head:]
        if len(bits) != (old_chunks + 7) // 8:
            return None
        held = [bool(bits[k // 8] & (0x80 >> (k % 8))) for k in range(old_chunks)]
        if old_chunk == self.chunk:
            return bytearray(held)
        have = bytearray(chunks)
        for k in range(chunks):
            first = k * self.chunk
            last = min(size, first + self.chunk) - 1
            have[k] = all(held[first // old_chunk:last // old_chunk + 1])
        return have

    def _remove_map(self, part: Path) -> None:
        """Delete the chunk map of a `.part` file.

        @param part Path of the `.part` file.
        """
        try:
            self._map_path(part).unlink()
        except OSError:
            pass

    def _on_offer(self, body: bytes, now: float) -> None:
        """Check a file offer and accept or refuse it.

        @param body FILE-OFFER body.
        @param now Monotonic time.
        """
        head = struct.calcsize(OFFER_FORMAT)
        transfer_id, size, digest, name_length = struct.unpack(OFFER_FORMAT, body[:head])
        fields = body[:head + name_length]
        signature = body[head + name_length:head + name_length + 64]
        if not self.encrypted and not verify(
                self.peer_key, signature, b"pixelTransfer offer" + self.handshake_hash + fields):
            self.log("Ignored a file offer with an invalid signature.")
            return
        if self.rx is not None and self.rx["id"] == transfer_id and self.rx["digest"] == digest:
            return
        name = safe_name(body[head:head + name_length], transfer_id)
        if self.download_dir is None:
            self._answer(transfer_id, 1)
            return
        target = self.download_dir / name
        part = self.download_dir / (name + ".part")
        if target.exists() and not self.overwrite:
            self.log(f"Refused {name}: the file exists.")
            self._answer(transfer_id, 2)
            return
        chunks = (size + self.chunk - 1) // self.chunk
        have = self._load_map(part, size, digest, chunks)
        try:
            handle = part.open("r+b") if have is not None else part.open("wb")
        except OSError as exc:
            self.log(f"Cannot write {part}: {exc}")
            self._answer(transfer_id, 1)
            return
        if have is None:
            have = bytearray(chunks)
            self._remove_map(part)
        count = sum(have)
        self.rx = {"id": transfer_id, "size": size, "digest": digest, "name": name,
                   "target": target, "part": part, "file": handle, "chunks": chunks,
                   "have": have, "count": count, "state": "receiving",
                   "start": now, "saved": now,
                   "earlier": chunk_bytes(size, (k for k, held in enumerate(have) if held),
                                          self.chunk)}
        self._answer(transfer_id, 0, have)
        if count:
            self.log(f"Resuming {name} ({size} bytes): {count} of {chunks} chunks "
                     "already received.")
        else:
            self.log(f"Receiving {name} ({size} bytes).")
        if count == chunks:
            self._finish_rx(now)

    def _on_data(self, body: bytes, now: float) -> None:
        """Store a received chunk.

        @param body DATA body.
        @param now Monotonic time.
        """
        transfer_id, chunk = struct.unpack(">BI", body[:5])
        data = body[5:]
        rx = self.rx
        if rx is None or rx["id"] != transfer_id or rx["state"] != "receiving":
            return
        if chunk >= rx["chunks"] or rx["have"][chunk]:
            return
        if len(data) != min(self.chunk, rx["size"] - chunk * self.chunk):
            return
        rx["file"].seek(chunk * self.chunk)
        rx["file"].write(data)
        rx["have"][chunk] = 1
        rx["count"] += 1
        if rx["count"] == rx["chunks"]:
            self._finish_rx(now)
        else:
            self._save_map(now)

    def _finish_rx(self, now: float) -> None:
        """Check the hash of a complete file and report the result.

        @param now Monotonic time.
        """
        rx = self.rx
        rx["file"].close()
        rx["state"] = "done"
        self._remove_map(rx["part"])
        digest = hashlib.sha256()
        with rx["part"].open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 16), b""):
                digest.update(block)
        ok = digest.digest() == rx["digest"]
        seconds = max(now - rx["start"], 1e-9)
        if ok:
            os.replace(rx["part"], rx["target"])
            self.stats["received_ok"] += 1
            self.log(f"Received {rx['target']}: "
                     f"{rate_text(rx['size'], rx['earlier'], seconds)}.")
        else:
            self.stats["failed"] += 1
            self.log(f"Wrong hash for {rx['name']}; kept as {rx['part']}.")
        self.control.append(Message(FILE_DONE, struct.pack(">BB", rx["id"], 0 if ok else 1)))

    # ----- status ----------------------------------------------------------

    def summary(self) -> str:
        """Return the counters for the end of a run, one or more lines.

        @return Text for the log.
        """
        stats = self.stats
        lines = [f"Summary: {stats['frames']} frames sent, {stats['resent']} resent; "
                 f"{stats['pixels']} pixels sent, {stats['repairs']} of them repairs; "
                 f"{stats['received']} frames received."]
        if stats["resent"]:
            by_wrong = ", ".join(f"{key}: {value}" for key, value in self.lost_by_wrong.items())
            lines.append(f"Lost frames by pixels wrong on the canvas: {by_wrong}. "
                         f"Wrong pixels: {stats['painted_over']} painted over, "
                         f"{stats['never_seen']} never appeared.")
        if self.latencies:
            ordered = sorted(self.latencies)
            median = ordered[len(ordered) // 2] * 1000
            slow = ordered[int(len(ordered) * 0.9)] * 1000
            worst = ordered[-1] * 1000
            lines.append(f"Own pixels appeared after {median:.0f} ms (median), "
                         f"{slow:.0f} ms (90%), {worst:.0f} ms (slowest); "
                         f"{len(ordered)} measured.")
        return "\n".join(lines)

    def status(self) -> str:
        """Return a one-line progress summary.

        @return One line of text.
        """
        parts = [self.state]
        if self.tx is not None:
            done = min(self.tx["acked"] * self.chunk, self.tx["size"])
            parts.append(f"sending {self.tx['path'].name} {done}/{self.tx['size']} bytes")
        if self.rx is not None and self.rx["state"] == "receiving":
            done = min(self.rx["count"] * self.chunk, self.rx["size"])
            parts.append(f"receiving {self.rx['name']} {done}/{self.rx['size']} bytes")
        stats = self.stats
        parts.append(f"frames {stats['frames']} resent {stats['resent']} "
                     f"repairs {stats['repairs']}")
        return "  ".join(parts)


# ----- files and keys ------------------------------------------------------

def check_private(path: Path) -> None:
    """Refuse a secret file that other users can read, as SSH does.

    @param path Private key or seed file.
    @throws ValueError If the file is readable by group or others.
    """
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise ValueError(f"{path} is accessible by other users; "
                         f"run: chmod 600 {path}")


def read_seed(path: Path) -> bytes:
    """Read a seed file (spec section 17.1).

    @param path Seed file.
    @return The file's bytes without one final line ending.
    @throws OSError If the file cannot be read.
    @throws ValueError If the seed is too short or readable by others.
    """
    check_private(path)
    seed = path.read_bytes()
    for ending in (b"\r\n", b"\n"):
        if seed.endswith(ending):
            seed = seed[:-len(ending)]
            break
    if len(seed) < MIN_SEED_BYTES:
        raise ValueError(f"seed must be at least {MIN_SEED_BYTES} bytes")
    return seed


def load_private_key(path: Path) -> Ed25519PrivateKey:
    """Load an OpenSSH Ed25519 private key, asking for its passphrase if needed.

    @param path Private key file.
    @return The key.
    @throws OSError If the file cannot be read.
    @throws ValueError If it is not an Ed25519 private key.
    """
    check_private(path)
    data = path.read_bytes()
    try:
        key = serialization.load_ssh_private_key(data, password=None)
    except TypeError:
        passphrase = getpass.getpass(f"Passphrase for {path}: ").encode()
        key = serialization.load_ssh_private_key(data, password=passphrase)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"{path} is not an Ed25519 key")
    return key


def load_public_key(path: Path) -> Ed25519PublicKey:
    """Load an OpenSSH Ed25519 public key (`ssh-ed25519 <base64> [comment]`).

    @param path Public key file.
    @return The key.
    @throws OSError If the file cannot be read.
    @throws ValueError If it is not an Ed25519 public key.
    """
    try:
        key = serialization.load_ssh_public_key(path.read_bytes().strip())
    except UnsupportedAlgorithm:
        raise ValueError(f"{path} is not an OpenSSH public key") from None
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError(f"{path} is not an Ed25519 public key")
    return key


def write_secret(path: Path, data: bytes) -> None:
    """Create a file readable only by its owner; never overwrite.

    @param path File to create.
    @param data Contents.
    @throws FileExistsError If the file exists.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def keygen(path: Path, comment: str) -> str:
    """Create an Ed25519 key pair in OpenSSH format.

    @param path Private key file; the public key goes to `<path>.pub`.
    @param comment Comment for the public key.
    @return The fingerprint.
    @throws FileExistsError If either file exists.
    """
    public_path = Path(str(path) + ".pub")
    if public_path.exists():
        raise FileExistsError(f"{public_path} exists")
    key = Ed25519PrivateKey.generate()
    write_secret(path, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ))
    line = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    public_path.write_bytes(line + (b" " + comment.encode() if comment else b"") + b"\n")
    return fingerprint(key.public_key())


# ----- server connection ---------------------------------------------------

def fetch_config(server: str) -> dict:
    """Read the server settings from `/api/config`.

    @param server Server base URL.
    @return The settings.
    @throws OSError If all CONFIG_ATTEMPTS requests fail.
    @throws ValueError If the answer is not JSON.
    """
    url = server.rstrip("/") + "/api/config"
    for attempt in range(1, CONFIG_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(url, timeout=READ_TIMEOUT) as response:
                return json.loads(response.read())
        except OSError:
            if attempt == CONFIG_ATTEMPTS:
                raise
            time.sleep(RECONNECT_DELAY)
    return {}


def prefix_groups(prefix: str) -> str:
    """Return the first four groups of an IPv6 /64 prefix such as `2001:db8::/64`.

    @param prefix Prefix with a length of 64.
    @return Text such as `2001:db8:0:0`.
    """
    network = ipaddress.IPv6Network(prefix, strict=False)
    groups = network.network_address.exploded.split(":")[:4]
    return ":".join(f"{int(group, 16):x}" for group in groups)


def decode_snapshot(png: bytes) -> bytes | None:
    """Decode a canvas snapshot to RGB bytes.

    @param png PNG image of the whole canvas.
    @return WIDTH * HEIGHT * 3 bytes, or None if the image is unusable.
    """
    try:
        from PIL import Image
        with Image.open(BytesIO(png)) as image:
            if image.size != (WIDTH, HEIGHT):
                return None
            return image.convert("RGB").tobytes()
    except (ImportError, OSError, ValueError):
        return None


def read_events(server: str, events: queue.Queue, stop: threading.Event) -> None:
    """Read the live feed and queue snapshots and `px` batches.

    Runs until `stop` is set. Queues `(kind, value)`: `"snapshot"` with RGB
    bytes, `"px"` with the batch data, or `"error"` with a message; after an
    error it reconnects.

    @param server Server base URL.
    @param events Queue that receives the results.
    @param stop Set to end the thread.
    """
    url = server.rstrip("/") + "/api/events"
    while not stop.is_set():
        try:
            request = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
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
                        if event == "reset":
                            break
                        if event in ("px", "snapshot") and data:
                            payload = base64.b64decode("".join(data))
                            if event == "px":
                                events.put(("px", payload))
                            else:
                                rgb = decode_snapshot(payload)
                                if rgb is None:
                                    events.put(("error", "unusable snapshot"))
                                else:
                                    events.put(("snapshot", rgb))
                        event, data = "", []
            if not stop.is_set():
                events.put(("error", "stream ended; reconnecting"))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            events.put(("error", f"connection lost: {exc!r}; reconnecting"))
        except Exception as exc:  # pylint: disable=broad-except
            # The reader must never die: without it the peer is blind.
            events.put(("error", f"unexpected error: {exc!r}; reconnecting"))
        stop.wait(RECONNECT_DELAY)


## Address flags in /proc/net/if_inet6 that make an address unsuitable as a
## source: temporary, DAD failed, deprecated, tentative.
UNUSABLE_ADDRESS_FLAGS = 0x01 | 0x08 | 0x20 | 0x40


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


def resolve_source(text: str, table: str | None = None) -> str:
    """Turn `--source` into an IPv6 address: an address, or an interface name.

    @param text An IPv6 address, or the name of an interface.
    @param table Contents of /proc/net/if_inet6, for tests.
    @return The source address.
    @throws ValueError If neither works.
    """
    try:
        return str(ipaddress.IPv6Address(text))
    except ValueError:
        return interface_address(text, table)


class Pinger:
    """Send pixels as ICMPv6 echo requests (spec section 9.1)."""

    def __init__(self, prefix: str, fping: str | None = None,
                 source: str | None = None) -> None:
        """Open an ICMPv6 socket, or fall back to fping.

        @param prefix First four groups of the server's /64 prefix.
        @param fping Path to fping, used if no ICMPv6 socket can be opened.
        @param source IPv6 address to send from, or None to let the system
               choose. Its /64 is the one the server counts.
        @throws OSError If neither a socket nor fping is available, or the
                source address cannot be used.
        """
        ## Address prefix.
        self.prefix = prefix
        ## fping path, if used.
        self.fping = None
        ## ICMPv6 socket, if used.
        self.sock = None
        ## Description of the method in use.
        self.method = ""
        ## Echo sequence number.
        self.sequence = 0
        ## Echo identifier.
        self.ident = int.from_bytes(os.urandom(2), "big")
        ## fping processes.
        self.running: list[subprocess.Popen] = []
        ## Pings that could not be sent.
        self.errors = 0
        ## Source address, or None.
        self.source = source
        origin = f" from {source}" if source else ""
        for kind, method in ((socket.SOCK_DGRAM, "ICMPv6 datagram socket"),
                             (socket.SOCK_RAW, "raw ICMPv6 socket")):
            try:
                sock = socket.socket(socket.AF_INET6, kind, socket.IPPROTO_ICMPV6)
            except (OSError, AttributeError):
                continue
            if source:
                try:
                    sock.bind((source, 0))
                except OSError as exc:
                    sock.close()
                    raise OSError(f"cannot send from {source}: {exc.strerror or exc}") from exc
            sock.setblocking(False)
            self.sock = sock
            self.method = method + origin
            return
        if fping is None:
            raise OSError("cannot open an ICMPv6 socket and fping is not available")
        self.fping, self.method = fping, "fping" + origin

    def address(self, position: int, colour: bytes) -> str:
        """Return the ping address that paints a pixel.

        @param position Canvas pixel index.
        @param colour RGB colour, 3 bytes.
        @return IPv6 address.
        """
        y, x = divmod(position, WIDTH)
        return f"{self.prefix}:{x}:{y}:{colour[0]:02x}{colour[1]:02x}:{colour[2]:02x}00"

    def send(self, pixels: list[Pixel]) -> None:
        """Send one ping per pixel, without waiting for replies.

        @param pixels Pixels as `(position, colour)`.
        """
        if not pixels:
            return
        addresses = [self.address(position, colour) for position, colour in pixels]
        if self.sock is not None:
            for address in addresses:
                self.sequence = (self.sequence + 1) & 0xFFFF
                packet = struct.pack("!BBHHH", 128, 0, 0, self.ident, self.sequence)
                try:
                    self.sock.sendto(packet, (address, 0))
                except OSError:
                    self.errors += 1
            try:
                while self.sock.recv(1500):
                    pass
            except OSError:
                pass
            return
        self.running = [process for process in self.running if process.poll() is None]
        self.running.append(subprocess.Popen(
            [self.fping, "--ipv6", "--quiet", "--count=1", "--interval=1",
             "--timeout=100", *([f"--src={self.source}"] if self.source else []),
             *addresses],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))


def run_peer(peer: Peer, server: str, pinger: Pinger) -> int:
    """Connect a peer to the server and run it until it finishes.

    @param peer The peer.
    @param server Server base URL.
    @param pinger Sends the peer's pixels.
    @return The peer's exit code, or 130 if interrupted.
    """
    events: queue.Queue = queue.Queue()
    stop = threading.Event()
    thread = threading.Thread(target=read_events, args=(server, events, stop), daemon=True)
    thread.start()
    connected = False
    next_tick = next_status = time.monotonic()
    try:
        while not peer.finished:
            now = time.monotonic()
            if now < next_tick:
                try:
                    kind, value = events.get(timeout=next_tick - now)
                except queue.Empty:
                    continue
                now = time.monotonic()
                if kind == "snapshot":
                    if not connected:
                        peer.log("Connected to the live feed.")
                    connected = True
                    peer.on_snapshot(value, now)
                elif kind == "px" and connected:
                    peer.on_px(value, now)
                elif kind == "error":
                    peer.log(f"Live feed: {value}")
                continue
            if connected:
                pinger.send(peer.tick(now))
            next_tick += TICK
            if next_tick < now:
                next_tick = now + TICK
            if now >= next_status:
                next_status = now + 1.0
                show_status(peer.status())
    except KeyboardInterrupt:
        show_status("")
        peer.log("Interrupted.")
        peer.interrupt()
        for line in peer.summary().splitlines():
            peer.log(line)
        return 130
    finally:
        stop.set()
    show_status("")
    for line in peer.summary().splitlines():
        peer.log(line)
    return peer.exit_code


def show_status(text: str) -> None:
    """Show text on the status line of the terminal.

    @param text One line, without a line break.
    """
    if sys.stderr.isatty():
        sys.stderr.write("\r\033[K" + text[:150])
        sys.stderr.flush()


def log_line(text: str) -> None:
    """Print an event above the status line.

    @param text Event text.
    """
    if sys.stderr.isatty():
        sys.stderr.write("\r\033[K")
    print(time.strftime("%H:%M:%S ") + text, file=sys.stderr, flush=True)


# ----- command line --------------------------------------------------------

def parse_region(text: str) -> Region | None:
    """Parse `X,Y,W,H`, or `auto` for None, for argparse.

    @param text Command-line value.
    @return The region, or None for `auto`.
    @throws argparse.ArgumentTypeError If the text is not a valid region.
    """
    if text == "auto":
        return None
    try:
        values = tuple(int(part) for part in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("region must be X,Y,W,H") from None
    if len(values) != 4:
        raise argparse.ArgumentTypeError("region must be X,Y,W,H")
    return values  # type: ignore[return-value]


def connect(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Run `listen` or `send`.

    @param args Parsed command line.
    @param parser Parser, for error messages.
    @return Exit status.
    """
    if not 0 <= args.repairs <= 20:
        parser.error("repairs must be between 0 and 20")
    if not (math.isfinite(args.rate) and args.rate > 0):
        parser.error("rate must be a number greater than zero")
    try:
        seed = read_seed(args.seed_file)
        key = load_private_key(args.key)
        peer_key = public_raw(load_public_key(args.peer_key))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if peer_key == public_raw(key.public_key()):
        parser.error("the peer key is your own key")

    prefix, rate = args.prefix, args.rate
    try:
        config = fetch_config(args.server)
    except (OSError, ValueError) as exc:
        print(f"Warning: cannot read the server settings: {exc}", file=sys.stderr)
        config = {}
    global MAX_RATE  # pylint: disable=global-statement
    if config:
        try:
            use_canvas_size(config.get("width"), config.get("height"))
        except ValueError as exc:
            parser.error(f"server settings: {exc}")
        limit = config.get("rate")
        if isinstance(limit, (int, float)) and limit > 0:
            MAX_RATE = float(limit)
        if prefix is None and config.get("prefix"):
            prefix = prefix_groups(config["prefix"])
    else:
        print(f"Warning: assuming a {WIDTH}x{HEIGHT} canvas and {MAX_RATE:g} px/s "
              "per /64; the peer must see the same canvas size.", file=sys.stderr)
    prefix = prefix or PIXELPINGS_PREFIX
    if rate > MAX_RATE * RATE_MARGIN:
        rate = MAX_RATE * RATE_MARGIN
        print(f"Warning: server rate limit is {MAX_RATE:g} px/s; sending at {rate:g}.",
              file=sys.stderr)
    problem = check_region(args.region) if args.region is not None else None
    if problem:
        parser.error(problem)

    try:
        source = resolve_source(args.source) if args.source else None
    except ValueError as exc:
        parser.error(str(exc))
    try:
        pinger = Pinger(prefix, shutil.which(args.fping), source)
    except OSError as exc:
        parser.error(str(exc))

    files: list[Path] = []
    download_dir = None
    if args.command == "send":
        for path in args.files:
            if not path.is_file():
                parser.error(f"not a file: {path}")
            files.append(path)
    else:
        download_dir = args.dir
        if not download_dir.is_dir():
            parser.error(f"not a directory: {download_dir}")

    peer = Peer(args.command == "send", seed, key, peer_key, args.region, rate,
                files, download_dir, args.overwrite, log_line, verbose=args.verbose,
                max_repairs=args.repairs, encrypt=args.encrypt)
    if args.encrypt:
        phase = "; encryption required"
    else:
        phase = "; not encrypted" if args.command == "send" else ""
    log_line(f"Own key {fingerprint(key.public_key())}, peer "
             f"{raw_fingerprint(peer_key)}; sending with {pinger.method} at {rate:g} px/s, "
             f"{args.repairs} repairs per pixel{phase}.")
    log_line("Waiting for the peer." if args.command == "send" else "Listening.")
    return run_peer(peer, args.server, pinger)


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run a subcommand.

    @param argv Arguments, without the program name.
    @return Exit status.
    """
    parser = argparse.ArgumentParser(
        description="Transfer files over the Pixelpings canvas (pixelTransfer)."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    keygen_parser = commands.add_parser("keygen", help="create an Ed25519 key pair")
    keygen_parser.add_argument(
        "path", type=Path, help="private key file; .pub is added for the public key"
    )
    keygen_parser.add_argument("--comment", default="pixeltransfer", help="public key comment")

    seed_parser = commands.add_parser("seedgen", help="create a seed file")
    seed_parser.add_argument("path", type=Path, help="seed file to create")

    print_parser = commands.add_parser("fingerprint", help="print a key's fingerprint")
    print_parser.add_argument("path", type=Path, help="public or private key file")

    for name, text in (("listen", "wait for a peer and receive files"),
                       ("send", "connect to a peer and send files")):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("--seed-file", type=Path, required=True, help="shared seed file")
        sub.add_argument("--key", type=Path,
                         default=Path.home() / ".pixelpings" / "id_ed25519",
                         help="own private key (default: ~/.pixelpings/id_ed25519)")
        sub.add_argument("--peer-key", type=Path, required=True, help="the peer's public key file")
        sub.add_argument("--region", type=parse_region, default=None,
                         help="canvas region X,Y,W,H, the same on both sides, or "
                         "auto: the sender tests the canvas and picks the least "
                         "guarded region, the listener finds it (default: auto)")
        sub.add_argument("--rate", type=float, default=DEFAULT_RATE,
                         help="pixels per second; at most 95%% of the server's "
                         f"limit per /64 is used (default: {DEFAULT_RATE:g})")
        sub.add_argument("--server", default=DEFAULT_SERVER,
                         help=f"server URL (default: {DEFAULT_SERVER})")
        sub.add_argument("--prefix", help="first four groups of the server's /64 address "
                         f"prefix (default: from the server, else {PIXELPINGS_PREFIX})")
        sub.add_argument("--fping", default="fping",
                         help="fping executable, used if no ICMPv6 socket can be opened")
        sub.add_argument("--source", metavar="ADDRESS|INTERFACE",
                         help="send pings from this IPv6 address, or from the global "
                         "address of this interface; the server counts its /64 "
                         "(default: chosen by the system)")
        sub.add_argument("--encrypt", action="store_true",
                         help="encrypt the connection (phase 2) and refuse it without "
                         "encryption" if name == "send" else
                         "accept only encrypted connections (phase 2); without it, "
                         "both kinds are accepted")
        sub.add_argument("-v", "--verbose", action="store_true",
                         help="report every lost frame and why")
        sub.add_argument("--repairs", type=int, default=MAX_REPAIRS,
                         help="repaints per wrong pixel before a frame is resent "
                         f"(default: {MAX_REPAIRS})")
        if name == "listen":
            sub.add_argument("--dir", type=Path, default=Path("."),
                             help="directory for received files (default: .)")
            sub.add_argument("--overwrite", action="store_true", help="replace existing files")
        else:
            sub.add_argument("files", type=Path, nargs="+", help="files to send")
            sub.set_defaults(overwrite=False, dir=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            print(keygen(args.path, args.comment))
            return 0
        if args.command == "seedgen":
            write_secret(args.path, os.urandom(32).hex().encode() + b"\n")
            print(f"Seed written to {args.path}.")
            return 0
        if args.command == "fingerprint":
            try:
                key = load_public_key(args.path)
            except ValueError:
                key = load_private_key(args.path).public_key()
            print(fingerprint(key))
            return 0
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return connect(args, parser)


if __name__ == "__main__":
    raise SystemExit(main())
