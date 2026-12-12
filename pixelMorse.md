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

The rate limit is not the constraint at these speeds. The word "PARIS " has
14 dots and dashes, which is 28 pings, so 6 WPM needs about 2.8 pings/s
against the 100 px/s allowance. The rate limit alone would allow about
214 WPM.

## Reliability

- **Ping loss.** A lost ping leaves the pixel stuck in the wrong state. The
  sender may send each transition ping twice, about 10 ms apart. Both copies
  land in the same update window, so the repeat is harmless. This doubles the
  ping cost, which is still far within the rate limit.
- **Overwrites.** Other users can paint the same pixel. Pick a coordinate in
  a quiet area of the canvas. A receiver should treat any colour other than
  white or black as off.
- **Timing source.** Schedule transitions against a monotonic clock from the
  start of the message, not with a sleep after each ping, so delays don't add
  up.

## Receiving

A receiver subscribes to `/api/events`, takes the starting colour of the
pixel from the `snapshot` event, and records the time of each `px` message
that changes the pixel. On times are classified as a dot below 2 T and a
dash otherwise. Off times are classified as a gap within a character below
2 T, a gap between characters below 5 T, and a gap between words otherwise.
The receiver should estimate T from the observed dot lengths rather than
assume it.

## Open points

- **Untested assumption.** The server is assumed to send only the final
  colour when a pixel changes more than once within one 100 ms window. This
  is the usual design for batched diffs, but it has not been verified. Either
  way, it is the reason dots must last well over 100 ms.
- **Update interval may change.** The 100 ms interval was measured, not
  documented. Re-measure it before relying on the 8 WPM maximum.
