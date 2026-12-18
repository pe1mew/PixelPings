## @file test_pixeltransfer.py
## @brief Unit tests and simulated transfers for pixeltransfer.py.
##
## @details The unit tests check the pixel position streams against the spec
## test vectors, frame and ACK encoding, phase 2 encrypted frames and session
## keys, file names, seed and key files, and source address selection.
##
## The transfer tests run two complete Peer objects, a sender and a
## receiver, against a simulated canvas instead of the real server, so no
## network traffic is sent. `FakeCanvas` models the server: a rate limit per
## sender, lost pings, pixels painted over by other people, repair loops that
## guard part of the canvas, and blocked senders. `TransferSetup` creates the
## two peers with fresh keys and temporary sender and receiver folders.
## `simulate()` advances a simulated clock one tick at a time: each peer's
## pings are painted on the canvas, and the canvas changes are fed back to
## both peers as the live feed.
"""Tests for pixeltransfer.py, including transfers over a simulated canvas."""

import os
import queue
import random
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import pixeltransfer as pt

SEED = b"0123456789abcdef0123456789abcdef"  ##< Shared test seed, 32 bytes.

## Phase 2 test vector, spec section 22: the expected shared secret, session
## keys and READY frame tag, in hex.
SECURE_VECTOR = {
    "Z": "2ed76ab549b1e73c031eb49c9448f0798aea81b698279a0c3dc3e49fbfc4b953",
    "k_IR": "a1f43f0ed397b95cc708355c9a020d7402f4005ecabbeed99c90267974e8713e",
    "k_RI": "fd6a95fd3c794eebeecd58f61355dd6625edf5f2eb86592b8f0d5190988182eb",
    "K_pos": "a7c0abbfcd28decc066d396a5a39017cd08e7cd5cbf9a2375530746505552a13",
    "READY tag": "3f36ab4cfc50bdd15672203f66537b72",
}
EPOCH = 1_800_000_000.0  ##< Wall clock time, in seconds, at simulated time 0.


