https://pixelpings.ffmuc.net/

# Send an image

Pixelpings accepts IPv6 ping requests on a 1920x1080 canvas. Set the image's
top-left position with `--x` and `--y`. `--width` and `--height` are optional;
each defaults to the corresponding source-image dimension. `--scale` applies
a percentage to those dimensions (100% is original size). Width and height are
scaled independently, so choose values with the image's aspect ratio in mind.
If the resulting image does not fit in the remaining canvas area, it is
automatically scaled down proportionally and a warning is printed. Fully
transparent pixels are skipped, leaving the canvas beneath them unchanged.
Partially transparent pixels are sent as their RGB color because Pixelpings
supports RGB, not alpha.

## How it works

1. The script opens the image and determines its output dimensions. After
   applying `--scale`, it proportionally reduces an oversized image to fit the
   canvas area available from `--x` and `--y`.
2. Pillow converts the image to RGBA and resizes it with Lanczos resampling.
   The script skips pixels with an alpha value of zero. For partially
   transparent pixels, it sends the RGB values without applying alpha.
3. Each remaining pixel becomes an IPv6 address containing the fixed
   Pixelpings prefix, its zero-based canvas coordinates, and its RGB color
   encoded as hexadecimal bytes.
4. By default, pixels are processed row by row. With `--fuzz`, the script
   collects and shuffles all pixel addresses before sending them; this uses
   memory proportional to the number of visible pixels.
5. Addresses are submitted to `fping` in batches of up to 500. The progress
   bar advances after each batch and counts submitted pixel addresses, not
   successful echo replies. `fping` sends one IPv6 ping per address with a
   10 ms interval and a 100 ms timeout.

On Debian/Ubuntu, install the runtime dependencies with apt (this avoids
installing Python packages into the externally managed system environment):

```sh
sudo apt install fping python3-pil
```

From the repository root, send an image:

```sh
python3 pixelpings/send_image.py pixelpings/images/baaa.png --x 100 --y 100
```

From the `pixelpings` directory, use paths relative to that directory:

```sh
python3 send_image.py images/baaa.png --x 100 --y 100
```

To resize to 200x200 and send pixels in random order, add `--width 200
--height 200 --fuzz`. To scale the source image to half size, use `--scale 50`.
If you run the command from the `pixelpings/images` directory instead:

```sh
python3 ../send_image.py baaa.png --x 100 --y 100 --width 200 --height 200 --fuzz
```

For a virtual environment instead, install `python3-full`, create the
environment from the repository root, then install `pixelpings/requirements.txt`
inside it:

```sh
sudo apt install python3-full fping
python3 -m venv .venv
.venv/bin/python -m pip install -r pixelpings/requirements.txt
```

Coordinates are zero-based; `--x` and `--y` select the image's top-left canvas
pixel. By default pixels are sent row by row; `--fuzz` shuffles their order.
The script displays a progress bar while submitting one request per
non-transparent pixel at no more than 100 requests per second. IPv6 connectivity
is required. `fping` may report targets as unreachable if no echo reply arrives
within its 100 ms timeout, even though the requests were submitted.
