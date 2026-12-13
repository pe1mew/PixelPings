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

SEED = b"0123456789abcdef0123456789abcdef"  # test seed, 32 bytes
## Phase 2 test vector, spec section 22.
SECURE_VECTOR = {
    "Z": "2ed76ab549b1e73c031eb49c9448f0798aea81b698279a0c3dc3e49fbfc4b953",
    "k_IR": "a1f43f0ed397b95cc708355c9a020d7402f4005ecabbeed99c90267974e8713e",
    "k_RI": "fd6a95fd3c794eebeecd58f61355dd6625edf5f2eb86592b8f0d5190988182eb",
    "K_pos": "a7c0abbfcd28decc066d396a5a39017cd08e7cd5cbf9a2375530746505552a13",
    "READY tag": "3f36ab4cfc50bdd15672203f66537b72",
}
EPOCH = 1_800_000_000.0  # wall clock at simulated time 0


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

    BACKGROUND = bytes((0x0B, 0x10, 0x26))

    def __init__(self, seed: int, loss: float = 0.0, overwrite: float = 0.0,
                 guarded: float = 0.0, interval: float = pt.TICK,
                 guard_rect: tuple[int, int, int, int] | None = None,
                 blocked: dict[int, float] | None = None) -> None:
        self.rng = random.Random(seed)
        self.loss = loss
        self.overwrite = overwrite
        self.interval = interval
        self.guard_rect = guard_rect
        self.blocked = blocked or {}  # sender -> time from which its pings are ignored
        self.phase = {
            position: self.rng.random() * interval
            for position in self.rng.sample(range(pt.PIXELS), int(guarded * pt.PIXELS))
        }
        self.dirty: dict[int, float] = {}
        self.rgb = bytearray(self.BACKGROUND * pt.PIXELS)
        self.batch = bytearray()
        self.noise: list[int] = []
        self.buckets: dict[int, tuple[float, float]] = {}
        self.dropped = 0

    def set(self, position: int, colour: bytes) -> None:
        self.rgb[3 * position:3 * position + 3] = colour
        self.batch += position.to_bytes(3, "big") + colour

    def paint(self, sender: int, pixels: list, now: float) -> None:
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
        if self.guard_rect is None:
            return False
        x0, y0, width, height = self.guard_rect
        x, y = position % pt.WIDTH, position // pt.WIDTH
        return x0 <= x < x0 + width and y0 <= y < y0 + height

    def flush(self, now: float) -> bytes:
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
    """Run peers against the canvas until both finish or the time is up."""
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
                 region: object = (0, 0, pt.WIDTH, pt.HEIGHT),
                 listen_region: object = None, encrypt: bool = False,
                 listen_encrypt: bool = False) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.source = root / "source"
        self.target = root / "target"
        self.source.mkdir()
        self.target.mkdir()
        for name, data in files.items():
            (self.source / name).write_bytes(data)
        for name, data in (existing or {}).items():
            (self.target / name).write_bytes(data)
        self.files = list(files)
        self.key_a, self.key_b = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        self.expected_a = Ed25519PrivateKey.generate() if wrong_key else self.key_a
        self.region, self.listen_region = region, listen_region
        self.encrypt, self.listen_encrypt = encrypt, listen_encrypt
        self.logs: list[str] = []
        self.new_peers()

    def new_peers(self) -> None:
        """Start a new connection: fresh peers with the same keys and folders."""
        key_a, key_b, expected_a = self.key_a, self.key_b, self.expected_a
        region, listen_region = self.region, self.listen_region
        self.clock = [0.0]
        wall = lambda: EPOCH + self.clock[0]  # noqa: E731
        self.sender = pt.Peer(
            True, SEED, key_a, pt.public_raw(key_b.public_key()),
            files=[self.source / name for name in self.files],
            region=region, log=lambda text: self.logs.append("A " + text), wall=wall,
            verbose=True, encrypt=self.encrypt,
        )
        self.receiver = pt.Peer(
            False, SEED, key_b, pt.public_raw(expected_a.public_key()),
            region=region if listen_region is None else listen_region,
            download_dir=self.target, log=lambda text: self.logs.append("B " + text),
            wall=wall, encrypt=self.listen_encrypt,
        )

    def run(self, canvas: FakeCanvas, limit: float) -> float:
        return simulate([self.sender, self.receiver], canvas, self.clock, limit)

    def close(self) -> None:
        self.tmp.cleanup()


