# Pixelpings experiments

[Pixelpings](https://pixelpings.ffmuc.net/) is a shared canvas that you
paint by pinging IPv6 addresses. It was 1920x1080 pixels until December
2026; since then it is 2560x1440 (see [below](#canvas-size)). Each address encodes a pixel's
position and colour. Anyone watching the website sees the canvas change
live.

This repository holds tools for painting the canvas, and four experiments
that use it in other ways:

1. [Measuring the server](#experiment-1-measuring-the-server): what limits
   how fast the canvas can change.
2. [Morse code over one pixel](#experiment-2-morse-code-over-one-pixel):
   sending text by blinking a single pixel black and white.
3. [Canvas activity heatmap](#experiment-3-canvas-activity-heatmap): which
   parts of the canvas people paint, and which pixels stay quiet.
4. [File transfer over the canvas](#experiment-4-file-transfer-over-the-canvas):
   sending any file between two parties, hidden in scattered pixels.

## Contents

| File | Purpose |
|---|---|
| `send_image.py` | Paint an image onto the canvas once. |
| `keep_image.py` | Paint an image, then keep repainting pixels others change. |
| `pixelmorsesender.py` | Send a message in Morse code over one pixel. |
| `pixelmorsereceiver.py` | Watch one pixel and decode its Morse code. |
| `pixelheatmap.py` | Record canvas activity, list quiet pixels, save a heatmap. |
| `pixeltransfer.py` | Transfer files between two parties over the canvas. |
| `pixelMorse.md` | Specification of the Morse code signalling. |
| `pixelTransfer.md` | Specification of file transfer over the canvas (draft; phases 1 and 2 implemented). |
| `pixelTransferGuide.md` | Guide to file transfer: how it works, setup, use, output, troubleshooting, results. |
| `test_send_image.py` | Unit tests for `send_image.py`. |
| `test_keep_image.py` | Unit tests for `keep_image.py`. |
| `test_pixeltransfer.py` | Unit tests for `pixeltransfer.py`, and transfers over a simulated canvas. |
| `test_canvas_size.py` | Tests for reading the canvas size in the Morse tools and the heatmap. |
| `Doxyfile` | Doxygen settings for the code documentation ([below](#code-documentation)). |
| `LICENSE`, `license.md` | MIT License and a summary of it. |
| `contributing.md`, `code_of_conduct.md` | How to contribute, and the rules for doing so. |

## Requirements

- IPv6 connectivity, to send pings. Watching the canvas works over IPv4 too.
- `fping`, for every tool that sends pings. `pixeltransfer.py` uses an
  ICMPv6 socket instead when it can, and needs `fping` only as a fallback.
- Pillow, for `send_image.py`, `keep_image.py`, `pixeltransfer.py` and the
  tests. The Morse and heatmap tools need only the Python standard library.
- `cryptography`, for `pixeltransfer.py` and its tests.

On Debian/Ubuntu, install the dependencies with apt. This avoids installing
Python packages into the externally managed system environment:

```sh
sudo apt install fping python3-pil python3-cryptography
```

For a virtual environment instead, install `python3-full`, create the
environment in this directory, then install `requirements.txt` inside it:

```sh
sudo apt install python3-full fping
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

The scripts are executable: run them as `./send_image.py` from this
directory, or as `python3 send_image.py` with a specific Python, such as
the one in your virtual environment.

Run the tests with `python3 -m unittest`.

## Code documentation

Every script documents its files, functions, classes and constants in
comments that doxygen reads. Doxygen turns them into HTML pages with the
readme as the start page:

```sh
sudo apt install doxygen
doxygen
```

Run `doxygen` in this directory. It writes the pages to `docs/html/`; open
`docs/html/index.html` in a browser. The `docs/` directory is not part of
the repository. Doxygen writes its warnings to `docs/doxygen-warnings.log`,
which should stay empty: it lists everything that is not documented. The
settings were tested with doxygen 1.17. An older version may not know
every setting in `Doxyfile`, such as `MARKDOWN_ID_STYLE`, and then warns
about the links between the documents.

The pages show each script's processing flow, every function with its
parameters and return value, the classes with their attributes, and the
other documents (the specifications and the guide).

When you change the code, document it in the same way:

- Each file starts with `## @file NAME`, `## @brief ...` and, where
  useful, `## @details ...`.
- Each function and class has a docstring: one summary sentence, then
  `@param` for every parameter, `@return` for a return value, and
  `@throws` for errors the caller should expect.
- A module constant has a `##` comment above it, or a `##<` comment after
  it on the same line.
- An attribute set in a method (`self.name = ...`) has a `##` comment on
  the line above. Doxygen does not read a `##<` comment after an attribute
  correctly.
- Leave a blank line between a line that ends in a `##<` comment and a
  following `##` comment. Without it, doxygen adds the second comment to
  the first.

## How painting works

A pixel is painted by pinging an address under the Pixelpings prefix
`2001:678:ed0:1225::/64`:

```
2001:678:ed0:1225:<x>:<y>:<RRGG>:<BB>00
```

`x` and `y` are zero-based decimal coordinates; red, green and blue are
hexadecimal bytes. For example, `2001:678:ed0:1225:640:360:dc00:6700` paints
pixel (640, 360) in the colour `#dc0067`. The server only has to see the
ping; no reply is needed.

The server publishes its settings at `/api/config` and streams every change
to viewers at `/api/events`.

## Sending an image

`send_image.py` paints an image onto the canvas once:

```sh
./send_image.py picture.png --x 100 --y 100
```

Set the image's top-left position with `--x` and `--y`. `--width` and
`--height` are optional; each defaults to the corresponding source-image
dimension. `--scale` applies a percentage to those dimensions (100% is
original size). Width and height are scaled independently, so choose values
with the image's aspect ratio in mind. If the resulting image does not fit
in the remaining canvas area, it is automatically scaled down proportionally
and a warning is printed. Fully transparent pixels are skipped, leaving the
canvas beneath them unchanged. Partially transparent pixels are sent as
their RGB colour because Pixelpings supports RGB, not alpha.

To resize to 200x200 and send pixels in random order, add `--width 200
--height 200 --fuzz`. To scale the source image to half size, use
`--scale 50`. `--rate PIXELS` sets the pixels per second (default 100), at
most the server's limit per /64 (750 in December 2026). In a live test at
`--rate 750`, 500 pixels appeared on the canvas within 1.4 s, at about 620
pixels per second: fping sends somewhat slower than asked at high rates.

### How it works

1. The script opens the image and determines its output dimensions. After
   applying `--scale`, it proportionally reduces an oversized image to fit
   the canvas area available from `--x` and `--y`.
2. Pillow converts the image to RGBA and resizes it with Lanczos resampling.
   The script skips pixels with an alpha value of zero. For partially
   transparent pixels, it sends the RGB values without applying alpha.
3. Each remaining pixel becomes an IPv6 address containing the fixed
   Pixelpings prefix, its zero-based canvas coordinates, and its RGB colour
   encoded as hexadecimal bytes.
4. By default, pixels are processed row by row. With `--fuzz`, the script
   collects and shuffles all pixel addresses before sending them; this uses
   memory proportional to the number of visible pixels.
5. Addresses are submitted to `fping` in batches of up to 500. The progress
   bar advances after each batch and counts submitted pixel addresses, not
   successful echo replies. `fping` sends one IPv6 ping per address with an
   interval of 1000 / `--rate` ms (10 ms by default, so at most 100
   requests per second) and a 100 ms timeout.

`fping` may report targets as unreachable if no echo reply arrives within
its 100 ms timeout, even though the requests were submitted.

### Canvas size

The server reports the canvas size and its rate limit per /64 in
`/api/config`. Every tool reads them at start:

- `send_image.py` and `keep_image.py` check the placement and the size of
  the image against the canvas, and `--rate` against the limit.
- `pixelmorsesender.py` and `pixelmorsereceiver.py` check that the pixel
  lies on the canvas; the receiver also needs the width to find the pixel
  in the live feed.
- `pixelheatmap.py` counts and draws the whole canvas.
- `pixeltransfer.py` uses the whole canvas, or chooses a part of it, and
  sends at most 95% of the limit. Both peers read the size from the same
  server, so they agree on it.

If the server cannot be reached, a tool warns and assumes 2560x1440 and
750 pixels per second. `--server URL` chooses another server. A tool that
is running when the canvas changes size does not notice; start it again.

## Keeping an image on the canvas

Other people paint over your image. `keep_image.py` paints an image like
`send_image.py`, and can then keep it in place until you stop it with
Ctrl-C, in one of two ways:

- **`--live`** follows the server's live feed and repaints a pixel as soon
  as someone paints over it, usually within a second. It needs no
  downloads after the start. This is the better choice in most cases.
- **`--canvas-url URL`** downloads a snapshot of the whole canvas every
  `--interval` seconds (default 5) and repaints the pixels that differ.

```sh
# paint once, like send_image.py
./keep_image.py logo.png --x 100 --y 100

# paint, then repair every pixel as soon as it is painted over
./keep_image.py logo.png --x 100 --y 100 --live

# the same, with the pings spread over two /64s
./keep_image.py logo.png --x 100 --y 100 --live --source vlan30,vlan31

# repair from a snapshot every 5 seconds instead
./keep_image.py logo.png --x 100 --y 100 \
    --canvas-url https://pixelpings.ffmuc.net/api/canvas.png
```

### Options

| Option | Default | Meaning |
|---|---|---|
| `IMAGE` | required | Image file, in any format Pillow reads. |
| `--x X`, `--y Y` | required | Canvas position of the image's top-left corner. |
| `--width W`, `--height H` | image size | Output size; an image that does not fit is scaled down, with a warning. |
| `--scale PERCENT` | 100 | Scales the width and height above. |
| `--fuzz` | off | Send pixels, and each pass's repairs, in random order instead of row by row. |
| `--source ADDRESS\|INTERFACE` | chosen by the system | Send the pings from this IPv6 address, or from the stable global address of this interface (Linux). Repeat it, or separate values with commas, to spread the pings over several /64s ([below](#sending-from-several-64s)). |
| `--rate PIXELS` | 50 | Most pixels per second from each source, at most the server's limit per /64, which the script reads from `/api/config` at start (750 in December 2026, 100 before). The default stays well below it: a /64 that sends a lot is blocked for a while ([below](#sending-from-several-64s)). fping sends somewhat slower than asked at high rates: about 610 pixels per second with `--rate 750`. |
| `--live` | off | Keep the image by following the live feed ([below](#following-the-live-feed)). |
| `--server URL` | `https://pixelpings.ffmuc.net` | Server whose live feed `--live` follows. |
| `--canvas-url URL` | none | Keep the image by downloading this snapshot of the whole canvas ([below](#repairing-from-a-snapshot)). Not together with `--live`. Without either, the script paints once and stops. |
| `--interval SECONDS` | 5 | `--canvas-url` only: time between two downloads of the snapshot. |
| `--tolerance LEVELS` | 0 | Largest difference per colour channel (0 to 255) still counted as correct. Raise it for a lossy snapshot such as a JPEG. |
| `--fping PATH` | `fping` | The fping executable. |

Size, scale, transparency and the pixel addresses work as in
`send_image.py` ([above](#sending-an-image)): fully transparent pixels are
not painted, and are not repaired either.

### Following the live feed

With `--live`, the script reads the server's live feed `/api/events`, the
same stream the website shows:

1. The feed starts with a snapshot of the whole canvas. The script compares
   the image with it and paints only the pixels that are wrong: an image
   that is still largely in place costs few pings to restore.
2. After that, the feed sends every change on the canvas, in batches every
   100 ms. The script keeps its own copy of the canvas up to date, and
   notes each pixel of the image that someone paints over.
3. Every 0.2 s it repaints the pixels it noted. A repaint usually shows up
   in the feed within a second; a pixel that is still wrong 2 s after it
   was sent goes out again, through the next source when there are
   several. Each round sends at most one batch of 500 pixels per source,
   also during the first painting, so the script can react between rounds.
4. It notes which source sent each pixel. When none of the pixels of one
   source appear for 20 s, while it sent at least 300 and the feed shows
   other changes, the server ignores that /64. The script then stops using
   it for 2 hours, twice as long after each further block, at most a day,
   and the other sources go on. With every source resting it sends nothing
   until the first one may send again.
5. When the connection drops, it reconnects, and starts again from the new
   snapshot.

In a live test, a 50-pixel image was painted over twice, 5 and 10 pixels
at a time; each time, every pixel was back within about a second.

### Repairing from a snapshot

With `--canvas-url`, the script compares the image with a snapshot of the
whole canvas, which it downloads before each pass. The Pixelpings server
publishes one at `https://pixelpings.ffmuc.net/api/canvas.png`, a PNG of
about 4 MB. Any URL serving an image of exactly the canvas size will do,
in any format Pillow reads.

1. The script paints the whole image once, in batches of up to 500 pixels,
   each sent by one `fping` run at 100 pings per second.
2. It waits `--interval` seconds, then downloads the snapshot.
3. It compares the image's rectangle in the snapshot with the image, and
   collects every visible pixel whose colour differs by more than
   `--tolerance` on any channel.
4. It sends those pixels again, in batches as in step 1, and goes back to
   step 2.

A pass that finds nothing to repair sends nothing, so while the image is
intact the script costs only the downloads: about 2 MB every 5 seconds
with the defaults. A failed download is reported, and the pass is
skipped; the next one tries again. Damage stays visible until the next
pass, up to `--interval` seconds; `--live` repairs it at once.

### Sending from several /64s

The server limits each /64 to a number of pixels per second (750, with a
burst of 3,000, in December 2026; 100 and 500 before),
and may ignore a /64 for a while after heavy sending (see the
[pixelTransfer guide](pixelTransferGuide.md#11-live-results)). On a host
with more than one /64, `--source` chooses where the pings come from. These
forms are equivalent, and may be mixed:

```sh
--source vlan30,vlan31
--source vlan30 --source vlan31
--source 2001:db8:0:30::5,vlan31
```

- **An interface name** stands for that interface's stable global address:
  not a temporary, deprecated or tentative one. It is looked up once, at
  startup; restart the script after the network prefix changes.
- **An address** must be on this host, or `fping` refuses it.
- **The batches go to the sources in turn**, and one `fping` per source runs
  at the same time, each at `--rate` pixels per second. Two /64s therefore
  paint up to 100 pixels per second by default, or about 1,200 with
  `--rate 750`. In a live test at 100 pixels per second each, two /64s painted a
  1,000-pixel image in 5.6 s, and all 1,000 pixels appeared.
- **Each repair pass starts with the next source.** A pixel whose ping one
  /64 lost, because it was blocked for example, goes out through another
  /64 in a later pass.
- **`--live` stops using a blocked /64.** More /64s do not prevent blocks:
  the batches spread the pixels evenly, so every /64 sends about as much,
  and all of them would be blocked at about the same time. A block is
  noticed within about 20 s ([above](#following-the-live-feed)), and the
  /64 rests for hours, as it must: sending into a blocked /64 makes its
  next block come sooner and last longer. `--canvas-url` and a single
  painting have no live feed to notice a block with, and keep using every
  source.

Without `--source`, the system chooses the address, which is usually the
one of the default route. On a host whose main network is shared with other
devices, leave that network's /64 out, so that a block of a /64 cannot hit
them. The [pixelTransfer guide](pixelTransferGuide.md#several-64s-on-one-host)
shows how to give one host several /64s with VLANs and source routing.

### Output

| Message | Meaning |
|---|---|
| `Sending from 2 source(s), at most 50 pixels per second each: ADDRESS, ADDRESS.` | The addresses `--source` resolved to, and `--rate`. |
| `Progress: [####------] ...` | Pixels submitted so far; not replies received. |
| `Submitted N pixel pings to Pixelpings.` | The first painting is done. |
| `fping marked one or more targets unreachable in N batch(es) ...` | Some replies took longer than fping's 100 ms timeout. Usually harmless: the pings were sent. |
| `Following the live feed of URL; press Ctrl-C to stop.` | `--live` has started. |
| `Live feed connected: N of M pixel(s) to paint.` | `--live`: the snapshot shows N of the image's M pixels wrong; those are painted now. |
| `[12:00:20] Repaired N pixel(s) in the last 10 s; the image is intact.` | `--live`: a summary, at most every 10 s, while there is something to repair. |
| `Warning: N pixel(s) were painted over 5 or more times within a minute ...` | `--live`: another repair loop probably keeps this area (see below). Printed at most every 10 minutes. |
| `Warning: none of the last N pixel(s) sent from ADDRESS appeared in S s ... Resting it for 2 h, until 14:30.` | `--live`: the server ignores that /64; it is not used until then. |
| `[14:30:02] Sending from ADDRESS again after its rest.` | `--live`: the rest is over; the /64 is used again. |
| `Warning: every source is resting; nothing is sent until 14:30 ...` | `--live`: every /64 is blocked; the script waits, and keeps following the feed. |
| `Warning: live feed: ...` | The live feed dropped; the script reconnects. |
| `Watching URL every N s; press Ctrl-C to stop.` | `--canvas-url`: the repair loop has started. |
| `[12:00:05] N wrong pixel(s); re-sending.` | `--canvas-url`: a pass found pixels to repair. |
| `[12:00:10] Canvas matches the image; watching.` | Printed once each time the image is intact again; then the script is silent. |
| `Warning: could not read canvas: ...` | `--canvas-url`: the download failed; the pass is skipped. |
| `Stopped watching.` | Stopped with Ctrl-C. |

### Troubleshooting

| What you see | Cause | What to do |
|---|---|---|
| `cannot find fping executable: fping` | fping is not installed. | `sudo apt install fping`, or give its path with `--fping`. |
| `fping: cannot bind source address : Cannot assign requested address` | A `--source` address is not on this host. | Check the addresses with `ip -6 -br addr`. |
| `interface NAME has no usable global IPv6 address` | The interface has no address in its /64, or is not there. | Check the interface; on a new VLAN, check that router advertisements arrive. |
| `canvas snapshot is WxH, expected WxH` | The URL serves a part of the canvas, or a scaled copy. | Use a URL that serves the whole canvas at full size. |
| `Warning: live feed: snapshot is WxH, expected WxH; the canvas size changed, restart the script` | The server changed the canvas size while the script was running. | Stop the script and start it again. |
| `Warning: could not read the canvas size from URL ...; assuming 2560x1440.` | `/api/config` could not be read. | Check the connection; placement is checked against the assumed size. |
| Pings are submitted, but no pixel changes | The server ignores the /64 for a while, though it still answers the pings. | Add another /64 with `--source`, and let the blocked one rest for some hours; `--live` does this itself. Send less: a lower `--rate`, a smaller image, or a quieter place. |
| The same pixels are repaired in every pass, or the repair-war warning | Someone else keeps that area, or the snapshot is lossy. | Raise `--tolerance` for a JPEG snapshot; otherwise move the image to a quieter place. |

Repair loops work against each other: two scripts that keep different
images in the same place repaint each other's pixels forever, and both use
up their rate limit. In a test, an image placed on top of someone else's
logo was painted back in waves every 2 seconds, each time the other loop
came round. Check the place first, for instance by watching it on the
website for a minute. [Experiment 3](#experiment-3-canvas-activity-heatmap)
shows where the canvas is quiet.

## Experiment 1: measuring the server

**Question:** how fast can the canvas change, as seen by a viewer?

**Method:** read the server settings from `/api/config`, then record the
live event stream at `/api/events` for 60 seconds and measure the time
between updates (12 December 2026).

**Results:**

| Property | Value |
|---|---|
| Rate limit per sending /64 network | 100 pixels/s, burst 500; anything above is dropped silently |
| Rate limit for the whole canvas | 20,000 pixels/s |
| Viewer update interval | 100 ms (10 updates/s) |

The server collects all pixel changes for 100 ms and sends them to viewers
as one batch. In the 60-second recording, 663 batches arrived; the median
gap between them was 100.0 ms and 80% of gaps fell between 97.8 and
101.6 ms. At that time about 550 pixels per second were being painted, from
117 networks.

**Conclusion:** viewers see every change rounded to a multiple of 100 ms.
For anything that uses timing, such as Morse code, this update interval is
the real limit, not the rate limit.

**Since then:** on 18 December 2026 the server reported other settings:

| Property | 12 December | 18 December |
|---|---|---|
| Canvas | 1920 x 1080 | 2560 x 1440 |
| Rate limit per sending /64 | 100 pixels/s, burst 500 | 750 pixels/s, burst 3,000 |
| Rate limit for the whole canvas | 20,000 pixels/s | 150,000 pixels/s |

The canvas was also far busier: about 18,000 pixel changes per second,
against 550 before. Many areas are now kept by other people's repair
loops: a test pixel painted there was painted back within 0.05 to 0.35 s.

## Experiment 2: Morse code over one pixel

**Question:** can a single pixel carry a readable message?

The sender blinks one pixel white (on) and black (off) in Morse code. A
pixel keeps its colour until changed, so the sender pings only when the
colour changes. The full signalling, timing and the reasoning behind the
speed limits are in [pixelMorse.md](pixelMorse.md).

### Speed

The rate limit would allow about 214 words per minute (WPM): the word
"PARIS ", the standard for measuring Morse speed, needs 28 pings. The
100 ms update interval is the real limit. A dot must last well over one
update, or both of its changes can land in the same batch and the dot
disappears:

| Dot length | WPM | Result |
|---|---|---|
| 100 ms | 12 | Unreliable: dots can disappear. |
| 150 ms | 8 | The specification's maximum. |
| 200 ms | 6 | The sender's maximum. |
| 400 ms | 3 | The default. |

### Sending

```sh
./pixelmorsesender.py "CQ CQ TEST"                  # message on the command line
./pixelmorsesender.py --message "CQ CQ TEST"        # the same, with -m/--message
./pixelmorsesender.py --file message.txt            # contents of a file
./pixelmorsesender.py                               # prompt: one message per line
./pixelmorsesender.py --x 500 --y 300 --wpm 6 "SOS"
./pixelmorsesender.py -r -m "CQ CQ TEST"            # keep sending until Ctrl-C
```

The defaults are pixel (1489, 383), the quietest pixel found in
experiment 3 on the old 1920x1080 canvas, and 3 WPM. That pixel may no
longer be quiet; run `pixelheatmap.py` to find a quiet one now. In a test
on the new canvas, "TEST 2560" sent at 6 WPM to pixel (647, 1439), a
pixel the old canvas did not have, was decoded correctly. `--wpm`
accepts up to 6. With `-r`/`--repeat` the message (from the command line or a file) is sent again
and again until Ctrl-C. Between repetitions the pixel stays off for 14 dot
lengths, so the receiver puts each repetition on its own line; `--pause
SECONDS` changes the extra 7 of those. Each colour change is pinged twice
(`--pings`), 20 ms apart, in case one is lost. `--dry-run` prints the timing
instead of sending. Ctrl-C during a message turns the pixel off before
exiting.

### Receiving

```sh
./pixelmorsereceiver.py                               # decoded text on screen
./pixelmorsereceiver.py --output received.txt         # text to a file, status on screen
```

The receiver uses the same defaults as the sender. With `--output` the
screen shows one status line that updates in place:

```
[█]  .-      4.8 WPM  12 chars  last: 'HELLO W'
```

The box shows the pixel as the receiver sees it (`█` on, blank off),
followed by the dots and dashes being received, the estimated speed, the
number of characters written and the most recent text.

The receiver detects the speed by itself: after every dot or dash it
re-estimates the dot length from its recent timings. `--wpm` only sets the
starting estimate; `--fixed-speed` turns detection off. A pause of 10 dot
lengths or more ends a message and starts a new line.

### Results

- **Timing.** A test message "TEST" at 3 WPM arrived at viewers with every
  change within 2 ms of its planned time, far inside the 100 ms rounding.
  The duplicate pings showed up as a single change.
- **Speed detection.** In a simulation with the sender's real timing,
  rounded to 100 ms batches, the receiver decoded a 54-character test
  sentence correctly at 1, 2, 3, 4.5 and 6 WPM, starting from the default
  3 WPM estimate.
- **Live test.** "HELLO WORLD" sent at 6 WPM to pixel (1, 1) was decoded
  exactly, with the speed detected as 6.0 WPM.

### Limitations

- **The first character at high speed.** A single 0.6 s flash could be a
  6 WPM dash or a 2 WPM dot. Until the receiver has seen both a dot and a
  dash, a message that starts with a dash can lose its first character
  ("THE" at 6 WPM came out as "6E"). Pass the sender's speed with `--wpm`
  to avoid this.
- **Other users.** Anyone can paint the same pixel. Pixel (1, 1), the
  first default, was painted white by someone else shortly after the first
  test. The default is now a quiet pixel from experiment 3, but quiet
  areas can fill up; rerun the heatmap before relying on one.
- **Untested assumption.** A pixel that changes twice within one 100 ms
  batch is assumed to show only its final colour.

## Experiment 3: canvas activity heatmap

**Question:** which parts of the canvas do people paint, and which pixels
are safe to use for Morse code?

```sh
./pixelheatmap.py                  # 30 minutes, top 10, heatmap-YYYYMMDD-HHMM.png
./pixelheatmap.py --minutes 60 --top 20 --output busy.png
```

`pixelheatmap.py` records the live event stream (30 minutes by default) and
counts how often each pixel is painted. Then it:

- **Lists the quietest pixels.** Only pixels never painted during the
  recording qualify. They are ranked by their distance to the nearest
  painted pixel, and listed pixels are at least `--separation` (default 50)
  pixels apart, so they do not all come from one empty area. The quietest
  pixel is printed as a ready-to-use sender command.
- **Saves a heatmap PNG.** Pixels never painted are white. Painted pixels
  run from green (least active) through blue (middle) to red (most active),
  on a logarithmic scale so that a few busy pixels do not turn everything
  else green.

Ctrl-C stops the recording early and analyses what was recorded so far.
The analysis takes about 10 seconds.

### Results

A one-minute test run (12 December 2026) recorded about 37,000 updates,
around 616 per second, covering 1.7% of the canvas. The heatmap showed what
people keep repainting: a large "IPv6", a skyline and some solid blocks, the
work of repair loops like `keep_image.py`. The busiest pixel was (0, 0),
painted 49 times in that minute. The quietest pixels lay in the empty area
at the bottom middle of the canvas, up to 205 pixels from any activity.

A 30-minute run (12 December 2026) recorded 1,569,464 updates, 872 per
second. 737,612 of the 2,073,600 pixels were painted at least once (35.6%).
The busiest pixel was again (0, 0), painted 1,376 times.

- **Repaired artwork.** The same pieces stand out: the large "IPv6", a
  skyline labelled "FELDKIRCHEN", "FFMUC" in block letters, an Arch Linux
  logo, a web address at the top right, small icons and solid blocks. They
  show mostly as green and blue: painted repeatedly, but no single area
  dominates. Hardly any red is visible.
- **Busy edges.** A dense band of scattered pixels runs along all four edges
  of the canvas. Pixel (1, 1), the first Morse default, lies in this band,
  which explains why it was painted over during the first test.
- **Quiet areas.** Scattered single paints reach most of the canvas, so the
  quiet areas are smaller than in the one-minute run: the quietest pixel is
  117 px from any activity, against 205 px then. Eight of the ten quietest
  pixels lie in a strip above the bottom edge, between x = 1239 and 1526;
  the other two lie on the right, below the web address.

| Rank | x | y | Distance to nearest activity |
|---|---|---|---|
| 1 | 1489 | 383 | 117 px |
| 2 | 1413 | 371 | 117 px |
| 3 | 1482 | 898 | 116 px |
| 4 | 1289 | 923 | 110 px |
| 5 | 1435 | 916 | 106 px |
| 6 | 1339 | 932 | 102 px |
| 7 | 1239 | 933 | 99 px |
| 8 | 1526 | 925 | 98 px |
| 9 | 1486 | 848 | 95 px |
| 10 | 1389 | 936 | 93 px |

The Morse tools now default to the quietest pixel, (1489, 383).

## Experiment 4: file transfer over the canvas

**Question:** can two parties exchange files of any type over the canvas,
faster than Morse code and hard for others to read along?

`pixeltransfer.py` implements phases 1 and 2 of the specification in
[pixelTransfer.md](pixelTransfer.md). The
[pixelTransfer guide](pixelTransferGuide.md) explains in full how it works,
how to use it, how to read its output and what to do when something goes
wrong; this section is a summary. Each pixel carries 3 bytes in its
colour. 64 pixels form a frame with a CRC, and the frames' pixels are
scattered over the canvas in a pseudo-random pattern that only the two
parties can compute from a shared seed. The parties identify each other
with Ed25519 keys in a signed handshake. The receiver acknowledges what it
has; the sender repaints damaged pixels and resends lost frames. Phase 1,
the default, sends the data in the clear. Phase 2 (`--encrypt`) agrees
fresh keys in the handshake with X25519, encrypts and authenticates every
frame with ChaCha20-Poly1305, and puts the data pixels at positions that
the seed alone does not reveal; a frame then carries 167 instead of 175
file bytes.

### Preparing

Each party creates a key pair and gives the public key file to the other,
who checks its fingerprint. One party creates the seed file and gives a
copy to the other, by a channel others cannot read:

```sh
./pixeltransfer.py keygen keys/peer-a          # keys/peer-a and keys/peer-a.pub
./pixeltransfer.py fingerprint keys/peer-a.pub
./pixeltransfer.py seedgen keys/seed
```

### Transferring

The two parties need different /64 networks, because the rate limit
applies per sending /64. The receiver listens, then the sender connects:

```sh
# peer B, receives into the directory downloads
./pixeltransfer.py listen --seed-file keys/seed --key keys/peer-b \
    --peer-key keys/peer-a.pub --dir downloads

# peer A, sends two files
./pixeltransfer.py send --seed-file keys/seed --key keys/peer-a \
    --peer-key keys/peer-b.pub report.pdf photo.jpg
```

Both show progress on a status line, log each step, and end with a summary
of frames sent and resent and pixels repaired. `-v` also reports every lost
frame: why it counted as lost, and how many of its pixels were wrong on the
canvas, split into pixels that appeared and were then painted over and
pixels that never appeared. The summary then adds these totals and how long
the sender's own pixels took to appear in the live feed. `--repairs N`
sets how often the sender repaints a wrong pixel before it resends the whole
frame (default 2). A pixel that someone paints over after it appeared is
repainted at the next tick, as soon as the live feed shows the change; in
simulation this lets transfers win against repair loops that check every few
seconds. Received files are
written as `<name>.part` and renamed only when their SHA-256 hash matches
the one the sender signed. A transfer that stops part-way resumes: the
receiver keeps the `.part` file with a chunk map (`<name>.part.map`), and
when the same file (same name, size and hash) is offered again, the sender
sends only the missing chunks. Existing files are not replaced unless `listen`
gets `--overwrite`. `--source ADDRESS` or `--source INTERFACE` chooses the
address, and so the /64, that a party sends from; a host with several
/64s, for example on separate VLANs, can then run both parties, or carry
on from another /64 when one is blocked. The
[guide](pixelTransferGuide.md#several-64s-on-one-host) shows how to set
that up.

Parts of the canvas may be guarded by repair loops that paint back every
change at once; no frame survives there. So the sender first paints 384
test pixels spread over an 8 x 4 grid, watches which are painted back, and
picks the least guarded of 13 candidate regions: the whole canvas, 4
horizontal bands or 8 vertical strips. The receiver looks for the
connection request in all of them. `-v` shows the share of bad test pixels
per grid cell. `--region X,Y,W,H` fixes the region instead; both parties
must then give the same one.

If the server ignores the sender's /64, nothing it paints appears. The
sender then stops with an error that says so: at the guard test if none of
the test pixels appeared, or later once none of its pixels appeared for
20 s while the live feed showed other changes.

The tool sends pings through an unprivileged ICMPv6 socket if the system
allows it (the user's group must be in `net.ipv4.ping_group_range`), else
through a raw socket (as root), else with `fping`.

### Results

**Speed.** At 95 pixels per second, a frame carries 175 file bytes, so the
maximum is about 260 bytes per second: 1 MB takes about an hour. This is
about 500 times faster than Morse code at 6 WPM.

**Simulation.** `test_pixeltransfer.py` runs both parties against a
simulated server with the real rate limit and 100 ms batching, and makes it
drop pings and paint over pixels at random. Results of trial runs
(12 December 2026):

| Damage per pixel sent | Result |
|---|---|
| None | 20 kB at 253 bytes/s; no frames resent. |
| 3% of pings lost, 2% painted over | 8 kB at 230 bytes/s; repaired pixels only, no frames resent. |
| 8% lost, 5% painted over (about 10% of frames damaged, the specification's target) | 8 of 8 runs correct, with 1 to 8 frames resent per 3 kB. |
| 15% lost, 10% painted over | 7 of 8 runs correct; in one, a message was lost more than 10 times and the transfer stopped. |

**Live test.** Two hosts in different /64 networks (12 December 2026)
transferred a 1 kB file intact. From the sender's start, the handshake took
5 s. The file then took 14 s, 70 bytes/s, where about 5 s was expected;
the CLOSE afterwards took 9 s instead of about 1 s. Both delays match the
6 s timeout after which a lost frame is resent, which suggests that frames
were lost; that version of the tool did not report it. For a small file
such delays dominate.

A second run sent a 100 kB file, also intact, in 535 s: 187 bytes/s, 72% of
the maximum. The sender resent 193 of its 771 frames (25%); the receiver
decoded 581 of them, so the resent frames had really not arrived, rather
than being resent too early. Only 3.3% of the sender's pixels needed a
repaint. Random, independent damage at that level would be repaired almost
completely (the simulation shows no resent frames at 8% ping loss), so
some pixels must fail persistently. Why is not yet known; the per-pixel
report of `-v` is meant to find out. About 13% of the receiver's ACK frames
were lost as well, which costs little, because each ACK repeats the
previous ones.

Later runs showed what `-v` was meant to find. While the sender's pixels got
through, every wrong pixel had appeared and was then painted over by someone
else; none were lost on the way. That led to the immediate repair described
above. Those runs also showed a server limit the site does not document:
after about 4 minutes of sending at 95 px/s, in one or two transfers, the
server ignored every ping from the sender's /64. It still answered the
pings, but painted nothing, even at 5 px/s, and the block covered every
host in that /64. It ended within an hour. The other /64, which had sent
much less, was not affected. Until the trigger is known, keep transfers
from one /64 to a few minutes.

The next day the canvas was fully painted and largely guarded: about half
of any test pixels were painted back within seconds, and a transfer over
the whole canvas stalled at its first frame, with about 30 of 64 pixels
painted over each time. Only the right-hand strip (x 1680 to 1919) was
almost free. There, 10 kB at 50 px/s arrived intact in 80 s, 125 bytes/s
(91% of the maximum at that rate), with no frames resent, both with 2 and
with 6 repairs per pixel. With the automatic choice, the sender's guard
test found 55% bad test pixels over the whole canvas and 8% in that strip,
chose the strip, and the transfer again needed no resends.

Two 100 kB transfers with the automatic choice ran into the block again,
after about 2.5 and 14 minutes; the second had sent more than 94 kB. The
new check stopped the sender 20 s after its pixels stopped appearing, with
an error that says why. Counting all pixels sent from the /64 before each
of the four blocks gives about 25,000, 16,000, 22,000 and 41,700, over 5
to 43 minutes, at 50 or 95 pixels per second: no single count or rate
explains them, so the trigger is unknown. Each block lasted 30 to 60
minutes. The site's own statistics show why heavy repainters are not
affected by per-/64 limits: on that day it counted about 38 million pixels
from nearly 14 million different /64s, under 3 pixels per network. Since
then, an interrupted transfer resumes where it stopped, so a large file
can be sent in several runs. A 100 kB file arrived intact that way in three
runs: the first two were each stopped by a block after about 6 minutes
(263, then 530 of 572 chunks), and the third, sent from a second /64 with
`--source`, resumed at 530 chunks, sent the last 7,250 bytes, and the hash
matched. A second 100 kB file went between two /64s on one host, each party
with `--source`: the sender's /64 was blocked twice and the transfer resumed
each time it was clear again, 8 to 12 minutes later, until the hash matched.
Right after a block, the other /64s of the same connection still painted
every test pixel, so a block covers one /64, not the whole connection.
Blocks also escalate: a /64 that resumed as soon as each block ended was
blocked four times in about 90 minutes, after about 15,500, 22,000,
15,000 and then only 3,500 pixels, while the blocks grew from under 9 to
about 30 minutes. A blocked /64 should rest for hours, not minutes.
Phase 2 was then checked live with a 5 kB file between the same two /64s:
both sides reported an encrypted connection, and the file arrived intact
in 41 s at 121 bytes/s, 97% of the maximum at 50 px/s, without a single
resent frame.

## Contributing

Contributions are welcome; see [contributing.md](contributing.md) and the
[Code of Conduct](code_of_conduct.md).

## License

This project is licensed under the MIT License; see [LICENSE](LICENSE) and
the summary in [license.md](license.md).
