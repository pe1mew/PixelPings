# pixelMorse: Morse code over a single Pixelpings pixel

This specification describes how to send Morse code over one pixel of the
Pixelpings canvas (https://pixelpings.ffmuc.net/) by switching it between
black and white. It sets the speed limits that follow from the server's rate
limits and update rate.

## Server facts

These values were read from `/api/config` and measured from the live event
stream on 2026-12-12.

| Property | Value | Source |
|---|---|---|
| Canvas size | 1920 x 1080 | `/api/config` |
| Address prefix | `2001:678:ed0:1225::/64` | `/api/config` |
| Rate limit per sending /64 | 100 px/s, burst 500; excess is dropped silently | `/api/config`, site text |
| Global rate limit | 20,000 px/s | `/api/config` |
| Viewer update interval | 100 ms (10 updates/s) | measured |

On 2026-12-18 the server reported a canvas of 2560 x 1440, a rate limit of
750 px/s per /64 with a burst of 3,000, and a global limit of 150,000
px/s. The Morse tools read the canvas size from `/api/config` at start.
None of this changes the timing below.

Viewers receive pixel changes over Server-Sent Events (`/api/events`, event
type `px`). The server collects the changes for 100 ms and sends them as one
`px` message. Over a 60-second measurement, 663 `px` messages arrived. The
median gap between them was 100.0 ms, and 80% of gaps fell between 97.8 and
101.6 ms. The browser redraws only when a message arrives, so a viewer sees
every on and off time rounded to a multiple of 100 ms.

## Signalling

- **Pixel.** One fixed canvas coordinate `(x, y)`, chosen by the sender.
- **States.** On is white (`ffffff`). Off is black (`000000`).
- **Ping address.** The same format as `send_image.py`:
  `2001:678:ed0:1225:<x>:<y>:<RRGG>:<BB>00`, with `x` and `y` in decimal.
  - On: `2001:678:ed0:1225:<x>:<y>:ffff:ff00`
  - Off: `2001:678:ed0:1225:<x>:<y>:0000:0000`
- **Transitions only.** A pixel keeps its colour until changed, so the sender
  pings only when the state changes: one ping at the start of each dot or
  dash, and one at its end.
- **Idle state.** Off. The sender sets the pixel to off before the first
  character and after the last one.

## Messages

- **Start.** A message starts with an off ping, followed by 7 T of silence
  before the first character, so a receiver always sees at least a word gap
  before it.
- **End.** Silence of 10 T or more ends a message. A receiver starts a new
  line of text there.
- **Repeated messages.** A sender that repeats a message leaves at least
  10 T of silence between repetitions, so a receiver keeps them apart.
  `pixelmorsesender.py --repeat` leaves 14 T: an extra pause of 7 T
  (`--pause`) plus the 7 T at the start of every message.

## Timing

Timing follows standard Morse, with the unit *T* as the dot length:

| Element | Length |
|---|---|
| Dot (on) | 1 T |
| Dash (on) | 3 T |
| Gap between dots and dashes within a character (off) | 1 T |
| Gap between characters (off) | 3 T |
| Gap between words (off) | 7 T |

Speed in words per minute uses the PARIS standard of 50 T per word:

```
T (seconds) = 1.2 / WPM
```

### Speed limits

| T | WPM | Status |
|---|---|---|
| 200 ms | 6 | **Default.** A viewer sees a dot as 100–300 ms and a dash as 500–700 ms. This leaves room for network jitter. |
| 150 ms | 8 | **Maximum.** A viewer sees a dot as 100–200 ms and a dash as 400–500 ms. Dots and dashes stay distinguishable only while jitter is small. |
| 100 ms | 12 | Not allowed. When both switches of a dot land in the same 100 ms window, the dot disappears. |

Implementations must reject `T < 150 ms` (above 8 WPM).

`pixelmorsesender.py` is stricter than this specification: it defaults to
3 WPM (T = 400 ms) and accepts at most 6 WPM, which keeps a margin for
network jitter.

The rate limit is not the constraint at these speeds. The word "PARIS " has
14 dots and dashes, which is 28 pings, so 6 WPM needs about 2.8 pings/s
against the 100 px/s allowance. The rate limit alone would allow about
214 WPM.

## Reliability

- **Ping loss.** A lost ping leaves the pixel stuck in the wrong state. The
  sender may send each transition ping more than once.
  `pixelmorsesender.py` sends two by default (`--pings`), 20 ms apart. A
  repeated ping sets the colour the pixel already has, so viewers see a single
  change; in a live test the stream showed each transition once. Two pings
  double the ping cost, which is still far within the rate limit.
- **Overwrites.** Other users can paint the same pixel. Pick a coordinate in
  a quiet area of the canvas. A receiver should treat any colour other than
  white or black as off.
- **Timing source.** Schedule transitions against a monotonic clock from the
  start of the message, not with a sleep after each ping, so delays don't add
  up.

## Receiving

A receiver subscribes to `/api/events`, takes the starting colour of the
pixel from the `snapshot` event, and records the time of each `px` message
that changes the pixel.

- **Starting colour.** The snapshot does not say since when the pixel has
  had its colour, so the receiver must not time it: timing starts at the
  first change after the snapshot. Timing from the snapshot itself turns a
  white pixel into a false dash in front of the first character.
- **On times.** A dot below 2 T, a dash from 2 T. On times far longer than a
  dash (above 6 T) are noise, for example another user painting the pixel
  white.
- **Off times.** Below 2 T a gap within a character, from 2 T a gap between
  characters, from 5 T a gap between words, and from 10 T the end of the
  message.
- **Speed.** The receiver should estimate T from the observed timings rather
  than assume it. `pixelmorsereceiver.py` re-estimates T after every element
  from its recent dots, dashes and gaps within characters. Until it has seen
  both a dot and a dash, a single on time is ambiguous (0.6 s is a 6 WPM dash
  or a 2 WPM dot), so the first character of a message can be decoded
  wrongly.

## Open points

- **Untested assumption.** The server is assumed to send only the final
  colour when a pixel changes more than once within one 100 ms window. This
  is the usual design for batched diffs, but it has not been verified. Either
  way, it is the reason dots must last well over 100 ms.
- **Update interval may change.** The 100 ms interval was measured, not
  documented. Re-measure it before relying on the 8 WPM maximum.