class PositionTests(unittest.TestCase):
    def test_spec_test_vectors(self) -> None:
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
            stream = pt.PositionStream(key, direction, (0, 0, pt.WIDTH, pt.HEIGHT))
            got = [divmod(stream.next_position(), pt.WIDTH)[::-1] for _ in range(8)]
            self.assertEqual(got, points)

    def test_directions_never_share_a_pixel(self) -> None:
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
        stream = pt.PositionStream(pt.bootstrap_key(SEED), 0, (0, 0, 512, 256))
        positions = [stream.next_position() for _ in range(pt.REUSE_EXCLUSION + 1)]
        self.assertEqual(len(set(positions)), len(positions))

    def test_region_checks(self) -> None:
        self.assertIsNone(pt.check_region((0, 0, pt.WIDTH, pt.HEIGHT)))
        self.assertIsNotNone(pt.check_region((0, 0, 100, 100)))
        self.assertIsNotNone(pt.check_region((1800, 0, 400, 400)))


class FrameTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        data = pt.encode_frame(pt.DATA, 42, 3, b"hello")
        self.assertEqual(len(data), pt.FRAME_BYTES)
        self.assertEqual(pt.decode_frame(data, 42), (pt.DATA, 3, b"hello"))

    def test_damage_wrong_index_and_empty_area_are_rejected(self) -> None:
        data = bytearray(pt.encode_frame(pt.DATA, 7, 0, b"x" * pt.BODY_BYTES))
        self.assertIsNone(pt.decode_frame(bytes(data), 8))
        data[100] ^= 1
        self.assertIsNone(pt.decode_frame(bytes(data), 7))
        self.assertIsNone(pt.decode_frame(bytes(pt.FRAME_BYTES), 0))

    def test_body_too_long(self) -> None:
        with self.assertRaises(ValueError):
            pt.encode_frame(pt.DATA, 0, 0, bytes(pt.BODY_BYTES + 1))

    def test_ack_round_trip(self) -> None:
        body = pt.encode_ack(10, [11, 12, 50, 138, 139, 5])
        self.assertEqual(len(body), 20)
        self.assertEqual(pt.decode_ack(body), (10, {11, 12, 50, 138}))


class SecureFrameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cipher = pt.ChaCha20Poly1305(bytes(range(32)))

    def test_round_trip(self) -> None:
        data = pt.encode_secure_frame(self.cipher, pt.DATA, 42, 3, b"hello")
        self.assertEqual(len(data), pt.FRAME_BYTES)
        self.assertNotIn(b"hello", data)
        self.assertEqual(pt.decode_secure_frame(self.cipher, data, 42), (pt.DATA, 3, b"hello"))

    def test_wrong_index_key_or_byte_is_rejected(self) -> None:
        data = pt.encode_secure_frame(self.cipher, pt.DATA, 7, 0, b"x" * pt.SECURE_BODY_BYTES)
        self.assertIsNone(pt.decode_secure_frame(self.cipher, data, 8))
        other = pt.ChaCha20Poly1305(bytes(32))
        self.assertIsNone(pt.decode_secure_frame(other, data, 7))
        damaged = bytearray(data)
        damaged[100] ^= 1
        self.assertIsNone(pt.decode_secure_frame(self.cipher, bytes(damaged), 7))
        self.assertIsNone(pt.decode_secure_frame(self.cipher, bytes(pt.FRAME_BYTES), 0))

    def test_body_limit(self) -> None:
        self.assertEqual(pt.SECURE_BODY_BYTES, 172)
        self.assertEqual(pt.SECURE_CHUNK_BYTES, 167)
        with self.assertRaises(ValueError):
            pt.encode_secure_frame(self.cipher, pt.DATA, 0, 0, bytes(pt.SECURE_BODY_BYTES + 1))

    def test_session_keys_vector(self) -> None:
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
        key = pt.X25519PrivateKey.generate()
        self.assertIsNone(pt.x25519_shared(key, bytes(32)))


class FileTests(unittest.TestCase):
    def test_safe_name(self) -> None:
        self.assertEqual(pt.safe_name(b"../../etc/passwd", 1), "passwd")
        self.assertEqual(pt.safe_name(b"..\\x\\report.pdf", 1), "report.pdf")
        self.assertEqual(pt.safe_name(b".hidden", 1), "hidden")
        self.assertEqual(pt.safe_name(b"a\x00b\x1fc", 1), "abc")
        self.assertEqual(pt.safe_name(b"..", 3), "transfer-3")

    def test_seed_file(self) -> None:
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
        self.assertEqual(pt.prefix_groups("2001:678:ed0:1225::/64"), "2001:678:ed0:1225")


