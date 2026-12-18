# pixelTransfer guide: sending files over the Pixelpings canvas

`pixeltransfer.py` sends files of any type between two parties over the
[Pixelpings](https://pixelpings.ffmuc.net/) canvas. There is no direct
connection between them: both only paint pixels by pinging IPv6 addresses
and watch the canvas change in the server's live feed. The data travels
in the colours of pixels scattered over the canvas, in a pattern that only
the two parties can compute.

This guide explains how the method works, how to set it up and use it, how
to read its output, and what to do when something goes wrong. The exact
protocol, with every field and constant, is in the specification,
[pixelTransfer.md](pixelTransfer.md). The readme's
[Experiment 4](readme.md#experiment-4-file-transfer-over-the-canvas)
summarises it.

**Status:** both phases are implemented. In phase 1, the default, the
parties identify each other with keys and the data is sent in the clear.
Phase 2 (`--encrypt`) also encrypts and authenticates every frame.

## Contents

1. [In short](#1-in-short)
2. [How it works](#2-how-it-works)
3. [What you need](#3-what-you-need)
4. [Preparing keys and a seed](#4-preparing-keys-and-a-seed)
5. [Sending files](#5-sending-files)
6. [Reading the output](#6-reading-the-output)
7. [Files it creates](#7-files-it-creates)
8. [Troubleshooting](#8-troubleshooting)
9. [Speed and limits](#9-speed-and-limits)
10. [Security and privacy](#10-security-and-privacy)
11. [Live results](#11-live-results)
12. [Testing](#12-testing)

## 1. In short

- **Every pixel carries 3 bytes** in its red, green and blue values.
- **64 pixels make a frame** of 192 bytes, with a header and a CRC-32.
  A frame of file data carries 175 bytes of the file.
- **The pixels of a frame are scattered** over the canvas. Their positions
  come from a pseudo-random generator keyed with a **seed** that both
  parties have. Others see random-looking pixels appear in random places.
- **The parties identify each other** with Ed25519 key pairs, in a signed
  handshake, much like SSH host and user keys.
- **The sender first tests the canvas** for areas where someone's repair
  loop paints every change back, and chooses a region without such guards.
- **Damage is repaired**: the sender watches its own pixels and repaints
  any that are painted over. The receiver acknowledges every frame it
  reads, and the sender sends lost frames again.
- **The file arrives intact or not at all**: the receiver checks the
  SHA-256 hash that the sender signed before it renames the file.
- **With `--encrypt`, the content is secret**: the handshake agrees fresh
  keys, every frame is encrypted with ChaCha20-Poly1305, and even someone
  with the seed cannot tell where the data pixels are
  ([section 2.12](#212-encryption-phase-2)).
- **Interrupted transfers resume**, sending only what is missing.
- **A host with several /64s** can choose which one to send from
  (`--source`), so one machine can run both parties, or carry on from
  another /64 when one is blocked.
- **The speed** is at most about 260 bytes per second at the default rate
  of 95 pixels per second (248 when encrypted): 10 kB in under a minute,
  100 kB in about seven.

## 2. How it works

### 2.1 The canvas as a shared medium

The canvas is 2560 x 1440 pixels (1920 x 1080 until December 2026; the
tool reads the size from the server). To paint a pixel, you ping the IPv6
address `2001:678:ed0:1225:X:Y:RRGG:BB00`, where X and Y are the position
in decimal digits and RRGGBB is the colour in hex. The server paints the
pixel and publishes the change to everyone watching, in batches every
100 ms, through a Server-Sent Events stream (`/api/events`). A new viewer
first gets a snapshot of the whole canvas.

Two limits matter:

- **750 pixels per second per sending /64 network**, with a burst of
  3,000 (100 and 500 until December 2026). Pings above that are dropped
  silently. Both parties therefore need their own /64. The tool sends at
  95 pixels per second by default, and never above 95% of the limit: a /64
  that sends a lot is blocked for a while (section 9).
- **Updates arrive every 100 ms.** The tool works in ticks of 100 ms: each
  tick it paints the pixels the rate allows and reads the latest batch.

A transfer uses the canvas in both directions: the sender paints file
data, the receiver paints acknowledgements. Each side reads the other's
pixels from the live feed, and checks its own pixels there too.

The canvas is a hostile medium. Other people paint over everything, often
with scripts, and some keep their images in place with repair loops. The
protocol is built for that: it expects damage and repairs it.

### 2.2 From bytes to pixels

A pixel's colour holds 24 bits, so each pixel carries 3 bytes. Its
position carries no data: the receiver already knows where to look.

Bytes are grouped into **frames** of 64 pixels, 192 bytes:

| Bytes | Content |
|---|---|
| 8 | Header: version and frame type, flags, frame index, body length, and the oldest frame the sender still needs acknowledged |
| 180 | Body: one message, padded with zeros |
| 4 | CRC-32 over the 188 bytes before it |

The CRC tells the receiver whether all 64 pixels of a frame are right. A
frame with one wrong pixel fails the check, and the receiver waits for a
repair or a resend. The frame index in the header must match the
positions the frame was read from, so that old pixels left on the canvas
from an earlier frame are never taken for a new one.

There are 12 frame types: three for the handshake (HELLO, HELLO-REPLY,
AUTH), READY, ACK, KEEPALIVE, and six for files and closing (FILE-OFFER,
FILE-ANSWER, DATA, FILE-DONE, FILE-CANCEL, CLOSE). A DATA frame carries a
transfer ID, a chunk number and 175 bytes of the file.

### 2.3 Scattering the pixels

The 64 pixels of a frame are not in a block. Their positions come from a
generator: SHA-256 over a key, the direction and a counter gives a stream
of numbers, which are turned into canvas positions. Frame 0 takes the
first 64 positions, frame 1 the next 64, and so on. A position is not used
again within 256 frames, so each position belongs to one frame at a time.

The key comes from the **seed**, a secret file both parties have. Without
the seed, an onlooker sees about 95 random-coloured pixels a second appear
at random places among tens of thousands of other changes, and cannot tell
which belong together, or that they form frames at all.

Two keys are used:

- **The bootstrap key** comes from the seed alone. It places the handshake
  frames, so that the receiver knows where to look before anything is
  agreed.
- **The session key** comes from the seed and a hash of the handshake. It
  places everything after the handshake, so each connection uses a new
  pattern.

### 2.4 Two directions on one canvas

The two parties paint at the same time. To keep them from painting over
each other, the cells of the region are split: the initiator (the sender,
`send`) uses the even cells, the responder (the receiver, `listen`) the
odd ones. Their pixels never collide.

### 2.5 Connecting: the handshake

Before any file data, the parties connect and prove who they are:

```mermaid
sequenceDiagram
    participant S as Sender (initiator)
    participant R as Receiver (responder)
    Note over S: guard test, choose a region
    S->>R: HELLO: version, rate, region, time, random nonce
    R->>S: HELLO-REPLY: receiver's public key, signature
    S->>R: AUTH: sender's public key, signature
    Note over S,R: both derive the session key
    R->>S: READY
    S->>R: FILE-OFFER: name, size, SHA-256, signature
    R->>S: FILE-ANSWER: accept, or which chunks it already has
    S->>R: DATA, DATA, DATA ...
    R->>S: ACK, ACK ...
    R->>S: FILE-DONE: hash correct
    S->>R: CLOSE
```

- **HELLO** is painted by the sender and **held**: it stays on the canvas,
  repaired whenever someone paints over it, until the receiver answers.
  Every 30 s the sender paints a fresh one. A receiver that starts later
  still finds it in the snapshot. The receiver ignores a HELLO older than
  60 s, and answers each one only once.
- **HELLO-REPLY** carries the receiver's public key and a signature over a
  hash of both messages. The sender accepts only the key in its peer key
  file, like an entry in SSH's `known_hosts`.
- **AUTH** carries the sender's public key and its signature. The receiver
  accepts only the key in its peer key file.
- **READY** confirms the connection; from here on, both use the session
  key.

A wrong key stops the handshake and the tool shows the fingerprint of the
key it refused. A handshake that takes more than 120 s fails.

### 2.6 Choosing a region: the guard test

Some people keep their artwork in place with repair loops that paint back
every change, often within a fraction of a second. A frame whose pixels
fall in such an area can never be read, however often it is repaired. On
a busy day this can cover most of the canvas.

So before the handshake, the sender **tests the canvas**. It divides it
into an 8 x 4 grid of cells of 240 x 270 pixels, paints 12 test pixels at
random places in each cell (384 in all, about 4 to 8 seconds), and watches
for 2 seconds more. A test pixel is **bad** if it never appeared, or if it
appeared and was then changed. It then compares 13 candidate regions:

- the whole canvas,
- 4 horizontal bands of the full width and a quarter of the height (2560 x
  360 on the current canvas),
- 8 vertical strips of an eighth of the width and the full height (320 x
  1440).

Each region scores the share of bad test pixels in its cells. The sender
takes the region with the lowest score, but prefers a larger one if it is
at most 5 percentage points worse: a larger region scatters the pixels
more widely.

The receiver does not need to be told: it watches for a HELLO in all 13
candidates at once. The HELLO names its region, and the receiver answers
in that region. Both then use it for the whole connection.

`--region X,Y,W,H` skips the test and fixes the region. Both parties must
then give the same region; a receiver with a fixed region only looks
there.

### 2.7 Getting frames through

Three mechanisms work together:

1. **Echo check and repair.** The sender reads its own pixels back from
   the live feed. Half a second after painting a pixel, it checks whether
   the canvas shows the right colour. If not, it paints it again. If a
   pixel appeared and someone then paints over it, the sender repaints it
   at the next tick, as soon as the feed shows the change. A pixel is
   repaired at most twice by default (`--repairs`); after that the frame is
   left to the next mechanism. Held frames, such as HELLO, are repaired
   for as long as they are held.
2. **Acknowledgements.** The receiver decodes a frame as soon as all its 64
   pixels are right at the same moment, and accepts each frame once. At
   most every 2 seconds it paints an ACK frame that lists what it has: the
   first missing frame and a bitmap of the 128 frames after it. Each ACK
   repeats the earlier ones, so a lost ACK costs little.
3. **Resending.** A frame counts as lost when it is not acknowledged within
   6 seconds, or when 3 later frames were acknowledged and it was not. Its
   message is then sent again in a new frame, at new positions. A message
   lost more than 10 times ends the connection.

The sender keeps at most 128 frames on their way at once, and the receiver
expects frames up to 128 ahead of what it has. This keeps the pipeline
full while the acknowledgements catch up.

### 2.8 Sending a file

1. **FILE-OFFER**: the sender offers the file's name, size and SHA-256
   hash, signed with its key.
2. **FILE-ANSWER**: the receiver accepts, or refuses (for example because
   the file exists). It writes into `<name>.part`.
3. **DATA**: the sender sends the file in chunks of 175 bytes, one per
   frame, in order. Chunks may arrive in any order.
4. **FILE-DONE**: when it has every chunk, the receiver checks the hash. It
   renames `<name>.part` to `<name>` only if the hash matches, and reports
   the result.
5. The sender offers the next file, or sends **CLOSE**.

One file is sent at a time. File names are cleaned: the receiver keeps
only the last part of the name, drops control characters and a leading
dot, and never writes outside its download directory.

### 2.9 Resuming

If a transfer stops part-way, the receiver keeps `<name>.part` and, next to
it, a chunk map `<name>.part.map`: the file's size, its hash and one bit
per chunk received. The map is saved at most every 2 seconds, always after
the data itself is on disk, and when the transfer stops early, including
on Ctrl+C.

When a later connection offers a file with the same name, size and hash,
the receiver keeps the `.part` file and answers with the first chunk it is
missing and a bitmap of the 128 chunks after it. The sender skips every
chunk the receiver has. If the file has changed, it does not match the map
and is sent in full.

### 2.10 When the server stops painting your pixels

The server sometimes ignores every ping from a /64 for a while: it still
answers the pings, but paints nothing. This is not documented; see
[section 11](#11-live-results) for what has been observed. Resending does
not help then, so the tool detects it. A peer stops with a clear error
when none of the pixels it watches appeared for 20 seconds, while it sent
at least 300 of them and the live feed showed other changes. The sender
also stops at the guard test if none of its test pixels appeared. Run the
same command later to resume, or right away from another /64 with
`--source`. Do not resume from the same /64 as soon as it is clear again:
blocks of a /64 that keeps sending grow longer and come sooner
([section 11](#11-live-results)). Let it rest for some hours.

### 2.11 Closing

After the last file, the sender sends CLOSE and stops when it is
acknowledged, or after 30 s. The receiver keeps running for 15 s after
CLOSE, so that it can still acknowledge a CLOSE that was sent again. If
nothing valid arrives from the peer for 60 s, a peer gives up: the
receiver without an error if no file was in progress.

### 2.12 Encryption (phase 2)

With `--encrypt`, the sender asks for an encrypted connection, and
refuses to continue without one. A receiver started with `--encrypt`
accepts only encrypted connections; without it, it accepts both kinds.

- **Fresh keys for each connection.** HELLO and HELLO-REPLY each carry a
  one-time X25519 public key. Both parties combine them into a shared
  secret, as SSH does, and derive three keys from it and the handshake
  hash: one for each direction's frames, and one for the positions of the
  session pixels. The one-time keys are then dropped, so a recording of
  the canvas cannot be decrypted later, even with both private keys
  (forward secrecy).
- **The signatures cover the one-time keys,** so nobody can slip in their
  own key. A reply without encryption to an encrypted request is refused,
  so an attacker cannot quietly downgrade the connection.
- **Every frame is encrypted and authenticated** with ChaCha20-Poly1305.
  The whole frame is ciphertext and the pixels look like random colours.
  The 16-byte tag replaces the CRC-32 and the frame index in the header,
  so a frame carries 167 file bytes instead of 175. A damaged or forged
  frame fails the tag and is ignored, like a frame with a wrong CRC.
- **The seed protects only the handshake.** The session pixels' positions
  come from the shared secret, so someone with the seed can find the
  handshake, but not the data pixels.

The handshake frames themselves (HELLO, HELLO-REPLY, AUTH) stay in the
clear; they hold only public keys, nonces and signatures. READY is the
first encrypted frame, and proves that both sides derived the same keys.

## 3. What you need

- **Two parties in different /64 networks**, both with IPv6. The rate
  limit applies per sending /64, and the server counts each /64 on its own.
  Two hosts in the same /64 would share one allowance.
- **Python 3.10 or later** with `cryptography` (keys and signatures) and
  `Pillow` (to read the snapshot):

  ```sh
  pip install -r requirements.txt
  # or on Debian and Ubuntu
  sudo apt install python3-cryptography python3-pil
  ```

- **A way to send pings.** The tool tries, in order:
  1. an unprivileged ICMPv6 datagram socket. On Linux this needs your group
     in `net.ipv4.ping_group_range`:

     ```sh
     sysctl net.ipv4.ping_group_range            # "1 0" means: nobody
     sudo sysctl -w net.ipv4.ping_group_range="0 2147483647"
     echo 'net.ipv4.ping_group_range = 0 2147483647' | \
         sudo tee /etc/sysctl.d/99-ping-group.conf  # keep it after a reboot
     ```

  2. a raw ICMPv6 socket, which needs root;
  3. `fping` (`--fping PATH` to choose one).

  The first log line names the method in use.

To check that pings from a network reach the canvas, paint a test pixel
with the site's builder, or with `send_image.py`, and watch for it.

### Several /64s on one host

Many home connections get a /56 from the provider: 256 /64 networks. A
router that puts some of them on separate VLANs gives one host several
/64s, and `--source` chooses which one a peer sends from. That allows
running `listen` and `send` on the same host, each from its own /64, or
continuing from a second /64 while the first is blocked.

On a Linux host with netplan and systemd-networkd, with the VLANs tagged
on the host's switch port (examples with VLANs 30 and 31 and the
documentation prefix `2001:db8`):

1. **VLAN interfaces**, in a netplan file that sorts after the one that
   defines the parent interface (netplan reads files alphabetically and
   must know the parent first), for example `/etc/netplan/99_vlans.yaml`:

   ```yaml
   network:
     version: 2
     renderer: networkd
     vlans:
       vlan30: {id: 30, link: enp3s0, dhcp4: false, accept-ra: true, ipv6-privacy: false}
       vlan31: {id: 31, link: enp3s0, dhcp4: false, accept-ra: true, ipv6-privacy: false}
   ```

   Apply it with `sudo netplan try`, which rolls back by itself if the
   connection is lost. Each VLAN should get an address in its /64 from
   the router's advertisements (`ip -6 -br addr`).

2. **Source routing.** Each VLAN's router advertisement adds a default
   route, and with several of them the system may send a packet out of
   one VLAN with the address of another, which the router may drop. Give
   each extra VLAN its own routing table and a rule for its /64, in a
   networkd drop-in such as
   `/etc/systemd/network/10-netplan-vlan30.network.d/50-source-routing.conf`
   (create the folder first):

   ```ini
   [IPv6AcceptRA]
   RouteTable=130

   [RoutingPolicyRule]
   From=2001:db8:0:30::/64
   Table=130
   Family=ipv6
   ```

   The same for VLAN 31 with table 131, then
   `sudo networkctl reload && sudo networkctl reconfigure vlan30 vlan31`.
   `ip -6 route get 2001:678:ed0:1225:1:1:ff00:0 from ADDRESS` shows which
   interface a source address uses.

3. **Choose the /64** with `--source vlan30` (an interface name, Linux
   only) or `--source 2001:db8:0:30::5` (an address). Without it, the
   system chooses, and the main table's /64 is used.

## 4. Preparing keys and a seed

Each party creates a key pair once:

```sh
./pixeltransfer.py keygen keys/peer-a        # writes keys/peer-a and keys/peer-a.pub
./pixeltransfer.py fingerprint keys/peer-a.pub
```

The default key is `~/.pixelpings/id_ed25519`; `--key` chooses another.
Keys are ordinary OpenSSH Ed25519 keys, so a key made with
`ssh-keygen -t ed25519` works too, with or without a passphrase (the tool
asks for it). `keygen` never overwrites a file.

The parties exchange **public** key files (`.pub`) and compare the
fingerprints over another channel, for example by phone. A fingerprint
looks like `SHA256:Wm4d...8Qs`, the same as `ssh-keygen -l` shows.

One party creates the seed and gives a copy to the other, by a channel
others cannot read:

```sh
./pixeltransfer.py seedgen keys/seed
```

A seed file holds 32 random bytes as hex. Any file of at least 16 bytes
works; one final line ending is ignored, so the same file works on Linux
and Windows. On Linux and macOS, the tool refuses a private key or seed
file that other users can read, as SSH does; `chmod 600 FILE` fixes that.
`keygen` and `seedgen` create their files that way.

Each party keeps its own private key; it never leaves the machine. A
typical layout:

| File | Peer A (sends) | Peer B (receives) |
|---|---|---|
| `keys/seed` | yes | yes, the same file |
| `keys/peer-a` | yes | no |
| `keys/peer-a.pub` | yes | yes |
| `keys/peer-b` | no | yes |
| `keys/peer-b.pub` | yes | yes |

## 5. Sending files

The receiver starts first and waits; the sender then connects:

```sh
# peer B: receive into the directory downloads
./pixeltransfer.py listen --seed-file keys/seed --key keys/peer-b \
    --peer-key keys/peer-a.pub --dir downloads

# peer A: send two files
./pixeltransfer.py send --seed-file keys/seed --key keys/peer-a \
    --peer-key keys/peer-b.pub report.pdf photo.jpg

# peer A: send a file encrypted (phase 2)
./pixeltransfer.py send --seed-file keys/seed --key keys/peer-a \
    --peer-key keys/peer-b.pub --encrypt secret.tar
```

Add `--encrypt` to `listen` as well to make the receiver refuse
unencrypted connections.

The receiver may also start later: the sender's HELLO stays on the canvas,
and the sender waits up to 120 s for an answer. Either side can be
stopped with Ctrl+C; an incomplete download is kept for resuming. To send
the rest of an interrupted file, run the same commands again with the same
file.

The roles are fixed per run: `send` connects and sends, `listen` waits and
receives. To send the other way, swap the commands and the keys.

### Options

| Option | Default | Meaning |
|---|---|---|
| `--seed-file FILE` | required | The shared seed. |
| `--key FILE` | `~/.pixelpings/id_ed25519` | Own private key. |
| `--peer-key FILE` | required | The other party's public key; the only key accepted. |
| `--region auto` or `X,Y,W,H` | `auto` | Region of the canvas to use. `auto`: the sender tests the canvas and chooses, the receiver finds it. A fixed region must be the same on both sides and have at least 131,072 pixels. |
| `--rate N` | 95 | Pixels per second. The tool sends at most 95% of the server's published limit per /64, which it reads from `/api/config` (750 in December 2026, 100 before). |
| `--repairs N` | 2 | Repaints per wrong pixel before a frame is left to be resent (0 to 20). Only matters on the side that sends data. |
| `-v`, `--verbose` | off | Report every lost frame and why, and the guard test's map. |
| `--server URL` | `https://pixelpings.ffmuc.net` | Server to use. |
| `--prefix GROUPS` | from the server | First four groups of the canvas address prefix. |
| `--fping PATH` | none | fping executable, if no ICMPv6 socket can be opened. |
| `--source ADDRESS` or `INTERFACE` | chosen by the system | Send pings from this IPv6 address, or from the stable global address of this interface (Linux). The server counts this address's /64. |
| `--dir DIR` | `.` | `listen` only: where received files go. |
| `--overwrite` | off | `listen` only: replace existing files instead of refusing them. |
| `--encrypt` | off | Phase 2. `send`: encrypt the connection, and stop if the receiver does not. `listen`: accept only encrypted connections; without it, both kinds are accepted. |

Other commands:

| Command | Does |
|---|---|
| `keygen FILE [--comment TEXT]` | Create a key pair: `FILE` and `FILE.pub`. |
| `seedgen FILE` | Create a seed file. |
| `fingerprint FILE` | Show the fingerprint of a public key file. |

## 6. Reading the output

### 6.1 The status line

While running, the last line of the terminal shows the state and the
counters, for example:

```
established  sending photo.jpg 52500/100000 bytes  frames 312 resent 14 repairs 860
```

The states are `probe` (guard test), `hello`, `auth`, `listen`,
`replied`, `established`, and at the end `closed`, `failed` or
`interrupted`.

### 6.2 Log lines

A normal run of the sender, with `-v`:

```
08:31:15 Own key SHA256:Wm4d..., peer SHA256:Hc7p...; sending with ICMPv6 datagram socket at 50 px/s, 2 repairs per pixel; not encrypted.
08:31:15 Waiting for the peer.
08:31:16 Connected to the live feed.
08:31:16 Testing 384 pixels for guarded areas.
08:31:25 Guard test: 212 of 384 test pixels painted back, 0 never appeared; using region 1680,0,240,1080 (8% bad, whole canvas 55%).
08:31:25 Bad test pixels per cell, % (columns of 240 px, rows of 270 px):
08:31:25    83 100  75  75  83  58  41   8
08:31:25    41  66  33  50  91  25  75   0
08:31:25    83  91   0  75  75   8  75  25
08:31:25   100 100   0  16  25 100  83   0
08:31:29 Peer SHA256:Hc7p... answered; authenticating.
08:31:31 Connected to SHA256:Hc7p... (not encrypted).
08:31:31 Offering test.bin (10000 bytes, 58 chunks).
08:31:35 Sending test.bin.
08:32:55 Sent test.bin: 10000 bytes in 80 s (125 bytes/s).
08:32:58 Summary: 64 frames sent, 0 resent; 4642 pixels sent, 162 of them repairs; 39 frames received.
08:32:58 Own pixels appeared after 55 ms (median), 57 ms (90%), 658 ms (slowest); 3968 measured.
```

With `--encrypt`, the first line ends in `encryption required`, and
`Connected to ...` says `(encrypted)`. Check that word when encryption
matters: both sides log it.

The guard map is laid out like the canvas: the top row is the top of the
canvas, the left column its left edge. Here the right-hand column was
almost free, so the sender chose the strip at x 1680 to 1919.

The receiver logs the matching steps:

```
Listening.
Connected to the live feed.
Connection request received in region 1680,0,240,1080; replied.
Connected to SHA256:Wm4d....
Receiving test.bin (10000 bytes).
Received downloads/test.bin: 10000 bytes in 81 s (124 bytes/s).
Peer closed the connection.
```

A resumed transfer says so on both sides, and its rate counts only the
bytes sent in this connection:

```
Resuming test.bin: the peer has 50 of 115 chunks.
Sent test.bin: 20000 bytes in 46 s, 11250 of them in this connection (245 bytes/s).
```

### 6.3 Lost frames (`-v`)

```
Frame 242 (DATA) lost: not acknowledged within 6 s; 12 of 64 pixels wrong (12 painted over, 0 never appeared); resending (attempt 2).
```

- **Why it counts as lost**: "not acknowledged within 6 s", or "3 later
  frames acknowledged".
- **Pixels wrong on the canvas**, at that moment, split into:
  - **painted over**: the pixel appeared, then someone changed it. Many of
    these in one area point to a guard; a few here and there are normal.
  - **never appeared**: the ping did not reach the canvas. Many of these
    at once point to ping loss on the way, or to a blocked /64.
- **0 of 64 pixels wrong**: the frame was fine on the canvas; the
  receiver's ACK was lost or late. This costs a resend but no more.
- **The attempt number** counts sends of the same message.

### 6.4 The summary

```
Summary: 613 frames sent, 46 resent; 42689 pixels sent, 3129 of them repairs; 300 frames received.
Lost frames by pixels wrong on the canvas: 0: 17, 1: 11, 2: 6, 3+: 12. Wrong pixels: 66 painted over, 207 never appeared.
Own pixels appeared after 79 ms (median), 107 ms (90%), 2649 ms (slowest); 38769 measured.
```

- **Line 1**: frames and pixels sent, how many frames were resent and how
  many pixels were repaints, and how many frames were read from the peer.
- **Line 2** (only if frames were resent): the lost frames grouped by how
  many of their pixels were wrong, and the totals of the two kinds of
  wrong pixels.
- **Line 3**: how long own pixels took to appear in the live feed. About
  50 to 150 ms is normal; it includes the 100 ms batching.

### 6.5 Messages from the live feed

`Live feed: stream ended; reconnecting` and `Live feed: connection lost:
...; reconnecting` mean the server closed the event stream. The tool
reconnects within seconds, takes the new snapshot and carries on; a
transfer is not affected. These are common on a busy day.

## 7. Files it creates

| File | Side | Content |
|---|---|---|
| `keys/NAME`, `keys/NAME.pub` | both | Key pair from `keygen`; the private key readable only by its owner. |
| `keys/seed` | both | Seed from `seedgen`; readable only by its owner. |
| `DIR/<name>` | receiver | A received file, only after its hash matched. |
| `DIR/<name>.part` | receiver | A file being received, or an incomplete one kept for resuming. |
| `DIR/<name>.part.map` | receiver | Which chunks of the `.part` file are present; deleted when the file is complete. An incomplete file can be resumed in the other phase: the chunk size differs, and the map is converted. |

Delete a `.part` file and its `.part.map` to throw away an incomplete
download.

## 8. Troubleshooting

| What you see | Cause | What to do |
|---|---|---|
| `No such file or directory: 'keys/peer-a'` | The private key is not on this machine; each party has only its own. | Check which side you are on: the sender uses its own key and the receiver's public key, and the other way round. |
| `... is accessible by other users; run: chmod 600 ...` | A private key or seed file can be read by others. | Run the `chmod` command shown. |
| `cannot open an ICMPv6 socket and fping is not available` | No way to send pings. | Allow ping sockets with `ping_group_range` ([section 3](#3-what-you-need)), run as root, or install `fping`. |
| Sender stays at `Waiting for the peer.`, then `no connection within the handshake timeout` | The receiver did not see the HELLO, or did not accept it. | Start the receiver; check that both use the same seed file; with a fixed `--region`, the same region on both sides; check the receiver's log for `Refused ...`. |
| `Refused reply from unknown key SHA256:...` or `Refused authentication from unknown key ...` | The other party uses a key that is not in your peer key file. | Check the `--peer-key` files and compare fingerprints. |
| `Ignored a connection request without encryption (listening with --encrypt).` | The receiver requires encryption; the sender did not ask for it. | Add `--encrypt` to `send`, or start `listen` without it. |
| `Error: the peer answered without encryption, which --encrypt requires` | The receiver answered in the clear. Only a receiver that does not support phase 2 does that, or someone tampering with the handshake. | Update the receiver's `pixeltransfer.py`. |
| `Peer refused NAME: file exists.` | The receiver already has a file of that name. | Rename it, or start `listen` with `--overwrite`. |
| `Error: none of the test pixels appeared on the canvas ...` or `Error: none of the last N pixels sent appeared ...` | The server ignores pings from your /64 ([section 2.10](#210-when-the-server-stops-painting-your-pixels)). | Wait: a first block lasted 5 to 60 minutes. Then run the same command again; the transfer resumes. A /64 that is blocked again soon after a block is blocked sooner and for longer each time, so after a second block let it rest for some hours. With another /64, resume from there at once with `--source`. |
| `cannot send from ADDRESS: ...` or `interface NAME has no usable global IPv6 address` | The `--source` address is not on this host, or the interface has no address in its /64 yet. | Check `ip -6 -br addr`; on a new VLAN, check that router advertisements arrive. |
| Many lost frames with most pixels **painted over** | The region is guarded, or very busy. | Use the automatic region (the default). If it chose the whole canvas, try a strip or band with `--region` on both sides. |
| Many lost frames with pixels **never appeared**, but not all | Ping loss on the way, or the rate limit. | Try a lower `--rate`. |
| Many frames lost with **0 pixels wrong** | ACKs from the receiver are lost or late. | Usually harmless. If it persists, check that the receiver's pings reach the canvas. |
| `Error: no frames from the peer; connection lost` | Nothing valid arrived from the peer for 60 s: it stopped, or its pixels no longer reach the canvas. | Check the other side's log. Run again to resume. |
| `Peer reports a wrong hash` / `Wrong hash for NAME` | The assembled file differs from what was offered: the file changed while it was being sent, or, very rarely, a damaged frame passed the CRC. | Send it again. |
| `Live feed: ... reconnecting` | The server closed the event stream. | Nothing; the tool reconnects. |

## 9. Speed and limits

**Theoretical speed.** A frame of 64 pixels carries 175 file bytes. At 95
pixels per second that is 1.48 frames per second, about **260 bytes per
second**, before any losses:

| File | Time at 95 px/s | Time at 50 px/s |
|---|---|---|
| 10 kB | 40 s | 75 s |
| 100 kB | 6.4 min | 12 min |
| 1 MB | 64 min | 2 hours |

Encrypted, a frame carries 167 file bytes, about **248 bytes per
second**: 5% slower. The handshake and guard test add about 15 to 20
seconds. Resent frames,
repairs and the receiver's ACKs take their share too; live, 90% of the
theoretical speed has been reached on an unguarded region.

**Why not faster?** The server publishes changes every 100 ms, and until
December 2026 it accepted 100 pixels per second per /64; the default of 95
comes from that. It now accepts 750, so `--rate` can be raised, but a /64
that sends a lot is blocked (below), and how the blocks behave at the new
limit has not been measured. Morse code over one pixel, for comparison,
carries about 0.5 bytes per second; this method is about 500 times faster.

**Blocked /64.** On the live server, long transfers from one /64 have
repeatedly been stopped after several minutes, when the server stopped
painting that network's pixels for 5 to 60 minutes. The trigger is not
known (see [section 11](#11-live-results)), and a /64 that resumes soon
after a block is blocked sooner and for longer each time. Until the
trigger is known, expect files above a few tens of kilobytes to need more
than one run, hours apart; resuming makes that cheap, and a second /64
with `--source` avoids the wait.

**Guards.** On a day when most of the canvas is guarded, only part of it
is usable, and the guard test picks that part. A region of 240 x 1080
pixels (a strip of the old canvas) still has room for the 256 frames of positions that must not
overlap, so a narrow strip costs no speed.

## 10. Security and privacy

**What both phases protect:**

- **Who you talk to.** Both parties prove possession of their private key
  in a signed handshake, and accept only the key in their peer key file.
  Someone with the seed but without a key cannot connect.
- **The file's integrity.** The receiver only keeps a file whose SHA-256
  hash matches the one in the offer. In phase 1 the sender signs the offer;
  in phase 2 every frame, the offer included, is authenticated.
- **Casual observation.** Without the seed, the pixels look like noise
  among other painting, in a pattern that changes with every connection.

**What phase 1 does not protect, and phase 2 does:**

- **The content.** In phase 1 the data is not encrypted: anyone with the
  seed, and anyone who records the canvas and later obtains the seed, can
  read the frames. In phase 2 every frame is encrypted with keys that exist
  only during the connection, and the data pixels cannot be found with the
  seed.
- **Integrity of individual frames.** In phase 1 a CRC-32 protects against
  damage, not against forgery; the signed hash catches a changed file at
  the end. In phase 2 a forged frame is rejected at once.

**What neither phase protects:**

- **That a transfer happens.** A careful observer can notice about 95
  random pixels a second appearing from one network and kept in place.
  The server itself sees which /64 pings which address.
- **The size and timing** of a transfer, and with the seed, who connects
  to whom: the handshake holds the public keys.
- **Against jamming.** Anyone can paint over the pixels; that slows or
  stops a transfer, but cannot change a file unnoticed.

Keep the seed secret, as you would a shared password, and keep each
private key on its own machine.

**Impact on others.** A transfer paints about 95 pixels a second over
other people's work, and repairs them when they are painted over. On this
canvas, where everything is painted over all the time, that is accepted
for this proof of concept, but it is still someone else's picture.

## 11. Live results

Tests between two parties in different /64 networks, December 2026.
Details are in the readme's
[Experiment 4](readme.md#experiment-4-file-transfer-over-the-canvas).

| Test | Result |
|---|---|
| 1 kB, whole canvas, 95 px/s | Intact; 70 bytes/s, slowed by the 6 s resend timeout. |
| 100 kB, whole canvas, 95 px/s | Intact in 535 s, 187 bytes/s; 25% of frames resent. |
| 10 kB, guarded canvas, whole canvas used | Stalled at the first frame: about 30 of 64 pixels painted over each time. |
| 10 kB, guarded canvas, right-hand strip, 50 px/s | Intact in 80 s, 125 bytes/s (91% of the maximum at that rate); no frames resent, with 2 and with 6 repairs. |
| 10 kB, guarded canvas, automatic region | The guard test chose the same strip (8% bad, whole canvas 55%); intact, 125 bytes/s, no frames resent. |
| 100 kB, automatic region, 50 px/s | Stopped twice by a blocked /64: after about 2.5 and 14 minutes. |
| 100 kB with resuming, automatic region, 50 px/s | Intact after three runs. Run 1 sent 263 of 572 chunks before a block; run 2 resumed there and reached 530 before the next block; run 3, from a second /64 with `--source`, resumed at 530, sent the last 7,250 bytes, and the SHA-256 hash matched. |
| 5 kB encrypted, two /64s on one host, automatic region, 50 px/s | Both sides reported an encrypted connection; intact in 41 s, 121 bytes/s (97% of the maximum at that rate, 30 chunks of 167 bytes), no frames resent. |
| 100 kB encrypted, two /64s on one host, automatic region, 50 px/s | Not finished: paused at 158 of 599 chunks to let the sender's /64 rest. Run 1 got 139 chunks before a block; run 2 resumed there, encrypted, and was blocked after about a minute (see the escalating blocks below). |
| 100 kB between two /64s on one host, automatic region, 50 px/s | Intact after three runs, both parties on one host, each with `--source` on its own /64. The sender's /64 was blocked twice, at 103 and at 324 of 572 chunks; each time the run resumed once it was clear again, 8 to 12 minutes later. The last run sent 248 chunks with only 4 resends, and the SHA-256 hash matched. |
| 3 kB encrypted, two /64s on one host, automatic region, 95 px/s, on the 2560 x 1440 canvas | The guard test chose the bottom band, 0,1080,2560,360, which the old canvas did not have (8% bad, whole canvas 24%); intact in 33 s, 90 bytes/s. 25 of 51 frames were resent, almost all because pixels were painted over: the canvas was far busier than before. |

**What the damage is.** While pixels got through, nearly every wrong pixel
had appeared and was then painted over; very few were lost on the way. On
a guarded day, about half of any test pixels were painted back within
seconds over most of the canvas, while some strips stayed almost free.

**The blocked /64.** Ten times, the server stopped painting pixels from
the sending /64, while still answering its pings. The block covered every
host in that /64. A first block of a /64 ended after 5 to 60 minutes.
Before each block, the /64 had sent about 25,000, 16,000, 22,000, 41,700,
19,000, 19,000, 15,500, 22,000, 15,000 and 3,500 pixels, over 1 to 43
minutes, at 50 or 95 pixels per second. No single count or rate explains
all ten, so the trigger is not known.

**Blocks escalate.** One /64 was blocked four times in about 90 minutes,
each time resuming as soon as it was clear again, at 50 pixels per
second:

| Block | Pixels sent since it was last clear | Sending time | Block lasted |
|---|---|---|---|
| 1 | about 15,500 | 12 min, with a pause | under 9 min |
| 2 | about 22,000 | 7 min | under 12 min |
| 3 | about 15,000 | 5 min | 21 to 31 min |
| 4 | about 3,500 | 1 min | over 2 min, when it was left to rest |

Each time, the /64 was blocked sooner, and stayed blocked longer. So the
server seems to count over a longer period than a few minutes, perhaps an
hour or more, and to punish a /64 that keeps coming back. During block 3,
about 1,150 test pixels were also sent into the blocked /64 by mistake,
which may have lengthened it. Pings from the blocked /64 to other hosts,
and to the canvas server itself, were answered normally throughout, with
the same round-trip times as from the other /64s: the block is the
server's, not the network's.

**A block covers one /64, not the connection.** With three /64s of the
same connection on one host, a block of one of them left the other two
working: right after it, test pixels from the blocked /64 did not appear
(0 of 40), while those from the other two all did (40 of 40 each). So
`--source` with another /64 of the same connection is a real way around
a block.

**Guards change.** In the third resume run, the guard test found a band
with only 2% bad test pixels, yet 20 of the 69 frames sent there needed a
resend, all with pixels painted over. A guard may start, or move, after
the test; the test is a snapshot of a few seconds.

**What the site documents.** The site documents only the rate
limit. Its own statistics show how the heavy repainting on the canvas
avoids per-/64 limits: on one day it counted about 38 million pixels from
nearly 14 million different /64s, under 3 pixels per network.

## 12. Testing

```sh
python -m unittest test_pixeltransfer
```

The tests cover the position generator against the specification's test
vectors, frame and ACK coding, file names, keys and seeds, and complete
transfers between two peers against a simulated server. The simulated
server applies the real rate limit and 100 ms batching, and can drop
pings, paint over pixels, guard areas with repair loops (instant, or
checking every few seconds), and block a sender's /64 from a given time.
Among other things, the tests check that:

- transfers arrive intact at the specification's damage target, and at
  speed when there is no damage;
- the sender picks the unguarded strip or band, and uses the whole canvas
  when nothing is guarded;
- a blocked sender stops with the right error within about 20 seconds;
- an interrupted transfer resumes and sends only the missing chunks, and
  a changed file is sent in full;
- an unknown key is refused, and an existing file is not overwritten;
- encrypted frames reject a wrong index, a wrong key and any changed byte,
  and the key derivation matches the specification's test vector;
- encrypted transfers arrive intact under damage, at speed without it, and
  at positions that the seed alone does not give;
- a receiver with `--encrypt` ignores a clear request, and a sender with
  `--encrypt` refuses a signed reply without encryption;
- a transfer interrupted in phase 1 resumes in phase 2, and maps from
  earlier versions are still read;
- `--source` binds the ping socket, or passes the address to fping, and
  an interface name gives that interface's stable global address.

The simulation runs on a simulated clock, so the whole suite takes a few
seconds.