class FakeCanvas:
    """A simulated Pixelpings server.

    It applies a token bucket per sender (100 px/s, burst 500), drops pings
    at random, paints over pixels at random, and publishes the changes as
    one batch per tick. A share of the canvas can be guarded, like artwork
    kept by a repair loop such as keep_image.py: the loop checks each guarded
    pixel every `interval` seconds, at its own phase, and paints back any
    change. The default interval is one batch. A guarded rectangle is kept
    by a loop that paints back every change in the same batch.
    """

    ## RGB colour of an empty canvas pixel.
    BACKGROUND = bytes((0x0B, 0x10, 0x26))

    def __init__(self, seed: int, loss: float = 0.0, overwrite: float = 0.0,
                 guarded: float = 0.0, interval: float = pt.TICK,
                 guard_rect: tuple[int, int, int, int] | None = None,
                 blocked: dict[int, float] | None = None) -> None:
        """Create an empty canvas.

        @param seed Seed for the random numbers, so a test always runs the same.
        @param loss Share of pings that are lost, from 0 to 1.
        @param overwrite Share of painted pixels that someone else paints over
               in the same batch, from 0 to 1.
        @param guarded Share of all canvas pixels kept by a repair loop.
        @param interval Seconds between two checks of a guarded pixel.
        @param guard_rect Rectangle (x, y, width, height) whose changes are
               painted back in the same batch, or None.
        @param blocked Per sender number, the simulated time from which its
               pings are ignored.
        """
        ## Random number generator of this canvas.
        self.rng = random.Random(seed)
        ## Share of pings that are lost.
        self.loss = loss
        ## Share of painted pixels that are painted over.
        self.overwrite = overwrite
        ## Seconds between two checks of a guarded pixel.
        self.interval = interval
        ## Rectangle painted back at once, or None.
        self.guard_rect = guard_rect
        ## Sender -> time from which its pings are ignored.
        self.blocked = blocked or {}
        ## Guarded pixel position -> phase, in seconds, of its repair loop check.
        self.phase = {
            position: self.rng.random() * interval
            for position in self.rng.sample(range(pt.PIXELS), int(guarded * pt.PIXELS))
        }
        ## Guarded position -> time it is painted back.
        self.dirty: dict[int, float] = {}
        ## Canvas contents, RGB per pixel.
        self.rgb = bytearray(self.BACKGROUND * pt.PIXELS)
        ## px entries of the current batch for the live feed.
        self.batch = bytearray()
        ## Positions to paint over at the next flush.
        self.noise: list[int] = []
        ## Sender -> (tokens left, time of last update) of its token bucket.
        self.buckets: dict[int, tuple[float, float]] = {}
        ## Number of pings dropped by the rate limit.
        self.dropped = 0

    def set(self, position: int, colour: bytes) -> None:
        """Set one pixel and add the change to the current batch.

        @param position Pixel position, y * WIDTH + x.
        @param colour RGB colour, 3 bytes.
        """
        self.rgb[3 * position:3 * position + 3] = colour
        self.batch += position.to_bytes(3, "big") + colour

    def paint(self, sender: int, pixels: list, now: float) -> None:
        """Apply the pings of one sender, after rate limit, blocking and loss.

        A guarded pixel that is painted is marked to be painted back later,
        and some painted pixels are marked to be painted over.

        @param sender Sender number; each sender has its own token bucket.
        @param pixels The pings as (position, colour) pairs.
        @param now Simulated time in seconds.
        """
        tokens, last = self.buckets.get(sender, (500.0, now))
        tokens = min(500.0, tokens + 100.0 * (now - last))
        for position, colour in pixels:
            if tokens < 1:
                self.dropped += 1
                continue
            tokens -= 1
            if now >= self.blocked.get(sender, float("inf")):
                continue
            if self.rng.random() < self.loss:
                continue
            phase = self.phase.get(position)
            if phase is None and self.in_guard_rect(position):
                self.dirty.setdefault(position, now)
            elif phase is not None and position not in self.dirty:
                scans = int((now - phase) // self.interval) + 1
                self.dirty[position] = max(phase + scans * self.interval, now + pt.TICK / 2)
            self.set(position, colour)
            if self.rng.random() < self.overwrite:
                self.noise.append(position)
        self.buckets[sender] = (tokens, now)

    def in_guard_rect(self, position: int) -> bool:
        """Tell whether a pixel lies in the guarded rectangle.

        @param position Pixel position, y * WIDTH + x.
        @return True if the pixel is inside `guard_rect`.
        """
        if self.guard_rect is None:
            return False
        x0, y0, width, height = self.guard_rect
        x, y = position % pt.WIDTH, position // pt.WIDTH
        return x0 <= x < x0 + width and y0 <= y < y0 + height

    def flush(self, now: float) -> bytes:
        """End the current batch: paint back guarded pixels and paint over pixels.

        @param now Simulated time in seconds.
        @return The px entries of the batch, as the live feed sends them.
        """
        for position, due in list(self.dirty.items()):
            if due <= now + pt.TICK / 2:
                del self.dirty[position]
                self.set(position, self.BACKGROUND)
        for position in self.noise:
            self.set(position, bytes(self.rng.randrange(256) for _ in range(3)))
        self.noise.clear()
        data = bytes(self.batch)
        self.batch.clear()
        return data


def simulate(peers: list, canvas: FakeCanvas, clock: list, limit: float) -> float:
    """Run peers against the canvas until both finish or the time is up.

    @param peers The peers; the index of a peer is its sender number.
    @param canvas The simulated canvas.
    @param clock A one-item list that receives the simulated time.
    @param limit Simulated time, in seconds, at which to stop.
    @return The simulated time at which the run ended.
    """
    for peer in peers:
        peer.on_snapshot(bytes(canvas.rgb), 0.0)
    now = 0.0
    while now < limit and not all(peer.finished for peer in peers):
        clock[0] = now
        for number, peer in enumerate(peers):
            canvas.paint(number, peer.tick(now), now)
        data = canvas.flush(now)
        for peer in peers:
            peer.on_px(data, now)
        now = round(now + pt.TICK, 6)
    return now


class TransferSetup:
    """Two peers with fresh keys, a sender directory and a receiver directory."""

    def __init__(self, files: dict[str, bytes], wrong_key: bool = False,
                 existing: dict[str, bytes] | None = None,
                 region: object = pt.WHOLE_CANVAS,
                 listen_region: object = None, encrypt: bool = False,
                 listen_encrypt: bool = False) -> None:
        """Create the folders and keys, then the two peers.

        @param files File name -> contents, written to the sender folder and sent.
        @param wrong_key If True, the receiver expects a different sender key.
        @param existing File name -> contents, written to the receiver folder first.
        @param region Canvas region (x, y, width, height) of the sender,
               pt.WHOLE_CANVAS for the whole canvas, or None to let the
               sender choose one.
        @param listen_region Region of the receiver; None means the same as
               `region`.
        @param encrypt If True, the sender asks for an encrypted connection.
        @param listen_encrypt If True, the receiver accepts only encrypted
               connections.
        """
        ## Temporary folder for both peers.
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        ## Sender folder with the files to send.
        self.source = root / "source"
        ## Receiver download folder.
        self.target = root / "target"
        self.source.mkdir()
        self.target.mkdir()
        for name, data in files.items():
            (self.source / name).write_bytes(data)
        for name, data in (existing or {}).items():
            (self.target / name).write_bytes(data)
        ## Names of the files to send.
        self.files = list(files)
        ## Private keys of the sender (A) and the receiver (B).
        self.key_a, self.key_b = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        ## Private key whose public key the receiver expects from the sender.
        self.expected_a = Ed25519PrivateKey.generate() if wrong_key else self.key_a
        ## Canvas regions of the sender and the receiver.
        self.region, self.listen_region = region, listen_region
        ## Encryption options of the sender and the receiver.
        self.encrypt, self.listen_encrypt = encrypt, listen_encrypt
        ## Log lines of both peers, prefixed "A " or "B ".
        self.logs: list[str] = []
        self.new_peers()

    def new_peers(self) -> None:
        """Start a new connection: fresh peers with the same keys and folders."""
        key_a, key_b, expected_a = self.key_a, self.key_b, self.expected_a
        region, listen_region = self.region, self.listen_region
        ## Simulated time, in a list so the peers' wall clock sees it.
        self.clock = [0.0]
        wall = lambda: EPOCH + self.clock[0]  # noqa: E731
        ## The sending peer (A).
        self.sender = pt.Peer(
            True, SEED, key_a, pt.public_raw(key_b.public_key()),
            files=[self.source / name for name in self.files],
            region=region, log=lambda text: self.logs.append("A " + text), wall=wall,
            verbose=True, encrypt=self.encrypt,
        )
        ## The receiving peer (B).
        self.receiver = pt.Peer(
            False, SEED, key_b, pt.public_raw(expected_a.public_key()),
            region=region if listen_region is None else listen_region,
            download_dir=self.target, log=lambda text: self.logs.append("B " + text),
            wall=wall, encrypt=self.listen_encrypt,
        )

    def run(self, canvas: FakeCanvas, limit: float) -> float:
        """Run the sender and the receiver against a canvas.

        @param canvas The simulated canvas.
        @param limit Simulated time, in seconds, at which to stop.
        @return The simulated time at which the run ended.
        """
        return simulate([self.sender, self.receiver], canvas, self.clock, limit)

    def close(self) -> None:
        """Remove the temporary folders."""
        self.tmp.cleanup()


class PositionTests(unittest.TestCase):
    """Tests for the pixel position streams and region checks."""
    def test_spec_test_vectors(self) -> None:
        """The bootstrap key and the first positions of both directions match the spec."""
        key = pt.bootstrap_key(b"example seed")
        self.assertEqual(
            key.hex(), "6bda6d73174c51e2eeaa27264b2ebd61408e9e61c87a8bfb7218739e9ca74095"
        )
        expected = {
            0: [(920, 975), (1666, 1078), (1042, 959), (188, 128), (1522, 922),
                (1774, 1075), (846, 984), (22, 271)],
            1: [(1125, 231), (585, 370), (515, 976), (1789, 92), (599, 576),
                (631, 630), (1009, 956), (69, 41)],
        }
        for direction, points in expected.items():
            # The spec's vectors are for the region 0,0,1920,1080.
            stream = pt.PositionStream(key, direction, (0, 0, 1920, 1080))
            got = [divmod(stream.next_position(), pt.WIDTH)[::-1] for _ in range(8)]
            self.assertEqual(got, points)

    def test_directions_never_share_a_pixel(self) -> None:
        """The two directions never use the same pixel and stay inside the region."""
        key = pt.bootstrap_key(SEED)
        region = (100, 50, 600, 400)
        forward = pt.PositionStream(key, 0, region)
        backward = pt.PositionStream(key, 1, region)
        first = {forward.next_position() for _ in range(5000)}
        second = {backward.next_position() for _ in range(5000)}
        self.assertFalse(first & second)
        for position in first | second:
            y, x = divmod(position, pt.WIDTH)
            self.assertTrue(100 <= x < 700 and 50 <= y < 450)

    def test_no_reuse_within_exclusion(self) -> None:
        """A position is not used again within REUSE_EXCLUSION positions."""
        stream = pt.PositionStream(pt.bootstrap_key(SEED), 0, (0, 0, 512, 256))
        positions = [stream.next_position() for _ in range(pt.REUSE_EXCLUSION + 1)]
        self.assertEqual(len(set(positions)), len(positions))

    def test_region_checks(self) -> None:
        """check_region() accepts the whole canvas and refuses too small or outside regions."""
        self.assertIsNone(pt.check_region((0, 0, pt.WIDTH, pt.HEIGHT)))
        self.assertIsNotNone(pt.check_region((0, 0, 100, 100)))
        self.assertIsNotNone(pt.check_region((pt.WIDTH - 200, 0, 400, 400)))


class FrameTests(unittest.TestCase):
    """Tests for phase 1 frame and ACK encoding."""
    def test_round_trip(self) -> None:
        """A phase 1 frame decodes to the type, number and body it was encoded with."""
        data = pt.encode_frame(pt.DATA, 42, 3, b"hello")
        self.assertEqual(len(data), pt.FRAME_BYTES)
        self.assertEqual(pt.decode_frame(data, 42), (pt.DATA, 3, b"hello"))

    def test_damage_wrong_index_and_empty_area_are_rejected(self) -> None:
        """A frame with a wrong index, a changed byte or only zero bytes is not decoded."""
        data = bytearray(pt.encode_frame(pt.DATA, 7, 0, b"x" * pt.BODY_BYTES))
        self.assertIsNone(pt.decode_frame(bytes(data), 8))
        data[100] ^= 1
        self.assertIsNone(pt.decode_frame(bytes(data), 7))
        self.assertIsNone(pt.decode_frame(bytes(pt.FRAME_BYTES), 0))

    def test_body_too_long(self) -> None:
        """A body longer than BODY_BYTES is refused."""
        with self.assertRaises(ValueError):
            pt.encode_frame(pt.DATA, 0, 0, bytes(pt.BODY_BYTES + 1))

    def test_ack_round_trip(self) -> None:
        """An ACK body decodes to its base and the acknowledged frames within range."""
        body = pt.encode_ack(10, [11, 12, 50, 138, 139, 5])
        self.assertEqual(len(body), 20)
        self.assertEqual(pt.decode_ack(body), (10, {11, 12, 50, 138}))


class SecureFrameTests(unittest.TestCase):
    """Tests for phase 2 encrypted frames and session keys."""
    def setUp(self) -> None:
        """Create a cipher with a fixed key for each test."""
        ## Cipher with the key bytes 0 to 31.
        self.cipher = pt.ChaCha20Poly1305(bytes(range(32)))

    def test_round_trip(self) -> None:
        """A secure frame hides its body and decodes to what it was encoded with."""
        data = pt.encode_secure_frame(self.cipher, pt.DATA, 42, 3, b"hello")
        self.assertEqual(len(data), pt.FRAME_BYTES)
        self.assertNotIn(b"hello", data)
        self.assertEqual(pt.decode_secure_frame(self.cipher, data, 42), (pt.DATA, 3, b"hello"))

    def test_wrong_index_key_or_byte_is_rejected(self) -> None:
        """A secure frame with a wrong index, a wrong key or a changed byte is not decoded."""
        data = pt.encode_secure_frame(self.cipher, pt.DATA, 7, 0, b"x" * pt.SECURE_BODY_BYTES)
        self.assertIsNone(pt.decode_secure_frame(self.cipher, data, 8))
        other = pt.ChaCha20Poly1305(bytes(32))
        self.assertIsNone(pt.decode_secure_frame(other, data, 7))
        damaged = bytearray(data)
        damaged[100] ^= 1
        self.assertIsNone(pt.decode_secure_frame(self.cipher, bytes(damaged), 7))
        self.assertIsNone(pt.decode_secure_frame(self.cipher, bytes(pt.FRAME_BYTES), 0))

    def test_body_limit(self) -> None:
        """The secure body holds 172 bytes, a DATA chunk 167 bytes, and a longer body is refused."""
        self.assertEqual(pt.SECURE_BODY_BYTES, 172)
        self.assertEqual(pt.SECURE_CHUNK_BYTES, 167)
        with self.assertRaises(ValueError):
            pt.encode_secure_frame(self.cipher, pt.DATA, 0, 0, bytes(pt.SECURE_BODY_BYTES + 1))

    def test_session_keys_vector(self) -> None:
        """The shared secret, the session keys and the READY tag match the spec test vector."""
        # Spec section 22: X25519 private keys 32 x 0x01 (initiator) and
        # 32 x 0x02 (responder), H = 32 zero bytes.
        initiator = pt.X25519PrivateKey.from_private_bytes(bytes([1]) * 32)
        responder = pt.X25519PrivateKey.from_private_bytes(bytes([2]) * 32)
        shared = pt.x25519_shared(initiator, pt.x25519_public(responder))
        self.assertEqual(shared, pt.x25519_shared(responder, pt.x25519_public(initiator)))
        k_ir, k_ri, k_pos = pt.session_keys(shared, bytes(32))
        self.assertEqual(len({k_ir, k_ri, k_pos}), 3)
        frame = pt.encode_secure_frame(pt.ChaCha20Poly1305(k_ir), pt.READY, 0, 0, b"")
        self.assertEqual(shared.hex(), SECURE_VECTOR["Z"])
        self.assertEqual(k_ir.hex(), SECURE_VECTOR["k_IR"])
        self.assertEqual(k_ri.hex(), SECURE_VECTOR["k_RI"])
        self.assertEqual(k_pos.hex(), SECURE_VECTOR["K_pos"])
        self.assertEqual(frame[-16:].hex(), SECURE_VECTOR["READY tag"])

    def test_unusable_peer_key_is_refused(self) -> None:
        """An all-zero peer public key gives no shared secret."""
        key = pt.X25519PrivateKey.generate()
        self.assertIsNone(pt.x25519_shared(key, bytes(32)))


class FileTests(unittest.TestCase):
    """Tests for file names, seed files, key files and prefixes."""
    def test_safe_name(self) -> None:
        """safe_name() removes folders, leading dots and control characters from a file name."""
        self.assertEqual(pt.safe_name(b"../../etc/passwd", 1), "passwd")
        self.assertEqual(pt.safe_name(b"..\\x\\report.pdf", 1), "report.pdf")
        self.assertEqual(pt.safe_name(b".hidden", 1), "hidden")
        self.assertEqual(pt.safe_name(b"a\x00b\x1fc", 1), "abc")
        self.assertEqual(pt.safe_name(b"..", 3), "transfer-3")

    def test_seed_file(self) -> None:
        """A seed file is read without its line ending, and a seed that is too short is refused."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "seed"
            for content in (b"x" * 20, b"x" * 20 + b"\n", b"x" * 20 + b"\r\n"):
                path.write_bytes(content)
                if os.name == "posix":
                    path.chmod(0o600)
                self.assertEqual(pt.read_seed(path), b"x" * 20)
            path.write_bytes(b"short\n")
            with self.assertRaises(ValueError):
                pt.read_seed(path)

    def test_keygen_and_load(self) -> None:
        """keygen() writes a key pair that loads again, and does not overwrite an existing key."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "peer-a"
            printed = pt.keygen(path, "test")
            private = pt.load_private_key(path)
            public = pt.load_public_key(Path(str(path) + ".pub"))
            self.assertEqual(pt.public_raw(private.public_key()), pt.public_raw(public))
            self.assertEqual(printed, pt.fingerprint(public))
            self.assertTrue(printed.startswith("SHA256:"))
            with self.assertRaises(FileExistsError):
                pt.keygen(path, "test")

    def test_prefix_groups(self) -> None:
        """prefix_groups() turns a /64 prefix into its four address groups."""
        self.assertEqual(pt.prefix_groups("2001:678:ed0:1225::/64"), "2001:678:ed0:1225")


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


class SourceTests(unittest.TestCase):
    """Tests for the choice of the source address of the pings."""
    def test_address_is_taken_as_is(self) -> None:
        """An IPv6 address is used as the source as given, in lower case."""
        self.assertEqual(pt.resolve_source("2001:DB8:0:30::7"), "2001:db8:0:30::7")

    def test_interface_gives_its_stable_global_address(self) -> None:
        """An interface name gives the stable global address of that interface."""
        # Skips the link-local, the temporary and the deprecated address.
        self.assertEqual(pt.resolve_source("vlan30", IF_INET6), "2001:db8:0:30::3")
        self.assertEqual(pt.resolve_source("vlan31", IF_INET6), "2001:db8:0:31::3")

    def test_unknown_interface_is_refused(self) -> None:
        """An interface name that is not in the table is refused."""
        with self.assertRaises(ValueError):
            pt.resolve_source("vlan99", IF_INET6)

    def test_socket_is_bound_to_the_source(self) -> None:
        """The raw socket of the Pinger is bound to the source address."""
        from unittest import mock

        fake = mock.MagicMock()
        with mock.patch.object(pt.socket, "socket", return_value=fake):
            pinger = pt.Pinger("2001:678:ed0:1225", source="2001:db8:0:30::3")
        fake.bind.assert_called_once_with(("2001:db8:0:30::3", 0))
        self.assertTrue(pinger.method.endswith("from 2001:db8:0:30::3"))

    def test_unusable_source_is_an_error(self) -> None:
        """A source address that cannot be bound gives a clear error and closes the socket."""
        from unittest import mock

        fake = mock.MagicMock()
        fake.bind.side_effect = OSError(99, "Cannot assign requested address")
        with mock.patch.object(pt.socket, "socket", return_value=fake):
            with self.assertRaisesRegex(OSError, "cannot send from"):
                pt.Pinger("2001:678:ed0:1225", source="2001:db8:0:30::9")
        fake.close.assert_called_once()

    def test_fping_gets_the_source(self) -> None:
        """Without a raw socket, fping is started with the source address."""
        from unittest import mock

        with mock.patch.object(pt.socket, "socket", side_effect=OSError("no")):
            pinger = pt.Pinger("2001:678:ed0:1225", "fping", "2001:db8:0:31::3")
        with mock.patch.object(pt.subprocess, "Popen") as popen:
            pinger.send([(0, bytes(3))])
        self.assertIn("--src=2001:db8:0:31::3", popen.call_args[0][0])


class SimulatedTransferTests(unittest.TestCase):
    """Complete transfers between two peers over a simulated canvas."""
    def test_clean_transfer_of_several_files(self) -> None:
        """Several files, an empty one included, arrive intact and quickly without losses."""
        rng = random.Random(1)
        files = {
            "random.bin": bytes(rng.randrange(256) for _ in range(5000)),
            "empty.txt": b"",
            "exact.bin": bytes(range(256)) * 2 + bytes(pt.CHUNK_BYTES * 3 - 512),
        }
        setup = TransferSetup(files)
        self.addCleanup(setup.close)
        took = setup.run(FakeCanvas(1), 600)
        self.assertTrue(setup.sender.finished, setup.logs)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual(setup.receiver.exit_code, 0, setup.logs)
        for name, data in files.items():
            self.assertEqual((setup.target / name).read_bytes(), data, name)
        self.assertEqual(setup.sender.stats["sent_ok"], 3)
        self.assertEqual(setup.sender.stats["resent"], 0)
        # 5,525 bytes at about 260 bytes/s, plus handshake and confirmations.
        self.assertLess(took, 60)

    def test_throughput_without_losses(self) -> None:
        """Without losses a large file is sent at more than 240 bytes per second."""
        data = os.urandom(20000)
        setup = TransferSetup({"big.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(2), 600)
        self.assertEqual((setup.target / "big.bin").read_bytes(), data)
        line = next(text for text in setup.logs if text.startswith("A Sent big.bin"))
        rate = float(line.split("(")[1].split()[0])
        self.assertGreater(rate, 240, line)

    def test_transfer_with_ping_loss_and_overwrites(self) -> None:
        """Lost pings and pixels painted over are repaired and the file arrives intact."""
        data = os.urandom(8000)
        setup = TransferSetup({"lossy.bin": data})
        self.addCleanup(setup.close)
        canvas = FakeCanvas(3, loss=0.03, overwrite=0.02)
        setup.run(canvas, 900)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual((setup.target / "lossy.bin").read_bytes(), data)
        self.assertGreater(setup.sender.stats["repairs"], 0)
        self.assertEqual(canvas.dropped, 0)

    def test_damage_at_the_spec_limit_needs_retransmissions(self) -> None:
        """At the spec's damage limit, lost frames are sent again and the file arrives intact."""
        # About 13% of pixels go wrong; after repairs about 10% of frames
        # are still damaged, the limit of NFR-2.
        data = os.urandom(3000)
        setup = TransferSetup({"heavy.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(4, loss=0.08, overwrite=0.05), 600)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual(setup.receiver.exit_code, 0, setup.logs)
        self.assertGreater(setup.sender.stats["resent"], 0)
        lost = [text for text in setup.logs if " lost: " in text]
        self.assertEqual(len(lost), setup.sender.stats["resent"], setup.logs)
        self.assertIn("frames sent", setup.sender.summary())
        self.assertEqual((setup.target / "heavy.bin").read_bytes(), data)

    def test_guarded_pixels_are_reported_as_painted_over(self) -> None:
        """Frames lost to a repair loop are sent again and reported as painted over."""
        # Repairs cannot beat a repair loop, so frames that hit guarded
        # pixels are lost and sent again at new positions.
        data = os.urandom(6000)
        setup = TransferSetup({"guarded.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(7, guarded=0.005), 600)
        sender = setup.sender
        self.assertEqual(sender.exit_code, 0, setup.logs)
        self.assertEqual((setup.target / "guarded.bin").read_bytes(), data)
        self.assertGreater(sender.stats["resent"], 0)
        self.assertEqual(sum(sender.lost_by_wrong.values()), sender.stats["resent"])
        self.assertGreater(sender.stats["painted_over"], 0)
        self.assertIn("painted over", sender.summary())

    def test_slow_repair_loops_are_beaten(self) -> None:
        """Pixels painted back by a slow repair loop are repainted, so few frames are sent again."""
        # A repair loop that checks every 5 s paints our pixels back long
        # after they appeared. The sender repaints them as soon as the live
        # feed shows it, so frames are decoded instead of resent.
        data = os.urandom(10000)
        setup = TransferSetup({"slow.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(3, guarded=0.2, interval=5.0), 600)
        sender = setup.sender
        self.assertEqual(sender.exit_code, 0, setup.logs)
        self.assertEqual((setup.target / "slow.bin").read_bytes(), data)
        self.assertGreater(sender.stats["repairs"], 0)
        self.assertLessEqual(sender.stats["resent"], 3, setup.logs)

    def test_live_feed_reader_survives_a_broken_stream(self) -> None:
        """The live feed reader reports a broken stream and connects again."""
        # The server may end the chunked stream mid-chunk; the reader must
        # report it and reconnect instead of dying.
        import http.client
        from unittest import mock

        stop = threading.Event()
        calls = []

        class Broken:
            """A live feed response that ends in the middle of a chunk."""
            def __enter__(self):
                """Enter the context.

                @return This response.
                """
                return self

            def __exit__(self, *exc):
                """Leave the context without handling an exception.

                @param exc The exception type, value and traceback.
                @return False.
                """
                return False

            def __iter__(self):
                """Give one line, then fail as a broken stream; the second call stops the reader.

                @return A generator of feed lines.
                """
                calls.append(1)
                if len(calls) >= 2:
                    stop.set()
                yield b"event: px\n"
                raise http.client.IncompleteRead(b"")

        events: queue.Queue = queue.Queue()
        with mock.patch.object(pt.urllib.request, "urlopen", return_value=Broken()), \
                mock.patch.object(pt, "RECONNECT_DELAY", 0.0):
            pt.read_events("http://example.invalid", events, stop)
        self.assertEqual(len(calls), 2)
        kind, value = events.get_nowait()
        self.assertEqual(kind, "error")
        self.assertIn("IncompleteRead", value)

    def test_candidate_regions_are_valid(self) -> None:
        """All candidate regions pass check_region(), and the first is the whole canvas."""
        regions = pt.candidate_regions()
        self.assertEqual(len(regions), 1 + pt.GRID_ROWS + pt.GRID_COLUMNS)
        self.assertEqual(regions[0], (0, 0, pt.WIDTH, pt.HEIGHT))
        for region in regions:
            self.assertIsNone(pt.check_region(region), region)

    def test_sender_picks_the_unguarded_strip(self) -> None:
        """The sender chooses the strip that is not guarded, and the receiver follows."""
        # Everything left of the last strip is painted back at once, so a
        # frame there can never be read; only the right-hand strip is usable.
        width = pt.WIDTH // pt.GRID_COLUMNS
        left = pt.WIDTH - width
        data = os.urandom(3000)
        setup = TransferSetup({"auto.bin": data}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(5, guard_rect=(0, 0, left, pt.HEIGHT)), 600)
        strip = (left, 0, width, pt.HEIGHT)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual(setup.sender.region, strip)
        self.assertEqual(setup.receiver.region, strip)
        self.assertEqual((setup.target / "auto.bin").read_bytes(), data)
        self.assertTrue(any(f"using region {pt.region_text(strip)}" in line
                            for line in setup.logs), setup.logs)

    def test_sender_picks_a_band(self) -> None:
        """The sender chooses the horizontal band that is not guarded."""
        data = os.urandom(1000)
        setup = TransferSetup({"band.bin": data}, region=None)
        self.addCleanup(setup.close)
        band = pt.HEIGHT // pt.GRID_ROWS
        top = pt.HEIGHT - band
        setup.run(FakeCanvas(6, guard_rect=(0, 0, pt.WIDTH, top)), 600)
        self.assertEqual(setup.sender.region, (0, top, pt.WIDTH, band), setup.logs)
        self.assertEqual((setup.target / "band.bin").read_bytes(), data)

    def test_quiet_canvas_uses_the_whole_canvas(self) -> None:
        """On a canvas without repair loops the sender uses the whole canvas."""
        data = os.urandom(1000)
        setup = TransferSetup({"quiet.bin": data}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(8), 600)
        self.assertEqual(setup.sender.region, (0, 0, pt.WIDTH, pt.HEIGHT))
        self.assertEqual((setup.target / "quiet.bin").read_bytes(), data)

    def test_transfer_on_another_canvas_size(self) -> None:
        """After use_canvas_size(), peers and canvas work on that size, region chosen or not."""
        self.addCleanup(pt.use_canvas_size, pt.WIDTH, pt.HEIGHT)
        pt.use_canvas_size(1920, 1080)
        self.assertEqual(pt.PIXELS, 1920 * 1080)
        for region in (pt.WHOLE_CANVAS, None):
            data = os.urandom(800)
            setup = TransferSetup({"old.bin": data}, region=region)
            self.addCleanup(setup.close)
            setup.run(FakeCanvas(9), 600)
            self.assertEqual(setup.sender.region, (0, 0, 1920, 1080), setup.logs)
            self.assertEqual((setup.target / "old.bin").read_bytes(), data)

    def test_unusable_canvas_sizes_are_refused(self) -> None:
        """use_canvas_size() refuses sizes that are not positive whole numbers."""
        for width, height in ((0, 1080), (1920, None), ("1920", 1080), (100000, 10)):
            with self.assertRaises(ValueError):
                pt.use_canvas_size(width, height)
        self.assertEqual(pt.PIXELS, pt.WIDTH * pt.HEIGHT)

    def test_listener_with_a_fixed_region_ignores_other_regions(self) -> None:
        """A receiver with a fixed region does not see a sender that uses another region."""
        # The sender chooses the strip; a listener fixed on the whole canvas
        # never sees its HELLO.
        setup = TransferSetup({"x.bin": b"x"}, region=None,
                              listen_region=(0, 0, pt.WIDTH, pt.HEIGHT))
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(5, guard_rect=(0, 0, 1680, pt.HEIGHT)), 60)
        self.assertEqual(setup.receiver.state, "listen")

    def test_blocked_sender_stops_with_a_clear_message(self) -> None:
        """A sender blocked during a transfer stops with a clear error within BLOCK_SECONDS."""
        # The server starts ignoring the sender's /64 in the middle of a
        # transfer, while other people keep painting.
        setup = TransferSetup({"big.bin": os.urandom(30000)})
        self.addCleanup(setup.close)
        stopped: list[float] = []
        log = setup.sender.log

        def timed_log(text: str) -> None:
            """Record the simulated time of the first error, then log the text.

            @param text The log line.
            """
            if text.startswith("Error"):
                stopped.append(setup.clock[0])
            log(text)

        setup.sender.log = timed_log
        setup.run(FakeCanvas(9, overwrite=0.01, blocked={0: 60.0}), 600)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertLess(stopped[0], 60.0 + pt.BLOCK_SECONDS + 5, setup.logs)
        self.assertTrue(any("ignores pings from this /64" in line for line in setup.logs),
                        setup.logs)

    def test_blocked_from_the_start_fails_at_the_guard_test(self) -> None:
        """A sender blocked from the start fails at the guard test with a clear error."""
        setup = TransferSetup({"x.bin": b"x"}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(9, overwrite=0.01, blocked={0: 0.0}), 60)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertTrue(any("none of the test pixels appeared" in line
                            for line in setup.logs), setup.logs)

    def test_interrupted_transfer_resumes(self) -> None:
        """An interrupted transfer resumes and sends only the missing chunks."""
        # The sender's /64 is blocked part-way; a second connection sends
        # only the chunks the receiver is missing.
        data = os.urandom(20000)
        setup = TransferSetup({"resume.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(10, overwrite=0.01, blocked={0: 40.0}), 600)
        self.assertEqual(setup.receiver.exit_code, 1, setup.logs)
        part = setup.target / "resume.bin.part"
        self.assertTrue(part.is_file())
        self.assertTrue((setup.target / "resume.bin.part.map").is_file())

        setup.new_peers()
        setup.run(FakeCanvas(11, overwrite=0.01), 600)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual((setup.target / "resume.bin").read_bytes(), data)
        self.assertFalse(part.exists())
        self.assertFalse((setup.target / "resume.bin.part.map").exists())
        resumed = [line for line in setup.logs if line.startswith("A Resuming")]
        self.assertEqual(len(resumed), 1, setup.logs)
        chunks = -(-len(data) // pt.CHUNK_BYTES)
        held = int(resumed[0].split("has ")[1].split()[0])
        self.assertGreater(held, 0)
        self.assertLess(setup.sender.stats["frames"], chunks - held + 10, setup.logs)
        self.assertTrue(any("of them in this connection" in line for line in setup.logs))

    def test_changed_file_is_not_resumed(self) -> None:
        """A file that changed since the interrupted transfer is sent again from the start."""
        setup = TransferSetup({"changed.bin": os.urandom(20000)})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(10, overwrite=0.01, blocked={0: 40.0}), 600)
        self.assertTrue((setup.target / "changed.bin.part.map").is_file())
        data = os.urandom(20000)
        (setup.source / "changed.bin").write_bytes(data)
        setup.new_peers()
        setup.run(FakeCanvas(11), 600)
        self.assertEqual((setup.target / "changed.bin").read_bytes(), data)
        self.assertFalse(any("Resuming" in line for line in setup.logs[-12:]), setup.logs)

    def test_answer_describes_held_chunks(self) -> None:
        """The answer gives the first missing chunk and a bitmap of the chunks held after it."""
        setup = TransferSetup({})
        self.addCleanup(setup.close)
        peer = setup.receiver
        peer._answer(7, 0, bytearray([1, 1, 0, 1, 0, 1]))
        body = peer.control.pop().body
        head = struct.calcsize(pt.ANSWER_FORMAT)
        self.assertEqual(struct.unpack(pt.ANSWER_FORMAT, body[:head]), (7, 0, 2))
        self.assertEqual(body[head:], bytes([0b01010000]) + bytes(15))
        peer._answer(8, 0, bytearray(3))
        self.assertEqual(len(peer.control.pop().body), head)

    def test_encrypted_transfer_with_damage(self) -> None:
        """An encrypted transfer with losses delivers all files and hides the session pixels."""
        rng = random.Random(12)
        files = {"secret.bin": os.urandom(6000), "empty.txt": b"",
                 "exact.bin": bytes(rng.randrange(256) for _ in range(pt.SECURE_CHUNK_BYTES * 3))}
        setup = TransferSetup(files, encrypt=True, listen_encrypt=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(12, loss=0.03, overwrite=0.02), 900)
        sender, receiver = setup.sender, setup.receiver
        self.assertEqual(sender.exit_code, 0, setup.logs)
        self.assertEqual(receiver.exit_code, 0, setup.logs)
        for name, data in files.items():
            self.assertEqual((setup.target / name).read_bytes(), data, name)
        self.assertTrue(sender.encrypted and receiver.encrypted)
        self.assertEqual(sender.chunk, pt.SECURE_CHUNK_BYTES)
        self.assertIn("Offering secret.bin (6000 bytes, 36 chunks).",
                      [line[2:] for line in setup.logs])
        self.assertEqual(sum("(encrypted)" in line for line in setup.logs), 2, setup.logs)
        # Someone who knows the seed cannot find the session pixels: they
        # are not where the phase 1 position key would put them.
        clear = pt.PositionStream(pt.session_key(SEED, sender.handshake_hash), 0, sender.region)
        used = pt.PositionStream(sender.session_out.positions.key, 0, sender.region)
        self.assertNotEqual(clear.frame(0), used.frame(0))
        self.assertIsNone(sender.ephemeral)
        self.assertEqual(sender.shared, b"")

    def test_encrypted_throughput(self) -> None:
        """Without losses an encrypted transfer runs at more than 230 bytes per second."""
        data = os.urandom(20000)
        setup = TransferSetup({"big.bin": data}, encrypt=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(2), 600)
        self.assertEqual((setup.target / "big.bin").read_bytes(), data)
        line = next(text for text in setup.logs if text.startswith("A Sent big.bin"))
        rate = float(line.split("(")[1].split()[0])
        self.assertGreater(rate, 230, line)

    def test_listener_without_encrypt_accepts_both(self) -> None:
        """A receiver without the encrypt option accepts clear and encrypted connections."""
        for encrypt in (False, True):
            setup = TransferSetup({"x.bin": b"data"}, encrypt=encrypt)
            self.addCleanup(setup.close)
            setup.run(FakeCanvas(13), 300)
            self.assertEqual(setup.sender.exit_code, 0, setup.logs)
            self.assertEqual(setup.receiver.encrypted, encrypt)
            self.assertEqual((setup.target / "x.bin").read_bytes(), b"data")

    def test_encrypting_listener_ignores_a_clear_request(self) -> None:
        """A receiver that requires encryption ignores a clear request, and the sender gives up."""
        setup = TransferSetup({"x.bin": b"data"}, listen_encrypt=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(14), pt.HANDSHAKE_TIMEOUT + 5)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertFalse((setup.target / "x.bin").exists())
        self.assertEqual(sum("without encryption" in line for line in setup.logs), 1, setup.logs)

    def test_signed_reply_without_encryption_is_refused(self) -> None:
        """An encrypting sender refuses a correctly signed reply that has no encryption."""
        # A responder that answers an encrypted HELLO in the clear: the
        # signature is valid, but --encrypt does not allow it.
        setup = TransferSetup({"x.bin": b"data"}, encrypt=True)
        self.addCleanup(setup.close)
        sender = setup.sender
        sender.on_snapshot(bytes(pt.PIXELS * 3), 0.0)
        sender.tick(0.0)
        reply = struct.pack(pt.REPLY_FORMAT, pt.VERSION, 0, pt.FRAME_PIXELS, 95,
                            *sender.region, os.urandom(16), bytes(32),
                            pt.public_raw(setup.key_b.public_key()))
        signature = setup.key_b.sign(b"pixelTransfer responder" + sender._hash(reply))
        sender._on_reply(reply + signature, 1.0)
        self.assertEqual(sender.exit_code, 1)
        self.assertTrue(any("answered without encryption" in line for line in setup.logs))

    def test_clear_transfer_resumes_encrypted(self) -> None:
        """A transfer interrupted in the clear resumes over an encrypted connection."""
        # The chunk size changes from 175 to 167 bytes; the receiver's map
        # is converted, so only missing bytes are sent again.
        data = os.urandom(20000)
        setup = TransferSetup({"switch.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(10, overwrite=0.01, blocked={0: 40.0}), 600)
        self.assertTrue((setup.target / "switch.bin.part.map").is_file())
        setup.encrypt = True
        setup.new_peers()
        setup.run(FakeCanvas(11, overwrite=0.01), 600)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual((setup.target / "switch.bin").read_bytes(), data)
        resumed = [line for line in setup.logs if line.startswith("A Resuming")]
        self.assertEqual(len(resumed), 1, setup.logs)
        self.assertGreater(int(resumed[0].split("has ")[1].split()[0]), 0)

    def test_first_version_map_is_read(self) -> None:
        """A part map in the first file format is read and converted to the current chunk size."""
        setup = TransferSetup({})
        self.addCleanup(setup.close)
        peer = setup.receiver
        part = setup.target / "old.bin.part"
        part.write_bytes(bytes(1000))
        digest = bytes(range(32))
        # 1000 bytes in 175-byte chunks: 6 chunks, of which 0, 1 and 5 held.
        (setup.target / "old.bin.part.map").write_bytes(
            pt.OLD_MAP_MAGIC + struct.pack(pt.OLD_MAP_FORMAT, 1000, digest) + bytes([0b11000100]))
        self.assertEqual(peer._load_map(part, 1000, digest, 6), bytearray([1, 1, 0, 0, 0, 1]))
        # In 167-byte chunks: chunk 0 (0-166) and 1 (167-333) lie in the
        # held 0-349; chunk 5 (835-999) needs old chunk 4, which is missing.
        peer.chunk = pt.SECURE_CHUNK_BYTES
        self.assertEqual(peer._load_map(part, 1000, digest, 6), bytearray([1, 1, 0, 0, 0, 0]))
        self.assertIsNone(peer._load_map(part, 1001, digest, 6))

    def test_unknown_key_is_refused(self) -> None:
        """A receiver refuses a sender whose key it does not expect, and no file is written."""
        setup = TransferSetup({"secret.bin": b"data"}, wrong_key=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(5), pt.HANDSHAKE_TIMEOUT + 5)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertFalse((setup.target / "secret.bin").exists())
        self.assertTrue(any("Refused authentication" in text for text in setup.logs), setup.logs)

    def test_existing_file_is_not_overwritten(self) -> None:
        """An existing file in the receiver folder is not overwritten."""
        setup = TransferSetup({"keep.txt": b"new"}, existing={"keep.txt": b"old"})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(6), 300)
        self.assertEqual((setup.target / "keep.txt").read_bytes(), b"old")
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertTrue(any("file exists" in text for text in setup.logs), setup.logs)


if __name__ == "__main__":
    unittest.main()