IF_INET6 = """\
fe800000000000000000000000000001 06 40 20 80   vlan30
20010db8000000300000000000000001 06 40 00 01   vlan30
20010db8000000300000000000000002 06 40 00 20   vlan30
20010db8000000300000000000000003 06 40 00 80   vlan30
20010db8000000310000000000000003 07 40 00 80   vlan31
"""


class SourceTests(unittest.TestCase):
    def test_address_is_taken_as_is(self) -> None:
        self.assertEqual(pt.resolve_source("2001:DB8:0:30::7"), "2001:db8:0:30::7")

    def test_interface_gives_its_stable_global_address(self) -> None:
        # Skips the link-local, the temporary and the deprecated address.
        self.assertEqual(pt.resolve_source("vlan30", IF_INET6), "2001:db8:0:30::3")
        self.assertEqual(pt.resolve_source("vlan31", IF_INET6), "2001:db8:0:31::3")

    def test_unknown_interface_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            pt.resolve_source("vlan99", IF_INET6)

    def test_socket_is_bound_to_the_source(self) -> None:
        from unittest import mock

        fake = mock.MagicMock()
        with mock.patch.object(pt.socket, "socket", return_value=fake):
            pinger = pt.Pinger("2001:678:ed0:1225", source="2001:db8:0:30::3")
        fake.bind.assert_called_once_with(("2001:db8:0:30::3", 0))
        self.assertTrue(pinger.method.endswith("from 2001:db8:0:30::3"))

    def test_unusable_source_is_an_error(self) -> None:
        from unittest import mock

        fake = mock.MagicMock()
        fake.bind.side_effect = OSError(99, "Cannot assign requested address")
        with mock.patch.object(pt.socket, "socket", return_value=fake):
            with self.assertRaisesRegex(OSError, "cannot send from"):
                pt.Pinger("2001:678:ed0:1225", source="2001:db8:0:30::9")
        fake.close.assert_called_once()

    def test_fping_gets_the_source(self) -> None:
        from unittest import mock

        with mock.patch.object(pt.socket, "socket", side_effect=OSError("no")):
            pinger = pt.Pinger("2001:678:ed0:1225", "fping", "2001:db8:0:31::3")
        with mock.patch.object(pt.subprocess, "Popen") as popen:
            pinger.send([(0, bytes(3))])
        self.assertIn("--src=2001:db8:0:31::3", popen.call_args[0][0])


