# pixelTransfer: file transfer over the Pixelpings canvas

**Status:** draft specification. Phase 1 is implemented in
`pixeltransfer.py`, including the automatic region choice (section 11.4),
the detection of a blocked /64 (section 9.4) and resuming (section 18).
Phase 2 is implemented as well, with `--encrypt`. How to use the tool, and what its output means, is in the
[pixelTransfer guide](pixelTransferGuide.md).

This document specifies how two parties exchange files of any type over the
Pixelpings canvas (https://pixelpings.ffmuc.net/). Data is coded in pixel
colours, and the pixels are scattered over the canvas in a pseudo-random
pattern that only the two parties can predict. The parties identify each
other with public keys and, in phase 2, encrypt everything they send. Both
directions use the same physical method: painting pixels by ping, and
reading them from the live event stream.

Part 1 says what the method does; part 2 says how. Server facts come from
[pixelMorse.md](pixelMorse.md) and experiments 1 and 3 in the
[readme](readme.md).

---

# Part 1: Functional specification

## 1. Goals

1. **Throughput.** Move file data as fast as the canvas allows: send at
   the highest ping rate the server accepts, and read every update the
   server publishes.
2. **Any file type.** Transfer files as plain bytes, with their name and
   size, and check that the received file is identical to the original.
3. **Hard to capture.** Data pixels are spread over the canvas in a
   pattern derived from a seed, so they disappear in other people's
   painting. In phase 2 the content is encrypted as well.
4. **Reliable.** Detect damaged or missing data and have it sent again,
   until the file is complete.
5. **Mutual identification.** Each party proves its identity with a key
   pair, as with SSH, and a peer accepts only the one public key it was
   given.

## 2. Phases

| Phase | Content | Identification | What an observer who knows the seed sees |
|---|---|---|---|
| 1 | Clear: data is coded but not encrypted. | Mutual, with signatures. The whole file is checked against a signed SHA-256 hash. | All file data. |
| 2 | Encrypted and authenticated, with forward secrecy. | Mutual, with signatures over the key exchange. | Only that a transfer takes place, and how much it sends. |

Phase 2 adds encryption to phase 1; it changes nothing else. One flag in the
handshake chooses the phase for each connection.

The scattering is **obfuscation, not security**. Anyone can record the whole
event stream. In phase 1, anyone who knows or guesses the seed can read the
data. Only phase 2 encryption protects the content.

## 3. Actors and roles

- **Initiator.** Starts the connection. By default, the party that sends a
  file.
- **Responder.** Waits for a connection. By default, the party that
  receives a file.
- **Peer.** Either party. Once a connection is up, the protocol allows
  either peer to offer a file. Version 1 of the tool sends files only from
  initiator to responder.

Each peer needs its own IPv6 /64 network to send from: the server limits the
ping rate per sending /64, so two peers in one /64 share a single allowance.
A test therefore needs two hosts in different /64 networks.

## 4. What the peers agree in advance

Agreed outside the canvas, for example in person or by chat. Seed and keys
are files; the tool takes their paths as arguments (section 8).

| Item | File | Purpose |
|---|---|---|
| Seed | Seed file, the same on both sides | Determines where the handshake pixels are, and in phase 1 also the data pixels. `seedgen` creates one with 256 random bits. |
| Own key pair | Private key file of each peer | Proves the peer's identity. |
| Peer's public key | Public key file of the other peer | The only key a peer accepts, as with an entry in SSH's `known_hosts`. |
| Region (optional) | None: an option | The part of the canvas to use. By default the sender chooses it from a fixed list of candidates and the receiver finds it (section 11.4). A fixed region must be the same on both sides, because the handshake positions depend on it. |

## 5. Use cases

1. **Prepare.** Each user creates an Ed25519 key pair and gives the public
   key file to the peer, who checks its fingerprint. One user creates a seed
   file and gives a copy to the peer.
2. **Wait for a file.** The responder starts listening with the seed file,
   its own key file and the peer's public key file. It accepts a connection
   only from the holder of that peer key.
3. **Send a file.** The initiator starts with the same kind of files and
   one or more files to send. The peers connect, identify each other, and transfer
   the files one after another. Both see progress, speed and the number of
   resent frames.
4. **Damaged or lost data.** Someone paints over a data pixel, or a ping is
   lost. The receiver reports what it is missing, and the sender sends it
   again. The user sees only a lower speed.
5. **Interruption.** A peer stops, or the connection is lost. The other
   peer gives up after a timeout and keeps the partial file as `.part`.
   Resuming it is an extension (section 21).

## 6. Functional requirements

| ID | Requirement |
|---|---|
| FR-1 | The sender codes file bytes into pixel colours, 3 bytes per pixel. |
| FR-2 | Pixel positions follow a pseudo-random sequence that both peers compute from shared key material. The two directions never use the same pixel. |
| FR-3 | Data is sent in frames of a fixed number of pixels. Each frame is protected by a CRC-32 (phase 1) or an authentication tag (phase 2). |
| FR-4 | The receiver reads every update from the event stream and decodes each frame as soon as its pixels are complete. |
| FR-5 | The receiver acknowledges frames it has received. The sender sends again what is missing or damaged. |
| FR-6 | The sender checks that its own pixels appear on the canvas, and repaints any pixel that is missing or painted over. |
| FR-7 | A connection starts with a handshake in which both peers prove their identity with Ed25519 signatures. A peer whose key differs from the given peer key file is refused. |
| FR-8 | In phase 2 the handshake also agrees session keys, and every frame is encrypted with them. |
| FR-9 | Any file type is transferred as bytes. The receiver checks the SHA-256 hash of the whole file before keeping it. |
| FR-10 | A received file name is never trusted as a path, and no existing file is overwritten unless the user asks for it. |
| FR-11 | The sender never exceeds the server's rate limit. |
| FR-12 | The seed and keys are read from files whose paths are given as arguments, never from the command line itself, where other users could see them in the process list. |

## 7. Non-functional requirements

| ID | Requirement |
|---|---|
| NFR-1 | Throughput: at least 240 bytes/s of file data with no losses (section 10). |
| NFR-2 | Robustness: complete a transfer correctly with up to 10% of frames lost or damaged. |
| NFR-3 | Platform: Python 3.10 or later on Linux, with IPv6. Packages: `cryptography`, and Pillow to decode the canvas snapshot. |
| NFR-4 | Resources: under 50 MB of memory, and under 10% of one CPU core at the server's current update rate. |
| NFR-5 | Interoperability: two implementations of this document work together. The test vectors in section 22 are normative. |

## 8. Command line

```sh
./pixeltransfer.py keygen keys/peer-a             # keys/peer-a and keys/peer-a.pub
./pixeltransfer.py seedgen keys/seed               # 256 random bits, as hex
./pixeltransfer.py fingerprint keys/peer-b.pub     # check the other peer's key

# peer B (responder)
./pixeltransfer.py listen --seed-file keys/seed --key keys/peer-b \
    --peer-key keys/peer-a.pub --dir downloads

# peer A (initiator)
./pixeltransfer.py send --seed-file keys/seed --key keys/peer-a \
    --peer-key keys/peer-b.pub report.pdf photo.jpg
./pixeltransfer.py send --seed-file keys/seed --key keys/peer-a \
    --peer-key keys/peer-b.pub --encrypt secret.tar
```

| Argument | Points to |
|---|---|
| `--seed-file FILE` | The shared seed file (section 17.1). Required. |
| `--key FILE` | Own private key. Default `~/.pixelpings/id_ed25519`. |
| `--peer-key FILE` | The peer's public key. Required. |

Common options: `--region X,Y,W,H` or `--region auto` (the default, section
11.4), `--rate PX_PER_S` (default 95, at most 95% of the server's limit;
section 9.3), `--repairs N` (section
15), `-v`, `--server URL`, `--prefix`, `--fping PATH`, `--source ADDRESS` (the
address, and so the /64, to send from); for `listen`, `--dir`
and `--overwrite`. `listen --encrypt` refuses connections that do not use
phase 2. The [guide](pixelTransferGuide.md#options) describes every option.

---

# Part 2: Technical specification

## 9. Physical layer

### 9.1 Writing a pixel

A pixel is painted with one ICMPv6 echo request to
`2001:678:ed0:1225:<x>:<y>:<RRGG>:<BB>00`, as in `send_image.py`. No reply is
needed. Excess pings are dropped silently, so a sender must pace itself (see
section 9.3).

Ways to send the pings, in order of preference:

1. An unprivileged ICMPv6 datagram socket
   (`socket(AF_INET6, SOCK_DGRAM, IPPROTO_ICMPV6)`). It works if the user's
   group is in `net.ipv4.ping_group_range`, which also applies to IPv6.
2. A raw ICMPv6 socket, which needs `CAP_NET_RAW`.
3. `fping`, started once per tick with that tick's addresses. This is the
   fallback.

### 9.2 Reading pixels

Each peer keeps a **mirror**: a W x H x 3 byte copy of the canvas, where
W and H are the canvas width and height that `/api/config` reports (2560 x
1440 since December 2026, 1920 x 1080 before). Both peers read them from
the same server, so they agree; regions and positions (section 11) are
canvas coordinates and do not depend on the size otherwise. The mirror
starts from the `snapshot` event of `/api/events` (a PNG) and is updated by
every `px` event (6-byte entries: a 3-byte index `y * W + x` and RGB). After a reconnect or a `reset`, it is rebuilt from the new
snapshot. Both events carry exact 24-bit colours, so the channel loses no
colour information.

Frames are always decoded from the mirror, never from the change events
alone. This is necessary because a repaint in the colour a pixel already
has may produce no event, and a frame can also be read from a snapshot.

### 9.3 Rates and iterations

| Quantity | Value | Consequence |
|---|---|---|
| Rate limit per sending /64 | 750 px/s, burst 3,000 (100 and 500 until December 2026) | Sustained rate R = 95 px/s by default; at most 95% of the limit. |
| Viewer update interval | 100 ms | Defines the iteration: the **tick**. |
| Global rate limit | 150,000 px/s (20,000 until December 2026) | Not reached by one transfer. |

**Sender iteration.** Every 100 ms tick, the sender may send its accumulated
budget: R x 0.1 s = 9.5 pixels on average. A token counter carries the
fraction over to the next tick. Version 1 does not use the burst.
Within a tick, pixels go out in this order of priority:

1. Repairs of its own pixels that are missing or painted over (section 15).
2. Frames carrying control messages.
3. Retransmitted data frames.
4. New data frames.

The pixels of a frame are sent in slot order. A frame may span several
ticks.

**Receiver iteration.** Every `px` batch (one per 100 ms) is processed
completely: it is applied to the mirror, each pixel is looked up among
expected positions, and every frame that has a touched pixel is decoded
again. At the current activity of about 900 updates per second, that is
about 90 pixels per batch. At the global limit it would be 2,000, which is
still cheap.

The sending rate limits the throughput, not the reading. The 10 Hz updates
only add up to 100 ms of delay.

### 9.4 A blocked /64

The server may ignore every ping from a /64 for a while: it still answers
the pings, but paints nothing. This is not documented. In live tests it
happened ten times, after 3,500 to 42,000 pixels from one /64 sent over
1 to 43 minutes; a first block lasted 5 to 60 minutes. No single count or
rate explains all ten. It covers one /64: other /64s of the same
connection kept working. Blocks escalate: a /64 that resumed as soon as
each block ended was blocked four times in about 90 minutes, after about
15,500, 22,000, 15,000 and then only 3,500 pixels, and the blocks grew
from under 9 to about 30 minutes. A peer should therefore not resume from
the same /64 right after a block. Retransmissions cannot help, so a peer stops with a clear error
when none of the pixels it watches (test pixels, reliable session frames
and held frames) appeared for 20 s, while at least 300 of them were sent
and the live feed showed other changes in the last 5 s. The initiator also
stops if none of its guard test pixels appeared (section 11.4). A host
with more than one /64 can resume at once from another one (`--source`).

## 10. Capacity

A pixel holds 24 bits: **3 bytes**, one for each of red, green and blue. The
position carries no data, because the receiver already knows it.

The original idea of a CRC in every pixel was considered and rejected. An
8-bit CRC per pixel would leave 2 data bytes per pixel, wasting a third of
the capacity, and would still not tell the receiver which frame the pixel
belongs to. Instead, a CRC-32 (or a 16-byte tag in phase 2) protects each
frame of 64 pixels, and lost frames are sent again.

| Quantity | Phase 1 | Phase 2 |
|---|---|---|
| Frame | 64 px = 192 bytes | 64 px = 192 bytes |
| Overhead per frame | 8 header + 4 CRC + 5 DATA header | 4 header + 16 tag + 5 DATA header |
| File bytes per frame | 175 | 167 |
| Frames per second at R = 95 px/s | 1.48 | 1.48 |
| File data rate | **260 bytes/s** (2.1 kbit/s) | **248 bytes/s** (2.0 kbit/s) |
| 100 kB file | 6.4 min | 6.7 min |
| 1 MB file | 64 min | 67 min |

These figures assume no losses; every resent frame reduces them. For
comparison, Morse code at 6 WPM carries about 0.5 bytes/s, so this method
is about 500 times faster.

## 11. Pixel positions

### 11.1 Region and directions

The region is a rectangle (x0, y0, w, h) that both peers use. Its cells are
numbered `c = (y - y0) * w + (x - x0)`.

- Direction 0 (initiator to responder) uses the even cells `c = 2j`.
- Direction 1 (responder to initiator) uses the odd cells `c = 2j + 1`.

Both directions draw from `M = floor(w * h / 2)` cells, so their pixels
never collide. The region must have at least 131,072 pixels, so that
`M >= 4 * U` (see below). The whole canvas gives M = 1,036,800.

### 11.2 Position generator

The generator produces an endless sequence of positions for one key K and
direction d:

```
for block = 0, 1, 2, ...:
    B = SHA-256(K || byte(d) || uint64_be(block))       # 32 bytes
    for each of the 8 big-endian uint32 words v in B:
        if v >= 2^32 - (2^32 mod M): skip               # avoid bias
        j = v mod M
        if j is among the last U accepted j: skip       # no reuse
        accept j; output cell c = 2j + d
        x = x0 + (c mod w);  y = y0 + floor(c / w)
```

- U = 16,384: a position is not reused within 256 frames. This covers the
  receiver's look-ahead (section 14), so each position belongs to exactly
  one expected frame.
- Frame k occupies the generator's outputs `k*N` to `k*N + N - 1`. Slot i
  of the frame is output `k*N + i`.
- Every peer runs the generator for its own sending direction and for the
  peer's direction.

### 11.3 Keys and streams

| Stream | Key K | Used for |
|---|---|---|
| Bootstrap | `K_boot = HKDF-SHA256(ikm = seed bytes (section 17.1), salt = "pixelTransfer v1 bootstrap", info = "positions")` | Handshake messages HELLO, HELLO-REPLY and AUTH. |
| Session, phase 1 | `K_pos = HKDF-SHA256(ikm = seed, salt = H, info = "positions")` | Everything after the handshake. |
| Session, phase 2 | `K_pos` from the key exchange (section 17.3) | Everything after the handshake. |

H is the handshake hash (section 16.3). Each stream numbers its frames
from 0, independently per direction.

### 11.4 Choosing the region

A canvas may be guarded: someone's repair loop paints back every change,
often within the same 100 ms batch. A frame in such an area can never be
read, however often it is repaired. Guards usually cover only part of the
canvas, so the initiator can choose a region that is not guarded.

**Candidates.** The region is one of 13 candidates, in this order of
preference: the whole canvas; 4 horizontal bands of W x H/4; 8 vertical
strips of W/8 x H. On the 2560 x 1440 canvas these are bands of 2560 x 360
(y = 0, 360, 720, 1080) and strips of 320 x 1440 (x = 0, 320, ..., 2240);
on the 1920 x 1080 canvas, bands of 1920 x 270 and strips of 240 x 1080.
Each has at least the minimum of 131,072 pixels.

**Guard test (initiator).** Before HELLO, the initiator paints 12 test
pixels at random places in each cell of an 8 x 4 grid (the strips crossed
with the bands): 384 pixels, about 4 s at 95 px/s. Each gets a colour that
differs from the pixel's current colour. It then watches for 2 s more. A
test pixel is **bad** if it never appeared, or if it appeared and was
changed afterwards. The score of a candidate is the share of bad test
pixels in the cells it covers. The initiator takes the lowest score, and
then the first candidate in the order above whose score is at most 5
percentage points higher, so that a larger region wins a near tie.

**Finding the HELLO (responder).** The responder reads bootstrap frame 0 of
direction 0 in all 13 candidates, 832 positions. The HELLO names its region
(section 16.1), and the responder accepts it only in the region it names.
It answers in that region, and the session uses it. If it reads more than
one valid HELLO, it answers the newest. It answers each nonce only once.

With `--region X,Y,W,H` there is no guard test and the responder reads only
that region; both sides must then give the same region.

## 12. Frames

A frame is N = 64 pixels = 192 bytes. Slot i carries frame bytes `3i`,
`3i+1` and `3i+2` as red, green and blue.

### 12.1 Phase 1 frame (clear)

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | Version (high 4 bits, = 1) and frame type (low 4 bits, see 12.3) |
| 1 | 1 | Flags (reserved, 0) |
| 2 | 4 | Frame index, uint32 big-endian. Must equal the index of the positions it was read from. |
| 6 | 1 | Body length L, 0 to 180 |
| 7 | 1 | Floor delta: the frame index minus the oldest frame the sender still needs acknowledged (section 14) |
| 8 | 180 | Body: L bytes of message, then zero padding |
| 188 | 4 | CRC-32 (zlib/IEEE polynomial) over bytes 0 to 187, big-endian |

The frame index check rejects old content still on the canvas at reused
positions.

### 12.2 Phase 2 frame (encrypted)

The whole frame is ciphertext. No byte is readable without the key, so the
pixels look like random colours.

| Offset | Size | Field |
|---|---|---|
| 0 | 176 | ChaCha20-Poly1305 ciphertext of the plaintext below |
| 176 | 16 | Poly1305 tag |

Plaintext (176 bytes): version and type (1), flags (1), body length L, 0 to
172 (1), floor delta (1), body (172, zero padded).

The nonce is `uint32(0) || uint64_be(frame index)`, and the key is the
sending direction's key (section 17.3). The frame index is not transmitted:
the receiver knows it from the positions. A failed tag means a damaged, old
or forged frame, and the frame is discarded.

### 12.3 Frame types

| Type | Name | Stream | Reliable | Body |
|---|---|---|---|---|
| 1 | HELLO | Bootstrap, I to R, frame 0 | Held | Section 16.1 |
| 2 | HELLO-REPLY | Bootstrap, R to I, frame 0 | Held | Section 16.1 |
| 3 | AUTH | Bootstrap, I to R, frame 1 | Held | Section 16.1 |
| 4 | READY | Session, R to I, frame 0 | Held | Empty |
| 5 | ACK | Session | No | Section 14 |
| 6 | KEEPALIVE | Session | No | Empty |
| 7 | FILE-OFFER | Session | Yes | Section 18 |
| 8 | FILE-ANSWER | Session | Yes | Section 18 |
| 9 | DATA | Session | Yes | Section 18 |
| 10 | FILE-DONE | Session | Yes | Section 18 |
| 11 | FILE-CANCEL | Session | Yes | Transfer ID (1), reason (1) |
| 12 | CLOSE | Session | Yes | Reason (1) |

- **Held** frames stay on the canvas until the answer arrives: the sender
  keeps repairing them (section 15). A receiver that starts later still
  finds them in the snapshot.
- **Reliable** frames are acknowledged, and sent again in a new frame if
  they are lost.
- **Unreliable** frames are neither acknowledged nor sent again.

Each message fits in one frame. There are no multi-frame messages.

## 13. Decoding

The receiver keeps a table that maps each position of the expected frames
to (frame index, slot). After each `px` batch:

1. Apply the batch to the mirror.
2. Collect the expected frames that have at least one touched position.
3. For each such frame, read its 64 pixels from the mirror and check the
   CRC and frame index (phase 1) or the tag (phase 2).
4. Accept a valid frame once, remove its positions from the table, and
   pass the message on. Later valid copies are duplicates and are ignored.

Damaged frames stay in the table. If a later repair by the sender touches
them, they are tried again. Most damage from lost pings is therefore fixed
without a retransmission.

Bootstrap frames are also checked every second, without waiting for
changes, because they may already be on the canvas.

## 14. Reliability

Selective-repeat ARQ, per direction, over frame indices:

- **Window.** The sender has at most W = 128 frames that are not yet
  acknowledged. The floor in each frame header is the oldest of those. If
  there is none, it is the frame's own index.
- **Look-ahead.** The receiver expects frames from its base up to base +
  128. Its base is the lowest frame index not yet received, but never lower
  than the latest floor it has seen.
- **ACK body** (20 bytes): base, uint32 (4), then a 128-bit bitmap (16) in
  which bit i is set if frame base + 1 + i was received. Bit i is the bit
  `0x80 >> (i mod 8)` of bitmap byte `floor(i / 8)`.
- **When to acknowledge.** A peer sends an ACK at most every 2 s, and only
  if it has received reliable frames since its last ACK.
- **Lost frames.** The sender treats a frame as lost when three later frames
  have been acknowledged, or when 6 s have passed since its last pixel was
  sent. It sends the frame's message again, in a new frame with a new index
  and new positions. In phase 2 this also gives a new nonce.
- **Unreliable frames** (ACK, KEEPALIVE) only move the floor and are never
  sent again.
- **Giving up.** After 10 retransmissions of one message, the transfer is
  cancelled with FILE-CANCEL.

## 15. Echo check and repair

The sender reads its own pixels back from its mirror. 500 ms after sending
a pixel, it compares the mirror with the intended colour:

- **Different** (ping lost, rate limit hit, or painted over): repaint the
  pixel at the next tick, as a repair.
- **Painted over later**: the sender also watches its own pixels in the live
  feed. When a pixel that already showed its colour changes to another
  colour, it is repaired at the next tick, without waiting for a check. The
  receiver decodes a frame as soon as all its pixels are right at once, so a
  quick repair usually wins against a repair loop that checks every few
  seconds.
- **At most 2 repairs** per pixel by default; the sender may choose
  another limit (`--repairs`), which the peer need not know. After that,
  the reliability layer takes over (section 14).
- **Held frames** (section 12.3) are checked every 2 s for as long as they
  are held, with no limit on repairs.

The check stops once the frame is acknowledged. Repairs come out of the
same rate budget.

## 16. Handshake

```mermaid
sequenceDiagram
    participant I as Initiator
    participant R as Responder
    Note over I,R: bootstrap stream, positions from the seed
    I->>R: HELLO (nonce, parameters, ephemeral key in phase 2)
    R->>I: HELLO-REPLY (nonce, identity key, signature)
    I->>R: AUTH (identity key, signature)
    Note over I,R: session stream, positions from K_pos
    R->>I: READY
    I->>R: FILE-OFFER
    R->>I: FILE-ANSWER (accept)
    I->>R: DATA, DATA, DATA ...
    R->>I: ACK (selective)
    I->>R: DATA (resent frames)
    R->>I: FILE-DONE
    I->>R: CLOSE
```

Every arrow is a frame painted by one peer and read from the event stream
by the other.

### 16.1 Messages

**HELLO** (initiator to responder, bootstrap frame 0, 68 bytes):

| Size | Field |
|---|---|
| 1 | Protocol version (1) |
| 1 | Capabilities: bit 0 = encryption (phase 2) |
| 1 | Frame size N (64) |
| 1 | Rate R in px/s, used for timeouts |
| 8 | Region x0, y0, w, h (uint16 each) |
| 8 | Timestamp, Unix seconds, uint64 |
| 16 | Nonce `n_I`, random |
| 32 | Ephemeral X25519 public key `E_I` (zeros in phase 1) |

**HELLO-REPLY** (responder to initiator, bootstrap frame 0, 156 bytes): the
version, the accepted capabilities, N, R and region (12 bytes), nonce `n_R`
(16), ephemeral key `E_R` (32, zeros in phase 1), identity key `S_R` (32),
and signature `sig_R` (64).

**Choosing the phase.** The responder accepts exactly the capabilities of
the HELLO, so bit 0 of the HELLO decides the phase. A HELLO with any other
bit set is ignored. A responder started with `--encrypt` ignores a HELLO
without bit 0. An initiator started with `--encrypt` ends the handshake
with an error when a correctly signed HELLO-REPLY does not have bit 0: the
signature shows that the responder itself chose not to encrypt, which
`--encrypt` does not allow. An attacker cannot strip the bit, because H,
and so both signatures, cover both messages.

**AUTH** (initiator to responder, bootstrap frame 1, 96 bytes): identity key
`S_I` (32) and signature `sig_I` (64).

**READY** (responder to initiator, session frame 0, empty): confirms that
the session has started. In phase 2 it is the first encrypted frame, so it
also proves that the responder derived the same keys.

### 16.2 Procedure

1. The initiator paints HELLO and holds it. Every 30 s it replaces it with a
   new one (new timestamp and nonce).
2. The responder reads bootstrap frame 0 of direction 0 every second, in
   every candidate region unless the region is fixed (section 11.4). It
   accepts a HELLO whose timestamp is at most 60 s old and whose parameters
   it supports. It ignores a HELLO with a nonce it has already answered.
3. The responder paints HELLO-REPLY and holds it.
4. The initiator checks that `S_R` equals the key in its peer key file and
   that `sig_R` is valid, then paints AUTH and holds it.
5. The responder checks that `S_I` equals the key in its peer key file and
   that `sig_I` is valid. It then derives the session keys and paints READY
   on the session stream.
6. When the initiator reads READY, the connection is established: it stops
   holding AUTH and sends its first session frame. The responder stops
   holding READY and HELLO-REPLY when it receives the first valid session
   frame from the initiator.

If the handshake takes longer than 120 s, the peer gives up. A key that
differs from the peer key file, or an invalid signature, ends the
handshake at once, and the user is told the fingerprint of the key that
was refused.

### 16.3 Handshake hash and signatures

```
H     = SHA-256("pixelTransfer v1" || SHA-256(seed) || HELLO body ||
                HELLO-REPLY body without sig_R)
sig_R = Ed25519-Sign(responder key, "pixelTransfer responder" || H)
sig_I = Ed25519-Sign(initiator key, "pixelTransfer initiator" || H || S_I)
```

H covers both nonces, both ephemeral keys, the parameters and the
responder's identity key. The signatures therefore bind the identities to
this session and these ephemeral keys. A replayed or altered handshake fails
verification, and a signature cannot be reflected to the other role.

## 17. Identities and keys

### 17.1 Key and seed files

- **Private key** (`--key`): an Ed25519 private key in OpenSSH format, the
  same as `ssh-keygen -t ed25519` writes. `keygen` writes the private key
  and a `.pub` file next to it; existing OpenSSH Ed25519 keys work too.
  Encrypted private keys ask for their passphrase.
- **Peer key** (`--peer-key`): one public key in OpenSSH format,
  `ssh-ed25519 <base64 key> [comment]`, as in a `.pub` file.
- **Seed** (`--seed-file`): the seed is the file's bytes, with one final
  line ending (LF or CRLF) removed, so editors that add a newline do not
  change it. It must be at least 16 bytes. `seedgen` writes 32 random bytes
  as 64 hexadecimal characters; the seed is then that text, not the bytes it
  encodes.
- **Permissions:** the tool refuses a private key or seed file that other
  users can read, as SSH does.
- **Fingerprint:** `SHA256:` followed by the unpadded base64 SHA-256 of
  the OpenSSH public key blob (the base64 field of the `.pub` line,
  decoded). This is exactly what `ssh-keygen -l` shows. Peers compare fingerprints over a
  second channel before their first transfer.

### 17.2 Phase 1

The handshake authenticates both peers, but frames after the handshake are
not protected against forgery. An attacker could change data on the canvas.
Such changes are caught at the end of the transfer: the FILE-OFFER contains
the file's SHA-256 hash and is signed (section 18), and the receiver checks
the whole file against it.

### 17.3 Phase 2 key exchange

As in SSH's `curve25519-sha256` key exchange: ephemeral Diffie-Hellman,
signed with the identity keys.

```
Z   = X25519(own ephemeral private key, peer's E)
OKM = HKDF-SHA256(ikm = Z, salt = H, info = "pixelTransfer v1 keys", length = 96)
k_IR = OKM[0:32]     # key for frames from initiator to responder
k_RI = OKM[32:64]    # key for frames from responder to initiator
K_pos = OKM[64:96]   # position key for the session streams
```

- The ephemeral keys are used once and then wiped, which gives forward
  secrecy. The initiator makes a new one for every HELLO, the responder for
  every HELLO-REPLY.
- A peer ephemeral key that gives an all-zero Z (a low-order point) is
  refused: the responder ignores the HELLO, the initiator the reply.
- Because K_pos depends on Z, an observer who knows the seed still cannot
  predict where session pixels are. The seed protects only the handshake.
- Each frame is encrypted with ChaCha20-Poly1305 (section 12.2). Nonces are
  never reused, because frame indices only increase and every connection has
  new keys.

### 17.4 Comparison with SSH

| SSH | pixelTransfer |
|---|---|
| TCP, a reliable byte stream | Its own frames and selective-repeat ARQ over the canvas (section 14) |
| Version exchange and algorithm negotiation | One version byte and one capability flag. The algorithms are fixed, because negotiation costs canvas capacity. |
| `curve25519-sha256` key exchange, signed by the host key | X25519, signed by both identity keys (section 16.3) |
| `known_hosts`, `authorized_keys` | The peer key file given with `--peer-key` |
| `chacha20-poly1305@openssh.com` | ChaCha20-Poly1305 with nonces from the frame index |
| Channels | One file transfer at a time |

The protocol is simplified rather than SSH itself, because SSH's packet
overhead and negotiation are built for a fast, reliable connection. A
channel of 260 bytes/s that loses frames needs a different design.

## 18. File transfer

One file at a time. Transfer IDs count from 1 within a connection.

**FILE-OFFER** (sender):

| Size | Field |
|---|---|
| 1 | Transfer ID |
| 8 | File size in bytes, uint64 |
| 32 | SHA-256 of the file |
| 1 | Name length n, at most 64 |
| n | File name, UTF-8 |
| 64 | Phase 1 only: Ed25519 signature by the sender over `"pixelTransfer offer" || H || all fields above` |

That is 170 bytes in phase 1 and 106 in phase 2, which fits in one frame.

**FILE-ANSWER** (receiver): transfer ID (1), status (1: 0 = accept, 1 =
refused by the user, 2 = file exists, 3 = too large), and the first missing
chunk F (uint32). When resuming, a 16-byte bitmap follows: bit i (`0x80 >>
(i % 8)` of byte `i // 8`) is set if the receiver already has chunk F + i.
Without a bitmap, F is 0 and the whole file is sent.

**Resuming.** The receiver keeps an incomplete download as `<name>.part`,
with `<name>.part.map` next to it: the file size, its SHA-256, the chunk
size and one bit per chunk received. It writes the map at most every 2 s, after the data is
on disk, and when the transfer stops early. When a later connection offers
a file with the same name, size and hash, the receiver keeps the `.part`
file and answers with the first missing chunk and the bitmap. The sender
skips every chunk before F and every chunk whose bit is set, and sends all
others, including any the bitmap cannot describe; duplicates are ignored.
If the offer does not match the map, the receiver starts again from an
empty `.part` file. The chunk size differs between the phases; when the
map was written with the other one, a chunk counts as received if all its
bytes lie in chunks received then, so a transfer can be resumed in the
other phase. Transfers often stop part-way because the server stops
painting a /64's pixels for a while (section 9.4), so resuming saves
sending everything again.

**DATA** (sender): transfer ID (1), chunk index (uint32), then file bytes.
Chunk k covers file bytes `k*C` to `k*C + C - 1`, with C = 175 in phase 1
and 167 in phase 2. Only the last chunk may be shorter.

**FILE-DONE** (receiver): transfer ID (1) and status (1: 0 = hash correct,
1 = hash wrong). The receiver writes into `<name>.part` and renames the file
only when the hash is correct. If the hash is wrong, the transfer fails;
version 1 does not try to find the bad chunks.

**Finished transfers.** After FILE-DONE, the sender stops resending the
DATA of that transfer, even if some of it was never acknowledged: the peer
already has the whole file.

**Closing.** After the last file, the initiator sends CLOSE and stops when
it is acknowledged. If that takes more than 30 s, or CLOSE is lost more
than 10 times, it stops anyway, without an error. The responder stops 15 s
after receiving CLOSE, longer than the 6 s retransmission timeout, so that
it can still acknowledge a CLOSE that is sent again. If CLOSE never arrives, it stops 60 s after the last
valid frame: without an error if no file is being received, with an error
otherwise.

**File names.** The receiver keeps only the last path component, and drops
control characters and a leading dot. If the name is empty, it uses
`transfer-<n>`. It never writes outside the download directory.

## 19. Timers and constants

| Constant | Value |
|---|---|
| Frame size N | 64 px (192 bytes) |
| Sending rate R | 95 px/s (at most 95% of the server's limit per /64) |
| Tick | 100 ms |
| Send window W, receiver look-ahead | 128 frames |
| Position reuse exclusion U | 16,384 positions (256 frames) |
| Minimum region | 131,072 px |
| Blocked /64 | none of at least 300 watched pixels appeared in 20 s, feed alive |
| Chunk map save | at most every 2 s |
| Guard test | 12 test pixels per cell of an 8 x 4 grid, watched 2 s more; 5-point margin |
| Echo check | 500 ms after sending, at most 2 repairs |
| Held frame check | every 2 s |
| ACK interval | at most one every 2 s |
| Retransmission timeout | 6 s, or 3 later frames acknowledged |
| Retransmissions per message | at most 10 |
| HELLO refresh and maximum age | 30 s and 60 s |
| Handshake timeout | 120 s |
| KEEPALIVE when idle | every 15 s |
| Peer considered gone | after 60 s without a valid frame |

## 20. Security considerations

| Threat | Phase 1 | Phase 2 |
|---|---|---|
| Observer without the seed | Sees about 95 extra updates per second of scattered pixels. Extracting data means guessing which pixels belong together. | Same, and the content is random. |
| Observer with the seed | Reads all data. | Finds the handshake, but not where the session pixels are or what they contain. Learns timing and volume. |
| Forged or changed data | Detected at the end of the file by the signed hash. | Every frame is authenticated. |
| Impersonation | Prevented by the signed handshake. | Same. |
| Replay of an old handshake | Rejected by the timestamp and nonces. | Same; old keys are useless. |
| Painting over pixels on purpose (jamming) | Possible: anyone can paint. It slows or stops a transfer, but cannot change the result undetected. | Same. |

The canvas cannot hide that traffic exists. A persistent observer sees
scattered noise at a steady rate.

**Impact on the canvas.** A transfer scatters about 95 pixels per second
over other people's work. For this proof of concept that is accepted: the
canvas is a hostile environment in which every image is painted over, and
the protocol is designed to work in it. A quiet region (see the heatmap in
the readme) gives fewer damaged frames; a guarded one cannot be used at
all, which is why the initiator tests the canvas first (section 11.4).

## 21. Extensions (not in version 1)

- **Forward error correction:** a Reed-Solomon code over the frame's bytes
  could repair a few damaged pixels without a retransmission. It is only
  worth adding if measurements show that many frames are damaged by just one
  or two pixels.
- **Using the burst:** send the first 500 pixels of a transfer at full speed.
- **Variable frame size:** smaller frames for ACKs, to save the receiver's
  rate budget.
- **Several files or both directions at once.**

## 22. Test vectors

Position generator, a seed file containing `example seed` (with or
without a final newline), region (0, 0, 1920, 1080), the whole canvas when
these vectors were made, bootstrap stream:

```
K_boot = 6bda6d73174c51e2eeaa27264b2ebd61408e9e61c87a8bfb7218739e9ca74095

direction 0, outputs 0-7:
(920, 975) (1666, 1078) (1042, 959) (188, 128) (1522, 922) (1774, 1075) (846, 984) (22, 271)

direction 1, outputs 0-7:
(1125, 231) (585, 370) (515, 976) (1789, 92) (599, 576) (631, 630) (1009, 956) (69, 41)
```

Because the canvas width is even, direction 0 gets the even columns and
direction 1 the odd ones.

Phase 2 key derivation (section 17.3), with the X25519 private keys 32
bytes of `0x01` (initiator) and 32 bytes of `0x02` (responder), and H = 32
zero bytes:

```
E_I   = a4e09292b651c278b9772c569f5fa9bb13d906b46ab68c9df9dc2b4409f8a209
E_R   = ce8d3ad1ccb633ec7b70c17814a5c76ecd029685050d344745ba05870e587d59
Z     = 2ed76ab549b1e73c031eb49c9448f0798aea81b698279a0c3dc3e49fbfc4b953
k_IR  = a1f43f0ed397b95cc708355c9a020d7402f4005ecabbeed99c90267974e8713e
k_RI  = fd6a95fd3c794eebeecd58f61355dd6625edf5f2eb86592b8f0d5190988182eb
K_pos = a7c0abbfcd28decc066d396a5a39017cd08e7cd5cbf9a2375530746505552a13
```

The phase 2 READY frame with index 0 and floor delta 0, encrypted with
k_IR, starts with `53c20e813ef9a51295022bc538cd5e31` and ends with the
tag `3f36ab4cfc50bdd15672203f66537b72`.

## 23. Verification plan

1. **Unit tests:** the position generator against section 22, the frame
   coding with damaged bytes, and the ARQ logic with lost and reordered
   frames. Done for both phases in `test_pixeltransfer.py`.
2. **Simulated canvas:** an in-process server with a token bucket (100/s,
   burst 500), 100 ms batching, random ping loss and random overwrites.
   Measure throughput and check that every file arrives intact at
   increasing damage. Done for both phases; the results are in the readme.
3. **Live test:** two hosts, each sending from its own /64, transfer a
   1 kB and a 100 kB file in both directions, in phase 1 and in phase 2.
   First check with `send_image.py` that pings from both networks reach
   the canvas. Record throughput, resent frames and repairs. Done for
   phase 1 in one direction; the results are in the readme and the guide.
   Phase 2 was checked with a 5 kB file between two /64s on one host.
   The other direction, and a 100 kB file in phase 2, are still to do.

## 24. Open points

- **Same-colour repaints.** Does the server publish a `px` entry when a
  pixel is repainted in the colour it already has? In the Morse test,
  duplicate pings appeared once, but they fell in the same 100 ms batch, so
  this is not settled. The design does not depend on it (section 9.2), but
  the answer affects how quickly frames are detected.
- **Token bucket details.** The exact refill behaviour of the rate limit is
  unknown. Measure whether 95 px/s gives zero drops, or whether the margin
  can be smaller.
- **Activity in the region.** Measured live: nearly all frame damage comes
  from other users painting over pixels after they appeared, not from lost
  pings. On a guarded day, about half of all pixels painted outside an
  unguarded strip were painted back, so the region matters more than the
  number of repairs (section 11.4).
- **Trigger of a blocked /64.** The server's reason for ignoring a /64
  (section 9.4) is unknown; the operators may be able to say.
- **Server changes.** The 100 ms interval and the rate limits were measured
  or read on 12 December 2026; on 13 December the global limit had risen
  from 20,000 to 60,000 px/s. On 18 December the canvas had grown to
  2560 x 1440, and the limits to 750 px/s per /64 (burst 3,000) and
  150,000 px/s. `pixeltransfer.py` reads `/api/config` at startup: it takes
  the address prefix and the canvas size from it, and stays 5% below the
  server's rate limit. The update interval is
  not published there and is not checked.