class SimulatedTransferTests(unittest.TestCase):
    def test_clean_transfer_of_several_files(self) -> None:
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
        data = os.urandom(20000)
        setup = TransferSetup({"big.bin": data})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(2), 600)
        self.assertEqual((setup.target / "big.bin").read_bytes(), data)
        line = next(text for text in setup.logs if text.startswith("A Sent big.bin"))
        rate = float(line.split("(")[1].split()[0])
        self.assertGreater(rate, 240, line)

    def test_transfer_with_ping_loss_and_overwrites(self) -> None:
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
        # The server may end the chunked stream mid-chunk; the reader must
        # report it and reconnect instead of dying.
        import http.client
        from unittest import mock

        stop = threading.Event()
        calls = []

        class Broken:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __iter__(self):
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
        regions = pt.candidate_regions()
        self.assertEqual(len(regions), 1 + pt.GRID_ROWS + pt.GRID_COLUMNS)
        self.assertEqual(regions[0], (0, 0, pt.WIDTH, pt.HEIGHT))
        for region in regions:
            self.assertIsNone(pt.check_region(region), region)

    def test_sender_picks_the_unguarded_strip(self) -> None:
        # Everything left of x = 1680 is painted back at once, so a frame
        # there can never be read; only the right-hand strip is usable.
        data = os.urandom(3000)
        setup = TransferSetup({"auto.bin": data}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(5, guard_rect=(0, 0, 1680, pt.HEIGHT)), 600)
        strip = (1680, 0, 240, pt.HEIGHT)
        self.assertEqual(setup.sender.exit_code, 0, setup.logs)
        self.assertEqual(setup.sender.region, strip)
        self.assertEqual(setup.receiver.region, strip)
        self.assertEqual((setup.target / "auto.bin").read_bytes(), data)
        self.assertTrue(any("using region 1680,0,240,1080" in line for line in setup.logs),
                        setup.logs)

    def test_sender_picks_a_band(self) -> None:
        data = os.urandom(1000)
        setup = TransferSetup({"band.bin": data}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(6, guard_rect=(0, 0, pt.WIDTH, 810)), 600)
        self.assertEqual(setup.sender.region, (0, 810, pt.WIDTH, 270), setup.logs)
        self.assertEqual((setup.target / "band.bin").read_bytes(), data)

    def test_quiet_canvas_uses_the_whole_canvas(self) -> None:
        data = os.urandom(1000)
        setup = TransferSetup({"quiet.bin": data}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(8), 600)
        self.assertEqual(setup.sender.region, (0, 0, pt.WIDTH, pt.HEIGHT))
        self.assertEqual((setup.target / "quiet.bin").read_bytes(), data)

    def test_listener_with_a_fixed_region_ignores_other_regions(self) -> None:
        # The sender chooses the strip; a listener fixed on the whole canvas
        # never sees its HELLO.
        setup = TransferSetup({"x.bin": b"x"}, region=None,
                              listen_region=(0, 0, pt.WIDTH, pt.HEIGHT))
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(5, guard_rect=(0, 0, 1680, pt.HEIGHT)), 60)
        self.assertEqual(setup.receiver.state, "listen")

    def test_blocked_sender_stops_with_a_clear_message(self) -> None:
        # The server starts ignoring the sender's /64 in the middle of a
        # transfer, while other people keep painting.
        setup = TransferSetup({"big.bin": os.urandom(30000)})
        self.addCleanup(setup.close)
        stopped: list[float] = []
        log = setup.sender.log

        def timed_log(text: str) -> None:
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
        setup = TransferSetup({"x.bin": b"x"}, region=None)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(9, overwrite=0.01, blocked={0: 0.0}), 60)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertTrue(any("none of the test pixels appeared" in line
                            for line in setup.logs), setup.logs)

    def test_interrupted_transfer_resumes(self) -> None:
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
        data = os.urandom(20000)
        setup = TransferSetup({"big.bin": data}, encrypt=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(2), 600)
        self.assertEqual((setup.target / "big.bin").read_bytes(), data)
        line = next(text for text in setup.logs if text.startswith("A Sent big.bin"))
        rate = float(line.split("(")[1].split()[0])
        self.assertGreater(rate, 230, line)

    def test_listener_without_encrypt_accepts_both(self) -> None:
        for encrypt in (False, True):
            setup = TransferSetup({"x.bin": b"data"}, encrypt=encrypt)
            self.addCleanup(setup.close)
            setup.run(FakeCanvas(13), 300)
            self.assertEqual(setup.sender.exit_code, 0, setup.logs)
            self.assertEqual(setup.receiver.encrypted, encrypt)
            self.assertEqual((setup.target / "x.bin").read_bytes(), b"data")

    def test_encrypting_listener_ignores_a_clear_request(self) -> None:
        setup = TransferSetup({"x.bin": b"data"}, listen_encrypt=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(14), pt.HANDSHAKE_TIMEOUT + 5)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertFalse((setup.target / "x.bin").exists())
        self.assertEqual(sum("without encryption" in line for line in setup.logs), 1, setup.logs)

    def test_signed_reply_without_encryption_is_refused(self) -> None:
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
        setup = TransferSetup({"secret.bin": b"data"}, wrong_key=True)
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(5), pt.HANDSHAKE_TIMEOUT + 5)
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertFalse((setup.target / "secret.bin").exists())
        self.assertTrue(any("Refused authentication" in text for text in setup.logs), setup.logs)

    def test_existing_file_is_not_overwritten(self) -> None:
        setup = TransferSetup({"keep.txt": b"new"}, existing={"keep.txt": b"old"})
        self.addCleanup(setup.close)
        setup.run(FakeCanvas(6), 300)
        self.assertEqual((setup.target / "keep.txt").read_bytes(), b"old")
        self.assertEqual(setup.sender.exit_code, 1)
        self.assertTrue(any("file exists" in text for text in setup.logs), setup.logs)


if __name__ == "__main__":
    unittest.main()
